"""Read-only Windows citations from a project explicitly enabled on the Gateway."""

from contextlib import closing
import os
import re
import sqlite3

from hermes_cli import kanban_db as kb
from hermes_cli.adele_control import valid_board, valid_status_request_id
from hermes_cli.kanban_commitments import _owner
from hermes_cli.kanban_document_search import search_body
from hermes_cli.kanban_operator_review import fleet_board_path, review_digest


def label(value, limit):
    return isinstance(value, str) and 0 < len(value) <= limit and value.isprintable() and value.strip() == value


def valid(request):
    return (isinstance(request, dict) and set(request) == {"fleet_id", "request_id", "profile", "customer", "project", "query", "cursor"}
            and valid_status_request_id(request["request_id"]) and label(request["fleet_id"], 256)
            and label(request["profile"], 256) and all(label(request[k], 128) for k in ("customer", "project"))
            and label(request["query"], 512) and isinstance(request["cursor"], str)
            and re.fullmatch(r"start|[1-9][0-9]{0,18}\.[0-9a-f]{64}", request["cursor"]) is not None)


def excerpt(value, query):
    text = " ".join("".join(c if c.isprintable() else " " for c in value).split())
    if len(text) > 120:
        return text[:120].rstrip() + "…"
    # Even a single-paragraph document should yield a partial quotation.
    head, sep, _ = text.rpartition(" ")
    if not sep:
        return None
    tail = text.partition(" ")[2]
    terms = query.casefold().split()
    if sum(term in tail.casefold() for term in terms) > sum(term in head.casefold() for term in terms):
        return "…" + tail
    return head + "…"


def read(root, home, policy, request):
    scope = policy.get("document_passage_search")
    if (not valid(request) or not isinstance(scope, dict) or scope.get("gateway_home") != str(home.resolve())
            or scope.get("profile") != request["profile"] or _owner() != request["profile"] or not valid_board(scope.get("board"))
            or "tenant" not in scope or not (scope["tenant"] is None or scope["tenant"] == "" or label(scope["tenant"], 256))
            or (os.environ.get("HERMES_TENANT") and scope["tenant"] != os.environ["HERMES_TENANT"])
            or os.environ.get("HERMES_KANBAN_TASK") or not isinstance(scope.get("projects"), list)
            or {"customer": request["customer"], "project": request["project"]} not in scope["projects"]):
        raise PermissionError("Project search is unavailable")
    board, tenant = scope["board"], scope["tenant"]
    binding = review_digest([str(home.resolve()), policy["fleet_id"], request["profile"], board, tenant,
                             request["customer"], request["project"], request["query"]])
    before = None
    if request["cursor"] != "start":
        anchor, _, stamp = request["cursor"].partition(".")
        if stamp != binding or int(anchor) > 2**63 - 1:
            raise ValueError("Use the cursor from this project search")
        before = int(anchor)
    with kb.scoped_current_board(board), closing(sqlite3.connect(fleet_board_path(root, board).as_uri() + "?mode=ro", uri=True)) as conn:
        conn.row_factory = sqlite3.Row
        conn.execute("BEGIN")
        page = search_body(conn, tenant, request["customer"], request["project"], None, request["query"], 5, before=before)
    cards = []
    for card in page["documents"]:
        hits = []
        for row in card["passages"][:3]:
            name = row["filename"]
            if not label(name, 255) or "/" in name or "\\" in name or not name.lower().endswith(".docx"):
                raise ValueError("Invalid Word citation filename")
            hits.append({"file": name, "paragraph": row["paragraph"], "excerpt": excerpt(row["excerpt"], request["query"]), "role": row["role"]})
        cards.append({"task": card["task_id"], "approval": card["approval_event_id"], "review": card["review_event_id"],
                      "passages": hits, "more": card["more_passages"] or len(card["passages"]) > 3})
    return {"state": "available", "fleet_id": policy["fleet_id"], "request_id": request["request_id"], "profile": request["profile"],
            "board": board, "tenant": tenant, "response_to": review_digest(request), "cards": cards,
            "next": f"{page['next_before']}.{binding}" if page["next_before"] else None,
            "skipped": sum(page["skipped"].values())}
