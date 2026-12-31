# -#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#
# __creation__ = 2026-12-31
# __author__ = "jndjama (Joy Ndjama)"
# __copyright__ = "Copyright 2026 ALTIKVA."
# __licence__ = "Apache-2.0 (https://www.apache.org/licenses/LICENSE-2.0)"
# -#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#
# Description: A check that could not be made: told once, no failure, no remediation.

"""A check that could not be made: told once, no failure, no remediation."""

from __future__ import annotations

import json
from collections.abc import Sequence
from pathlib import Path

import pytest
from typer.testing import CliRunner

from _fakes import ScriptedProvider, fixed
from spero import cli
from spero.alerting.base import Alerter
from spero.api.supervisor import Supervisor
from spero.core.engine import MAX_UNREAD_REASONS, ActionStatus, Engine, TargetOutcome
from spero.core.models import Policy, ProbeSpec
from spero.core.policy import load_policy_str
from spero.probes import build_probe
from spero.providers.command import CommandResult

OK = CommandResult(0, "ok", "")
DOWN = CommandResult(1, "status: failed", "")
REFUSED = CommandResult(3, "could not read: token refused", "")


class Recorder(Alerter):
    def __init__(self) -> None:
        self.sent: list[tuple[str, str]] = []

    async def fire(self, target: str, detail: str) -> None:
        self.sent.append(("fire", detail))

    async def unread(self, target: str, detail: str) -> None:
        self.sent.append(("unread", detail))

    async def resolve(self, target: str, detail: str) -> None:
        self.sent.append(("resolve", detail))

    def names(self) -> list[str]:
        return [event for event, _ in self.sent]


def _policy(*, unread_exit_code: int | None = 3, remediated: bool = True) -> Policy:
    params: dict[str, object] = {"command": ["check"]}
    if unread_exit_code is not None:
        params["unread_exit_code"] = unread_exit_code
    target: dict[str, object] = {"name": "web", "probe": {"type": "command", "params": params}}
    if remediated:
        restart = {"type": "restart", "params": {"unit": "web"}, "autonomy": "auto"}
        target["remediations"] = [{**restart, "max_attempts": 2}]
    return load_policy_str(json.dumps({"targets": [target]}))


class Rig:
    """An engine on one target checked every five minutes."""

    def __init__(self, policy: Policy) -> None:
        self.now = 0.0
        self.reading = OK
        self.alerts = Recorder()
        self.provider = ScriptedProvider(self._answer)
        self.engine = Engine(
            policy,
            provider_factory=lambda _spec: self.provider,
            alerter=self.alerts,
            clock=lambda: self.now,
        )

    def _answer(self, command: str | Sequence[str]) -> CommandResult:
        return self.reading if command == ["check"] else CommandResult(0, "", "")

    async def read(self, *readings: CommandResult) -> TargetOutcome:
        for self.reading in readings:
            (outcome,) = await self.engine.run_cycle()
            self.now += 300
        return outcome

    def remediated(self) -> bool:
        return any(c != ["check"] for c in self.provider.commands)

    def events(self) -> list[tuple[str, str]]:
        return [(e.kind, e.detail) for e in self.engine.events]


async def test_refused_reads_are_told_once_and_remediate_nothing() -> None:
    rig = Rig(_policy())
    outcome = await rig.read(*[REFUSED] * 39)

    assert outcome.unread and outcome.repeated and outcome.failures == 0
    assert outcome.action is not None and outcome.action.status is ActionStatus.withheld
    await rig.read(OK)

    assert rig.alerts.names() == ["unread", "resolve"]
    assert not rig.remediated()
    assert rig.events() == [
        ("unread", "could not be read: could not read: token refused"),
        ("info", "read again, after 3 h without an answer"),
    ]


async def test_an_open_alert_survives_a_refused_read() -> None:
    rig = Rig(_policy(remediated=False))
    await rig.read(DOWN, REFUSED, DOWN)
    assert rig.alerts.names() == ["fire"]
    assert rig.engine.failures("web") == 2  # the refused read neither counts nor clears

    await rig.read(OK)
    assert rig.alerts.names() == ["fire", "resolve"]
    assert rig.events()[-1] == ("info", "recovered: ok")


async def test_a_failure_after_a_refused_read_is_alerted_on() -> None:
    rig = Rig(_policy())
    await rig.read(REFUSED, REFUSED, DOWN)
    assert rig.alerts.names() == ["unread", "fire"]
    assert not rig.remediated()  # one failure, not three

    await rig.read(DOWN)
    assert rig.alerts.names() == ["unread", "fire"]
    assert rig.remediated()


async def test_only_a_new_reason_is_told_again() -> None:
    rig = Rig(_policy())
    await rig.read(*[CommandResult(3, f"refused on port {port}", "") for port in range(50)])
    assert len(rig.events()) == 1

    await rig.read(REFUSED, *[CommandResult(3, "refused on port 7", "")], REFUSED)
    assert [kind for kind, _ in rig.events()] == ["unread", "unread"]
    assert rig.alerts.names() == ["unread"]

    await rig.read(*[CommandResult(3, "x" * n, "") for n in range(1, 50)])
    assert len(rig.events()) == MAX_UNREAD_REASONS


