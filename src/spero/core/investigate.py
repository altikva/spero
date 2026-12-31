# -#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#
# __creation__ = 2026-12-29
# __author__ = "jndjama (Joy Ndjama)"
# __copyright__ = "Copyright 2026 ALTIKVA."
# __licence__ = "Apache-2.0 (https://www.apache.org/licenses/LICENSE-2.0)"
# -#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#
# Description: Runs investigations beside supervision, within the limits of the policy.

"""Runs investigations beside supervision, within the limits of the policy.

``request`` never waits: a job is queued and started when a slot is free. Every
investigation is recorded before it starts, so the cooldown and the daily limit
hold across a restart when the store is used. One that cannot be recorded does
not run, since nothing would then bound how often it is repeated.
"""

from __future__ import annotations

import asyncio
import logging
import threading
import time
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from typing import Protocol

from spero.core.models import InvestigationLimits, InvestigatorSpec, TargetPolicy
from spero.investigators import Incident, Investigator, Report, build_investigator

logger = logging.getLogger(__name__)

_DAY_S = 86_400.0
_CLOSE_S = 2.0  # how long a stop waits for the programs to be killed
_KEEP_IN_MEMORY = 200


@dataclass(slots=True, frozen=True)
class Investigation:
    """One investigation, with its report once there is one."""

    id: str
    target: str
    investigator: str
    started_at: float
    finished_at: float | None = None
    report: Report | None = None


class InvestigationStore(Protocol):
    def begin(self, investigation: Investigation) -> None: ...

    def finish(self, id: str, report: Report, finished_at: float) -> None: ...

    def since(self, when: float) -> list[Investigation]: ...

    def recent(self, target: str | None = None, limit: int = 20) -> list[Investigation]:
        """The latest investigations, newest first."""
        ...


class MemoryInvestigationStore:
    def __init__(self) -> None:
        self._rows: dict[str, Investigation] = {}
        self._lock = threading.Lock()

    def begin(self, investigation: Investigation) -> None:
        with self._lock:
            self._rows[investigation.id] = investigation
            while len(self._rows) > _KEEP_IN_MEMORY:
                del self._rows[next(iter(self._rows))]

    def finish(self, id: str, report: Report, finished_at: float) -> None:
        with self._lock:
            if id in self._rows:
                self._rows[id] = replace(self._rows[id], report=report, finished_at=finished_at)

    def since(self, when: float) -> list[Investigation]:
        with self._lock:
            return [r for r in self._rows.values() if r.started_at >= when]

    def recent(self, target: str | None = None, limit: int = 20) -> list[Investigation]:
        with self._lock:
            rows = [r for r in self._rows.values() if target is None or r.target == target]
        return rows[::-1][:limit]


def new_id() -> str:
    return uuid.uuid4().hex


def iso(when: float) -> str:
    return datetime.fromtimestamp(when, UTC).isoformat(timespec="seconds")


async def run_investigation(
    investigator: Investigator,
    incident: Incident,
    target: TargetPolicy,
    *,
    timeout: float,
    redact: bool = True,
) -> Report:
    """One investigation, start to end. A failure comes back as a failed report."""
    if redact:
        incident = incident.redacted()
    incident = incident.bounded()
    try:
        investigator.attach(target, redact=redact)
        report = await asyncio.wait_for(investigator.investigate(incident), timeout)
    except TimeoutError:
        report = Report.failure(f"no report after {timeout:g} s")
    except Exception as exc:
        report = Report.failure(f"{type(exc).__name__}: {exc}")
    return report.redacted() if redact else report


@dataclass(slots=True)
class _Job:
    target: TargetPolicy
    incident: Incident
    spec: InvestigatorSpec
    limits: InvestigationLimits
    cooldown_s: float


