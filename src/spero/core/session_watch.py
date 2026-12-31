# -#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#
# __creation__ = 2026-12-30
# __author__ = "jndjama (Joy Ndjama)"
# __copyright__ = "Copyright 2026 ALTIKVA."
# __licence__ = "Apache-2.0 (https://www.apache.org/licenses/LICENSE-2.0)"
# -#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#
# Description: Takes in session reports and keeps the alerts in line with the rules.

"""Takes in the session reports and keeps the alerts in line with the rules."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass

from spero.alerting.base import Alerter, NullAlerter, delivery
from spero.core.sessions import (
    LOST,
    MAX_REPORTS_PER_MINUTE,
    Receipt,
    Session,
    SessionsSpec,
    SessionStore,
    TooManyReports,
    breaches,
    clock_offset,
    merge,
    parse_report,
)

logger = logging.getLogger(__name__)

_TICK_S = 5.0
# Two checks further apart than this: the host slept, and no report could arrive.
_SLEPT_S = 60.0
# How long to wait before each new try of a message that did not go through.
_AGAIN_S = (30.0, 60.0, 120.0, 240.0, 480.0)


@dataclass(slots=True)
class _Unsent:
    event: str
    detail: str
    tries: int  # so far
    next_at: float


class SessionWatch:
    """Receives the reports and keeps the alerts in line with the rules.

    All the state is in the store: the list and the open alerts survive a restart, and
    a token revoked from another command is noticed at the next check.
    """

    def __init__(
        self,
        spec: SessionsSpec,
        store: SessionStore,
        *,
        alerter: Alerter | None = None,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.spec = spec
        self.store = store
        self.alerter = alerter or NullAlerter()
        self.clock = clock
        self._listening_since = self._checked_at = clock()
        self._wake = asyncio.Event()
        self._lock = asyncio.Lock()
        self._unsent: dict[str, _Unsent] = {}  # by alert, lost at a restart
        self._recent: dict[str, deque[float]] = {}

    async def authenticate(self, token: str) -> str | None:
        """The machine this token was made for, or None."""
        return await asyncio.to_thread(self.store.machine_for, token)

    async def accepts_reports(self) -> bool:
        return await asyncio.to_thread(self.store.has_tokens)

    def count_report(self, machine: str) -> None:
        """Count one request of this machine. Raises TooManyReports past the limit."""
        now = time.monotonic()
        recent = self._recent.setdefault(machine, deque())
        while recent and recent[0] <= now - 60:
            recent.popleft()
        if len(recent) >= MAX_REPORTS_PER_MINUTE:
            raise TooManyReports(machine)
        recent.append(now)

    async def receive(self, machine: str, data: object) -> Receipt | None:
        """Take in the complete list of a machine. None if its token is gone by now."""
        reported, refused, refused_ids = parse_report(data)
        offset = clock_offset(data, self.clock())
        async with self._lock:
            now = self.clock()
            known = await asyncio.to_thread(self.store.sessions, machine)
            save, delete = merge(
                machine, known, reported, refused_ids, now, self.spec.keep_ended_h * 3600, offset
            )
            if not await asyncio.to_thread(self.store.record, machine, save, delete, now):
                return None
        self._wake.set()
        return Receipt(len(reported), refused)

    async def sessions(self) -> list[Session]:
        return await asyncio.to_thread(self.store.sessions)

    async def check(self) -> None:
        """Forget the sessions that ended long ago, then open and close alerts."""
        async with self._lock:
            now = self.clock()
            await asyncio.to_thread(self.store.purge, now - self.spec.keep_ended_h * 3600)
            snap = await asyncio.to_thread(self.store.snapshot)
        if now - self._checked_at > _SLEPT_S:
            self._listening_since = now
        self._checked_at = now
        wanted = breaches(
            self.spec,
            snap.machines,
            snap.sessions,
            snap.open_alerts,
            now=now,
            listening_since=self._listening_since,
        )
        states = {f"session/{s.machine}/{s.id}": s for s in snap.sessions}
        # Recorded first: if the store cannot take it, the alert must not be sent again
        # at every check.
        for key in sorted(snap.open_alerts - wanted.keys()):
            await asyncio.to_thread(self.store.close_alert, key)
            about_session = key.count("/") == 3
            session = states.get(key.rpartition("/")[0])
            detail = "back to normal"
            if about_session and session is not None and session.state == LOST:
                detail = "gone without saying it ended"
            elif about_session and (session is None or session.finished):
                detail = "session over"
            waiting = self._unsent.pop(key, None)
            if waiting is None or waiting.event != "fire":  # else nobody heard of it
                await self._send("resolve", key, detail)
        for key in sorted(wanted.keys() - snap.open_alerts):
            await asyncio.to_thread(self.store.open_alert, key, now)
            await self._send("fire", key, wanted[key])
        for key, late in list(self._unsent.items()):
            if now >= late.next_at:
                await self._send(late.event, key, late.detail, late.tries)

    async def _send(self, event: str, key: str, detail: str, tries: int = 0) -> None:
        """Send a message, and keep it for later if it does not go through."""
        self._unsent.pop(key, None)
        send = self.alerter.fire if event == "fire" else self.alerter.resolve
        try:
            answer = delivery(await send(key, detail))
            why = None if answer.sent else answer.why
        except Exception as exc:
            why = type(exc).__name__  # its text can hold the address, which is a secret
        if why is None:
            return
        if tries == len(_AGAIN_S):
            logger.error("the alert about %s could not be sent, giving up: %s", key, why)
            return
        logger.warning("the alert about %s could not be sent, will try again: %s", key, why)
        self._unsent[key] = _Unsent(event, detail, tries + 1, self.clock() + _AGAIN_S[tries])

    async def run(self, stop: asyncio.Event) -> None:
        """Check after each report, and every few seconds, until ``stop`` is set."""
        while not stop.is_set():
            self._wake.clear()
            try:
                await self.check()
            except Exception as exc:  # a store that fails now may work at the next check
                logger.warning("agent sessions could not be checked: %s", type(exc).__name__)
            waiters = [asyncio.ensure_future(e.wait()) for e in (stop, self._wake)]
            with contextlib.suppress(asyncio.CancelledError):
                await asyncio.wait(waiters, timeout=_TICK_S, return_when=asyncio.FIRST_COMPLETED)
            for waiter in waiters:
                waiter.cancel()
