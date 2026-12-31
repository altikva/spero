# -#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#
# __creation__ = 2026-06-03
# __author__ = "jndjama (Joy Ndjama)"
# __copyright__ = "Copyright 2026 ALTIKVA."
# __licence__ = "Apache-2.0 (https://www.apache.org/licenses/LICENSE-2.0)"
# -#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#
# Description: Continuous supervision: run the engine on a schedule until told to stop.

"""Continuous supervision: run the engine on a schedule until told to stop.

Each target gets its own APScheduler interval job at its probe's ``interval``, with
``max_instances=1`` + ``coalesce`` so a slow probe can't pile up or overlap itself.
The loop is just an asyncio event the caller sets to stop (SIGINT/SIGTERM in the CLI).

When the engine has an owned provider, each ``owned`` target gets a task of its own
in place of an interval job: it wakes as soon as the process exits, and twice a
second to notice what another command changed (``spero stop``, ``start``,
``reset``). On the way out every owned process is stopped, then the events still
waiting for the store get one last try, bounded in time.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import Awaitable, Callable, Sequence
from datetime import UTC, datetime, timedelta

from apscheduler.events import EVENT_JOB_ERROR, JobExecutionEvent
from apscheduler.schedulers.asyncio import AsyncIOScheduler

from spero.core.engine import Engine, PolicyChange, TargetOutcome
from spero.core.models import Policy, TargetPolicy
from spero.core.policy import PolicyReloader, PolicyReloadError
from spero.providers.owned import OWNED

logger = logging.getLogger(__name__)

OnOutcome = Callable[[TargetOutcome], Awaitable[None] | None] | None
OnReload = Callable[[PolicyChange | PolicyReloadError], None] | None

# How often an owned target looks for a change made from outside this process.
_OWNED_TICK_S = 0.5
# Pause between an exit and what follows: a signal that ends the whole service
# reaches its children and this process together, and must not cause a restart.
_EXIT_SETTLE_S = 0.1
# How long the owned tasks get to finish what they were doing at shutdown.
_OWNED_DRAIN_S = 5.0


async def _tick(
    engine: Engine,
    target: TargetPolicy,
    store_engine: object | None,
    on_outcome: OnOutcome,
) -> None:
    while True:
        outcome = await engine.supervise(target)
        if store_engine is not None:
            await engine.persist(store_engine)
        if on_outcome is not None:
            result = on_outcome(outcome)
            if asyncio.iscoroutine(result):
                await result
        # The network came back while this check was being alerted on, stored or printed:
        # its job was still running, so the scheduler could not bring the next one forward.
        if not engine.is_due_again(target.name):
            return


def build_scheduler(
    engine: Engine,
    policy: Policy,
    *,
    store_engine: object | None = None,
    on_outcome: OnOutcome = None,
    default_interval: int = 30,
) -> AsyncIOScheduler:
    """One interval job per target, started staggered then every probe interval."""
    scheduler = AsyncIOScheduler(timezone=UTC)

    def _on_error(event: JobExecutionEvent) -> None:
        logger.error("watch job %s failed: %s", event.job_id, event.exception)

    scheduler.add_listener(_on_error, EVENT_JOB_ERROR)

    targets = _scheduled(engine, policy.targets)
    _add_jobs(scheduler, engine, targets, store_engine, on_outcome, default_interval)
    return scheduler


def _scheduled(engine: Engine, targets: Sequence[TargetPolicy]) -> list[TargetPolicy]:
    """The targets an interval job checks: all but those supervised as owned processes."""
    if engine.owned is None:
        return list(targets)
    return [t for t in targets if t.provider != OWNED]


def _add_jobs(
    scheduler: AsyncIOScheduler,
    engine: Engine,
    targets: Sequence[TargetPolicy],
    store_engine: object | None,
    on_outcome: OnOutcome,
    default_interval: int,
) -> None:
    now = datetime.now(UTC)
    for i, target in enumerate(targets):
        interval = target.probe.interval or default_interval
        # Stagger first runs so N targets don't all fire (and all persist) at once.
        first = now + timedelta(seconds=min(i * 0.5, float(interval)))
        scheduler.add_job(
            _tick,
            "interval",
            seconds=interval,
            args=[engine, target, store_engine, on_outcome],
            id=target.name,
            max_instances=1,
            coalesce=True,
            misfire_grace_time=interval,
            next_run_time=first,
        )


def _check_now(scheduler: AsyncIOScheduler, engine: Engine) -> None:
    """Bring forward the next check of the targets whose failures were held."""
    for target in engine.policy.targets:
        if engine.is_due_again(target.name) and scheduler.get_job(target.name) is not None:
            scheduler.modify_job(target.name, next_run_time=datetime.now(UTC))


def reconcile_scheduler(
    scheduler: AsyncIOScheduler,
    engine: Engine,
    policy: Policy,
    change: PolicyChange,
    *,
    store_engine: object | None = None,
    on_outcome: OnOutcome = None,
    default_interval: int = 30,
) -> None:
    """Bring the jobs in line with a reloaded policy.

    Only added, removed and changed targets are touched. The job of an unchanged
    target is left alone, so a reload does not shift its schedule.
    """
    for name in (*change.removed, *change.changed):
        if scheduler.get_job(name) is not None:
            scheduler.remove_job(name)
    by_name = {t.name: t for t in policy.targets}
    fresh = [by_name[name] for name in (*change.added, *change.changed)]
    fresh = _scheduled(engine, fresh)
    _add_jobs(scheduler, engine, fresh, store_engine, on_outcome, default_interval)


class _OwnedRunners:
    """The tasks supervising the owned targets, one each."""

    def __init__(
        self,
        engine: Engine,
        stop: asyncio.Event,
        store_engine: object | None,
        on_outcome: OnOutcome,
    ) -> None:
        self.engine = engine
        self.stop = stop
        self.store_engine = store_engine
        self.on_outcome = on_outcome
        self.closing = False
        self._tasks: dict[str, tuple[asyncio.Event, asyncio.Task[None]]] = {}
        assert engine.owned is not None
        engine.owned.on_exit = self.wake

    def wake(self, name: str) -> None:
        if name in self._tasks:
            self._tasks[name][0].set()

    async def sync(self, policy: Policy) -> None:
        """Run one task per owned target of ``policy``, and only for those."""
        wanted = [t.name for t in policy.targets if t.provider == OWNED]
        gone = [name for name in self._tasks if name not in wanted]
        await asyncio.gather(*(self._retire(name) for name in gone))
        for name in wanted:
            if name in self._tasks:
                self.wake(name)  # apply new settings now
                continue
            wake = asyncio.Event()
            self._tasks[name] = (wake, asyncio.create_task(self._run(name, wake)))

    async def _retire(self, name: str) -> None:
        wake, task = self._tasks.pop(name)
        wake.set()  # the task sees it left the table and returns
        await task
        await self.engine.release_owned(name, "no longer an owned target of the policy")
        await self._persist()

    async def _persist(self) -> None:
        if self.store_engine is not None:
            await self.engine.persist(self.store_engine)

    async def _run(self, name: str, wake: asyncio.Event) -> None:
        last: object = None
        while not (self.closing or self.stop.is_set()):
            entry = self._tasks.get(name)
            target = next((t for t in self.engine.policy.targets if t.name == name), None)
            if entry is None or entry[0] is not wake or target is None or target.provider != OWNED:
                return
            wake.clear()
            try:
                outcome = await self.engine.supervise(target)
                await self._persist()
                # Only changes are passed on: this runs far more often than a probe.
                action = outcome.action
                seen = (outcome.healthy, outcome.stopped, outcome.detail, action and action.status)
                if seen != last and self.on_outcome is not None:
                    result = self.on_outcome(outcome)
                    if asyncio.iscoroutine(result):
                        await result
                last = seen
            except Exception:  # one bad pass must not end the supervision of a target
                logger.exception("supervision of %s failed", name)
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(wake.wait(), _OWNED_TICK_S)
                await asyncio.sleep(_EXIT_SETTLE_S)

    async def close(self) -> None:
        """Stop every owned process, then let the tasks end."""
        self.closing = True
        for wake, _ in self._tasks.values():
            wake.set()
        await self.engine.close_owned()
        tasks = [task for _, task in self._tasks.values()]
        if tasks:
            _, pending = await asyncio.wait(tasks, timeout=_OWNED_DRAIN_S)
            for task in pending:  # stuck on a slow alert channel; nothing left to start
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            # A start that was under way when the first pass ran.
            await self.engine.close_owned()
        self._tasks.clear()


async def watch(
    engine: Engine,
    policy: Policy,
    *,
    store_engine: object | None = None,
    on_outcome: OnOutcome = None,
    stop: asyncio.Event | None = None,
    reloader: PolicyReloader | None = None,
    reload_now: asyncio.Event | None = None,
    on_reload: OnReload = None,
    poll_interval: float = 2.0,
) -> None:
    """Run the scheduler until ``stop`` is set, then shut it down cleanly.

    With a ``reloader`` the policy can change while running: setting ``reload_now``
    (SIGHUP in the CLI) reloads at once, and a reloader built with ``on_change``
    also picks up edits to the file. A file that fails to load never stops
    supervision; the current policy stays in force and ``on_reload`` gets the error.
    """
    stop = stop or asyncio.Event()
    scheduler = build_scheduler(engine, policy, store_engine=store_engine, on_outcome=on_outcome)
    scheduler.start()
    engine.network.on_back = lambda: _check_now(scheduler, engine)
    owned = None
    try:
        if engine.owned is not None:
            owned = _OwnedRunners(engine, stop, store_engine, on_outcome)
            await owned.sync(policy)
        if reloader is None:
            await stop.wait()
            return
        reload_now = reload_now or asyncio.Event()
        while not await _stop_or_wake(stop, reload_now, poll_interval):
            force = reload_now.is_set()
            reload_now.clear()
            try:
                new_policy = reloader.poll(force=force)
            except PolicyReloadError as exc:
                if on_reload is not None:
                    on_reload(exc)
                else:
                    logger.warning("policy reload skipped, keeping the current policy: %s", exc)
                continue
            if new_policy is None:
                continue
            change = await engine.apply_policy(new_policy)
            reconcile_scheduler(
                scheduler,
                engine,
                new_policy,
                change,
                store_engine=store_engine,
                on_outcome=on_outcome,
            )
            if owned is not None:
                await owned.sync(new_policy)
            if on_reload is not None:
                on_reload(change)
            else:
                logger.info("policy reloaded: %s", change.summary())
    finally:
        if scheduler.running:
            scheduler.shutdown(wait=False)
        try:
            await engine.close_investigations()
            if owned is not None:
                await owned.close()
            await engine.network.close()
            await engine.outbox.close()
        finally:  # last, so that it includes how the owned processes ended
            await engine.store_last(store_engine)
            engine.report_lost()


async def _stop_or_wake(stop: asyncio.Event, wake: asyncio.Event, timeout: float) -> bool:
    """Wait for ``stop``, ``wake`` or the timeout. True means stop."""
    waiters = [asyncio.ensure_future(stop.wait()), asyncio.ensure_future(wake.wait())]
    try:
        await asyncio.wait(waiters, timeout=timeout, return_when=asyncio.FIRST_COMPLETED)
    finally:
        for waiter in waiters:
            waiter.cancel()
    return stop.is_set()
