# -#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#
# __creation__ = 2026-12-31
# __author__ = "jndjama (Joy Ndjama)"
# __copyright__ = "Copyright 2026 ALTIKVA."
# __licence__ = "Apache-2.0 (https://www.apache.org/licenses/LICENSE-2.0)"
# -#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#
# Description: Tell a failing target apart from this machine having lost its network.

"""Tell a failing target apart from this machine having lost its network.

When every target fails at once, their number says nothing: a general outage looks the
same. So the policy names reference points, outside what is watched. One that answers is
enough for every failure to be reported as usual. When none does, the failures are held
and one alert says that the network is lost.

A mistake in the policy must never hide an outage. A reference point is only believed
silent if it answered shortly before: a wrong command or a host long gone proves
nothing. Without two such points, failures are reported as usual.

A target that answers proves that the network works, whatever the reference points say.
It ends the loss, and their silence is not believed again before two of them answer.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Awaitable, Callable, Coroutine
from dataclasses import dataclass
from enum import Enum
from typing import TypeVar

from spero.alerting.outbox import Outbox
from spero.core.models import NetworkSpec, Policy, ProbeSpec, TargetPolicy
from spero.core.sessions import duration
from spero.probes import build_probe
from spero.providers.base import Provider

# The name under which the loss of the network is alerted on and recorded.
NETWORK = "network of this machine"
# How often the reference points are checked while nothing fails.
REFRESH_S = 300.0
# How long an answer of a reference point makes its silence worth believing.
TRUST_S = 900.0
# How often they are checked while the network is lost.
POLL_S = 5.0
# How many targets the alert names.
MAX_NAMES = 20

Note = Callable[[str, str, str], None]
T = TypeVar("T")


class Verdict(Enum):
    works = "a reference point answers"
    lost = "none answers, and that is believed"
    unknown = "none answers, which proves nothing"


@dataclass(slots=True, eq=False)
class _Reference:
    number: int
    ask: Callable[[], Awaitable[bool]]
    answered_at: float | None = None
    silent: bool = False  # already said


class Network:
    def __init__(
        self,
        policy: Policy,
        *,
        provider: Callable[[], Provider],
        outbox: Outbox,
        clock: Callable[[], float],
        note: Note,
    ) -> None:
        self.provider = provider
        self.outbox = outbox
        self.clock = clock
        self.note = note
        # Stands still while the machine sleeps, so that an answer does not grow old then.
        self.monotonic: Callable[[], float] = time.monotonic
        self.poll_s = POLL_S
        # Called when the network is back, so that the targets are checked at once.
        self.on_back: Callable[[], None] | None = None
        self.lost_since: float | None = None
        self._tasks: set[asyncio.Task[object]] = set()
        self._asking: asyncio.Task[bool] | None = None
        self._watcher: asyncio.Task[object] | None = None
        self._take(policy)

    def _take(self, policy: Policy) -> None:
        self.policy = policy
        self.spec: NetworkSpec | None = policy.network
        specs = self.spec.references if self.spec is not None else []
        self._references = [_Reference(i, self._question(spec)) for i, spec in enumerate(specs, 1)]
        self._asked_at: float | None = None
        self._distrust_said = False

    def _question(self, spec: ProbeSpec) -> Callable[[], Awaitable[bool]]:
        async def ask() -> bool:
            try:
                return (await build_probe(spec).check(self.provider())).healthy
            except Exception:  # no answer, whatever the reason
                return False

        return ask

    def concerns(self, target: TargetPolicy) -> bool:
        return self.spec is not None and target.uses_network

    def refresh(self) -> None:
        """Check the reference points now and then, beside supervision."""
        now = self.monotonic()
        due = self._asked_at is None or now - self._asked_at >= REFRESH_S
        if due and self.lost_since is None:
            self._ask()

    async def verdict(self) -> Verdict:
        """Whether this machine has lost its network. Asked when a target fails."""
        if self.lost_since is None:
            spec = self.spec
            if await asyncio.shield(self._ask()):
                return Verdict.works
            if self.spec is not spec:  # reloaded meanwhile: the new ones have not answered yet
                return Verdict.unknown
            if self.lost_since is None:  # not found out by another target meanwhile
                if not self._trusted():
                    return Verdict.unknown
                await self._begin()
                return Verdict.lost
        if self._watcher is None or self._watcher.done():
            self._watcher = self._spawn(self._wait_for_it())
        return Verdict.lost

    async def answered(self, target: str, during: float | None) -> None:
        """A target answered. ``during`` is ``lost_since`` when that reading began."""
        if during is None or during != self.lost_since:
            return
        back = await asyncio.shield(self._ask())  # the network may only just be back
        if during != self.lost_since:
            return
        if back:
            await self._back()
            return
        for reference in self._references:
            reference.answered_at = None
        self._distrust_said = True  # said here
        detail = (
            f"{target} answers while no reference point does: the network works, "
            "failures are reported as usual"
        )
        self.note(NETWORK, "error", detail)
        await self._end(detail)

    async def reload(self, policy: Policy) -> None:
        """Follow a reloaded policy."""
        if policy.network == self.spec:
            self.policy = policy
            return
        # A round under way is left to end: a target may be waiting for it.
        self._asking = None
        self._take(policy)
        if self.lost_since is not None:
            await self._end("the reference points of the policy were changed")

    async def close(self) -> None:
        tasks = list(self._tasks)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        self._asking = self._watcher = None

    def _spawn(self, work: Coroutine[object, object, T]) -> asyncio.Task[T]:
        task = asyncio.create_task(work)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return task

    def _ask(self) -> asyncio.Task[bool]:
        """One round of questions, shared by all who ask while it runs."""
        if self._asking is None or self._asking.done():
            self._asked_at = self.monotonic()
            self._asking = self._spawn(self._round())
        return self._asking

    async def _round(self) -> bool:
        """Whether a reference point answers. Returns at the first one that does."""
        asked = self._references
        answers = [self._spawn(self._one(reference)) for reference in asked]
        self._spawn(self._name_silent(asked, answers))
        for answer in asyncio.as_completed(answers):
            if await answer:
                return True
        return False

    async def _one(self, reference: _Reference) -> bool:
        if not await reference.ask():
            return False
        reference.answered_at = self.monotonic()
        reference.silent = False
        self._distrust_said = False
        return True

    async def _name_silent(
        self, asked: list[_Reference], answers: list[asyncio.Task[bool]]
    ) -> None:
        """Say once which reference point is silent while another one answers."""
        got = await asyncio.gather(*answers)
        if asked is not self._references:  # reloaded meanwhile: their numbers mean others now
            return
        for reference, answered in zip(asked, got, strict=True):
            if any(got) and not answered and not reference.silent:
                reference.silent = True
                self.note(NETWORK, "error", f"reference point {reference.number} does not answer")

    def _trusted(self) -> bool:
        now = self.monotonic()
        recent = [
            r
            for r in self._references
            if r.answered_at is not None and now - r.answered_at < TRUST_S
        ]
        if len(recent) >= 2:
            return True
        if not self._distrust_said:
            self._distrust_said = True
            self.note(
                NETWORK,
                "error",
                "no reference point answers, but fewer than two did shortly before: "
                "failures are reported as usual",
            )
        return False

    async def _begin(self) -> None:
        self.lost_since = self.clock()
        self._watcher = self._spawn(self._wait_for_it())
        names = [t.name for t in self.policy.targets if self.concerns(t)]
        shown = ", ".join(names[:MAX_NAMES])
        if len(names) > MAX_NAMES:
            shown += f" and {len(names) - MAX_NAMES} more"
        what = "1 target is" if len(names) == 1 else f"{len(names)} targets are"
        detail = f"no reference point answers; {what} not watched until one does: {shown}"
        self.note(NETWORK, "unread", detail)
        await self.outbox.fire(NETWORK, detail)

    async def _wait_for_it(self) -> None:
        while True:
            await asyncio.sleep(self.poll_s)
            if await asyncio.shield(self._ask()):
                break
        self._watcher = None  # ending: no longer to be cancelled
        await self._back()

    async def _back(self) -> None:
        assert self.lost_since is not None
        detail = f"back after {duration(self.clock() - self.lost_since)}"
        self.note(NETWORK, "info", detail)
        await self._end(detail)

    async def _end(self, detail: str) -> None:
        self.lost_since = None
        if self._watcher is not None:
            self._watcher.cancel()
            self._watcher = None
        if self.on_back is not None:
            self.on_back()
        await self.outbox.resolve(NETWORK, detail)
