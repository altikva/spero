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

A check that could not be made says nothing about the target. It is told once, is no
failure, and leads to no remediation and no investigation. An alert already open
stays open.

When the policy names reference points (``network``), the failure of a target reached
over the network is held while none of them answers: see ``spero.core.network``.

An ``owned`` target is not probed. Spero is the parent of its process (see
``spero.providers.owned``), and each check brings that process in line with what
is wanted: a crash is restarted at once under the breaker, a clean exit is left
alone until ``spero start``, a requested stop ends the process. Only an engine
given an owned provider does this; the others report such a target as not
supervised and touch nothing.

A target can name an investigator (``investigate``): when an alert opens on it, an
engine given ``investigations`` asks for the cause. That runs beside supervision,
and its summary goes to the alert channel. No remediation ever depends on it.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import re
import threading
import time
from collections import deque
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from enum import StrEnum

from sqlalchemy import Engine as SAEngine

from spero.alerting.base import Alerter, NullAlerter
from spero.alerting.outbox import Outbox
from spero.core.breaker import BreakerState, BreakerStore, MemoryBreakerStore
from spero.core.investigate import Investigations, iso, new_id
from spero.core.models import Autonomy, Policy, RemediationSpec, TargetPolicy
from spero.core.network import Network, Verdict
from spero.core.sessions import duration
from spero.core.stop import MemoryStopStore, StopState, StopStore
from spero.investigators import Incident, IncidentEvent, Report, ReportStatus
from spero.probes import build_probe
from spero.probes.base import NOT_READY, Probe, ProbeResult
from spero.probes.owned import OwnedProcessProbe
from spero.providers.base import Provider
from spero.providers.host import make_provider
from spero.providers.owned import OWNED, Child, LaunchSpec, OwnedProvider, describe_exit
from spero.remediations import build_remediation
from spero.store.db import error_reason, session_scope
from spero.store.models import Event

logger = logging.getLogger(__name__)

# Decides whether a `gated` remediation may run. Return True to approve.
Approver = Callable[[TargetPolicy, RemediationSpec], Awaitable[bool]]
ProviderFactory = Callable[[str], Provider]

# How many events are kept in memory until a store takes them. The oldest are
# dropped first, about 1 KB each.
MAX_EVENTS = 10_000
# How long a stop waits for the store to take the last events. Short: it comes on
# top of stopping the owned processes, and a service manager soon kills what is
# slow to leave (20 s in the systemd unit provided, 10 s for Docker).
LAST_WRITE_S = 2.0
# How many events of a target are handed to its investigator.
INCIDENT_EVENTS = 20
# How many different reasons are told while a target cannot be read.
MAX_UNREAD_REASONS = 10


class _GivenUp(Exception):
    """The process is stopping and has already counted this batch as lost."""


async def _in_daemon_thread(work: Callable[[], None]) -> None:
    """Run ``work`` in a thread that cannot keep the process from ending.

    The threads of ``asyncio.to_thread`` are waited for at exit, however long a
    store takes to answer.
    """
    loop = asyncio.get_running_loop()
    done: asyncio.Future[None] = loop.create_future()

    def settle(error: BaseException | None) -> None:
        if done.done():  # the caller was cancelled
            return
        if error is None:
            done.set_result(None)
        else:
            done.set_exception(error)

    def run() -> None:
        error: BaseException | None = None
        try:
            work()
        except BaseException as exc:
            error = exc
        with contextlib.suppress(RuntimeError):  # the loop is closed: nobody waits
            loop.call_soon_threadsafe(settle, error)

    threading.Thread(target=run, name="spero-events", daemon=True).start()
    await done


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
    # An owned target seen by an engine that does not supervise such targets:
    # ``healthy`` only means "not failing" here too.
    unsupervised: bool = False
    # The check could not be made: ``healthy`` is false and only means "not known".
    unread: bool = False
    # An unread target whose reason has already been given.
    repeated: bool = False


