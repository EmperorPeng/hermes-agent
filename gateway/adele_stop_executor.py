"""Observe the durable Adele latch and signal Gateway-owned work."""

from __future__ import annotations

import asyncio
import logging
import sys
from collections.abc import Callable

from agent.interrupt_compat import request_hard_interrupt
from gateway.config import Platform
from gateway.session_authorities import all_authorities
from gateway.session_runtime_workers import executing_sessions, physical_workers, side_agents
from hermes_constants import get_default_hermes_root, get_hermes_home
from persistence.authority.adele_stop import (
    GATEWAY_WORK_CATEGORIES,
    StopStateUnavailable,
    read_detached_worker_presence,
    read_stop_state,
    record_gateway_observation,
)

logger = logging.getLogger(__name__)
_REASON = "Adele fleet emergency stop"


class GatewayStopObserver:
    """One Gateway's local view of a single fleet stop generation."""

    def __init__(self, runner):
        self.runner = runner
        self._signalled: set[tuple] = set()
        self.signal_errors = False

    def _signal_once(self, key: tuple, signal: Callable[[], object]) -> None:
        if key in self._signalled:
            return
        self._signalled.add(key)
        try:
            if signal() is False:
                self.signal_errors = True
        except Exception:
            self.signal_errors = True
            logger.warning("Unable to signal Gateway work for Adele fleet stop", exc_info=True)

    def _stop_legacy_turn(self, key: str, pending: bool) -> None:
        self.runner._interrupt_running_turn(
            key, interrupt_reason=_REASON, invalidation_reason="adele_fleet_stop", tool_reason=_REASON,
        )
        if pending:
            from gateway.run_turn_setup_guard import cancel_preagent_setup

            cancel_preagent_setup(self.runner, key)

    def observe(self) -> tuple[dict[str, int], bool, bool]:
        """Signal owner-loop work and sample what this runtime still tracks."""
        from gateway.run import _AGENT_PENDING_SENTINEL
        from gateway.run_runtime import stop_authority_turns

        remaining = dict.fromkeys(GATEWAY_WORK_CATEGORIES, 0)
        claimed_routes: set[str] = set()
        active_keys: set[tuple] = set()
        for authority in all_authorities(self.runner):
            sessions = list(executing_sessions(authority))
            claimed_routes.update(live.route for _, live, _ in sessions)
            remaining["session_turns"] += len(sessions)
            workers = getattr(authority, "_managed_workers", {})
            managed = tuple(sorted((sid, id(worker)) for sid, worker in workers.items()
                                   if not worker.closed.is_set()))
            spawning = tuple(sorted(getattr(authority, "_managed_spawning", {}).items()))
            remaining["managed_workers"] += len(managed) + len(spawning)
            if sessions or managed or spawning:
                turns = tuple(sorted((sid, generation) for sid, _, generation in sessions))
                token = ("authority", id(authority), turns, managed, spawning)
                active_keys.add(token)
                self._signal_once(
                    token, lambda: stop_authority_turns(
                        authority, in_process=True, reason=_REASON, tool_reason=_REASON),
                )
            for cancel in getattr(authority, "_cron_cancellations", {}).values():
                token = ("cron", id(cancel))
                active_keys.add(token)
                self._signal_once(token, cancel.set)
            for category, work in (("in_process_workers", physical_workers(authority)),
                                   ("side_agents", side_agents(authority))):
                for worker, holder in work:
                    remaining[category] += 1
                    if holder and holder[0] is not None:
                        agent = holder[0]
                        token = (category, id(worker), id(agent))
                        active_keys.add(token)
                        self._signal_once(token, lambda: request_hard_interrupt(agent, _REASON, tool_reason=_REASON))

        for key, agent in self.runner._running_agent_items():
            if key not in claimed_routes:
                remaining["legacy_turns"] += 1
                token = ("legacy", key, id(agent))
                active_keys.add(token)
                self._signal_once(token, lambda: self._stop_legacy_turn(key, agent is _AGENT_PENDING_SENTINEL))

        for future, agent in list(getattr(self.runner, "_deferred_agent_workers", {}).items()):
            if not future.done():
                remaining["deferred_workers"] += 1
                if agent is not None:
                    token = ("deferred", id(future), id(agent))
                    active_keys.add(token)
                    self._signal_once(token, lambda: request_hard_interrupt(agent, _REASON, tool_reason=_REASON))

        adapter_maps = (self.runner.adapters, *self.runner._profile_adapters.values())
        api_adapters = {
            id(adapter): adapter
            for adapters in adapter_maps
            if (adapter := adapters.get(Platform.API_SERVER)) is not None
        }
        for adapter in api_adapters.values():
            count, agents = adapter.fleet_stop_work()
            remaining["api_work"] += count
            for agent_id, agent in agents.items():
                token = ("api_agent", agent_id)
                active_keys.add(token)
                self._signal_once(token, lambda: request_hard_interrupt(agent, _REASON, tool_reason=_REASON))
        if api_runs := sys.modules.get("gateway.platforms.api_server_runs"):
            remaining["api_workers"] = api_runs.api_worker_live_count()

        if background := sys.modules.get("agent.subagents.background"):
            targets, live, workers = background.fleet_stop_work()
            remaining["async_delegations"] = live
            remaining["async_delegation_workers"] = workers
            for delegation_id in targets:
                token = ("delegation", delegation_id)
                active_keys.add(token)
                self._signal_once(token, lambda: background.interrupt_fleet_delegation(delegation_id, _REASON))

        remaining["cron_runs"] = self.runner._running_cron_job_count()
        if cron_workers := sys.modules.get("cron.scheduler_detached_worker"):
            teardowns = cron_workers.live_worker_teardowns()
            remaining["cron_worker_teardowns"] = len(teardowns)
            for future, agent in teardowns.items():
                if not future.done() and agent is not None:
                    token = ("cron_worker", id(future), id(agent))
                    active_keys.add(token)
                    self._signal_once(token, lambda: request_hard_interrupt(agent, _REASON, tool_reason=_REASON))

        attempted = bool(self._signalled)
        self._signalled.intersection_update(active_keys)
        return remaining, attempted, self.signal_errors


