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

import httpx
import pytest

from _fakes import ScriptedProvider
from spero.alerting import outbox as outbox_module
from spero.alerting.base import Alerter, Delivery
from spero.alerting.webhook import WebhookAlerter
from spero.api.app import create_app
from spero.api.supervisor import Supervisor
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
    assert delays[:4] == pytest.approx([0.01, 0.02, 0.04, 0.04], abs=0.004)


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
    assert ("did not confirm: web" in caplog.text) is not back
    assert len(rig.notes("stopped before the channel confirmed")) == (0 if back else 1)


async def test_a_stop_does_not_send_twice_what_is_on_its_way() -> None:
    rig = Rig("web")
    rig.channel.gate = asyncio.Event()
    check = asyncio.create_task(rig.check(60, web=DOWN))
    await _until(lambda: rig.channel.tries == 1)
    check.cancel()  # what the scheduler does to a check under way when it stops
    closing = asyncio.create_task(rig.engine.outbox.close())
    await asyncio.sleep(0.02)
    rig.channel.gate.set()
    await closing
    assert rig.channel.names() == [("fire", "web")]
    assert rig.channel.tries == 1
    assert rig.engine.outbox.waiting == []


async def test_stopping_the_server_tries_once_more_too() -> None:
    rig = Rig("web")
    rig.channel.up = False
    supervisor = Supervisor(rig.engine.policy, alerter=rig.channel)
    supervisor.engine.provider_factory = lambda _: ScriptedProvider(lambda _argv: DOWN)
    supervisor.engine.outbox.first_delay_s = 60
    app = create_app(supervisor=supervisor)
    async with app.router.lifespan_context(app):  # what `spero serve` runs
        await _until(lambda: bool(supervisor.engine.outbox.waiting))
        rig.channel.up = True
        assert rig.channel.got == []
    assert rig.channel.names() == [("fire", "web")]


async def test_a_recovery_refused_before_a_new_failure_is_told_with_it() -> None:
    rig = Rig("web")
    await rig.check(60, web=DOWN)
    rig.channel.up = False
    await rig.check(120, web=OK)
    await rig.check(180, web=DOWN)
    rig.channel.up = True
    await _until(lambda: not rig.engine.outbox.waiting)
    assert rig.channel.names() == [("fire", "web"), ("fire", "web")]
    detail = rig.channel.got[-1][2]
    assert "since 1970-01-01T00:03:00+00:00" in detail
    assert "it had recovered at 1970-01-01T00:02:00+00:00, which may not have been told" in detail


class Mute(Channel):
    """A channel that may have received what it says nothing about."""

    def __init__(self) -> None:
        super().__init__()
        self.silent: set[str] = set()
        self.sent: list[tuple[str, str]] = []

    async def _take(self, event: str, target: str, detail: str) -> Delivery | bool:  # type: ignore[override]
        self.sent.append((event, target))
        silent = target in self.silent
        taken = await super()._take(event, target, detail) if not silent else False
        if silent and self.gate is not None:
            await self.gate.wait()
        return Delivery(None, "ReadTimeout") if silent else taken


def _mute(*names: str, delays: tuple[float, ...], silent: set[str]) -> tuple[Rig, Mute]:
    rig, channel = Rig(*names), Mute()
    channel.silent = silent
    rig.channel = rig.engine.outbox.alerter = channel
    rig.engine.outbox.unsure_delays_s = delays
    return rig, channel


# The real waits, a thousand times faster.
FAST = tuple(delay / 1000 for delay in outbox_module.UNSURE_DELAYS_S)


async def test_an_alert_outlasts_a_channel_silent_for_two_minutes() -> None:
    rig, channel = _mute("web", delays=FAST, silent={"web"})
    await rig.check(60, web=DOWN)
    asyncio.get_running_loop().call_later(0.1, channel.silent.clear)  # just under 2 minutes
    await _until(lambda: not rig.engine.outbox.waiting)
    assert channel.sent == [("fire", "web")] * 3
    [(event, _, detail)] = channel.got
    assert event == "fire"
    assert "sent again, you may have it already" in detail


async def test_a_channel_always_silent_gets_four_messages_and_no_more() -> None:
    rig, channel = _mute("web", delays=FAST, silent={"web"})
    await rig.check(60, web=DOWN)
    await _until(lambda: not rig.engine.outbox.waiting)
    await asyncio.sleep(0.05)
    assert channel.sent == [("fire", "web")] * 4
    assert rig.notes("sent 4 times, not sent again: ReadTimeout")


