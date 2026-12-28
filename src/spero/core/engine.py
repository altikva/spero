# -#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#
# __creation__ = 2026-06-03
# __author__ = "jndjama (Joy Ndjama)"
# __copyright__ = "Copyright 2026 ALTIKVA."
# __licence__ = "Apache-2.0 (https://www.apache.org/licenses/LICENSE-2.0)"
# -#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#
# Description: The supervision engine: probe -> count failures -> remediate -> alert.

"""The supervision engine: probe -> count failures -> remediate -> alert.

Per target:
check health; on failure increment a counter and, once the failure count reaches a
remediation's ``max_attempts``, run the most-escalated eligible remediation -- but
only as far as its ``autonomy`` allows:

* ``suggest`` -> record a suggestion, never act;
* ``gated``   -> act only if the ``approver`` says yes (human-in-the-loop);
* ``auto``    -> act unattended.

A target with a crash-loop breaker is only remediated when its state can be read
and saved: a restart that cannot be counted would let the breaker never trip.

``policy.frozen`` is the global action freeze; nothing is applied while it is set.
A target stopped on request (``spero stop``, see ``spero.core.stop``) is not probed,
remediated or alerted on until it is started again.

A target that reads as not ready can be given a delay (``unready_grace_s``): until
it has stayed so for that long, readings are recorded and nothing else happens.
A failed reading is not delayed.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from enum import StrEnum

from spero.alerting.base import Alerter, NullAlerter
from spero.core.breaker import BreakerState, BreakerStore, MemoryBreakerStore
from spero.core.models import Autonomy, Policy, RemediationSpec, TargetPolicy
from spero.core.stop import MemoryStopStore, StopState, StopStore
from spero.probes import build_probe
from spero.probes.base import NOT_READY
from spero.providers.base import Provider
from spero.providers.host import make_provider
from spero.remediations import build_remediation
from spero.store.db import error_reason, session_scope
from spero.store.models import Event

logger = logging.getLogger(__name__)

# Decides whether a `gated` remediation may run. Return True to approve.
Approver = Callable[[TargetPolicy, RemediationSpec], Awaitable[bool]]
ProviderFactory = Callable[[str], Provider]


async def deny_all(target: TargetPolicy, spec: RemediationSpec) -> bool:
    """Default approver for unattended runs: gated actions wait for a human."""
    return False


class ActionStatus(StrEnum):
    waiting = "waiting"  # failure count below the remediation threshold
    frozen = "frozen"  # blocked by the global action freeze
    suggested = "suggested"  # autonomy=suggest, not executed
    awaiting_approval = "awaiting_approval"  # autonomy=gated, approver declined
    applied = "applied"  # executed successfully
    failed = "failed"  # executed but the action reported failure
    tripped = "tripped"  # crash-loop breaker tripped, a human must reset the target
    backoff = "backoff"  # breaker backoff: too soon after the last restart
    withheld = "withheld"  # no remediation may act: the failure, or an unusable breaker store


@dataclass(slots=True)
class ActionOutcome:
    remediation: str
    status: ActionStatus
    detail: str = ""


@dataclass(slots=True)
class TargetOutcome:
    target: str
    healthy: bool
    detail: str
    failures: int = 0
    action: ActionOutcome | None = None
    # Stopped on request: not probed, so ``healthy`` only means "not failing".
    stopped: bool = False


@dataclass(slots=True, frozen=True)
class PolicyChange:
    """What a policy reload did to the target list, by target name."""

    added: tuple[str, ...] = ()
    removed: tuple[str, ...] = ()
    changed: tuple[str, ...] = ()  # same name, different spec

    def summary(self) -> str:
        return f"{len(self.added)} added, {len(self.removed)} removed, {len(self.changed)} changed"


class Engine:
    def __init__(
        self,
        policy: Policy,
        *,
        provider_factory: ProviderFactory = make_provider,
        approver: Approver = deny_all,
        approver_name: str = "approver",
        alerter: Alerter | None = None,
        breaker_store: BreakerStore | None = None,
        stop_store: StopStore | None = None,
        clock: Callable[[], float] = time.time,
        delay_unready: bool = True,
    ) -> None:
        self.policy = policy
        self.provider_factory = provider_factory
        self.approver = approver
        # Label for the audit trail: who authorizes gated actions on this engine
        # (e.g. "human", "ai", "owner"). `auto` actions are attributed to the policy.
        self.approver_name = approver_name
        self.alerter = alerter or NullAlerter()
        self.breaker_store: BreakerStore = breaker_store or MemoryBreakerStore()
        self.stop_store: StopStore = stop_store or MemoryStopStore()
        self.clock = clock
        # False for a single cycle, which cannot wait out a delay.
        self.delay_unready = delay_unready
        # When each target was first read as not ready, until it reads healthy.
        self._unready_since: dict[str, float] = {}
        self._failures: dict[str, int] = {}
        self._open_alerts: set[str] = set()
        # Targets whose last failure was not remediable (a port held by another
        # process). Entering that state alerts even over an alert already open.
        self._conflicts: set[str] = set()
        # Targets this engine has seen stopped, so the stop and the resume are each
        # recorded once even when another process (`spero stop`) flips the store.
        self._stopped: set[str] = set()
        # Targets dropped by a reload. A probe already in flight when its target was
        # removed must not write state back for it.
        self._retired: set[str] = set()
        # Targets whose stop could not be read at the last look, with the reason.
        self._unread_stops: dict[str, str] = {}
        # Targets already alerted on because their breaker state cannot be used.
        self._blocked: set[str] = set()
        self._persist_failing = False
        self._events: list[Event] = []
        self._lock = asyncio.Lock()
        self._persist_lock = asyncio.Lock()

    @property
    def events(self) -> list[Event]:
        return list(self._events)

    def failures(self, target: str) -> int:
        return self._failures.get(target, 0)

    def _record(self, node: str, target: str, kind: str, detail: str) -> None:
        self._events.append(Event(node=node, target=target, kind=kind, detail=detail))

    async def stop_target(self, name: str, reason: str = "") -> bool:
        """Stop supervising ``name`` on request. Returns False if already stopped.

        Takes effect at once: the failure counter is cleared and an open alert is
        resolved, so the stop itself never pages anyone.
        """
        state = StopState(stopped_at=self.clock(), reason=reason)
        changed = await asyncio.to_thread(self.stop_store.stop, name, state)
        await self._enter_stop(name, state)
        return changed

    async def start_target(self, name: str) -> bool:
        """Resume supervising ``name``. Returns False if it was not stopped."""
        changed = await asyncio.to_thread(self.stop_store.start, name)
        self._leave_stop(name)
        return changed

    def _node(self, name: str) -> str:
        target = next((t for t in self.policy.targets if t.name == name), None)
        return target.provider if target is not None else "spero"

    async def _enter_stop(self, name: str, state: StopState) -> None:
        if name in self._stopped:
            return
        self._stopped.add(name)
        self._failures.pop(name, None)
        self._unready_since.pop(name, None)
        self._conflicts.discard(name)
        self._blocked.discard(name)
        why = f": {state.reason}" if state.reason else ""
        self._record(self._node(name), name, "stop", f"stopped on request{why}")
        if name in self._open_alerts:
            self._open_alerts.discard(name)
            try:
                await self.alerter.resolve(name, "stopped on request")
            except Exception as exc:  # a failing alert channel must not block a stop
                self._record(self._node(name), name, "error", f"resolve failed: {exc}")

    def _leave_stop(self, name: str) -> None:
        if name in self._stopped:
            self._stopped.discard(name)
            self._failures.pop(name, None)
            self._unready_since.pop(name, None)
            self._record(self._node(name), name, "stop", "started: supervision resumed")

    async def _stopped_outcome(self, target: TargetPolicy) -> TargetOutcome | None:
        """The outcome of a target stopped on request, or None if it is supervised.

        With a breaker, a store that cannot be read does not end supervision: the
        last known answer stands, and nothing is remediated until it reads again.
        """
        try:
            state = await asyncio.to_thread(self.stop_store.get, target.name)
        except Exception as exc:
            if target.breaker is None:
                raise
            self._unread_stops[target.name] = error_reason(exc)
            if target.name not in self._stopped:
                return None
            return TargetOutcome(target.name, True, "stopped on request", 0, stopped=True)
        self._unread_stops.pop(target.name, None)
        if state is None:
            self._leave_stop(target.name)
            return None
        await self._enter_stop(target.name, state)
        detail = f"stopped on request: {state.reason}" if state.reason else "stopped on request"
        return TargetOutcome(target.name, True, detail, 0, stopped=True)

    async def apply_policy(self, policy: Policy) -> PolicyChange:
        """Swap in a reloaded policy without losing the state of unchanged targets.

        Targets are matched by name. An unchanged target keeps its failure counter
        and its open alert, so a reload never delays an escalation already under
        way. A changed target (same name, different spec) restarts its counter but
        keeps its open alert, so a still-failing target does not alert twice. A
        removed target loses its counter and has its open alert resolved.
        """
        async with self._lock:
            old = {t.name: t for t in self.policy.targets}
            new = {t.name: t for t in policy.targets}
            change = PolicyChange(
                added=tuple(n for n in new if n not in old),
                removed=tuple(n for n in old if n not in new),
                changed=tuple(n for n in new if n in old and new[n] != old[n]),
            )
            for name in change.removed:
                self._failures.pop(name, None)
                self._unready_since.pop(name, None)
                self._conflicts.discard(name)
                self._blocked.discard(name)
                if name in self._open_alerts:
                    self._open_alerts.discard(name)
                    try:
                        await self.alerter.resolve(name, "removed from policy")
                    except Exception as exc:  # a failing alert channel must not block a reload
                        self._record(old[name].provider, name, "error", f"resolve failed: {exc}")
            for name in change.changed:
                self._blocked.discard(name)
                self._failures.pop(name, None)
                self._unready_since.pop(name, None)
            self._stopped -= set(change.removed)
            self._retired = (self._retired | set(change.removed)) - set(new)
            self.policy = policy
            self._record("spero", "policy", "info", f"policy reloaded: {change.summary()}")
            return change

    async def run_cycle(self) -> list[TargetOutcome]:
        """Supervise every target once, concurrently.

        Serialized by a lock so overlapping callers (a scheduler plus a manual
        trigger) can't double-count failures or double-fire remediations.
        """
        async with self._lock:
            return list(await asyncio.gather(*(self._supervise(t) for t in self.policy.targets)))

    async def supervise(self, target: TargetPolicy) -> TargetOutcome:
        """Supervise a single target (fault-isolated).

        Used by the watch scheduler, which runs one job per target at the target's
        own interval with ``max_instances=1`` -- a target can't overlap itself, and
        distinct targets touch distinct state, so this needs no global lock. Don't
        mix concurrent ``supervise()`` and ``run_cycle()`` on the same engine.
        """
        return await self._supervise(target)

    async def _supervise(self, target: TargetPolicy) -> TargetOutcome:
        # One misbehaving target (a probe/remediation that *raises*) must never take
        # down supervision of the others, so isolate every target here.
        try:
            return await self._supervise_inner(target)
        except Exception as exc:
            self._record(target.provider, target.name, "error", f"{type(exc).__name__}: {exc}")
            failures = self._failures.get(target.name, 0)
            return TargetOutcome(target.name, False, f"error: {exc}", failures)

    async def _supervise_inner(self, target: TargetPolicy) -> TargetOutcome:
        stopped = await self._stopped_outcome(target)
        if stopped is not None:
            return stopped
        provider = self.provider_factory(target.provider)
        probe = build_probe(target.probe)
        node = target.provider
        result = await probe.check(provider)
        if target.name in self._retired:  # removed by a reload while this probe ran
            return TargetOutcome(target.name, result.healthy, result.detail, 0)

        if result.healthy:
            self._failures[target.name] = 0
            self._unready_since.pop(target.name, None)
            self._conflicts.discard(target.name)
            self._blocked.discard(target.name)
            if target.name in self._open_alerts:
                self._open_alerts.discard(target.name)
                self._record(node, target.name, "info", f"recovered: {result.detail}")
                await self.alerter.resolve(target.name, result.detail)
            return TargetOutcome(target.name, True, result.detail, 0)

        # Stopped while the probe ran: the failure is the requested stop, not a crash.
        stopped = await self._stopped_outcome(target)
        if stopped is not None:
            return stopped

        grace = target.unready_grace_s
        if grace is None:
            grace = probe.default_unready_grace_s
        if self.delay_unready and grace and result.state == NOT_READY:
            now = self.clock()
            waited = now - self._unready_since.setdefault(target.name, now)
            if waited < grace:
                self._record(
                    node,
                    target.name,
                    "probe_fail",
                    f"[waiting {waited:.0f}/{grace:g}s] {result.detail}",
                )
                failures = self._failures.get(target.name, 0)
                return TargetOutcome(target.name, False, result.detail, failures)

        if not result.remediable:
            return await self._withhold(node, target, result.detail)

        self._conflicts.discard(target.name)
        n = self._failures.get(target.name, 0) + 1
        self._failures[target.name] = n
        self._record(node, target.name, "probe_fail", f"[{n}] {result.detail}")
        fault = await self._breaker_fault(target)
        if fault is not None and target.name not in self._blocked:
            await self._block(node, target.name, f"{result.detail}; {fault}")
        elif target.name not in self._open_alerts:
            self._open_alerts.add(target.name)
            await self.alerter.fire(target.name, result.detail)

        action = await self._select_and_act(node, target, provider, n, fault)
        return TargetOutcome(target.name, False, result.detail, n, action)

    async def _breaker_fault(self, target: TargetPolicy) -> str | None:
        """Why the breaker of ``target`` cannot be relied on, or None.

        Only asked for a target that could be remediated.
        """
        if target.breaker is None:
            return None
        if all(s.autonomy is Autonomy.suggest for s in target.remediations):
            return None
        unread = self._unread_stops.get(target.name)
        if unread is not None:
            return f"no remediation runs: the recorded stops cannot be read ({unread})"
        try:
            state = await asyncio.to_thread(self.breaker_store.load, target.name)
            if not state.tripped:  # a tripped breaker needs no write to hold
                await asyncio.to_thread(self.breaker_store.check_writable)
        except Exception as exc:
            return _breaker_fault_detail(exc)
        return None

    async def _block(self, node: str, name: str, detail: str) -> None:
        """Alert, once, that nothing is remediated on ``name`` for want of its breaker."""
        if name in self._blocked:
            return
        self._blocked.add(name)
        self._open_alerts.add(name)
        self._record(node, name, "breaker", f"withheld: {detail}")
        await self.alerter.fire(name, detail)

    async def _save_breaker(
        self, node: str, name: str, state: BreakerState, detail: str
    ) -> str | None:
        """Save ``state``. On failure block the target and return the reason."""
        try:
            await asyncio.to_thread(self.breaker_store.save, name, state)
        except Exception as exc:
            fault = _breaker_fault_detail(exc)
            await self._block(node, name, f"{detail}; {fault}")
            return fault
        return None

    async def _release_restart(self, node: str, name: str, restart: float) -> None:
        """Take back a restart counted ahead of a remediation that then failed."""
        try:
            state = await asyncio.to_thread(self.breaker_store.load, name)
            if restart in state.restarts:  # not if the breaker was reset meanwhile
                state.restarts.remove(restart)
                await asyncio.to_thread(self.breaker_store.save, name, state)
        except Exception as exc:
            reason = error_reason(exc)
            self._record(node, name, "error", f"failed restart still counted: {reason}")

    async def _withhold(self, node: str, target: TargetPolicy, detail: str) -> TargetOutcome:
        """A failure no remediation may act on: alert, record, run nothing.

        The failure counter goes back to zero, so if the state later turns into
        an ordinary failure the escalation ladder starts from its first step.
        """
        self._failures[target.name] = 0
        self._record(node, target.name, "conflict", detail)
        if target.name not in self._open_alerts or target.name not in self._conflicts:
            self._open_alerts.add(target.name)
            await self.alerter.fire(target.name, detail)
        self._conflicts.add(target.name)
        action = None
        if target.remediations:
            action = ActionOutcome(
                target.remediations[0].type,
                ActionStatus.withheld,
                "no remediation acts on this state; a human has to look",
            )
        return TargetOutcome(target.name, False, detail, 0, action)

    async def _select_and_act(
        self,
        node: str,
        target: TargetPolicy,
        provider: Provider,
        n: int,
        fault: str | None = None,
    ) -> ActionOutcome | None:
        if not target.remediations:
            return None

        # The list is the escalation ladder (validated non-decreasing max_attempts):
        # the most-escalated eligible step is the LAST one whose threshold is reached.
        eligible = [s for s in target.remediations if n >= s.max_attempts]
        if not eligible:
            nxt = target.remediations[0]
            return ActionOutcome(
                nxt.type, ActionStatus.waiting, f"{n}/{nxt.max_attempts} failures before {nxt.type}"
            )
        spec = eligible[-1]

        if fault is not None and spec.autonomy is not Autonomy.suggest:
            return ActionOutcome(spec.type, ActionStatus.withheld, fault)

        breaker: BreakerState | None = None
        if target.breaker is not None and fault is None:
            breaker = await asyncio.to_thread(self.breaker_store.load, target.name)
            if breaker.tripped:
                return ActionOutcome(spec.type, ActionStatus.tripped, breaker.detail)
            now = self.clock()
            if breaker.should_trip(target.breaker, now):
                breaker.tripped_at = now
                breaker.detail = (
                    f"{len(breaker.restarts)} restarts within {target.breaker.window_s}s; "
                    f"remediation stopped until `spero reset {target.name}`"
                )
                unsaved = await self._save_breaker(node, target.name, breaker, breaker.detail)
                if unsaved is not None:
                    return ActionOutcome(spec.type, ActionStatus.withheld, unsaved)
                self._record(node, target.name, "breaker", f"tripped: {breaker.detail}")
                await self.alerter.fire(target.name, f"restart breaker tripped: {breaker.detail}")
                return ActionOutcome(spec.type, ActionStatus.tripped, breaker.detail)
            left = breaker.backoff_left(target.breaker, now)
            if left > 0:
                return ActionOutcome(
                    spec.type, ActionStatus.backoff, f"{left:.0f}s left before the next restart"
                )

        if self.policy.frozen:
            self._record(node, target.name, "remediation", f"frozen: skipped {spec.type}")
            return ActionOutcome(spec.type, ActionStatus.frozen)

        if spec.autonomy is Autonomy.suggest:
            self._record(node, target.name, "remediation", f"suggested {spec.type}")
            return ActionOutcome(spec.type, ActionStatus.suggested, "autonomy=suggest")

        if spec.autonomy is Autonomy.gated and not await self.approver(target, spec):
            self._record(node, target.name, "remediation", f"awaiting approval: {spec.type}")
            return ActionOutcome(spec.type, ActionStatus.awaiting_approval)

        # Count the restart before running it: if the store fails between the two,
        # the restart is already recorded and the breaker still trips.
        restart = None
        if breaker is not None and target.breaker is not None:
            restart = self.clock()
            breaker.prune(target.breaker, restart)
            breaker.restarts.append(restart)
            unsaved = await self._save_breaker(node, target.name, breaker, f"{spec.type} not run")
            if unsaved is not None:
                return ActionOutcome(spec.type, ActionStatus.withheld, unsaved)
            self._blocked.discard(target.name)

        res = await build_remediation(spec).apply(provider)
        actor = (
            "auto (policy)"
            if spec.autonomy is Autonomy.auto
            else f"approved by {self.approver_name}"
        )
        self._record(node, target.name, "remediation", f"{spec.type}: {res.detail} [{actor}]")
        if res.success:
            # Acted: clear the counter so we don't re-fire every cycle while the
            # target takes time to come back. A genuinely still-broken target will
            # re-accumulate failures and escalate again from the bottom of the ladder.
            self._failures[target.name] = 0
            return ActionOutcome(spec.type, ActionStatus.applied, res.detail)
        if restart is not None:
            await self._release_restart(node, target.name, restart)
        return ActionOutcome(spec.type, ActionStatus.failed, res.detail)

    async def persist(self, store_engine: object) -> None:
        """Flush collected events to the store, then clear them.

        A store that cannot be written never stops supervision: the events are kept
        for the next flush.

        Lock-guarded so concurrent ticks can't race the batch swap, and the
        (blocking) DB write runs in a worker thread so it never stalls the event
        loop -- the rest of the fleet keeps probing while one persist commits.
        """
        from sqlalchemy import Engine as SAEngine

        if not isinstance(store_engine, SAEngine):
            return
        async with self._persist_lock:
            if not self._events:
                return
            batch, self._events = self._events, []

            def _write() -> None:
                with session_scope(store_engine) as session:
                    session.add_all(batch)

            try:
                await asyncio.to_thread(_write)
            except Exception as exc:
                self._events[:0] = batch  # in-place prepend preserves order
                if not self._persist_failing:
                    logger.warning(
                        "cannot store events (%s): kept in memory until the store can be written",
                        error_reason(exc),
                    )
                self._persist_failing = True
            else:
                self._persist_failing = False


def _breaker_fault_detail(exc: Exception) -> str:
    return f"no remediation runs: the breaker state cannot be used ({error_reason(exc)})"
