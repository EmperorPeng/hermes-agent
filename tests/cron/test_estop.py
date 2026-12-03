"""Global emergency stop (`hermes pause` / `hermes resume`) — agent/estop.py.

The ESTOP sentinel is a resumable pause for NEW work only: cron dispatch,
kanban dispatch, and new gateway turns are halted while it is engaged; work
already in flight is never touched. Removing the sentinel (`hermes resume`)
restores normal operation with no restart.

Ported from: gastownhall/gastown estop.go (MIT); related prior art: #26778
(/panic — kill/exit semantics, deliberately different) and #44617
(interrupt in-flight cron — deliberately NOT done here).
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path

import pytest

from agent import estop


@pytest.fixture
def hermes_home(tmp_path, monkeypatch):
    """Point HERMES_HOME at a temp dir and reset estop module log state."""
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    estop._logged_components.clear()
    return tmp_path


# ── sentinel create / remove ────────────────────────────────────────────────


def test_engage_creates_sentinel_and_is_engaged(hermes_home):
    assert estop.is_engaged() is False
    estop.engage()
    assert (hermes_home / "ESTOP").exists()
    assert estop.is_engaged() is True


@pytest.mark.parametrize("check_error", [False, True])
def test_queued_one_shot_releases_unstarted_claim_when_paused(hermes_home, monkeypatch, check_error):
    from unittest.mock import Mock
    from cron import scheduler

    if check_error:
        def unavailable(*_args):
            raise OSError("synthetic pause check failure")
        monkeypatch.setattr(estop, "check_paused", unavailable)
    else:
        estop.engage("test")
    claim, clear, settle = Mock(), Mock(), Mock()
    monkeypatch.setattr(scheduler, "claim_job_for_fire", claim)
    monkeypatch.setattr(scheduler, "clear_run_claim", clear)
    monkeypatch.setattr(scheduler, "settle_unstarted_execution", settle)
    job = {"id": "job", "execution_id": "execution", "schedule": {"kind": "once"}}
    assert scheduler._process_due_job(job, None, None, False) is False
    claim.assert_not_called()
    clear.assert_called_once_with("job")
    settle.assert_called_once()


def test_failed_sentinel_creation_is_not_reported_as_paused(hermes_home, monkeypatch, capsys):
    from hermes_cli.subcommands.pause import cmd_pause

    def denied(*args, **kwargs):
        raise PermissionError("synthetic failure")

    monkeypatch.setattr(Path, "write_text", denied)
    monkeypatch.setattr(Path, "touch", denied)
    assert cmd_pause(argparse.Namespace(reason=None)) == 1
    assert "unable to confirm pause" in capsys.readouterr().out.lower()
    assert "unable to confirm pause" in estop.pause_command("").lower()
    assert not (hermes_home / "ESTOP").exists()


def test_touch_fallback_still_engages_when_payload_write_fails(hermes_home, monkeypatch):
    def denied(*args, **kwargs):
        raise PermissionError("synthetic failure")

    monkeypatch.setattr(Path, "write_text", denied)
    estop.engage("reason")
    assert estop.is_engaged()
    assert estop.get_state() == {"reason": None, "engaged_at": None}


def test_partial_resume_does_not_report_success(hermes_home, monkeypatch, capsys):
    from hermes_cli.subcommands.pause import cmd_resume

    local = hermes_home / "ESTOP"
    root = hermes_home / "root" / "ESTOP"
    root.parent.mkdir()
    local.touch()
    root.touch()
    original_unlink = Path.unlink

    def unlink(path, *args, **kwargs):
        if path == root:
            raise PermissionError("synthetic failure")
        return original_unlink(path, *args, **kwargs)

    monkeypatch.setattr(estop, "_candidate_sentinel_paths", lambda: [local, root])
    monkeypatch.setattr(Path, "unlink", unlink)
    assert cmd_resume(argparse.Namespace()) == 1
    assert "unable to confirm resume" in capsys.readouterr().out.lower()
    assert not local.exists()
    assert root.exists()
    assert "unable to confirm resume" in estop.pause_command("off").lower()
    assert estop.is_engaged()


def test_unknown_fleet_root_holds_work_and_does_not_partially_resume(hermes_home, monkeypatch, capsys):
    from hermes_cli.subcommands.pause import cmd_resume

    local = hermes_home / "ESTOP"

    def unavailable():
        raise OSError("synthetic root lookup failure")

    monkeypatch.setattr(estop, "_canonical_root", unavailable)
    assert estop.is_engaged() is True
    assert estop.get_state() == {"reason": None, "engaged_at": None}
    assert estop.paused_reply() is not None
    local.touch()
    assert cmd_resume(argparse.Namespace()) == 1
    assert "unable to confirm resume" in capsys.readouterr().out.lower()
    assert local.exists()


def test_transient_stat_failure_cannot_report_unpaused(hermes_home, monkeypatch):
    class TransientPath:
        calls = 0

        def stat(self):
            self.calls += 1
            if self.calls % 2:
                raise PermissionError("synthetic transient error")
            raise FileNotFoundError

    path = TransientPath()
    monkeypatch.setattr(estop, "_candidate_sentinel_paths", lambda: [path])
    assert estop.get_state() == {"reason": None, "engaged_at": None}
    assert estop.paused_reply() is not None


@pytest.mark.parametrize("getter", ["get_hermes_home", "get_default_hermes_root"])
def test_real_home_resolver_errors_do_not_use_an_unrelated_default(hermes_home, monkeypatch, getter):
    import hermes_constants

    def unavailable():
        raise OSError("synthetic resolver failure")

    monkeypatch.setattr(hermes_constants, getter, unavailable)
    assert estop.is_engaged() is True
    assert estop.get_state() == {"reason": None, "engaged_at": None}
    assert estop.disengage() is False


def test_disengage_removes_sentinel(hermes_home):
    estop.engage()
    assert estop.disengage() is True
    assert not (hermes_home / "ESTOP").exists()
    assert estop.is_engaged() is False
    # Disengaging when not engaged is a no-op that reports False.
    assert estop.disengage() is False


def test_reason_and_timestamp_stored(hermes_home):
    estop.engage(reason="runaway cron fan-out")
    state = estop.get_state()
    assert state is not None
    assert state["reason"] == "runaway cron fan-out"
    assert state["engaged_at"]  # ISO timestamp string

    raw = json.loads((hermes_home / "ESTOP").read_text(encoding="utf-8"))
    assert raw["reason"] == "runaway cron fan-out"




def test_corrupt_sentinel_still_engages(hermes_home):
    """A hand-touched/corrupt ESTOP file must still pause (fail safe)."""
    (hermes_home / "ESTOP").write_text("not json", encoding="utf-8")
    assert estop.is_engaged() is True
    state = estop.get_state()
    assert state is not None
    assert state.get("reason") is None


# ── paused notice for new gateway turns ─────────────────────────────────────




def test_paused_reply_surfaces_reason_and_resume_hint(hermes_home):
    estop.engage(reason="deploy window")
    notice = estop.paused_reply()
    assert notice is not None
    assert "paused" in notice.lower()
    assert "deploy window" in notice




# ── check_paused: cheap gate + log-once ─────────────────────────────────────




# ── cron scheduler integration ──────────────────────────────────────────────


def test_cron_tick_skips_dispatch_when_engaged(hermes_home, monkeypatch):
    from cron import scheduler

    calls = []

    def _fake_get_due_jobs():
        calls.append(1)
        return []

    monkeypatch.setattr(scheduler, "get_due_jobs", _fake_get_due_jobs)

    estop.engage(reason="test")
    assert scheduler.tick(verbose=False) == 0
    assert calls == [], "engaged ESTOP must skip the due-job scan entirely"


def test_cron_tick_resumes_after_disengage(hermes_home, monkeypatch):
    from cron import scheduler

    calls = []

    def _fake_get_due_jobs():
        calls.append(1)
        return []

    monkeypatch.setattr(scheduler, "get_due_jobs", _fake_get_due_jobs)

    estop.engage()
    scheduler.tick(verbose=False)
    assert calls == []

    estop.disengage()
    scheduler.tick(verbose=False)
    assert calls == [1], "resume must restore normal cron dispatch"


# ── kanban dispatcher integration ───────────────────────────────────────────


def test_kanban_dispatch_blocked_when_engaged(hermes_home):
    from gateway.kanban_watchers_common import _kanban_dispatch_allowed

    assert _kanban_dispatch_allowed() is True
    estop.engage(reason="test")
    assert _kanban_dispatch_allowed() is False
    estop.disengage()
    assert _kanban_dispatch_allowed() is True


# ── gateway turn-start integration ──────────────────────────────────────────


class _FakeSource:
    platform = None
    chat_id = "c1"
    user_id = "u1"
    user_name = "user"
    chat_type = "dm"
    profile = None


class _FakeEvent:
    internal = False
    text = "hello"

    def __init__(self):
        self.source = _FakeSource()

    def get_command(self) -> str | None:
        return None


@pytest.mark.asyncio
async def test_gateway_new_turn_gets_paused_reply(hermes_home):
    from gateway.run import GatewayRunner

    runner = object.__new__(GatewayRunner)
    runner._is_user_authorized = lambda source: True  # bare-instance stub
    estop.engage(reason="maintenance")
    reply = await runner._handle_message(_FakeEvent())
    assert reply is not None
    assert "paused" in reply.lower()
    assert "maintenance" in reply


@pytest.mark.asyncio
async def test_heartbeat_authority_does_not_admit_while_paused(hermes_home, monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock, Mock

    from gateway import run_heartbeat_acceptance
    from gateway.run import GatewayRunner

    runner = object.__new__(GatewayRunner)
    runner._warm_goals_session_db = AsyncMock()
    runner._delivery_adapter_for = lambda source: SimpleNamespace(_message_handler=True)
    runner._prime_revived_route = Mock()
    runner.session_authority = object()
    admit = AsyncMock(return_value=True)
    monkeypatch.setattr(run_heartbeat_acceptance, "admit_heartbeat", admit)
    source = _FakeSource()
    watch = {"route": (source, "session")}

    estop.engage("maintenance")
    await runner._heartbeat_poll_watch(watch, "route", source, "session")
    admit.assert_not_awaited()
    assert watch == {"route": (source, "session")}

    estop.disengage()
    await runner._heartbeat_poll_watch(watch, "route", source, "session")
    admit.assert_awaited_once()


def test_gateway_holds_new_turn_when_pause_check_unavailable(hermes_home, monkeypatch):
    import builtins

    from agent.i18n import t
    from gateway.run import GatewayRunner

    runner = object.__new__(GatewayRunner)
    runner._mute_drops = lambda event: False
    event = _FakeEvent()
    real_import = builtins.__import__

    def unavailable(name, *args, **kwargs):
        if name == "agent.estop":
            raise ImportError("pause module unavailable")
        return real_import(name, *args, **kwargs)

    with monkeypatch.context() as outage:
        outage.setattr(builtins, "__import__", unavailable)
        assert runner._hm_estop_gate(event, event.source, False) == t("gateway.pause.check_unavailable")
        command = _FakePauseEvent("off")
        assert runner._hm_estop_gate(command, command.source, False) is None

    assert runner._hm_estop_gate(event, event.source, False) is None


def test_gateway_holds_new_turn_when_pause_check_raises(hermes_home, monkeypatch):
    from agent.i18n import t
    from gateway.run import GatewayRunner

    runner = object.__new__(GatewayRunner)
    runner._mute_drops = lambda event: False
    event = _FakeEvent()

    def fail():
        raise OSError("synthetic check failure")

    monkeypatch.setattr(estop, "paused_reply", fail)
    assert runner._hm_estop_gate(event, event.source, False) == t("gateway.pause.check_unavailable")


@pytest.mark.asyncio
async def test_gateway_internal_events_bypass_estop(hermes_home):
    """Internal events (in-flight work completions) must NOT be paused."""
    from gateway.run import GatewayRunner

    runner = object.__new__(GatewayRunner)
    estop.engage()
    event = _FakeEvent()
    event.internal = True
    # An internal event proceeds past the estop gate; the bare runner then
    # blows up further down the pipeline on missing attributes — that error
    # (anything but a paused reply) proves the gate let it through.
    try:
        reply = await runner._handle_message(event)
    except Exception:
        return
    assert reply is None or "paused" not in (reply or "").lower()


# ── CLI: hermes pause / hermes resume ───────────────────────────────────────


def test_cli_pause_engages_with_reason(hermes_home, capsys):
    from hermes_cli.subcommands.pause import cmd_pause

    rc = cmd_pause(argparse.Namespace(reason="ops incident"))
    assert rc == 0
    assert estop.is_engaged() is True
    assert estop.get_state()["reason"] == "ops incident"
    assert "paused" in capsys.readouterr().out.lower()


def test_cli_pause_idempotent(hermes_home, capsys):
    from hermes_cli.subcommands.pause import cmd_pause

    assert cmd_pause(argparse.Namespace(reason=None)) == 0
    assert cmd_pause(argparse.Namespace(reason=None)) == 0
    assert estop.is_engaged() is True


def test_cli_resume_disengages(hermes_home, capsys):
    from hermes_cli.subcommands.pause import cmd_pause, cmd_resume

    cmd_pause(argparse.Namespace(reason=None))
    rc = cmd_resume(argparse.Namespace())
    assert rc == 0
    assert estop.is_engaged() is False
    assert "resumed" in capsys.readouterr().out.lower()






# ── hermes status surfacing ─────────────────────────────────────────────────


def test_status_line_when_paused(hermes_home):
    from hermes_cli.status import _estop_status_line

    assert _estop_status_line() is None
    estop.engage(reason="ops")
    line = _estop_status_line()
    assert line is not None
    assert "paused" in line.lower()
    assert "ops" in line
    estop.disengage()
    assert _estop_status_line() is None


# ── post-merge audit fixes (#81148 follow-up) ───────────────────────────────


@pytest.mark.parametrize("error", [PermissionError, NotADirectoryError])
def test_is_engaged_fails_safe_on_stat_error(hermes_home, monkeypatch, error):
    """A stat failure must report ENGAGED (fail safe) — the pause has to
    hold even when HERMES_HOME is misbehaving, matching the module's
    corrupt-sentinel doctrine."""
    class _BoomPath:
        def stat(self):
            raise error("synthetic stat failure")

    monkeypatch.setattr(estop, "sentinel_path", lambda: _BoomPath())
    assert estop.is_engaged() is True
    assert estop.get_state() is not None
    assert estop.paused_reply() is not None


class _FakeCmdEvent(_FakeEvent):
    text = "/status"

    def get_command(self):
        return "status"

    def get_command_args(self):
        return ""


@pytest.mark.asyncio
async def test_gateway_slash_commands_bypass_estop(hermes_home):
    """Recognized slash commands must pass the estop gate — /pause off is
    the in-band resume path for messaging-only users, and /status, /help
    and friends must keep working while paused."""
    from gateway.run import GatewayRunner

    runner = object.__new__(GatewayRunner)
    runner._is_user_authorized = lambda source: True
    estop.engage(reason="maintenance")
    # The command proceeds past the estop gate; the bare runner then blows
    # up further down on missing attributes — anything but the paused
    # notice proves the gate let it through.
    try:
        reply = await runner._handle_message(_FakeCmdEvent())
    except Exception:
        return
    assert reply is None or "hermes is paused" not in (reply or "").lower()


class _FakePauseEvent(_FakeEvent):
    def __init__(self, args=""):
        super().__init__()
        self._args = args
        self.text = f"/pause {args}".strip()

    def get_command(self):
        return "pause"

    def get_command_args(self):
        return self._args


@pytest.mark.asyncio
async def test_gateway_pause_command_engages_and_resumes(hermes_home):
    from gateway.run import GatewayRunner

    runner = object.__new__(GatewayRunner)

    reply = await runner._handle_pause_command(_FakePauseEvent("deploy window"))
    assert "paused" in reply.lower()
    assert estop.is_engaged() is True
    assert estop.get_state()["reason"] == "deploy window"

    # Re-issuing without args reports already-paused instead of clobbering.
    reply = await runner._handle_pause_command(_FakePauseEvent(""))
    assert "already paused" in reply.lower()

    reply = await runner._handle_pause_command(_FakePauseEvent("off"))
    assert "resumed" in reply.lower()
    assert estop.is_engaged() is False

    reply = await runner._handle_pause_command(_FakePauseEvent("off"))
    assert "wasn't paused" in reply.lower()


def test_pause_command_registered_for_gateway():
    from hermes_cli.commands import GATEWAY_KNOWN_COMMANDS, resolve_command

    cmd = resolve_command("pause")
    assert cmd is not None and cmd.name == "pause"
    assert "pause" in GATEWAY_KNOWN_COMMANDS
    # Must be dispatchable while an agent is running (in-band emergency stop).
    assert cmd.busy_policy == "dispatch"


def test_profile_gateway_honors_canonical_root_estop(tmp_path, monkeypatch):
    """fleet-analyst-class: HERMES_HOME is a profile dir; pause lives at root.

    A process launched with HERMES_HOME=~/.hermes/profiles/fleet-analyst must
    still treat ~/.hermes/ESTOP as engaged. Otherwise `hermes pause` is not
    a global emergency stop (t_7b65ff88).
    """
    root = tmp_path / "hermes-root"
    profile = root / "profiles" / "fleet-analyst"
    profile.mkdir(parents=True)
    monkeypatch.setenv("HERMES_HOME", str(profile))
    estop._logged_components.clear()

    assert estop.is_engaged() is False
    (root / "ESTOP").write_text("{\"reason\": \"thundering herd\"}\n", encoding="utf-8")
    assert estop.is_engaged() is True
    assert estop.paused_reply() is not None
    assert "paused" in estop.paused_reply().lower()
    # Profile-local engage still works and is independent.
    estop.engage(reason="local")
    assert (profile / "ESTOP").exists()
    assert estop.is_engaged() is True
    (root / "ESTOP").unlink()
    assert estop.is_engaged() is True  # still held by profile sentinel
    estop.disengage()
    assert estop.is_engaged() is False
