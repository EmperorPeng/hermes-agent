"""Linux process-exit evidence for interrupted tool dispatches."""

from __future__ import annotations

import os
import sys
from uuid import UUID


def _kernel_scope() -> str | None:
    if sys.platform != "linux" or not hasattr(os, "pidfd_open"):
        return None
    from hermes_cli.process_identity import _live_boot_id
    from process_identity import _resolve_local_pid_namespace

    # A fork into a new PID namespace can inherit the parent's Python caches.
    namespace = _resolve_local_pid_namespace().id
    boot = _live_boot_id()
    if not namespace or not boot:
        return None
    try:
        return f"{UUID(boot)}:{namespace}"
    except ValueError:
        return None


def dispatch_owner() -> str | None:
    scope = _kernel_scope()
    return f"{scope}:{os.getpid()}" if scope else None


def dispatch_owner_exited(owner: str | None) -> bool:
    if not isinstance(owner, str) or not owner:
        return False
    scope, _, pid_text = owner.rpartition(":")
    if scope != _kernel_scope() or len(pid_text) > 10 or not pid_text.isascii() or not pid_text.isdecimal():
        return False
    pid = int(pid_text)
    if not 0 < pid < 2**31 or pid == os.getpid():
        return False
    import select

    try:
        fd = os.pidfd_open(pid)
    except ProcessLookupError:
        # A second kernel interface must agree before treating an absent PID as proof.
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return True
        except OSError:
            pass
        return False
    except OSError:
        return False
    try:
        # A live process reusing the PID conservatively keeps the hold.
        poller = select.poll()
        poller.register(fd, select.POLLIN)
        return any(events & select.POLLIN for _, events in poller.poll(0))
    except OSError:
        return False
    finally:
        os.close(fd)