class Investigations:
    """The investigations of one engine. ``on_note`` and ``on_report`` are its callbacks."""

    def __init__(
        self,
        store: InvestigationStore | None = None,
        *,
        clock: Callable[[], float] = time.time,
        redact: bool = True,
        build: Callable[[InvestigatorSpec], Investigator] = build_investigator,
    ) -> None:
        self.store: InvestigationStore = store or MemoryInvestigationStore()
        self.clock = clock
        self.redact = redact
        self.build = build
        self.on_note: Callable[[TargetPolicy, str], None] = lambda target, detail: None
        self.on_report: Callable[[TargetPolicy, Report], Awaitable[None]] | None = None
        self._queue: list[_Job] = []
        self._running: dict[asyncio.Task[None], _Job] = {}
        self._admission = asyncio.Lock()
        self._closed = False

    def request(
        self,
        target: TargetPolicy,
        incident: Incident,
        spec: InvestigatorSpec,
        limits: InvestigationLimits,
        cooldown_s: float,
    ) -> None:
        """Queue an investigation. Returns at once."""
        if self._closed:
            return
        self._queue.append(_Job(target, incident, spec, limits, cooldown_s))
        self._pump()

    def cancel(self, name: str) -> None:
        """Drop the queued investigations of a target and end the running ones."""
        self._queue = [job for job in self._queue if job.target.name != name]
        for task, job in self._running.items():
            if job.target.name == name:
                task.cancel()

    def drop_queued(self, name: str) -> None:
        """Drop what has not started: the target recovered."""
        self._queue = [job for job in self._queue if job.target.name != name]

    async def close(self) -> None:
        """End everything (shutdown)."""
        self._closed = True
        self._queue.clear()
        tasks = list(self._running)
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.wait(tasks, timeout=_CLOSE_S)

    def _pump(self) -> None:
        while self._queue and len(self._running) < self._queue[0].limits.concurrent:
            job = self._queue.pop(0)
            task = asyncio.create_task(self._run(job))
            self._running[task] = job
            task.add_done_callback(self._ended)

    def _ended(self, task: asyncio.Task[None]) -> None:
        self._running.pop(task, None)
        if not task.cancelled() and (exc := task.exception()) is not None:
            logger.error("investigation failed: %s", type(exc).__name__)
        if not self._closed:
            self._pump()

    async def _run(self, job: _Job) -> None:
        name = job.target.name
        try:
            refused = await self._admit(job)
        except Exception as exc:
            refused = f"it cannot be recorded ({type(exc).__name__})"
        if refused is not None:
            self.on_note(job.target, f"not investigated: {refused}")
            return
        self.on_note(job.target, f"started by {job.target.investigate_by}")
        try:
            report = await run_investigation(
                self.build(job.spec),
                job.incident,
                job.target,
                timeout=job.spec.timeout_s,
                redact=self.redact,
            )
        except asyncio.CancelledError:
            if not self._closed:
                self.on_note(job.target, "ended: the target is no longer supervised")
                await self._finish(job, Report.failure(f"cancelled: {name} is not supervised"))
            raise
        await self._finish(job, report)
        if self.on_report is not None:
            await self.on_report(job.target, report)

    async def _admit(self, job: _Job) -> str | None:
        """Record the investigation, or say which limit refuses it."""
        async with self._admission:  # two jobs must not both take the last slot
            now = self.clock()
            window = max(_DAY_S, job.cooldown_s)
            past = await asyncio.to_thread(self.store.since, now - window)
            today = [i for i in past if i.started_at >= now - _DAY_S]
            if len(today) >= job.limits.per_day:
                return f"limit of {job.limits.per_day} per day reached"
            name = job.target.name
            last = max((i.started_at for i in past if i.target == name), default=None)
            if last is not None and now - last < job.cooldown_s:
                return f"already done {now - last:.0f} s ago (cooldown {job.cooldown_s:g} s)"
            row = Investigation(job.incident.id, name, job.target.investigate_by, now)
            await asyncio.to_thread(self.store.begin, row)
            return None

    async def _finish(self, job: _Job, report: Report) -> None:
        try:
            await asyncio.to_thread(self.store.finish, job.incident.id, report, self.clock())
        except Exception as exc:  # the report still goes to the alert channel
            self.on_note(job.target, f"report not stored ({type(exc).__name__})")
