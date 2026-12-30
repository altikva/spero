# -#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#
# __creation__ = 2026-12-30
# __author__ = "jndjama (Joy Ndjama)"
# __copyright__ = "Copyright 2026 ALTIKVA."
# __licence__ = "Apache-2.0 (https://www.apache.org/licenses/LICENSE-2.0)"
# -#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#
# Description: Sends the agent sessions of this machine to a Spero server.

"""Sends the agent sessions of this machine to a Spero server.

Agents never wait for this: it reads what they write and runs on its own.
"""

from __future__ import annotations

import time
from collections.abc import Callable, Sequence
from datetime import UTC, datetime
from ipaddress import ip_address
from threading import Event
from urllib.parse import urlsplit

import httpx

from spero.core.sessions import MAX_SESSIONS, REPORT_VERSION
from spero.reporters.base import Observed, Process, Reader, processes

_LOOK_S = 2.0  # how often the sessions are read
_SEND_S = 50.0  # the longest without a report: Spero expects one a minute
_RETRY_S = 10.0

Say = Callable[[str], None]


def is_local(url: str) -> bool:
    host = urlsplit(url).hostname or ""
    try:
        return ip_address(host).is_loopback
    except ValueError:
        return host == "localhost"


def _document(sessions: Sequence[Observed]) -> dict[str, object]:
    return {
        "version": REPORT_VERSION,
        "sent_at": datetime.now(UTC).isoformat(),
        "sessions": [s.entry() for s in sessions],
    }


class Reporter:
    def __init__(
        self,
        readers: Sequence[Reader],
        *,
        url: str,
        token: str,
        names: bool = True,
        say: Say = print,
        transport: httpx.BaseTransport | None = None,
        list_processes: Callable[[], dict[int, Process]] = processes,
    ) -> None:
        self.readers = readers
        self.names = names
        self.say = say
        self.list_processes = list_processes
        self.url = f"{url.rstrip('/')}/sessions/report"
        # A proxy set for the web has no business with a server on this machine.
        self.client = httpx.Client(
            timeout=10,
            headers={"Authorization": f"Bearer {token}"},
            trust_env=not is_local(url),
            transport=transport,
        )
        self._sent: object = None  # the states of the last report that went through
        self._next = 0.0
        self._said = ""
        self._remarked: set[int] = set()

    def collect(self) -> list[Observed]:
        """Every session of the machine. Raises OSError if they cannot be read."""
        found = self.list_processes()
        now = time.time()
        sessions = [s for reader in self.readers for s in reader.read(found, now)]
        if not self.names:
            for s in sessions:
                s.name = None
        sessions.sort(key=lambda s: s.state == "ended")  # the ones to drop first go last
        return sessions[:MAX_SESSIONS]

    def report(self) -> dict[str, object]:
        return _document(self.collect())

    def look(self, now: float) -> None:
        """Read the sessions, and send them if one changed or if it is time."""
        try:
            sessions = self.collect()
        except OSError as exc:
            # Sending nothing is right: Spero then says that the machine is silent.
            self._tell(f"the sessions cannot be read: {exc}")
            return
        for i, reader in enumerate(self.readers):  # once each: the count in it can change
            if reader.remark and i not in self._remarked:
                self._remarked.add(i)
                self.say(reader.remark)
        states = [(s.id, s.state, s.waiting_for) for s in sessions]
        if now < self._next and (states == self._sent or self._sent is None):
            return
        problem = self._send(sessions)
        self._sent = states if problem is None else None
        self._next = now + (_SEND_S if problem is None else _RETRY_S)
        self._tell(problem or f"reporting to {self.url}")

    def _send(self, sessions: list[Observed]) -> str | None:
        """What went wrong, or None."""
        try:
            r = self.client.post(self.url, json=_document(sessions))
            answer = r.json() if r.status_code == 200 else {}
        except (httpx.HTTPError, ValueError) as exc:
            return f"no answer from {self.url} ({type(exc).__name__}), trying again"
        if r.status_code == 200:
            refused = answer.get("refused") if isinstance(answer, dict) else None
            return f"some sessions were refused: {refused}" if refused else None
        why = {
            401: "the token is not valid (see `spero token add`)",
            404: "no `sessions` in its policy, or no token created yet",
        }.get(r.status_code, "trying again")
        return f"{self.url} answered {r.status_code}: {why}"

    def _tell(self, text: str) -> None:
        """Say something once, not at every try."""
        if text != self._said:
            self._said = text
            self.say(text)

    def run(self, stop: Event) -> None:
        while not stop.is_set():
            self.look(time.monotonic())
            stop.wait(_LOOK_S)
        self.client.close()
