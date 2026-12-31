# -#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#
# __creation__ = 2026-12-31
# __author__ = "jndjama (Joy Ndjama)"
# __copyright__ = "Copyright 2026 ALTIKVA."
# __licence__ = "Apache-2.0 (https://www.apache.org/licenses/LICENSE-2.0)"
# -#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#
# Description: An alert the channel did not take is tried again until it is sent.

"""An alert the channel did not take is tried again until it is sent."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Callable

import pytest

from _fakes import ScriptedProvider
from spero.alerting import outbox as outbox_module
from spero.alerting.base import Alerter
from spero.core.engine import Engine
from spero.core.policy import load_policy_str
from spero.core.watch import watch
from spero.providers.command import CommandResult

OK = CommandResult(0, "ok", "")
DOWN = CommandResult(1, "status: failed", "")
REFUSED = CommandResult(3, "token refused", "")


class Channel(Alerter):
    """A channel that can be cut, and keeps what it received."""

    def __init__(self) -> None:
        self.up = True
        self.poison = ""  # the one target whose messages are refused
        self.raises = False
        self.gate: asyncio.Event | None = None
        self.tries = 0
        self.got: list[tuple[str, str, str]] = []

    async def _take(self, event: str, target: str, detail: str) -> bool:
        self.tries += 1
        up = self.up and target != self.poison
        if self.gate is not None:
            await self.gate.wait()
        if not up:
            if self.raises:
                raise OSError("https://hooks.example.com/secret")
            return False
        self.got.append((event, target, detail))
        return True

    async def fire(self, target: str, detail: str) -> bool:
        return await self._take("fire", target, detail)

    async def unread(self, target: str, detail: str) -> bool:
        return await self._take("unread", target, detail)

    async def resolve(self, target: str, detail: str) -> bool:
        return await self._take("resolve", target, detail)

    def names(self) -> list[tuple[str, str]]:
        return [(event, target) for event, target, _ in self.got]


class Rig:
    def __init__(self, *names: str, delay: float = 0.005) -> None:
        self.now = 0.0
        self.reading = dict.fromkeys(names, OK)
        self.channel = Channel()
        targets = [
            {
                "name": name,
                "probe": {
                    "type": "command",
                    "params": {"command": ["check", name], "unread_exit_code": 3},
                },
            }
            for name in names
        ]
        self.engine = Engine(
            load_policy_str(json.dumps({"targets": targets})),
            provider_factory=lambda _: ScriptedProvider(lambda argv: self.reading[argv[1]]),
            alerter=self.channel,
            clock=lambda: self.now,
        )
        self.engine.outbox.first_delay_s = delay

    async def check(self, at: float, **readings: CommandResult) -> None:
        self.now = at
        self.reading.update(readings)
        await self.engine.run_cycle()

    def notes(self, text: str) -> list[str]:
        return [e.detail for e in self.engine.events if text in e.detail]


async def _until(ready: Callable[[], bool]) -> None:
    async with asyncio.timeout(2):
        while not ready():
            await asyncio.sleep(0.002)


@pytest.mark.parametrize("raises", [False, True])
async def test_an_alert_is_tried_again_until_it_is_sent(raises: bool) -> None:
    rig = Rig("web")
    rig.channel.up, rig.channel.raises = False, raises
    await rig.check(60, web=DOWN)
    await _until(lambda: rig.channel.tries >= 3)
    assert rig.channel.got == []
    await rig.check(90)  # still down: nothing more is queued
    rig.channel.up = True
    await _until(lambda: bool(rig.channel.got))
    await rig.check(120)
    [(event, target, detail)] = rig.channel.got
    assert (event, target) == ("fire", "web")
    assert "status: failed" in detail
    assert "since 1970-01-01T00:01:00+00:00" in detail
    assert len(rig.notes("alert not sent")) == 1
    assert len(rig.notes("has been sent")) == 1
    assert not rig.notes("secret")
    assert rig.engine.outbox.waiting == []


async def test_an_alert_that_goes_through_is_sent_as_it_is() -> None:
    rig = Rig("web")
    await rig.check(60, web=DOWN)
    await rig.check(90, web=OK)
    assert rig.channel.names() == [("fire", "web"), ("resolve", "web")]
    assert not any("since" in detail or "from" in detail for *_, detail in rig.channel.got)
    assert rig.channel.tries == 2


async def test_a_failure_that_ended_unsaid_makes_one_message() -> None:
    rig = Rig("web")
    rig.channel.up = False
    await rig.check(60, web=DOWN)
    await rig.check(120, web=OK)
    rig.channel.up = True
    await _until(lambda: not rig.engine.outbox.waiting)
    [(event, _, detail)] = rig.channel.got
    assert event == "resolve"
    assert "was failing from 1970-01-01T00:01:00+00:00 to 1970-01-01T00:02:00+00:00" in detail
    assert "status: failed" in detail


async def test_a_recovery_is_tried_again_too() -> None:
    rig = Rig("web")
    await rig.check(60, web=DOWN)
    rig.channel.up = False
    await rig.check(120, web=OK)
    rig.channel.up = True
    await _until(lambda: not rig.engine.outbox.waiting)
    assert rig.channel.names() == [("fire", "web"), ("resolve", "web")]
    assert "could not be told" not in rig.channel.got[-1][2]


async def test_failures_that_follow_each_other_make_one_message() -> None:
    rig = Rig("web")
    rig.channel.up = False
    for at, reading in ((60, DOWN), (120, OK), (180, DOWN), (240, OK), (300, DOWN)):
        await rig.check(at, web=reading)
    rig.channel.up = True
    await _until(lambda: not rig.engine.outbox.waiting)
    [(event, _, detail)] = rig.channel.got
    assert event == "fire"
    assert "since 1970-01-01T00:05:00+00:00" in detail
    assert "2 earlier failures since 1970-01-01T00:01:00+00:00" in detail


async def test_what_is_kept_does_not_grow_with_the_length_of_the_cut(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(outbox_module, "MAX_MISSED", 3)
    rig = Rig("web", delay=60)
    rig.channel.up = False
    for i in range(1, 9):
        await rig.check(120 * i, web=DOWN)
        await rig.check(120 * i + 60, web=OK)
    assert rig.engine.outbox.waiting == ["web"]
    assert len(rig.engine.outbox._untold["web"].missed) == 3
    rig.channel.up = True
    await rig.check(3600, web=DOWN)
    [(_, _, detail)] = rig.channel.got
    assert "3 or more earlier failures since 1970-01-01T00:02:00+00:00" in detail


async def test_a_target_that_cannot_be_read_is_not_called_failing_later() -> None:
    rig = Rig("web")
    rig.channel.up = False
    await rig.check(60, web=REFUSED)
    rig.channel.up = True
    await _until(lambda: not rig.engine.outbox.waiting)
    assert rig.channel.names() == [("unread", "web")]


async def test_a_message_refused_for_itself_does_not_hold_the_others() -> None:
    rig = Rig("a", "b", "c")
    rig.channel.up, rig.channel.poison = False, "a"
    await rig.check(60, a=DOWN, b=DOWN, c=DOWN)
    rig.channel.up = True
    await _until(lambda: len(rig.channel.got) == 2)
    assert sorted(rig.channel.names()) == [("fire", "b"), ("fire", "c")]
    assert rig.engine.outbox.waiting == ["a"]


async def test_a_recovery_during_a_new_try_follows_the_alert() -> None:
    rig = Rig("web")
    rig.channel.up = False
    await rig.check(60, web=DOWN)
    rig.channel.up, rig.channel.gate = True, asyncio.Event()
    tries = rig.channel.tries
    await _until(lambda: rig.channel.tries > tries)
    async with asyncio.timeout(1):  # the check does not wait for the slow channel
        await rig.check(120, web=OK)
    rig.channel.gate.set()
    await _until(lambda: not rig.engine.outbox.waiting)
    assert rig.channel.names() == [("fire", "web"), ("resolve", "web")]
    assert "was failing" not in rig.channel.got[-1][2]


async def test_checks_keep_their_pace_while_an_alert_waits() -> None:
    rig = Rig("web", "db")
    rig.channel.up = False
    await rig.check(60, web=DOWN)
    rig.channel.gate = asyncio.Event()  # the channel no longer answers at all
    tries = rig.channel.tries
    await _until(lambda: rig.channel.tries > tries)
    async with asyncio.timeout(1):
        for at in range(90, 390, 30):
            await rig.check(at)
    assert rig.engine.failures("web") == 11
    rig.channel.gate.set()


async def test_a_new_try_comes_later_each_time(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(outbox_module, "MAX_DELAY_S", 0.04)
    delays: list[float] = []
    real = asyncio.wait_for

    async def spy(waited: object, timeout: float) -> object:
        delays.append(timeout)
        return await real(waited, timeout)  # type: ignore[arg-type]

    monkeypatch.setattr(outbox_module.asyncio, "wait_for", spy)
    rig = Rig("web", delay=0.01)
    rig.channel.up = False
    await rig.check(60, web=DOWN)
    await _until(lambda: len(delays) >= 4)
    assert delays[:4] == [0.01, 0.02, 0.04, 0.04]


@pytest.mark.parametrize("back", [True, False])
async def test_a_stop_tries_once_more_then_says_what_is_lost(
    back: bool, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(outbox_module, "LAST_TRY_S", 0.05)
    rig = Rig("web", delay=60)
    rig.channel.up = False
    rig.reading["web"] = DOWN
    stop = asyncio.Event()
    task = asyncio.create_task(watch(rig.engine, rig.engine.policy, stop=stop))
    await _until(lambda: bool(rig.engine.outbox.waiting))
    rig.channel.up = back
    if not back:
        rig.channel.gate = asyncio.Event()  # never answers
    stop.set()
    async with asyncio.timeout(2):
        await task
    assert rig.channel.names() == ([("fire", "web")] if back else [])
    assert ("could not be sent: web" in caplog.text) is not back
    assert len(rig.notes("stopped before the alert")) == (0 if back else 1)


async def test_a_channel_that_raises_does_not_hold_the_remediation() -> None:
    target = {
        "name": "web",
        "probe": {"type": "command", "params": {"command": ["check"]}},
        "remediations": [
            {
                "type": "restart",
                "params": {"unit": "web"},
                "autonomy": "auto",
                "max_attempts": 1,
            }
        ],
    }
    provider = ScriptedProvider(lambda argv: DOWN if argv[0] == "check" else OK)
    channel = Channel()
    channel.up, channel.raises = False, True
    engine = Engine(
        load_policy_str(json.dumps({"targets": [target]})),
        provider_factory=lambda _: provider,
        alerter=channel,
    )
    [outcome] = await engine.run_cycle()
    assert outcome.action is not None
    assert outcome.action.status == "applied"
