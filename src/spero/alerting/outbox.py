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

What waits is held in memory: it is lost if the process is killed.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime

from spero.alerting.base import Alerter

logger = logging.getLogger(__name__)

# Seconds before the first new try, doubled after each one that fails, up to the last.
FIRST_DELAY_S = 5.0
MAX_DELAY_S = 60.0
# How long a stop waits for the messages still to be sent.
LAST_TRY_S = 2.0
# How many earlier failures of a target are counted while nothing can be sent.
MAX_MISSED = 100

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
    sending: bool = False
    refused: bool = False  # the channel did not take the last message
    delayed: float | None = None  # when the failure it did not take began

    @property
    def empty(self) -> bool:
        return self.failure is None and self.recovery is None


class Outbox:
    def __init__(self, alerter: Alerter, *, clock: Callable[[], float], note: Note) -> None:
        self.alerter = alerter
        self.clock = clock
        self.note = note
        self.first_delay_s = FIRST_DELAY_S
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
        untold.failure = _Failure(detail, since, unread)
        untold.recovery = None
        await self._first_try(target, untold)

    async def resolve(self, target: str, detail: str) -> None:
        """The target is healthy again, or no longer watched. Never raises."""
        untold = self._untold.setdefault(target, _Untold())
        untold.recovery = _Recovery(detail, self.clock())
        await self._first_try(target, untold)

    async def close(self) -> None:
        """Try once more what waits, for a short time, then say what is lost."""
        self._closed = True
        if self._task is not None:
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)
            self._task = None
        if self._untold:
            tries = [asyncio.create_task(self._send(t, u)) for t, u in list(self._untold.items())]
            _, pending = await asyncio.wait(tries, timeout=LAST_TRY_S)
            for one in pending:
                one.cancel()
            await asyncio.gather(*tries, return_exceptions=True)
        for target in self._untold:
            self.note(target, "error", "stopped before the alert could be sent")
        if self._untold:
            logger.error("stopped with alerts that could not be sent: %s", ", ".join(self._untold))

    async def _first_try(self, target: str, untold: _Untold) -> None:
        # A message about this target is on its way: whoever sends it goes on with this.
        if not untold.sending:
            await self._send(target, untold)
        if self._untold and not self._closed and (self._task is None or self._task.done()):
            self._wake = asyncio.Event()  # belongs to the running loop
            self._task = asyncio.create_task(self._keep_trying())

    async def _keep_trying(self) -> None:
        delay = self.first_delay_s
        while self._untold:
            self._wake.clear()
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self._wake.wait(), delay)
            # Up to the first refusal: the channel is most likely down for all of them.
            sent = refused = False
            for target, untold in list(self._untold.items()):
                if untold.sending or self._untold.get(target) is not untold:
                    continue
                if not await self._send(target, untold):
                    refused = True
                    break
                sent = True
            delay = min(delay * 2, MAX_DELAY_S) if refused and not sent else self.first_delay_s

    async def _send(self, target: str, untold: _Untold) -> bool:
        """Tell the channel what it does not know. False if it did not take it."""
        while not untold.empty:
            failure, recovery, missed = untold.failure, untold.recovery, list(untold.missed)
            late = failure is not None and failure.since == untold.delayed
            untold.sending = True
            try:
                why = await self._try(target, late, failure, recovery, missed)
            finally:
                untold.sending = False
            if why is not None:
                untold.delayed = failure.since if failure is not None else None
                if not untold.refused:
                    untold.refused = True
                    self.note(target, "error", f"alert not sent, will try again: {why}")
                    logger.warning(
                        "the alert about %s was not sent, will try again: %s", target, why
                    )
                # Last in line, so that a message refused for itself does not hold the others.
                self._untold.pop(target, None)
                self._untold[target] = untold
                return False
            if untold.refused:
                untold.refused = False
                self.note(target, "info", "the alert that was waiting has been sent")
            # Things may have changed during the call: only what was said is struck out.
            told = set(missed) if failure is None else {*missed, failure.since}
            untold.missed = [since for since in untold.missed if since not in told]
            if untold.failure is failure:
                untold.failure = None
            if untold.recovery is recovery:
                untold.recovery = None
        self._untold.pop(target, None)
        self._wake.set()  # the channel answers: no need to wait for the others
        return True

    async def _try(
        self,
        target: str,
        late: bool,
        failure: _Failure | None,
        recovery: _Recovery | None,
        missed: list[float],
    ) -> str | None:
        """Send one message. Returns why it did not go through, or None."""
        more = ""
        if missed:
            times = "1 earlier failure" if len(missed) == 1 else f"{len(missed)} earlier failures"
            if len(missed) >= MAX_MISSED:
                times = f"{MAX_MISSED} or more earlier failures"
            more = f"; {times} since {_iso(missed[0])} could not be told either"
        try:
            if recovery is not None:
                detail = recovery.detail
                if failure is not None:
                    was = "could not be read" if failure.unread else "was failing"
                    detail += (
                        f" ({was} from {_iso(failure.since)} to {_iso(recovery.at)}, which could "
                        f"not be told at the time: {failure.detail}{more})"
                    )
                taken = await self.alerter.resolve(target, detail)
            else:
                assert failure is not None
                detail = failure.detail
                if late or missed:
                    delayed = ", this alert was delayed" if late else ""
                    detail += f" (since {_iso(failure.since)}{delayed}{more})"
                send = self.alerter.unread if failure.unread else self.alerter.fire
                taken = await send(target, detail)
        except Exception as exc:
            return type(exc).__name__  # its text can hold the address, which is a secret
        return "refused or not answered" if taken is False else None


def _iso(when: float) -> str:
    return datetime.fromtimestamp(when, UTC).isoformat(timespec="seconds")
