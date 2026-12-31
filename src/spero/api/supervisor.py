# -#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#
# __creation__ = 2026-06-06
# __author__ = "jndjama (Joy Ndjama)"
# __copyright__ = "Copyright 2026 ALTIKVA."
# __licence__ = "Apache-2.0 (https://www.apache.org/licenses/LICENSE-2.0)"
# -#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#
# Description: Supervisor: drives the engine in the background and exposes live
#              status + recent events as JSON for the control-plane API.

"""A long-lived supervisor that backs the control-plane API.

`spero serve` runs one of these: it drives the supervision loop (the same
`core.watch` scheduler as `spero watch`) in the background and keeps the latest
per-target outcome in memory, so the API can answer "what is this worker
supervising right now, and how is it doing" without re-probing. This is the read
model a remote owner observes (see `spero top --remote`).
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator

from spero.alerting.base import Alerter
from spero.core.breaker import BreakerStore
from spero.core.engine import Approver as ApproverType
from spero.core.engine import Engine, TargetOutcome, deny_all
from spero.core.investigate import Investigations, iso
from spero.core.models import Policy, TargetPolicy
from spero.core.session_watch import SessionWatch
from spero.core.stop import StopStore
from spero.core.watch import watch


class Supervisor:
    """Runs the watch loop and serves its live state as plain dicts."""

    def __init__(
        self,
        policy: Policy,
        *,
        store_engine: object | None = None,
        approver: ApproverType = deny_all,
        approver_name: str = "approver",
        alerter: Alerter | None = None,
        stop_store: StopStore | None = None,
        breaker_store: BreakerStore | None = None,
        investigations: Investigations | None = None,
        sessions: SessionWatch | None = None,
    ) -> None:
        self.policy = policy
        self.sessions = sessions
        if store_engine is not None:
            from sqlalchemy import Engine as SAEngine

            from spero.store.breaker import SQLBreakerStore
            from spero.store.stop import SQLStopStore

            if isinstance(store_engine, SAEngine):
                if breaker_store is None:
                    breaker_store = SQLBreakerStore(store_engine)
                if stop_store is None:
                    stop_store = SQLStopStore(store_engine)
        self.engine = Engine(
            policy,
            approver=approver,
            approver_name=approver_name,
            alerter=alerter,
            breaker_store=breaker_store,
            stop_store=stop_store,
            investigations=investigations,
        )
        self.store_engine = store_engine
        self.latest: dict[str, TargetOutcome] = {}
        self._stop = asyncio.Event()
        self._task: asyncio.Task[None] | None = None
        self._session_task: asyncio.Task[None] | None = None

    def _on_outcome(self, outcome: TargetOutcome) -> None:
        self.latest[outcome.target] = outcome

    async def start(self) -> None:
        self._stop.clear()
        self._task = asyncio.create_task(
            watch(
                self.engine,
                self.policy,
                store_engine=self.store_engine,
                on_outcome=self._on_outcome,
                stop=self._stop,
            )
        )
        if self.sessions is not None:
            self._session_task = asyncio.create_task(self.sessions.run(self._stop))

    async def stop(self) -> None:
        self._stop.set()
        if self._task is not None:
            await self._task
            self._task = None
        if self._session_task is not None:
            await self._session_task
            self._session_task = None

    async def stop_target(self, name: str, reason: str = "") -> bool:
        """Stop supervising the named target on request. Raises KeyError if unknown.

        Returns False if it was already stopped.
        """
        self._target(name)
        changed = await self.engine.stop_target(name, reason)
        await self._refresh(name)
        return changed

    async def start_target(self, name: str) -> bool:
        """Resume supervising the named target. Raises KeyError if unknown.

        Returns False if it was not stopped.
        """
        self._target(name)
        changed = await self.engine.start_target(name)
        self.latest.pop(name, None)  # not probed since the start
        return changed

    async def _refresh(self, name: str) -> None:
        state = await asyncio.to_thread(self.engine.stop_store.get, name)
        if state is not None:
            detail = f"stopped on request: {state.reason}" if state.reason else "stopped on request"
            self.latest[name] = TargetOutcome(name, True, detail, 0, stopped=True)

    def status(self) -> dict[str, object]:
        """Live status: the freeze flag and one entry per declared target."""
        return {
            "frozen": self.policy.frozen,
            "targets": [
                self._target_status(t.name, t.provider, t.probe.type) for t in self.policy.targets
            ],
        }

    def _target_status(self, name: str, provider: str, probe: str) -> dict[str, object]:
        o = self.latest.get(name)
        if o is None:  # not probed yet
            return {
                "target": name,
                "provider": provider,
                "probe": probe,
                "healthy": None,
                "stopped": False,
                "supervised": True,
                "unread": False,
                "failures": 0,
                "detail": "",
                "action": None,
            }
        return {
            "target": name,
            "provider": provider,
            "probe": probe,
            "healthy": None if o.unsupervised or o.unread else o.healthy,
            "stopped": o.stopped,
            "supervised": not o.unsupervised,
            "unread": o.unread,
            "failures": o.failures,
            "detail": o.detail,
            "action": _action_dict(o),
        }

    async def object_yaml(self, name: str) -> str:
        """YAML of the object the named target supervises. Raises KeyError if unknown."""
        from spero.core.inspect import object_yaml

        return await object_yaml(self._target(name))

    async def object_logs(self, name: str, *, tail: int = 200) -> str:
        """Recent log lines of the named target's pod(s). Raises KeyError if unknown."""
        from spero.core.inspect import object_logs

        return await object_logs(self._target(name), tail=tail)

    def stream_logs(self, name: str, *, tail: int = 200) -> AsyncIterator[str]:
        """A live ``kubectl logs -f`` stream for the named target's pods.

        Validates eagerly (KeyError unknown target, LookupError no streamable pods)
        so the caller maps errors to HTTP before the stream opens; the returned async
        iterator yields lines until cancelled.
        """
        from spero.core.inspect import _stream_argv, stream_logs

        target = self._target(name)
        _stream_argv(target, tail=tail)  # raise now if not streamable
        return stream_logs(target, tail=tail)

    def metrics(self) -> str:
        """Prometheus text-format metrics built from the latest per-target state."""
        lines = [
            "# HELP spero_up 1 if the supervisor is running",
            "# TYPE spero_up gauge",
            "spero_up 1",
            "# HELP spero_frozen 1 if the global action freeze is on",
            "# TYPE spero_frozen gauge",
            f"spero_frozen {int(self.policy.frozen)}",
            "# HELP spero_target_healthy 1 healthy, 0 unhealthy",
            "# TYPE spero_target_healthy gauge",
        ]
        for t in self.policy.targets:
            o = self.latest.get(t.name)
            if o is not None and not o.unsupervised and not o.unread:
                lines.append(f'spero_target_healthy{{target="{_esc(t.name)}"}} {int(o.healthy)}')
        lines += [
            "# HELP spero_target_unread 1 if the target could not be read, healthy or not",
            "# TYPE spero_target_unread gauge",
        ]
        for t in self.policy.targets:
            o = self.latest.get(t.name)
            unread = o is not None and o.unread
            lines.append(f'spero_target_unread{{target="{_esc(t.name)}"}} {int(unread)}')
        lines += [
            "# HELP spero_target_stopped 1 if the target is stopped on request",
            "# TYPE spero_target_stopped gauge",
        ]
        for t in self.policy.targets:
            o = self.latest.get(t.name)
            stopped = o is not None and o.stopped
            lines.append(f'spero_target_stopped{{target="{_esc(t.name)}"}} {int(stopped)}')
        lines += [
            "# HELP spero_target_failures consecutive probe failures",
            "# TYPE spero_target_failures gauge",
        ]
        for t in self.policy.targets:
            o = self.latest.get(t.name)
            failures = o.failures if o is not None else 0
            lines.append(f'spero_target_failures{{target="{_esc(t.name)}"}} {failures}')
        return "\n".join(lines) + "\n"

    def _target(self, name: str) -> TargetPolicy:
        target = next((t for t in self.policy.targets if t.name == name), None)
        if target is None:
            raise KeyError(name)
        return target

    def dropped_events(self) -> int:
        """Events lost to the engine's memory limit since the start."""
        return self.engine.dropped

    async def investigations(self, target: str | None, limit: int) -> list[dict[str, object]]:
        """The latest investigations with their reports, newest first."""
        if self.engine.investigations is None:
            return []
        store = self.engine.investigations.store
        rows = await asyncio.to_thread(store.recent, target, limit)
        return [
            {
                "id": i.id,
                "target": i.target,
                "investigator": i.investigator,
                "started_at": iso(i.started_at),
                "finished_at": iso(i.finished_at) if i.finished_at is not None else None,
                "report": i.report.model_dump(mode="json") if i.report is not None else None,
            }
            for i in rows
        ]

    def events(self, limit: int = 50) -> list[dict[str, str]]:
        """Recent events, newest last. From the store if persisting, else in-memory."""
        from sqlalchemy import Engine as SAEngine

        if isinstance(self.store_engine, SAEngine):
            from spero.store import recent_events

            rows = list(reversed(recent_events(self.store_engine, limit=limit)))
        else:
            rows = self.engine.events[-limit:]
        return [
            {"node": e.node, "target": e.target, "kind": e.kind, "detail": e.detail} for e in rows
        ]


def _esc(value: str) -> str:
    """Escape a Prometheus label value (backslash, double-quote, newline)."""
    return value.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")


def _action_dict(o: TargetOutcome) -> dict[str, str] | None:
    if o.action is None:
        return None
    return {
        "remediation": o.action.remediation,
        "status": o.action.status.value,
        "detail": o.action.detail,
    }
