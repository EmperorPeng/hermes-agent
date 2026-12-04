"""Reserve one physical Codex Responses stream, including fallback and delegated streams."""

from contextlib import ExitStack
from contextvars import ContextVar
import re
from threading import Lock
import time
from uuid import uuid4

import httpx

from agent.adele_model_policy import ModelRouteDenied
from agent.estop import open_fleet_execution_version, require_fleet_execution_version
from hermes_constants import get_default_hermes_root
from persistence.authority.adele_codex_usage import CodexUsageUnavailable, codex_usage_slot

_ACTIVE = ContextVar("adele_codex_responses_attempt", default=None)
_ID = re.compile(r"[A-Za-z0-9_.:-]{1,200}", re.ASCII)
_USAGE_URL = "https://chatgpt.com/backend-api/wham/usage"


def _included_usage_deadline(payload):
    if not isinstance(payload, dict) or payload.get("plan_type") not in (
        "go", "plus", "pro", "prolite", "promax",
    ):
        return None
    credits = payload.get("credits")
    if not isinstance(credits, dict) or credits.get("has_credits") is not False or credits.get("unlimited") is not False:
        return None
    spend = payload.get("spend_control")
    if (payload.get("rate_limit_reached_type") is not None
            or (spend is not None and (not isinstance(spend, dict) or spend.get("reached") is not False))):
        return None
    additional = payload.get("additional_rate_limits")
    if additional is None:
        additional = []
    if not isinstance(additional, list) or any(not isinstance(item, dict) for item in additional):
        return None
    now = time.time()
    resets = []
    for limits in (payload.get("rate_limit"), *(item.get("rate_limit") for item in additional)):
        if (not isinstance(limits, dict) or limits.get("allowed") is not True
                or limits.get("limit_reached") is not False):
            return None
        windows = [limits[k] for k in ("primary_window", "secondary_window") if limits.get(k) is not None]
        if not windows:
            return None
        for window in windows:
            if not isinstance(window, dict):
                return None
            used, reset = window.get("used_percent"), window.get("reset_at")
            if type(used) not in (int, float) or not 0 <= used < 100 or type(reset) is not int or reset <= now:
                return None
            resets.append(reset)
    return min(resets)


def check_reserved_request(request):
    """Called by the SDK origin guard on the actual request, after merging SDK header overrides."""
    attempt = _ACTIVE.get()
    if attempt is None:
        if request.method == "POST":
            raise ModelRouteDenied("Adèle requires a usage reservation before sending a Codex Responses request")
        return
    if attempt.dispatched or request.method != "POST" or request.url.raw_path != b"/backend-api/codex/responses":
        raise ModelRouteDenied("Adèle requires a new reservation for each physical Codex Responses request")
    headers = {}
    for name in ("authorization", "chatgpt-account-id", "x-openai-internal-codex-residency"):
        values = request.headers.get_list(name)
        if len(values) > 1:
            raise ModelRouteDenied("Adèle could not identify a unique Codex subscription credential")
        if values:
            headers[name] = values[0]
    if not headers.get("authorization", "").lower().startswith("bearer ") or not headers.get("chatgpt-account-id"):
        raise ModelRouteDenied("Adèle requires a subscription token and account ID on the Codex request")
    try:
        with httpx.Client(trust_env=False, follow_redirects=False, timeout=15) as probe:
            response = probe.get(_USAGE_URL, headers={**headers, "cache-control": "no-cache"})
            response.raise_for_status()
            payload = response.json()
            deadline = _included_usage_deadline(payload)
            allowed = (isinstance(payload, dict) and response.headers.get("age", "0").strip() == "0"
                       and payload.get("account_id", headers["chatgpt-account-id"]) == headers["chatgpt-account-id"])
    except (httpx.HTTPError, ValueError, RecursionError):
        raise ModelRouteDenied("Adèle could not confirm this Codex account's current included usage") from None
    if deadline is None or not allowed:
        raise ModelRouteDenied("Adèle could not verify available included Codex usage without credits")
    if attempt.cancelled and attempt.cancelled():
        raise InterruptedError("Codex request interrupted before dispatch")
    require_fleet_execution_version(attempt.fleet_version)
    attempt.slot.begin(attempt.operation, attempt.session)
    if time.time() >= deadline:
        attempt.slot.finish()
        raise ModelRouteDenied("Adèle deferred Codex because a reported quota window reset before dispatch")
    attempt.request = request
    attempt.dispatched = True