async def watch_gateway_stop(runner) -> None:
    """Keep reading the shared latch while this Gateway owns its runtime."""
    executor_id = (getattr(runner, "session_runtime_descriptor", None) or {}).get("instance_id")
    if not executor_id:
        return
    home = get_hermes_home().resolve()
    root = get_default_hermes_root(home=home).resolve()
    loop = asyncio.get_running_loop()
    version = None
    observer = GatewayStopObserver(runner)
    last_report = None
    next_heartbeat = 0.0
    signal_attempted = False
    while True:
        try:
            state = await asyncio.to_thread(read_stop_state, root)
            next_version = state.execution_version if state is not None and state.latched else None
            if version != next_version:
                version, last_report, signal_attempted = next_version, None, False
                next_heartbeat = 0.0
                observer = GatewayStopObserver(runner)
            if next_version is not None:
                remaining, attempted, failed = observer.observe()
                detached = await asyncio.to_thread(read_detached_worker_presence, root)
                remaining["detached_cron_workers"] = int(detached["cron"])
                remaining["kanban_clients"] = int(detached["kanban"])
                remaining["codex_model_operations"] = int(detached["codex"])
                signal_attempted |= attempted
                report = remaining, signal_attempted, failed
                if (report != last_report or loop.time() >= next_heartbeat) and await asyncio.to_thread(
                        record_gateway_observation, root, state=state, executor_id=executor_id,
                        executor_home=str(home),
                        remaining=remaining, signal_attempted=signal_attempted, signal_errors=failed):
                    last_report = report
                    next_heartbeat = loop.time() + 4.0
        except StopStateUnavailable:
            # Admission holds independently while the store is unverified.
            # Preserve the last accepted observation for the next readable poll.
            pass
        await asyncio.sleep(0.5)
