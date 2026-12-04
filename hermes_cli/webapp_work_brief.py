"""Read a personal briefing for one explicitly authorized Webapp conversation."""
import asyncio
from contextlib import closing
from datetime import datetime
import hmac
import json
import secrets
import sqlite3
import time

from fastapi import HTTPException
from fastapi.responses import JSONResponse

from gateway.adele_stop_control import _trusted_policy
from gateway.config import Platform
from gateway.owner_identity import host_owner_subject, principal_subject
from gateway.session_authorities import async_owner_scope
from gateway.session_contract import SessionActor, SessionRef
from hermes_cli import kanban_db as kb, webapp_sign_in
from hermes_cli.kanban_attention import is_urgent
from hermes_cli.kanban_commitments import briefing
from hermes_cli.kanban_desktop_work_brief import scope_matches
from hermes_cli.kanban_operator_review import fleet_board_path
from hermes_cli.web_routers.chat_ws import _authority_for_ticket_home
from hermes_cli.web_server_cron import _cron_profile_home
from hermes_constants import get_default_hermes_root
from persistence.core.errors import AuthorityRefusal


_ALERTS = ("overdue", "insufficient_time", "due_soon", "awaiting_approval")
_LIMIT = 24
_SELECTION_KEY = secrets.token_bytes(32)
_SELECTION_SECONDS = 15 * 60


def _selection(scope, generation, view, observed_at, task_id):
    # Bind a returned row to this worker, verified login and exact operator grant.
    payload = json.dumps([scope, generation, view, observed_at, task_id], ensure_ascii=True,
                         sort_keys=True, separators=(",", ":")).encode("ascii")
    return hmac.digest(_SELECTION_KEY, payload, "sha256").hex()


def _scope(root, home, profile, session_id, reader):
    grant = _trusted_policy(root).get("mobile_work_brief")
    if (not scope_matches(grant, home, profile) or not grant["tenant"]
            or grant.get("session_id") != session_id or grant.get("reader") != reader):
        raise PermissionError("No matching mobile reader")
    return grant


def _read(root, scope, generation, view, task_id, observed_at, selection):
    board = scope["board"]
    with kb.scoped_current_board(board), closing(sqlite3.connect(
            fleet_board_path(root, board).as_uri() + "?mode=ro", uri=True, timeout=1)) as conn:
        conn.row_factory = sqlite3.Row
        conn.execute("BEGIN")
        if task_id is not None:
            expected = _selection(scope, generation, view, observed_at, task_id)
            if not hmac.compare_digest(expected.encode(), selection.encode()):
                raise HTTPException(409, "Refresh the briefing to select this card")
            observed = datetime.fromisoformat(observed_at)
            if not 0 <= time.time() - observed.timestamp() <= _SELECTION_SECONDS:
                raise HTTPException(409, "Refresh the briefing to select this card")
            explanation = briefing(conn, tenant=scope["tenant"], explain_task=task_id)
            if (explanation["state"] != "available" or explanation["task_id"] != task_id
                    or "needs_source" in explanation["flags"]):
                raise HTTPException(409, "Card is no longer available in this briefing")
            reasons = [reason["reason"] for reason in explanation["current_reasons"] if reason["reason"] in _ALERTS]
            if any(reason["urgent"] for reason in explanation["current_reasons"]):
                reasons.append("urgent")
            return {"session_id": scope["session_id"], "profile": scope["profile"], "board": board,
                    "tenant": scope["tenant"], "view": view, "task_id": task_id, "observed_at": observed_at,
                    "checked_at": explanation["as_of"], "due_at": explanation["due_at"],
                    "seconds_to_deadline": explanation["seconds_to_deadline"], "estimate_minutes": explanation["estimate_minutes"],
                    "reasons": reasons}
        brief = briefing(conn, tenant=scope["tenant"], include_suggestions=False)
    items = []
    total = 0
    for item in brief["items"]:
        if not item["has_source"]:
            continue
        reasons = [flag for flag in _ALERTS if flag in item["flags"]]
        urgent = any(is_urgent({"reason": reason, "importance": item["importance"]}) for reason in reasons)
        if urgent:
            reasons.append("urgent")
        if (view == "attention") != urgent:
            continue
        total += 1
        if len(items) < _LIMIT:
            items.append({"id": item["id"], "due_at": item["due_at"], "reasons": reasons,
                          "selection": _selection(scope, generation, view, brief["as_of"], item["id"])})
    return {"session_id": scope["session_id"], "profile": scope["profile"], "board": board, "tenant": scope["tenant"],
            "view": view, "as_of": brief["as_of"], "total": total, "items": items}


async def read_for_chat(request, profile, session_id, view, task_id=None, observed_at=None):
    if not webapp_sign_in.applies(request) or not webapp_sign_in.sign_in_of(request):
        raise HTTPException(403, "Signed-in Webapp required")
    session = getattr(request.state, "session", None)
    if not session or not session.user_id:
        raise HTTPException(403, "Signed-in Webapp required")
    if not profile or not session_id or len(session_id) > 256 or view not in ("ordinary", "attention"):
        raise HTTPException(400, "Invalid briefing selection")
    selection = request.headers.get("x-hermes-briefing-selection")
    if any(value is not None for value in (task_id, observed_at, selection)) and not (
            task_id and len(task_id) <= 256 and observed_at and len(observed_at) <= 40
            and selection and len(selection) == 64):
        raise HTTPException(400, "Invalid card selection")
    name, home = _cron_profile_home(profile)
    primary = getattr(request.app.state, "session_authority", None)
    authority = _authority_for_ticket_home(primary, str(home)) if primary is not None else None
    reader = {"provider": session.provider, "issuer": session.issuer or "", "user_id": session.user_id,
              "org_id": session.org_id or ""}
    subject = principal_subject(reader)
    if authority is None or subject != host_owner_subject():
        raise HTTPException(403, "Briefing unavailable in this chat")
    root = get_default_hermes_root(home=home).resolve()
    async with async_owner_scope(authority):
        try:
            scope = await asyncio.to_thread(_scope, root, home, name, session_id, reader)
            actor = SessionActor(subject, authority.profile_id, frozenset({"session:read"}), "")
            authority.authorize(actor, SessionRef(authority.profile_id, session_id), "session:read")
            source = authority.sessions[session_id].source
            if source is None or source.platform != Platform.LOCAL or source.chat_type != "dm":
                raise PermissionError("Personal chat required")
        except (OSError, TypeError, ValueError, AttributeError, AuthorityRefusal):
            raise HTTPException(403, "Briefing unavailable in this chat") from None
        try:
            result = await asyncio.to_thread(_read, root, scope, webapp_sign_in.sign_in_of(request), view,
                                             task_id, observed_at, selection)
        except (OSError, ValueError, RuntimeError, sqlite3.Error):
            raise HTTPException(503, "Briefing data unavailable") from None
    if not webapp_sign_in.check(request):
        raise HTTPException(403, "Signed-in Webapp required")
    return JSONResponse(result, headers={"Cache-Control": "no-store"})
