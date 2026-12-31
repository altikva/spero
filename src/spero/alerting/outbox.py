# -#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#
# __creation__ = 2026-12-31
# __author__ = "jndjama (Joy Ndjama)"
# __copyright__ = "Copyright 2026 ALTIKVA."
# __licence__ = "Apache-2.0 (https://www.apache.org/licenses/LICENSE-2.0)"
# -#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#
# Description: Send alerts, and keep trying the ones the channel did not take.

"""Send alerts, and keep trying the ones the channel did not take.

A message is tried at once. If the channel does not take it, what is left to say about
the target is kept and tried again beside supervision, with a growing delay, until it
is sent. At most one message waits per target: a failure that ended before it could be
told makes one message with its recovery.

A message that may have arrived, because it left and no clear answer came, is sent four
times at most, over about 17 minutes. Its wait is its own: it holds no other message, and
what happens next to the same target is told at once.

What waits is held in memory: it is lost if the process is killed.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime

from spero.alerting.base import Alerter, Delivery, delivery

logger = logging.getLogger(__name__)

# Seconds before the refused messages are first tried again, doubled while the channel
# refuses, up to the last.
FIRST_DELAY_S = 5.0
MAX_DELAY_S = 60.0
# How long a stop waits for the messages still to be sent.
LAST_TRY_S = 2.0
# How many earlier failures of a target are counted while nothing can be sent.
MAX_MISSED = 100
# Seconds before each new try of a message that may have arrived. Far enough apart to
# outlast a channel that says nothing for a while, few enough not to flood one that is slow.
UNSURE_DELAYS_S = (5.0, 120.0, 900.0)
_UNSURE = "the channel may have received the alert, its answer is not known"

# Takes a target, the kind of an event and its detail.
Note = Callable[[str, str, str], None]


@dataclass(slots=True, frozen=True, eq=False)
class _Failure:
    detail: str
    since: float
    unread: bool


@dataclass(slots=True, frozen=True, eq=False)
class _Recovery:
    detail: str
    at: float


@dataclass(slots=True, eq=False)
class _Untold:
    """What the channel has not been told about one target."""

    failure: _Failure | None = None
    recovery: _Recovery | None = None
    # When earlier failures began, that also ended without being told.
    missed: list[float] = field(default_factory=list)
    # The end of the failure the channel knows of, if it was not confirmed and the target
    # fails again.
    returned: _Recovery | None = None
    refused: bool = False  # the channel did not confirm the last message
    tried: _Failure | None = None  # the failure in that message
    # The last message that may have arrived, and how many times it was sent.
    unsure: tuple[_Failure | None, _Recovery | None] | None = None
    unsure_sends: int = 0
    # When to send it again. None for a refused message, which waits for the channel.
    due: float | None = None
    # The task sending a message about this target. Whoever asked for it may be
    # cancelled: it goes on, so that nobody sends the same message again.
    sender: asyncio.Task[bool | None] | None = None

    @property
    def empty(self) -> bool:
        return self.failure is None and self.recovery is None

    @property
    def may_have_arrived(self) -> bool:
        """Whether what is left to say is a message that got no clear answer."""
        return self.unsure is not None and self.unsure == (self.failure, self.recovery)

    @property
    def sending(self) -> bool:
        return self.sender is not None and not self.sender.done()


class Outbox:
    def __init__(self, alerter: Alerter, *, clock: Callable[[], float], note: Note) -> None:
        self.alerter = alerter
        self.clock = clock
        self.note = note
        self.first_delay_s = FIRST_DELAY_S
        self.unsure_delays_s = UNSURE_DELAYS_S
        # When the refused messages are tried again, all at the same time.
        self._refused_due = 0.0
        self._untold: dict[str, _Untold] = {}
        self._task: asyncio.Task[None] | None = None
        self._wake = asyncio.Event()
        self._closed = False

    @property
    def waiting(self) -> list[str]:
        """The targets something is still to be said about."""
        return list(self._untold)

    async def fire(self, target: str, detail: str, *, unread: bool = False) -> None:
        """The target fails, or cannot be read. Never raises."""
        untold = self._untold.setdefault(target, _Untold())
        since = self.clock()
        before = untold.failure
        if before is not None and untold.recovery is not None:
            if len(untold.missed) >= MAX_MISSED:
                del untold.missed[1]  # the first one says since when
            untold.missed.append(before.since)
        elif before is not None and before.unread == unread:
            since = before.since  # the same failure, told in other words
        elif untold.recovery is not None:
            untold.returned = untold.recovery
        untold.failure = _Failure(detail, since, unread)
        untold.recovery = None
        await self._first_try(target, untold)

    async def resolve(self, target: str, detail: str) -> None:
        """The target is healthy again, or no longer watched. Never raises."""
        untold = self._untold.setdefault(target, _Untold())
        untold.recovery = _Recovery(detail, self.clock())
        await self._first_try(target, untold)

    async def close(self) -> None:
        """Try once more what waits, for a short time, then say what is lost.

        A message already on its way is waited for, not sent a second time. One that may
        have arrived is not sent again.
        """
        self._closed = True
        if self._task is not None:
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)
            self._task = None
        tries = [
            self._start(target, untold)
            for target, untold in list(self._untold.items())
            if untold.sending or not untold.may_have_arrived
        ]
        if tries:
            _, pending = await asyncio.wait(tries, timeout=LAST_TRY_S)
            for one in pending:
                one.cancel()
            await asyncio.gather(*tries, return_exceptions=True)
        for target in self._untold:
            self.note(target, "error", "stopped before the channel confirmed the alert")
        if self._untold:
            names = ", ".join(self._untold)
            logger.error("stopped with alerts that the channel did not confirm: %s", names)

    def _start(self, target: str, untold: _Untold) -> asyncio.Task[bool | None]:
        """The task that sends what is untold: the one under way, if any."""
        if untold.sender is None or untold.sender.done():
            untold.sender = asyncio.create_task(self._send(target, untold))
        return untold.sender

    async def _first_try(self, target: str, untold: _Untold) -> None:
        # A message about this target is on its way: whoever sends it goes on with this.
        if not untold.sending:
            await asyncio.shield(self._start(target, untold))
        if self._untold and not self._closed and (self._task is None or self._task.done()):
            self._wake = asyncio.Event()  # belongs to the running loop
            self._task = asyncio.create_task(self._keep_trying())

    async def _keep_trying(self) -> None:
        """Send again what waits: each message that may have arrived at its own time, and
        the refused ones in turn, since they wait for the channel and not for a target."""
        loop = asyncio.get_running_loop()
        delay = self.first_delay_s
        while self._untold:
            self._wake.clear()
            idle = [untold for untold in self._untold.values() if not untold.sending]
            if idle:
                first = min(self._due(untold) for untold in idle)
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(self._wake.wait(), max(0.0, first - loop.time()))
            else:
                await self._wake.wait()
            refused = []
            for target, untold in list(self._untold.items()):
                if untold.sending or self._due(untold) > loop.time():
                    continue
                if untold.due is None:
                    refused.append((target, untold))
                else:
                    self._start(target, untold)
            if not refused:
                continue
            # Up to the first refusal: the channel is most likely down for all of them.
            sent = down = False
            for target, untold in refused:
                if untold.sending or untold.due is not None or untold.empty:
                    continue
                answer = await asyncio.shield(self._start(target, untold))
                if answer is False:
                    down = True
                    break
                sent = sent or answer is True
            delay = min(delay * 2, MAX_DELAY_S) if down and not sent else self.first_delay_s
            self._refused_due = loop.time() + delay

    def _due(self, untold: _Untold) -> float:
        return self._refused_due if untold.due is None else untold.due

    async def _send(self, target: str, untold: _Untold) -> bool | None:
        """Tell the channel what it does not know. False if it refused, None if unknown."""
        loop = asyncio.get_running_loop()
        confirmed = False
        while not untold.empty:
            failure, recovery, missed = untold.failure, untold.recovery, list(untold.missed)
            returned = untold.returned
            answer = await self._try(target, untold, failure, recovery, missed)
            if answer.sent is None:
                if untold.unsure != (failure, recovery):
                    untold.unsure, untold.unsure_sends = (failure, recovery), 0
                untold.unsure_sends += 1
            given_up = answer.sent is None and untold.unsure_sends > len(self.unsure_delays_s)
            if answer.sent is not True and not given_up:
                untold.tried = failure
                if not untold.refused:
                    untold.refused = True
                    what = "alert not sent" if answer.sent is False else _UNSURE
                    self.note(target, "error", f"{what}, will try again: {answer.why}")
                    logger.warning("about %s: %s, will try again: %s", target, what, answer.why)
                self._wake.set()  # there is a new time to wait for
                if answer.sent is None:
                    if untold.failure is not failure or untold.recovery is not recovery:
                        continue  # there is something new to say, which does not wait
                    untold.due = loop.time() + self.unsure_delays_s[untold.unsure_sends - 1]
                    return None
                untold.due = None
                if self._refused_due <= loop.time():
                    self._refused_due = loop.time() + self.first_delay_s
                # Last in line, so that a message refused for itself does not hold the others.
                self._untold.pop(target, None)
                self._untold[target] = untold
                return False
            confirmed = not given_up
            if given_up:
                what = f"{_UNSURE}, sent {untold.unsure_sends} times, not sent again"
                self.note(target, "error", f"{what}: {answer.why}")
                logger.error("about %s: %s: %s", target, what, answer.why)
            elif untold.refused:
                self.note(target, "info", "the alert that was waiting has been sent")
            untold.refused = False
            # Things may have changed during the call: only what was said is struck out.
            told = set(missed) if failure is None else {*missed, failure.since}
            untold.missed = [since for since in untold.missed if since not in told]
            if untold.returned is returned or untold.returned is recovery:
                untold.returned = None
            if untold.failure is failure:
                untold.failure = None
            if untold.recovery is recovery:
                untold.recovery = None
        self._untold.pop(target, None)
        if confirmed:
            self._refused_due = 0.0  # the channel answers: no need to wait for the others
        self._wake.set()
        return True if confirmed else None

    async def _try(
        self,
        target: str,
        untold: _Untold,
        failure: _Failure | None,
        recovery: _Recovery | None,
        missed: list[float],
    ) -> Delivery:
        """Send one message."""
        maybe = failure is not None and untold.unsure is not None and untold.unsure[0] is failure
        more = ""
        if missed:
            times = "1 earlier failure" if len(missed) == 1 else f"{len(missed)} earlier failures"
            if len(missed) >= MAX_MISSED:
                times = f"{MAX_MISSED} or more earlier failures"
            more = f"; {times} since {_iso(missed[0])} may not have been told either"
        try:
            if recovery is not None:
                detail = recovery.detail
                if failure is not None:
                    was = "could not be read" if failure.unread else "was failing"
                    untold_then = "may not have been told" if maybe else "could not be told"
                    detail += (
                        f" ({was} from {_iso(failure.since)} to {_iso(recovery.at)}, which "
                        f"{untold_then} at the time: {failure.detail}{more})"
                    )
                return delivery(await self.alerter.resolve(target, detail))
            assert failure is not None
            notes = []
            if untold.tried is not None and untold.tried.since == failure.since:
                notes.append("sent again, you may have it already" if maybe else "delayed")
            if untold.returned is not None:
                notes.append(
                    f"it had recovered at {_iso(untold.returned.at)}, which may not have been told"
                )
            detail = failure.detail
            if notes or missed:
                detail += f" ({', '.join([f'since {_iso(failure.since)}', *notes])}{more})"
            send = self.alerter.unread if failure.unread else self.alerter.fire
            return delivery(await send(target, detail))
        except Exception as exc:  # its text can hold the address, which is a secret
            return Delivery(False, type(exc).__name__)


def _iso(when: float) -> str:
    return datetime.fromtimestamp(when, UTC).isoformat(timespec="seconds")
