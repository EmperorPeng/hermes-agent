"""A stop request distinguishes confirmed process exits from unknown outcomes."""

from agent.i18n import t
from gateway.stop_processes import _kill, stopped_reply
from terminal_backends.process_registry import process_registry


def test_one_failed_kill_does_not_prevent_other_attempts(monkeypatch):
    seen = []

    def kill(pid, **kwargs):
        seen.append(pid)
        if pid == "raises":
            raise RuntimeError("synthetic error")
        if pid == "scope":
            return {"status": "already_exited", "scope_stop_failed": "scope"}
        if pid == "unknown":
            return None
        return {"status": "killed"}

    monkeypatch.setattr(process_registry, "kill_process", kill)
    assert _kill(frozenset({"ok", "raises", "scope", "unknown"})) == 1
    assert set(seen) == {"ok", "raises", "scope", "unknown"}


def test_stop_reply_reports_request_and_unconfirmed_processes():
    reply = stopped_reply("gateway.stop.stopped", 1, attempted=3)
    assert t("gateway.stop.requested") in reply
    assert t("gateway.stop.processes_stopped", count=1) in reply
    assert t("gateway.stop.processes_unconfirmed", count=2) in reply