async def test_a_message_that_may_have_arrived_delays_no_other() -> None:
    rig, channel = _mute("slow", "refused", "late", delays=(60, 60, 60), silent={"slow"})
    channel.poison = "refused"
    await rig.check(60, slow=DOWN, refused=DOWN)
    await _until(lambda: channel.sent.count(("fire", "refused")) >= 4)
    channel.poison = ""
    await _until(lambda: ("fire", "refused") in channel.names())
    channel.poison = "late"  # refused while only the slow one waits
    await rig.check(90, late=DOWN)
    await _until(lambda: channel.sent.count(("fire", "late")) >= 3)
    channel.poison = ""
    await _until(lambda: ("fire", "late") in channel.names())
    assert channel.sent.count(("fire", "slow")) == 1
    assert rig.engine.outbox.waiting == ["slow"]


async def test_a_refused_message_does_not_delay_one_that_may_have_arrived() -> None:
    rig, channel = _mute("slow", "refused", delays=(0.01, 60, 60), silent={"slow"})
    rig.engine.outbox.first_delay_s = 60
    channel.poison = "refused"
    await rig.check(60, slow=DOWN, refused=DOWN)
    await _until(lambda: channel.sent.count(("fire", "slow")) == 2)
    assert channel.sent.count(("fire", "refused")) == 1


@pytest.mark.parametrize("in_flight", [False, True])
async def test_what_happens_next_is_told_at_once(in_flight: bool) -> None:
    rig, channel = _mute("web", delays=(60, 60, 60), silent={"web"})
    if in_flight:
        channel.gate = asyncio.Event()
        first = asyncio.create_task(rig.check(60, web=DOWN))
        await _until(lambda: channel.sent == [("fire", "web")])
        recovery = asyncio.create_task(rig.engine.outbox.resolve("web", "ok"))
        await asyncio.sleep(0.005)
        channel.silent.clear()
        channel.gate.set()
        await asyncio.gather(first, recovery)
    else:
        await rig.check(60, web=DOWN)
        channel.silent.clear()
        await rig.check(120, web=OK)
    await _until(lambda: not rig.engine.outbox.waiting)
    assert channel.sent == [("fire", "web"), ("resolve", "web")]
    assert "which may not have been told at the time" in channel.got[0][2]


class Receiver:
    """A web address that reads each message, counts it, then answers in its own way."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, status: int | None) -> None:
        self.status = status  # None: too slow to answer
        self.events: list[str] = []
        transport = httpx.MockTransport(self._receive)
        client = httpx.AsyncClient
        monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: client(transport=transport, **kw))

    def _receive(self, request: httpx.Request) -> httpx.Response:
        self.events.append(json.loads(request.content)["event"])
        if self.status is None:
            raise httpx.ReadTimeout(f"no answer from {request.url}", request=request)
        return httpx.Response(self.status, headers={"Location": "/seen"})


@pytest.mark.parametrize(("status", "why"), [(None, "ReadTimeout"), (302, "HTTP 302")])
async def test_a_message_that_may_have_arrived_is_not_sent_without_end(
    status: int | None,
    why: str,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    receiver = Receiver(monkeypatch, status)
    rig = Rig("web")
    rig.engine.outbox.unsure_delays_s = (0.005, 0.005, 0.005)
    rig.engine.outbox.alerter = WebhookAlerter("https://hooks.example.com/secret")
    await rig.check(60, web=DOWN)
    await _until(lambda: not rig.engine.outbox.waiting)
    assert receiver.events == ["fire"] * 4
    await asyncio.sleep(0.1)  # far more than the delay between two tries
    await rig.check(120, web=OK)
    await _until(lambda: not rig.engine.outbox.waiting)
    await asyncio.sleep(0.1)
    assert receiver.events == ["fire"] * 4 + ["resolve"] * 4
    assert len(rig.notes(f"sent 4 times, not sent again: {why}")) == 2
    assert not rig.notes("alert not sent")
    assert not rig.notes("has been sent")
    assert why in caplog.text
    assert "/secret" not in caplog.text


async def test_a_refusal_is_tried_again_and_logged_with_its_code(
    caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    receiver = Receiver(monkeypatch, 503)
    rig = Rig("web", delay=0.001)
    rig.engine.outbox.alerter = WebhookAlerter("https://hooks.example.com/secret")
    await rig.check(60, web=DOWN)
    await _until(lambda: len(receiver.events) > 5)
    receiver.status = 200
    await _until(lambda: not rig.engine.outbox.waiting)
    assert rig.notes("alert not sent, will try again: HTTP 503")
    assert "HTTP 503" in caplog.text
    assert "/secret" not in caplog.text


async def test_a_stop_does_not_send_again_what_may_have_arrived(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    receiver = Receiver(monkeypatch, 302)
    rig = Rig("web", delay=60)
    rig.engine.outbox.alerter = WebhookAlerter("https://hooks.example.com/secret")
    await rig.check(60, web=DOWN)
    await rig.engine.outbox.close()
    assert receiver.events == ["fire"]
    assert rig.notes("stopped before the channel confirmed")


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