async def test_a_stop_ends_an_unread_state() -> None:
    rig = Rig(_policy())
    await rig.read(REFUSED)
    await rig.engine.stop_target("web")
    assert rig.alerts.names() == ["unread", "resolve"]
    await rig.engine.start_target("web")
    await rig.read(REFUSED)
    assert rig.alerts.names() == ["unread", "resolve", "unread"]


async def test_a_command_without_the_setting_fails_as_before() -> None:
    rig = Rig(_policy(unread_exit_code=None))
    outcome = await rig.read(REFUSED, REFUSED)
    assert not outcome.unread and outcome.failures == 2
    assert rig.alerts.names() == ["fire"]
    assert rig.remediated()


@pytest.mark.parametrize("code", [0, 256, -1, True, "3"])
def test_an_exit_code_that_cannot_be_used_is_refused(code: object) -> None:
    with pytest.raises(ValueError, match="unread_exit_code"):
        build_probe(ProbeSpec(type="command", params={"command": "x", "unread_exit_code": code}))


@pytest.mark.parametrize(
    ("type_", "params", "answer"),
    [
        ("systemd", {"unit": "web"}, CommandResult(1, "", "Failed to connect to bus")),
        ("port", {"port": 80}, CommandResult(1, "", "Permission denied")),
        ("port", {"port": 80}, CommandResult(127, "", "not found")),
        ("disk", {"path": "/data"}, CommandResult(1, "", "Permission denied")),
        ("disk", {"path": "/data"}, CommandResult(0, "garbage", "")),
        ("http", {"url": "http://web"}, CommandResult(127, "", "ConnectionLost")),
        ("postgres", {}, CommandResult(127, "", "not found")),
        ("postgres", {}, CommandResult(3, "", "no attempt")),
        ("kafka", {"bootstrap": "b:9092"}, CommandResult(127, "", "not found")),
        ("pod", {"selector": "app=x"}, CommandResult(1, "", "Unauthorized")),
        ("resource-usage", {"selector": "app=x"}, CommandResult(1, "", "Unauthorized")),
    ],
)
async def test_probes_that_could_not_read(
    type_: str, params: dict[str, object], answer: CommandResult
) -> None:
    probe = build_probe(ProbeSpec(type=type_, params=params))
    result = await probe.check(ScriptedProvider(lambda _command: answer))
    assert result.is_unread and not result.healthy and not result.remediable


@pytest.mark.parametrize(
    ("type_", "params", "answer"),
    [
        ("systemd", {"unit": "web"}, CommandResult(3, "inactive", "")),
        ("http", {"url": "http://web"}, CommandResult(7, "000", "")),
        ("postgres", {}, CommandResult(2, "no response", "")),
        ("kafka", {"bootstrap": "b:9092"}, CommandResult(124, "", "timed out")),
        (
            "deployment",
            {"name": "web"},
            CommandResult(1, "", 'Error from server (NotFound): deployments "web" not found'),
        ),
    ],
)
async def test_an_answer_that_is_a_failure_stays_one(
    type_: str, params: dict[str, object], answer: CommandResult
) -> None:
    probe = build_probe(ProbeSpec(type=type_, params=params))
    result = await probe.check(ScriptedProvider(lambda _command: answer))
    assert not result.healthy and not result.is_unread and result.remediable


async def test_a_channel_that_knows_only_fire_is_still_told() -> None:
    fired: list[str] = []

    class Old(Alerter):
        async def fire(self, target: str, detail: str) -> None:
            fired.append(detail)

        async def resolve(self, target: str, detail: str) -> None: ...

    await Old().unread("web", "token refused")
    assert fired == ["could not be read: token refused"]


def test_watch_prints_it_once(capsys: pytest.CaptureFixture[str]) -> None:
    detail = "[token] refused"
    cli._log_outcome(TargetOutcome("web", False, detail, unread=True))
    assert "web could not be read: [token] refused" in capsys.readouterr().out
    cli._log_outcome(TargetOutcome("web", False, detail, unread=True, repeated=True))
    assert capsys.readouterr().out == ""


def test_heal_does_not_act_on_it(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    provider = ScriptedProvider(fixed(3, "token refused"))
    monkeypatch.setattr(cli, "make_provider", lambda _spec: provider)
    policy = tmp_path / "policy.yaml"
    policy.write_text(_policy().model_dump_json())

    result = CliRunner().invoke(cli.app, ["heal", "web", "--yes", "--policy", str(policy)])

    assert result.exit_code == 1
    assert "could not be read" in result.output
    assert provider.commands == [["check"]]


def test_the_api_says_neither_healthy_nor_unhealthy() -> None:
    sup = Supervisor(_policy())
    sup.latest["web"] = TargetOutcome("web", False, "token refused", unread=True)

    target = json.loads(json.dumps(sup.status()))["targets"][0]
    assert (target["healthy"], target["unread"]) == (None, True)
    assert 'spero_target_healthy{target="web"}' not in sup.metrics()
    assert 'spero_target_unread{target="web"} 1' in sup.metrics()