def release_rejected_request(response):
    """Only a refusal of the same wire request can undo its write-ahead hold."""
    attempt = _ACTIVE.get()
    if attempt is not None and attempt.dispatched and response.request is attempt.request:
        attempt.slot.finish()
        attempt.dispatched = False


class _ReservedStream:
    def __init__(self, resources, slot, session, operation, cancelled):
        self.resources = resources
        self.slot = slot
        self.session = session
        self.operation = operation
        self.cancelled = cancelled
        self.fleet_version = open_fleet_execution_version()
        self.dispatched = False
        self.terminal = False
        self.closed = False
        self.response_id = None
        self.lock = Lock()

    def __iter__(self):
        for event in self.stream:
            kind = getattr(event, "type", "")
            if kind in {"response.created", "response.completed", "response.incomplete", "response.failed"}:
                response = getattr(event, "response", None)
                rid = getattr(response, "id", None)
                with self.lock:
                    if not self.closed and not self.terminal and isinstance(rid, str) and _ID.fullmatch(rid):
                        if self.response_id is None:
                            self.slot.identify_turn(self.session, rid)
                            self.response_id = rid
                        if rid != self.response_id:
                            raise ModelRouteDenied("Adèle received conflicting Codex response identities")
                        if kind == f"response.{getattr(response, 'status', '')}" and kind != "response.created":
                            self.slot.finish()
                            self.terminal = True
            yield event

    @property
    def response(self):
        return self.stream.response

    def close(self):
        with self.lock:
            if not self.closed:
                self.closed = True
                self.resources.close()


def open_responses_stream(client, kwargs, session_id, *, cancelled=None):
    """Reserve official Codex streams. Leave compatible local SDK streams on their usual path."""
    from openai import APIStatusError

    from agent.adele_model_policy import CODEX_MODEL_BASE_URL, require_bound_sdk_http_client

    if str(getattr(client, "base_url", "") or "").strip().rstrip("/") != CODEX_MODEL_BASE_URL:
        return client.responses.create(**kwargs)
    if not isinstance(getattr(client, "_client", None), httpx.Client):
        raise ModelRouteDenied("Adèle cannot bind this Codex client to a usage reservation")
    require_bound_sdk_http_client(client, CODEX_MODEL_BASE_URL)
    session = session_id if isinstance(session_id, str) and _ID.fullmatch(session_id) else uuid4().hex
    extra = kwargs.get("extra_body")
    context = kwargs.get("context_management")
    if isinstance(extra, dict):
        context = extra.get("context_management", context)
    has_compaction = isinstance(context, list) and any(
        isinstance(item, dict) and item.get("type") == "compaction" for item in context)
    operation = "responses/create (inline compaction enabled)" if has_compaction else "responses/create"
    with ExitStack() as resources:
        try:
            slot = resources.enter_context(codex_usage_slot(get_default_hermes_root().resolve()))
            slot.require_available()
            attempt = _ReservedStream(resources, slot, session, operation, cancelled)
            token = _ACTIVE.set(attempt)
            try:
                attempt.stream = client.responses.create(**kwargs)
            except APIStatusError as exc:
                if exc.status_code in (401, 403, 413, 415):
                    release_rejected_request(exc.response)
                raise
            finally:
                _ACTIVE.reset(token)
            resources.callback(attempt.stream.close)
            if not attempt.dispatched:
                raise ModelRouteDenied("Adèle did not observe the reserved Codex request at its HTTP boundary")
            attempt.resources = resources.pop_all()
            return attempt
        except CodexUsageUnavailable as exc:
            raise ModelRouteDenied(str(exc)) from exc