@dataclass(slots=True)
class _Unread:
    """A target that cannot be read, from the first refused check to the next answer."""

    since: float
    reasons: set[str] = field(default_factory=set)

    def is_new(self, detail: str) -> bool:
        """Whether this reason is still to be told.

        Digits are left out: a port or a date would make every message a new one.
        """
        reason = re.sub(r"\d+", "0", detail)
        if reason in self.reasons or len(self.reasons) >= MAX_UNREAD_REASONS:
            return False
        self.reasons.add(reason)
        return True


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
        owned: OwnedProvider | None = None,
        investigations: Investigations | None = None,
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
        # Every alert goes through it, so that one the channel refuses is not lost.
        self.outbox = Outbox(
            self.alerter,
            clock=clock,
            note=lambda name, kind, detail: self._record(self._node(name), name, kind, detail),
        )
        self.network = Network(
            policy,
            provider=lambda: self.provider_factory("local"),
            outbox=self.outbox,
            clock=clock,
            note=lambda name, kind, detail: self._record("local", name, kind, detail),
        )
        # False for a single cycle, which cannot wait out a delay.
        self.delay_unready = delay_unready
        # Given by `spero watch` only: without it no owned process is started.
        self.owned = owned
        # Given by `spero watch` and `spero serve`: without it nothing is investigated.
        self.investigations = investigations
        if investigations is not None:
            investigations.on_note = self._note_investigation
            investigations.on_report = self._deliver_report
        # Targets whose open alert has already been handed to an investigator.
        self._investigated: set[str] = set()
        # The latest events of each target, kept after the store has taken them.
        self._history: dict[str, deque[IncidentEvent]] = {}
        # Owned targets whose process crashed and is due a restart, and those
        # whose clean exit or freeze has already been reported.
        self._crashed: set[str] = set()
        self._exit_alerted: set[str] = set()
        self._frozen_reported: set[str] = set()
        # Clean exits the store has not taken yet.
        self._unsaved_exits: dict[str, float] = {}
        # Last error of each owned target, so one that lasts is recorded once.
        self._owned_errors: dict[str, str] = {}
        # When each target was first read as not ready, until it reads healthy.
        self._unready_since: dict[str, float] = {}
        self._failures: dict[str, int] = {}
        self._open_alerts: set[str] = set()
        # Targets whose last failure was not remediable (a port held by another
        # process). Entering that state alerts even over an alert already open.
        self._conflicts: set[str] = set()
        # Targets that cannot be read now, and the open alerts that say only that.
        self._unread: dict[str, _Unread] = {}
        self._unread_alerts: set[str] = set()
        # Targets whose last failure was put down to the loss of the network.
        self._held: set[str] = set()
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
        # Events recorded, and lost to the limit, since the start.
        self._recorded = 0
        self._dropped = 0
        # The total lost at which the log next says so.
        self._warn_dropped_at = 1
        # The total lost when the store last began to fail.
        self._dropped_before_failure = 0
        self._lock = asyncio.Lock()
        self._persist_lock = asyncio.Lock()
        # Flushes under way, held here because the loop keeps only a weak
        # reference; the one still waiting for the lock; and how many events had
        # been recorded when a flush was last asked for.
        self._flushes: set[asyncio.Task[None]] = set()
        self._queued_flush: asyncio.Task[None] | None = None
        self._flush_upto = 0
        # The batch being written, neither in the list nor in the store yet.
        self._writing: list[Event] = []
        # The lock settles which came first: the stop giving up, or the batch being
        # committed. After that nobody knows whether the store took it.
        self._stop_lock = threading.Lock()
        self._given_up = False
        self._committing = False
        self._lost_at_stop = 0
        self._unsure_at_stop = 0

    @property
    def events(self) -> list[Event]:
        return list(self._events)

    @property
    def dropped(self) -> int:
        """Events lost to the memory limit since the start."""
        return self._dropped

    def events_since(self, seen: int) -> tuple[list[Event], int]:
        """The events kept among those recorded after the first ``seen``, and the total.

        A reader passes the total back the next time. The length of ``events``
        cannot serve as its cursor: it stops changing once the limit is reached.
        """
        new = min(self._recorded - seen, len(self._events))
        return self._events[len(self._events) - new :], self._recorded

    def failures(self, target: str) -> int:
        return self._failures.get(target, 0)

    def _record(self, node: str, target: str, kind: str, detail: str) -> None:
        self._events.append(Event(node=node, target=target, kind=kind, detail=detail))
        self._recorded += 1
        history = self._history.setdefault(target, deque(maxlen=INCIDENT_EVENTS))
        history.append(IncidentEvent(at=iso(self.clock()), kind=kind, detail=detail))
        self._enforce_limit()

    def _enforce_limit(self) -> None:
        """Drop the oldest events over the limit, and say so now and then."""
        excess = len(self._events) - MAX_EVENTS
        if excess <= 0:
            return
        del self._events[:excess]
        self._dropped += excess
        if self._dropped >= self._warn_dropped_at:
            logger.warning(
                "too many events in memory: dropping the oldest, %d lost since the start",
                self._dropped,
            )
            self._warn_dropped_at = self._dropped + MAX_EVENTS

    async def _fire(self, name: str, detail: str) -> None:
        """Send an alert, then ask for the cause if the target wants it.

        In that order: whatever the investigator does, the alert has been tried. A
        channel that fails does not cancel the investigation.
        """
        await self.outbox.fire(name, detail)
        self._investigate(name, detail)

    def _close_alert(self, name: str) -> None:
        self._open_alerts.discard(name)
        self._unread_alerts.discard(name)
        self._investigated.discard(name)
        if self.investigations is not None:
            self.investigations.drop_queued(name)

    def incident(self, target: TargetPolicy, detail: str) -> Incident:
        """What an investigator is told about the failure of ``target``."""
        return Incident(
            id=new_id(),
            target=target.name,
            provider=target.provider,
            probe=target.probe.type,
            detail=detail,
            detected_at=iso(self._unready_since.get(target.name, self.clock())),
            failures=self._failures.get(target.name, 0),
            events=list(self._history.get(target.name, ())),
            context=target.investigate.context if target.investigate is not None else {},
        )

    def _investigate(self, name: str, detail: str) -> None:
        """Ask for an investigation, once per open alert. Never waits, never raises."""
        if self.investigations is None or name in self._investigated:
            return
        if name not in self._open_alerts:  # stopped or removed while the alert was sent
            return
        target = next((t for t in self.policy.targets if t.name == name), None)
        if target is None or target.investigate is None:
            return
        self._investigated.add(name)
        self.investigations.request(
            target,
            self.incident(target, detail),
            self.policy.investigators[target.investigate.by],
            self.policy.investigation_limits,
            target.investigate.cooldown_s,
        )

    def _note_investigation(self, target: TargetPolicy, detail: str) -> None:
        self._record(target.provider, target.name, "investigation", detail)

    async def _deliver_report(self, target: TargetPolicy, report: Report) -> None:
        name = target.name
        summary = " ".join(report.summary.split())[:500]
        self._note_investigation(target, f"{report.status.value}: {summary}")
        if report.status is ReportStatus.failed or name in self._retired:
            return
        try:
            await self.alerter.report(name, report, recovered=name not in self._open_alerts)
        except Exception as exc:  # the message may quote the channel's URL
            self._record(target.provider, name, "error", f"report failed: {type(exc).__name__}")

    async def close_investigations(self) -> None:
        """End the investigations under way (shutdown)."""
        if self.investigations is not None:
            await self.investigations.close()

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
        if self.investigations is not None:
            self.investigations.cancel(name)
        self._crashed.discard(name)
        self._exit_alerted.discard(name)
        self._frozen_reported.discard(name)
        self._unsaved_exits.pop(name, None)
        self._failures.pop(name, None)
        self._unready_since.pop(name, None)
        self._unread.pop(name, None)
        self._conflicts.discard(name)
        self._blocked.discard(name)
        why = f": {state.reason}" if state.reason else ""
        self._record(self._node(name), name, "stop", f"stopped on request{why}")
        if name in self._open_alerts:
            self._close_alert(name)
            await self.outbox.resolve(name, "stopped on request")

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
                if self.investigations is not None:
                    self.investigations.cancel(name)
                self._history.pop(name, None)
                self._failures.pop(name, None)
                self._unready_since.pop(name, None)
                self._unread.pop(name, None)
                self._held.discard(name)
                self._conflicts.discard(name)
                self._blocked.discard(name)
                self._crashed.discard(name)
                self._exit_alerted.discard(name)
                self._frozen_reported.discard(name)
                if name in self._open_alerts:
                    self._close_alert(name)
                    await self.outbox.resolve(name, "removed from policy")
            for name in change.changed:
                self._blocked.discard(name)
                self._failures.pop(name, None)
                self._unready_since.pop(name, None)
                self._unread.pop(name, None)
                if new[name].provider != OWNED:
                    self._crashed.discard(name)
                    self._exit_alerted.discard(name)
                    self._frozen_reported.discard(name)
            self._stopped -= set(change.removed)
            self._retired = (self._retired | set(change.removed)) - set(new)
            self.policy = policy
            await self.network.reload(policy)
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
            outcome = await self._supervise_inner(target)
            self._owned_errors.pop(target.name, None)
            return outcome
        except Exception as exc:
            error = f"{type(exc).__name__}: {exc}"
            # An owned target is checked twice a second.
            if target.provider != OWNED or self._owned_errors.get(target.name) != error:
                self._record(target.provider, target.name, "error", error)
            if target.provider == OWNED:
                self._owned_errors[target.name] = error
            failures = self._failures.get(target.name, 0)
            return TargetOutcome(target.name, False, f"error: {exc}", failures)

    async def _supervise_inner(self, target: TargetPolicy) -> TargetOutcome:
        if target.provider == OWNED:
            return await self._supervise_owned(target)
        self._held.discard(target.name)
        stopped = await self._stopped_outcome(target)
        if stopped is not None:
            return stopped
        provider = self.provider_factory(target.provider)
        probe = build_probe(target.probe)
        node = target.provider
        lost_since = self.network.lost_since
        result = await probe.check(provider)
        cut = False
        # A single cycle cannot know whether the reference points used to answer.
        if self.delay_unready and self.network.concerns(target):
            self.network.refresh()
            # Not ready, or held by another process: that was read, so the network works.
            read = result.state == NOT_READY or not (result.remediable or result.is_unread)
            if result.healthy or read:
                await self.network.answered(target.name, lost_since)
            else:
                result, cut = await self._consider_network(target, probe, provider, result)
        if target.name in self._retired:  # removed by a reload while this probe ran
            return TargetOutcome(target.name, result.healthy, result.detail, 0)

        if result.healthy:
            self._failures[target.name] = 0
            self._unready_since.pop(target.name, None)
            self._conflicts.discard(target.name)
            self._blocked.discard(target.name)
            self._read_again(node, target.name)
            if target.name in self._open_alerts:
                only_unread = target.name in self._unread_alerts
                self._close_alert(target.name)
                if not only_unread:
                    self._record(node, target.name, "info", f"recovered: {result.detail}")
                await self.outbox.resolve(target.name, result.detail)
            return TargetOutcome(target.name, True, result.detail, 0)

        # Stopped while the probe ran: the failure is the requested stop, not a crash.
        stopped = await self._stopped_outcome(target)
        if stopped is not None:
            return stopped

        if cut:  # one alert tells it for all the targets
            self._held.add(target.name)
            detail = f"this machine has lost its network ({result.detail})"
            return await self._not_read(node, target, detail, alert=False)
        if result.is_unread:
            return await self._not_read(node, target, result.detail)
        self._read_again(node, target.name)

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
        elif target.name not in self._open_alerts or target.name in self._unread_alerts:
            self._open_alerts.add(target.name)
            self._unread_alerts.discard(target.name)
            await self._fire(target.name, result.detail)

        action = await self._select_and_act(node, target, provider, n, fault)
        return TargetOutcome(target.name, False, result.detail, n, action)

    async def _consider_network(
        self, target: TargetPolicy, probe: Probe, provider: Provider, result: ProbeResult
    ) -> tuple[ProbeResult, bool]:
        """The reading to go by, and whether it only means that the network is lost."""
        verdict = await self.network.verdict()
        if verdict is Verdict.lost:
            return result, True
        if verdict is Verdict.unknown or target.name in self._open_alerts:
            return result, False
        # The network may have come back since the reading: look again before alerting.
        again = await probe.check(provider)
        if again.healthy:
            detail = f"failed once, then answered at once: {result.detail}"
            self._record(target.provider, target.name, "info", detail)
        return again, False

    def is_due_again(self, name: str) -> bool:
        """Whether the last failure of a target was held for a loss that is over."""
        return name in self._held and self.network.lost_since is None

    async def _not_read(
        self, node: str, target: TargetPolicy, detail: str, *, alert: bool = True
    ) -> TargetOutcome:
        """A check that could not be made: say it once, count nothing, run nothing."""
        name = target.name
        unread = self._unread.setdefault(name, _Unread(self.clock()))
        new = unread.is_new(detail)
        if new:
            self._record(node, name, "unread", f"could not be read: {detail}")
        action = None
        if target.remediations:
            action = ActionOutcome(
                target.remediations[0].type,
                ActionStatus.withheld,
                "nothing is remediated while the target cannot be read",
            )
        if alert and name not in self._open_alerts:
            self._open_alerts.add(name)
            self._unread_alerts.add(name)
            await self.outbox.fire(name, detail, unread=True)
        failures = self._failures.get(name, 0)
        return TargetOutcome(name, False, detail, failures, action, unread=True, repeated=not new)

    def _read_again(self, node: str, name: str) -> None:
        unread = self._unread.pop(name, None)
        if unread is not None:
            lasted = duration(self.clock() - unread.since)
            self._record(node, name, "info", f"read again, after {lasted} without an answer")

    async def _breaker_fault(self, target: TargetPolicy) -> str | None:
        """Why the breaker of ``target`` cannot be relied on, or None.

        Only asked for a target that could be remediated.
        """
        if target.breaker is None:
            return None
        # An owned target has no remediations, and is restarted nonetheless.
        if target.remediations and all(s.autonomy is Autonomy.suggest for s in target.remediations):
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
        self._unread_alerts.discard(name)
        self._record(node, name, "breaker", f"withheld: {detail}")
        await self._fire(name, detail)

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
            self._unread_alerts.discard(target.name)
            await self._fire(target.name, detail)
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
            breaker, blocked = await self._check_breaker(node, target, spec.type)
            if blocked is not None:
                return blocked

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

    async def _check_breaker(
        self, node: str, target: TargetPolicy, action: str
    ) -> tuple[BreakerState, ActionOutcome | None]:
        """The breaker state of ``target``, and why ``action`` may not run now, if so.

        Trips the breaker when the restarts in the window reached the limit.
        """
        assert target.breaker is not None
        breaker = await asyncio.to_thread(self.breaker_store.load, target.name)
        if breaker.tripped:
            return breaker, ActionOutcome(action, ActionStatus.tripped, breaker.detail)
        now = self.clock()
        if breaker.should_trip(target.breaker, now):
            breaker.tripped_at = now
            breaker.detail = (
                f"{len(breaker.restarts)} restarts within {target.breaker.window_s}s; "
                f"remediation stopped until `spero reset {target.name}`"
            )
            unsaved = await self._save_breaker(node, target.name, breaker, breaker.detail)
            if unsaved is not None:
                return breaker, ActionOutcome(action, ActionStatus.withheld, unsaved)
            self._record(node, target.name, "breaker", f"tripped: {breaker.detail}")
            await self._fire(target.name, f"restart breaker tripped: {breaker.detail}")
            return breaker, ActionOutcome(action, ActionStatus.tripped, breaker.detail)
        left = breaker.backoff_left(target.breaker, now)
        if left > 0:
            detail = f"{left:.0f}s left before the next restart"
            return breaker, ActionOutcome(action, ActionStatus.backoff, detail)
        return breaker, None

    async def release_owned(self, name: str, why: str) -> None:
        """Stop the process of ``name``, if any, and say so in the audit trail."""
        if self.owned is None:
            return
        child = await self.owned.stop(name)
        if child is not None:
            self._record(OWNED, name, "stop", f"stopped {child.describe()}: {why}")

    async def close_owned(self) -> None:
        """Stop every owned process, all at once (shutdown)."""
        if self.owned is None:
            return
        for name, child in (await self.owned.close()).items():
            self._record(OWNED, name, "stop", f"stopped {child.describe()}: shutting down")

    async def _supervise_owned(self, target: TargetPolicy) -> TargetOutcome:
        name = target.name
        stopped = await self._stopped_outcome(target)
        if stopped is not None:
            await self.release_owned(name, "stopped on request")
            return stopped
        owned = self.owned
        if owned is None:
            detail = "not supervised in this mode: only `spero watch` starts it"
            return TargetOutcome(name, True, detail, unsupervised=True)
        if owned.closed or name in self._retired:
            return TargetOutcome(name, True, "supervision is ending")

        probe = build_probe(target.probe)
        assert isinstance(probe, OwnedProcessProbe)
        spec = probe.spec
        alerts: list[str] = []  # sent last, so a slow channel does not delay a restart

        child = owned.child(name)
        if child is not None and child.ended and not child.reported:
            if child.exit_code == 0:
                self._unsaved_exits[name] = self.clock()
                how = f"{child.describe()} exited with code 0"
                self._record(OWNED, name, "probe_fail", f"{how}; not restarted")
            else:
                assert child.exit_code is not None
                how = f"{child.describe()} {describe_exit(child.exit_code)}"
                alerts += self._owned_crash(name, how)
            child.reported = True

        # A changed target takes its new settings, unless the freeze holds the old
        # process as it is until it lifts. One that is ending is left to end, so
        # that how it ended is not lost.
        stale = child is not None and child.tag != target and (child.running or child.ended)
        if stale and not self.policy.frozen:
            await self.release_owned(name, "settings changed")
            child = None

        exited, unread = await self._clean_exit(name)
        if exited:
            return await self._owned_exited(name, spec.program, child, alerts)
        if unread is None:
            self._exit_alerted.discard(name)

        if child is not None and not child.ended:
            return await self._owned_alive(target, child, alerts)
        return await self._owned_launch(target, spec, alerts, unread)

    async def _clean_exit(self, name: str) -> tuple[bool, str | None]:
        """Whether ``name`` waits for ``spero start``, and why that cannot be read.

        A clean exit seen here holds even while the store cannot take or give it.
        """
        written = False
        try:
            if name in self._unsaved_exits:
                at = self._unsaved_exits[name]
                await asyncio.to_thread(self.stop_store.record_clean_exit, name, at)
                del self._unsaved_exits[name]
                written = True
            return await asyncio.to_thread(self.stop_store.clean_exit, name) is not None, None
        except Exception as exc:
            known = written or name in self._unsaved_exits or name in self._exit_alerted
            return known, error_reason(exc)

    def _owned_crash(self, name: str, how: str) -> list[str]:
        """Count a failure of an owned process. Returns the alert to send, if one."""
        self._crashed.add(name)
        n = self._failures.get(name, 0) + 1
        self._failures[name] = n
        self._record(OWNED, name, "probe_fail", f"[{n}] {how}")
        if name in self._open_alerts:
            return []
        self._open_alerts.add(name)
        return [how]

    async def _send(self, name: str, alerts: list[str]) -> None:
        for detail in alerts:
            await self._fire(name, detail)

    async def _owned_exited(
        self, name: str, program: str, child: Child | None, alerts: list[str]
    ) -> TargetOutcome:
        """A clean exit: down, and left alone until ``spero start``."""
        self._crashed.discard(name)
        who = child.describe() if child is not None and child.exit_code == 0 else program
        detail = (
            f"{who} exited with code 0 and will not be restarted; "
            f"start it again with `spero start {name}`"
        )
        if name not in self._exit_alerted:
            self._exit_alerted.add(name)
            self._open_alerts.add(name)
            alerts.append(detail)
        await self._send(name, alerts)
        return TargetOutcome(name, False, detail, self._failures.get(name, 0))

    async def _owned_alive(
        self, target: TargetPolicy, child: Child, alerts: list[str]
    ) -> TargetOutcome:
        name = target.name
        if not child.running:
            await self._send(name, alerts)
            detail = f"{child.describe()} ended; stopping what it left behind"
            return TargetOutcome(name, False, detail, self._failures.get(name, 0))
        detail = f"{child.describe()} running"
        # Recovered once it has stayed up for a probe interval: resolving at once
        # would open and close an alert on every turn of a crash loop.
        if self.clock() - child.started_at >= target.probe.interval:
            self._failures.pop(name, None)
            if name in self._open_alerts:
                self._close_alert(name)
                self._record(OWNED, name, "info", f"recovered: {detail}")
                await self.outbox.resolve(name, detail)
        await self._send(name, alerts)
        return TargetOutcome(name, True, detail, self._failures.get(name, 0))

    async def _owned_launch(
        self, target: TargetPolicy, spec: LaunchSpec, alerts: list[str], unread: str | None
    ) -> TargetOutcome:
        """Start the process, when the breaker and the freeze allow it."""
        assert self.owned is not None and target.breaker is not None
        name = target.name
        restart = name in self._crashed
        failures = self._failures.get(name, 0)
        fault = await self._breaker_fault(target)
        if fault is None and unread is not None:
            fault = f"nothing is started: the recorded clean exits cannot be read ({unread})"
        if fault is not None:
            detail = f"{spec.program} is not running; {fault}"
            if name not in self._blocked:
                # One alert for both: what happened, and why nothing is started.
                await self._block(OWNED, name, "; ".join([*alerts, detail]))
            action = ActionOutcome("start", ActionStatus.withheld, fault)
            return TargetOutcome(name, False, detail, failures, action)
        self._blocked.discard(name)

        blocked: ActionOutcome | None = None
        if restart:
            breaker, blocked = await self._check_breaker(OWNED, target, "start")
        else:
            # A first or requested start is not counted, but a tripped breaker holds.
            breaker = await asyncio.to_thread(self.breaker_store.load, name)
            if breaker.tripped:
                blocked = ActionOutcome("start", ActionStatus.tripped, breaker.detail)
        if blocked is not None:
            detail = f"{spec.program} is not running"
            if blocked.status is ActionStatus.tripped:
                self._crashed.discard(name)  # after a reset it starts afresh
                detail = f"{detail}: {breaker.detail}"
                if name not in self._open_alerts:
                    alerts.append(f"restart breaker tripped: {breaker.detail}")
                self._open_alerts.add(name)
            else:
                detail = f"{detail}: waiting for the backoff before a restart"
            await self._send(name, alerts)
            return TargetOutcome(name, False, detail, failures, blocked)

        if self.policy.frozen:
            detail = f"{spec.program} is not running and the action freeze is on"
            if name not in self._frozen_reported:
                self._frozen_reported.add(name)
                self._record(OWNED, name, "remediation", f"frozen: did not start {spec.program}")
            if name not in self._open_alerts:
                self._open_alerts.add(name)
                alerts.append(detail)
            await self._send(name, alerts)
            action = ActionOutcome("start", ActionStatus.frozen)
            return TargetOutcome(name, False, detail, failures, action)
        self._frozen_reported.discard(name)

        counted = None
        if restart:
            # Counted before the start: if the store fails in between, the restart
            # is on record and the breaker still trips.
            counted = self.clock()
            breaker.prune(target.breaker, counted)
            breaker.restarts.append(counted)
            unsaved = await self._save_breaker(OWNED, name, breaker, f"{spec.program} not started")
            if unsaved is not None:
                await self._send(name, alerts)
                detail = f"{spec.program} is not running; {unsaved}"
                action = ActionOutcome("start", ActionStatus.withheld, unsaved)
                return TargetOutcome(name, False, detail, failures, action)
        result = await self.owned.start(name, spec, tag=target)
        self._crashed.discard(name)
        child = result.child
        if child is None:
            if self.owned.closed:  # not run at all, so not a restart to count
                if counted is not None:
                    await self._release_restart(OWNED, name, counted)
                return TargetOutcome(name, True, "supervision is ending")
            # A start that failed stays counted: it is a crash, and taking it back
            # would let a command that cannot start be retried without end.
            how = f"could not start {spec.program}: {result.error}"
            alerts += self._owned_crash(name, how)
            await self._send(name, alerts)
            action = ActionOutcome("start", ActionStatus.failed, result.error)
            return TargetOutcome(name, False, how, self._failures[name], action)
        child.started_at = self.clock()
        verb = "restarted" if restart else "started"
        done = f"{verb} {child.describe()}{spec.env_note()}"
        self._record(OWNED, name, "remediation", done)
        await self._send(name, alerts)
        applied = ActionOutcome("start", ActionStatus.applied, done) if restart else None
        return TargetOutcome(name, True, f"{child.describe()} running", failures, applied)

    async def persist(self, store_engine: object) -> None:
        """Flush the events recorded so far to the store, then clear them.

        A store that cannot be written never stops supervision: the newest
        ``MAX_EVENTS`` events are kept for the next flush.

        The write runs in a task of the engine, so cancelling the caller does not
        interrupt it: the batch is still stored, or put back. Callers that arrive
        while a write is under way share the one flush that follows it.
        """
        if not isinstance(store_engine, SAEngine):
            return
        self._flush_upto = self._recorded
        flush = self._queued_flush
        if flush is None or flush.done():
            flush = self._queued_flush = asyncio.create_task(self._flush(store_engine))
            self._flushes.add(flush)
            flush.add_done_callback(self._flushes.discard)
        await asyncio.shield(flush)

    async def store_last(self, store_engine: object, timeout: float | None = LAST_WRITE_S) -> None:
        """Try once more to store what is waiting, before the process stops.

        Gives up after ``timeout`` seconds (None: when the store itself does) and
        counts what is left as lost, except a batch being committed: the store may
        still take that one. Call ``report_lost`` next to log both numbers.
        """
        if not isinstance(store_engine, SAEngine):
            return
        loop = asyncio.get_running_loop()
        deadline = None if timeout is None else loop.time() + timeout
        while self._events or self._writing:
            last = asyncio.create_task(self.persist(store_engine))
            left = None if deadline is None else max(0.0, deadline - loop.time())
            _, pending = await asyncio.wait({last}, timeout=left)
            if pending or self._persist_failing:
                last.cancel()
                break
        if not self._writing and not self._events:
            return
        with self._stop_lock:
            self._given_up = True
            unsure = len(self._writing) if self._committing else 0
        lost = len(self._writing) + len(self._events) - unsure
        for flush in self._flushes:
            flush.cancel()
        self._events, self._writing = [], []
        self._dropped += lost
        self._lost_at_stop += lost
        self._unsure_at_stop += unsure

    def report_lost(self) -> None:
        """Log how many events the stop lost, or may have lost, if any."""
        if self._unsure_at_stop:
            logger.warning(
                "stopped while the store was taking events: %d may be stored or lost",
                self._unsure_at_stop,
            )
        if self._lost_at_stop:
            logger.error(
                "stopped before the store could take the last events: %d lost, %d since the start",
                self._lost_at_stop,
                self._dropped,
            )

    async def _flush(self, store_engine: SAEngine) -> None:
        """Write one batch of events, or put it back.

        Lock-guarded so concurrent ticks can't race the batch swap, and the
        (blocking) DB write runs in a worker thread so it never stalls the event
        loop -- the rest of the fleet keeps probing while one persist commits.
        """
        async with self._persist_lock:
            self._queued_flush = None
            # Events recorded since the flush was asked for stay for the next one.
            take = len(self._events) - (self._recorded - self._flush_upto)
            if take <= 0:
                return
            batch, self._events = self._events[:take], self._events[take:]
            self._writing = batch
            self._committing = False
            dropped_before = self._dropped

            def _write() -> None:
                with session_scope(store_engine) as session:
                    session.add_all(batch)
                    session.flush()
                    with self._stop_lock:
                        if self._given_up:  # keep the number reported true
                            raise _GivenUp
                        self._committing = True

            try:
                await _in_daemon_thread(_write)
            except Exception as exc:
                self._writing = []
                self._events[:0] = batch  # in-place prepend preserves order
                if not self._persist_failing:
                    self._dropped_before_failure = dropped_before
                    logger.warning(
                        "cannot store events (%s): the newest %d are kept in memory until "
                        "the store can be written",
                        error_reason(exc),
                        MAX_EVENTS,
                    )
                self._persist_failing = True
                self._enforce_limit()  # events were recorded during the write
            else:
                self._writing = []
                if self._persist_failing:
                    logger.warning(
                        "events can be stored again: %d lost meanwhile",
                        self._dropped - self._dropped_before_failure,
                    )
                self._persist_failing = False


def _breaker_fault_detail(exc: Exception) -> str:
    return f"no remediation runs: the breaker state cannot be used ({error_reason(exc)})"
