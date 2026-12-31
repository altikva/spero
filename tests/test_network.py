# -#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#
# __creation__ = 2026-12-31
# __author__ = "jndjama (Joy Ndjama)"
# __copyright__ = "Copyright 2026 ALTIKVA."
# __licence__ = "Apache-2.0 (https://www.apache.org/licenses/LICENSE-2.0)"
# -#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#
# Description: A cut of this machine's network is one alert, and never hides an outage.

"""A cut of this machine's network is one alert, and never hides an outage."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Callable, Sequence

import pytest
from pydantic import ValidationError

from _fakes import ScriptedProvider
from spero.alerting.base import Alerter
from spero.core.engine import ActionStatus, Engine
from spero.core.models import Policy
from spero.core.network import NETWORK, TRUST_S
from spero.core.policy import load_policy_str
from spero.core.watch import watch
from spero.probes.base import ProbeResult
from spero.providers.command import CommandResult

OK = CommandResult(0, "ok", "")
DOWN = CommandResult(1, "", "no answer")

NAMES = ["a", "b", "c", "d", "e"]
REFERENCES = ["ref-1", "ref-2"]


class Recorder(Alerter):
    def __init__(self) -> None:
        self.got: list[tuple[str, str, str]] = []

    async def fire(self, target: str, detail: str) -> None:
        self.got.append(("fire", target, detail))

    async def unread(self, target: str, detail: str) -> None:
        self.got.append(("unread", target, detail))

    async def resolve(self, target: str, detail: str) -> None:
        self.got.append(("resolve", target, detail))

    def take(self) -> list[tuple[str, str]]:
        got, self.got = self.got, []
        return [(event, target) for event, target, _ in got]


def _probe(name: str) -> dict[str, object]:
    return {"type": "command", "params": {"command": ["check", name]}}


def _policy(
    names: Sequence[str] = NAMES,
    *,
    references: Sequence[str] | None = REFERENCES,
    local: Sequence[str] = (),
) -> Policy:
    restart = {"type": "restart", "params": {"unit": "x"}, "autonomy": "auto", "max_attempts": 1}
    data: dict[str, object] = {
        "targets": [
            {
                "name": n,
                "probe": _probe(n),
                "needs_network": n not in local,
                "remediations": [restart],
            }
            for n in names
        ]
    }
    if references is not None:
        data["network"] = {"references": [_probe(r) for r in references]}
    return load_policy_str(json.dumps(data))


class Rig:
    def __init__(self, policy: Policy) -> None:
        self.now = 1000.0
        self.down: set[str] = set()
        self.asked: list[str] = []
        self.on_ask: Callable[[str], None] = lambda _name: None
        self.restarts = 0
        self.alerts = Recorder()
        self.engine = Engine(
            policy,
            provider_factory=lambda _: ScriptedProvider(self._answer),
            alerter=self.alerts,
            clock=lambda: self.now,
        )
        self.engine.network.monotonic = lambda: self.now
        self.engine.network.poll_s = 0.005

    def _answer(self, argv: str | Sequence[str]) -> CommandResult:
        if argv[0] != "check":
            self.restarts += 1
            return OK
        name = argv[1]
        self.asked.append(name)
        answer = DOWN if name in self.down else OK
        self.on_ask(name)
        return answer

    async def check(self, after: float = 30) -> None:
        self.now += after
        await self.engine.run_cycle()
        await asyncio.sleep(0.002)  # the reference points are asked beside the checks

    async def back(self) -> None:
        async with asyncio.timeout(2):
            while self.engine.network.lost_since is not None:
                await asyncio.sleep(0.002)

    def cut(self) -> None:
        self.down = {*NAMES, *REFERENCES}

    def notes(self, text: str) -> list[str]:
        return [e.detail for e in self.engine.events if text in e.detail]


async def test_a_cut_is_one_alert_and_one_recovery() -> None:
    rig = Rig(_policy())
    await rig.check()
    rig.cut()
    for _ in range(6):
        await rig.check()
    [(event, target, detail)] = rig.alerts.got
    assert (event, target) == ("fire", NETWORK)
    assert "5 targets are not watched until one does: a, b, c, d, e" in detail
    assert [rig.engine.failures(n) for n in NAMES] == [0] * 5
    assert rig.restarts == 0
    assert len(rig.notes("this machine has lost its network")) == 5  # once per target

    rig.down.clear()
    await rig.back()
    await rig.check()
    assert rig.alerts.take() == [("fire", NETWORK), ("resolve", NETWORK)]
    assert rig.notes("back after 2 min")


@pytest.mark.parametrize("answering", REFERENCES)
async def test_a_general_outage_is_reported_when_one_reference_answers(answering: str) -> None:
    rig = Rig(_policy())
    await rig.check()
    rig.cut()
    rig.down.discard(answering)
    await rig.check()
    assert sorted(rig.alerts.take()) == [("fire", n) for n in NAMES]
    assert rig.restarts == 5


async def test_without_reference_points_nothing_changes() -> None:
    rig = Rig(_policy(references=None))
    rig.cut()
    await rig.check()
    assert sorted(rig.alerts.take()) == [("fire", n) for n in NAMES]
    assert sorted(rig.asked) == NAMES  # no second look either
    assert rig.restarts == 5


async def test_references_that_never_answered_hide_nothing() -> None:
    """A wrong command, or a start during a cut: nothing says that the network is lost."""
    rig = Rig(_policy())
    rig.down = set(REFERENCES)
    await rig.check()
    rig.cut()
    await rig.check()
    assert sorted(rig.alerts.take()) == [("fire", n) for n in NAMES]
    assert len(rig.notes("failures are reported as usual")) == 1


async def test_a_single_reference_left_hides_nothing() -> None:
    rig = Rig(_policy())
    rig.down = {"ref-2"}
    await rig.check()
    rig.cut()
    await rig.check()
    assert sorted(rig.alerts.take()) == [("fire", n) for n in NAMES]
    assert rig.notes("reference point 2 does not answer")


async def test_references_gone_for_long_hide_nothing() -> None:
    rig = Rig(_policy())
    await rig.check()
    rig.down = set(REFERENCES)
    for _ in range(5):
        await rig.check(after=TRUST_S / 4)
    rig.cut()
    await rig.check()
    assert sorted(rig.alerts.take()) == [("fire", n) for n in NAMES]


async def test_a_target_still_failing_after_the_cut_gets_its_alert() -> None:
    rig = Rig(_policy())
    await rig.check()
    rig.cut()
    await rig.check()
    rig.down = {"c"}
    await rig.back()
    await rig.check()
    assert rig.alerts.take() == [("fire", NETWORK), ("resolve", NETWORK), ("fire", "c")]


async def test_a_local_target_fails_as_usual_during_a_cut() -> None:
    rig = Rig(_policy(local=["e"]))
    await rig.check()
    rig.cut()
    await rig.check()
    assert sorted(rig.alerts.got)[0][1] == "e"
    assert "4 targets" in sorted(rig.alerts.got)[1][2]
    assert sorted(rig.alerts.take()) == [("fire", "e"), ("fire", NETWORK)]


async def test_an_alert_open_before_the_cut_stays_open() -> None:
    rig = Rig(_policy())
    rig.down = {"a"}
    await rig.check()
    rig.cut()
    await rig.check()
    rig.down = {"a"}
    await rig.back()
    await rig.check()
    assert rig.alerts.take() == [("fire", "a"), ("fire", NETWORK), ("resolve", NETWORK)]
    assert rig.restarts == 2  # before and after the cut, not during it
    rig.down.clear()
    await rig.check()
    assert rig.alerts.take() == [("resolve", "a")]


async def test_a_cut_that_ends_before_the_references_are_asked() -> None:
    rig = Rig(_policy(["a"]))
    await rig.check()
    rig.cut()

    def back(name: str) -> None:
        if name == "a":
            rig.down.clear()

    rig.on_ask = back
    await rig.check()
    assert rig.alerts.take() == []
    assert rig.engine.failures("a") == 0
    assert rig.notes("failed once, then answered at once: no answer")


async def test_the_references_are_asked_once_for_all_and_seldom_when_all_is_well() -> None:
    rig = Rig(_policy())
    for _ in range(10):  # five minutes
        await rig.check()
    assert [rig.asked.count(r) for r in REFERENCES] == [1, 1]
    rig.cut()
    rig.engine.network.poll_s = 60
    await rig.check()
    # Not once per target. One that fails just as a round ends may ask a second one.
    assert all(rig.asked.count(r) in (2, 3) for r in REFERENCES)


async def test_watch_checks_the_targets_as_soon_as_the_network_is_back() -> None:
    policy = _policy(["a"])
    policy.targets[0].probe.interval = 3600
    rig = Rig(policy)
    stop = asyncio.Event()
    task = asyncio.create_task(watch(rig.engine, policy, stop=stop))
    async with asyncio.timeout(3):
        while "ref-2" not in rig.asked:
            await asyncio.sleep(0.002)
        rig.cut()
        await rig.engine.supervise(policy.targets[0])  # its own next check is in an hour
        assert rig.engine.network.lost_since is not None
        rig.down = {"a"}
        while ("fire", "a") not in [(e, t) for e, t, _ in rig.alerts.got]:
            await asyncio.sleep(0.002)
        stop.set()
        await task
    assert rig.alerts.take() == [("fire", NETWORK), ("resolve", NETWORK), ("fire", "a")]


async def test_a_target_that_answers_proves_that_the_network_works() -> None:
    """Reference points silent for a reason of their own must not hide an outage."""
    rig = Rig(_policy())
    await rig.check()
    rig.down = {*REFERENCES, "e"}
    for _ in range(6):
        await rig.check()
    [lost, back, failing] = rig.alerts.got
    assert lost[:2] == ("fire", NETWORK)
    assert back[:2] == ("resolve", NETWORK)
    assert "answers while no reference point does" in back[2]
    assert failing[:2] == ("fire", "e")
    assert rig.restarts  # remediated as usual
    assert not rig.notes("back after")

    rig.down.clear()
    await rig.check(after=300)  # they answer again, and are believed again
    rig.alerts.take()
    rig.cut()
    await rig.check()
    assert rig.alerts.take() == [("fire", NETWORK)]


async def test_a_target_that_is_not_ready_has_answered_too(monkeypatch: pytest.MonkeyPatch) -> None:
    class NotReady:
        async def check(self, _provider: object) -> ProbeResult:
            return ProbeResult.read(False, "0 of 1 ready")

    rig = Rig(_policy(["a"]))
    await rig.check()
    rig.cut()
    await rig.check()
    assert rig.engine.network.lost_since is not None
    monkeypatch.setattr("spero.core.engine.build_probe", lambda _spec: NotReady())
    await rig.check()
    assert rig.engine.network.lost_since is None


async def test_only_a_reading_begun_during_this_cut_ends_it() -> None:
    rig = Rig(_policy(["a"]))
    await rig.check()
    rig.cut()
    await rig.check()
    network = rig.engine.network
    since = network.lost_since
    assert since is not None
    await network.answered("a", None)  # read before the cut
    await network.answered("a", since - 1)  # read during an earlier cut
    assert network.lost_since == since
    await network.answered("a", since)
    assert network.lost_since is None


async def test_a_target_that_answers_before_the_references_are_asked_again() -> None:
    """The usual end of a real cut: it is told as such."""
    rig = Rig(_policy())
    rig.engine.network.poll_s = 60
    await rig.check()
    rig.cut()
    await rig.check()
    rig.down.clear()
    await rig.check()
    [_, (event, target, detail)] = rig.alerts.got
    assert (event, target, detail) == ("resolve", NETWORK, "back after 30 s")
    rig.alerts.take()
    rig.cut()
    await rig.check()
    assert rig.alerts.take() == [("fire", NETWORK)]  # still believed


async def test_a_reading_begun_before_the_cut_does_not_end_it() -> None:
    rig = Rig(_policy(["a", "b"]))
    await rig.check()
    rig.cut()
    begun, slow = asyncio.Event(), asyncio.Event()
    check = rig.engine.provider_factory

    class Slow(ScriptedProvider):
        async def run(self, *args: object, **kwargs: object) -> CommandResult:
            begun.set()
            await slow.wait()
            return OK

    rig.engine.provider_factory = lambda _: Slow(rig._answer)
    late = asyncio.create_task(rig.engine.supervise(rig.engine.policy.targets[1]))
    await begun.wait()
    rig.engine.provider_factory = check
    await rig.engine.supervise(rig.engine.policy.targets[0])
    assert rig.engine.network.lost_since is not None
    slow.set()
    assert (await late).healthy
    assert rig.engine.network.lost_since is not None
    assert rig.alerts.take() == [("fire", NETWORK)]


async def test_references_that_prove_nothing_give_no_second_look() -> None:
    rig = Rig(_policy(["a"]))
    rig.down = set(REFERENCES)
    await rig.check()
    rig.cut()
    rig.asked.clear()
    await rig.check()
    assert rig.asked.count("a") == 1
    assert rig.alerts.take() == [("fire", "a")]


@pytest.mark.parametrize("references", [None, ["ref-3", "ref-4"]])
async def test_a_reload_while_the_references_are_asked_loses_no_check(
    references: list[str] | None,
) -> None:
    rig = Rig(_policy(["a"]))
    await rig.check()
    rig.cut()
    asked, go = asyncio.Event(), asyncio.Event()

    async def ask() -> bool:
        asked.set()
        await go.wait()
        return False

    for reference in rig.engine.network._references:
        reference.ask = ask
    task = asyncio.create_task(rig.engine.supervise(rig.engine.policy.targets[0]))
    await asked.wait()
    await rig.engine.apply_policy(_policy(["a"], references=references))
    go.set()
    assert not (await task).healthy
    assert rig.alerts.take() == [("fire", "a")]


@pytest.mark.parametrize("slow", ["channel", "outcome"])
async def test_a_cut_that_ends_while_a_check_is_being_told_delays_no_alert(slow: str) -> None:
    policy = _policy(["a"])
    policy.targets[0].probe.interval = 3600
    rig = Rig(policy)
    await rig.check()
    rig.cut()

    async def wait_for_the_end() -> None:
        while rig.engine.network.lost_since is None:
            await asyncio.sleep(0.002)
        rig.down = {"a"}
        await rig.back()

    class SlowChannel(Recorder):
        async def fire(self, target: str, detail: str) -> None:
            await super().fire(target, detail)
            if target == NETWORK:
                await wait_for_the_end()

    if slow == "channel":
        rig.alerts = SlowChannel()
        rig.engine.outbox.alerter = rig.alerts
    told = 0

    async def on_outcome(_outcome: object) -> None:
        nonlocal told
        told += 1
        if slow == "outcome" and told == 1:
            await wait_for_the_end()

    stop = asyncio.Event()
    task = asyncio.create_task(watch(rig.engine, policy, stop=stop, on_outcome=on_outcome))
    async with asyncio.timeout(3):
        while ("fire", "a") not in [(e, t) for e, t, _ in rig.alerts.got]:
            await asyncio.sleep(0.002)
        stop.set()
        await task
    assert rig.asked.count("a") <= 5
    assert rig.alerts.take().count(("fire", "a")) == 1


@pytest.mark.parametrize("references", [["ref-3", "ref-4"], ["ref-3", "ref-4", "ref-5"]])
async def test_a_reload_while_the_references_are_asked_blames_none_of_the_new_ones(
    references: list[str],
) -> None:
    rig = Rig(_policy())
    go = asyncio.Event()

    async def silent() -> bool:
        await go.wait()
        return False

    network = rig.engine.network
    network._references[0].ask = silent
    network.refresh()
    await asyncio.sleep(0.002)
    tasks = set(network._tasks)
    assert tasks
    await rig.engine.apply_policy(_policy(references=references))
    go.set()
    assert await asyncio.gather(*tasks, return_exceptions=True)
    assert [t.exception() for t in tasks] == [None] * len(tasks)
    assert not rig.notes("does not answer")


async def test_a_reload_keeps_the_cut_unless_the_references_change() -> None:
    rig = Rig(_policy())
    await rig.check()
    rig.cut()
    await rig.check()
    await rig.engine.apply_policy(_policy(["a", "b"]))
    await rig.check()
    assert rig.alerts.take() == [("fire", NETWORK)]
    await rig.engine.apply_policy(_policy(["a", "b"], references=None))
    await rig.check()
    assert sorted(rig.alerts.take()) == [("fire", "a"), ("fire", "b"), ("resolve", NETWORK)]


async def test_a_remediation_is_shown_as_withheld_during_a_cut() -> None:
    rig = Rig(_policy(["a"]))
    await rig.check()
    rig.cut()
    [outcome] = await rig.engine.run_cycle()
    assert outcome.unread
    assert outcome.action is not None
    assert outcome.action.status is ActionStatus.withheld


@pytest.mark.parametrize(
    ("network", "why"),
    [
        ({"references": []}, "at least 2"),
        ({"references": [_probe("ref-1")]}, "at least 2"),
        ({"references": [_probe("ref-1"), _probe("ref-1")]}, "given twice"),
        ({"references": [_probe("ref-1"), _probe("a")]}, "outside of what is watched"),
        ({"references": [_probe("ref-1"), {"type": "nope"}]}, "nope"),
        ({"reference": [_probe("ref-1"), _probe("ref-2")]}, "reference"),
    ],
)
def test_references_that_cannot_be_relied_on_are_refused(
    network: dict[str, object], why: str
) -> None:
    data = {"targets": [{"name": "a", "probe": _probe("a")}], "network": network}
    with pytest.raises(ValidationError, match=why):
        load_policy_str(json.dumps(data))


@pytest.mark.parametrize(
    ("provider", "asked", "expected"),
    [
        ("local", None, False),
        ("local", True, True),
        ("ssh:web-01", None, True),
        ("k8s:/shop", None, True),
        ("ssh:web-01", False, False),
    ],
)
def test_which_targets_need_the_network(provider: str, asked: bool | None, expected: bool) -> None:
    target = {"name": "a", "provider": provider, "probe": _probe("a"), "needs_network": asked}
    [parsed] = load_policy_str(json.dumps({"targets": [target]})).targets
    assert parsed.uses_network is expected
