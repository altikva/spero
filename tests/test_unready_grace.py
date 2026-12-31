# -#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#
# __creation__ = 2026-12-28
# __author__ = "jndjama (Joy Ndjama)"
# __copyright__ = "Copyright 2026 ALTIKVA."
# __licence__ = "Apache-2.0 (https://www.apache.org/licenses/LICENSE-2.0)"
# -#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#
# Description: Tests for the delay before acting on a target that reads as not ready.

"""Tests for the delay before acting on a target that reads as not ready."""

from __future__ import annotations

import json
from collections.abc import Sequence
from pathlib import Path

import pytest
from pydantic import ValidationError
from typer.testing import CliRunner

from _fakes import ScriptedProvider, fixed
from spero import cli
from spero.alerting.base import Alerter
from spero.core.engine import ActionStatus, Engine, TargetOutcome
from spero.core.models import Policy
from spero.core.policy import load_policy_str
from spero.probes import PROBES, build_probe
from spero.probes.base import NOT_READY, UNREAD
from spero.providers.command import CommandResult

READY = CommandResult(0, json.dumps({"status": {"ready": True}}), "")
UNREADY = CommandResult(0, json.dumps({"status": {"ready": False}}), "")
UNREADABLE = CommandResult(1, "", "connection refused")


class Recorder(Alerter):
    def __init__(self) -> None:
        self.fired: list[str] = []
        self.resolved: list[str] = []

    async def fire(self, target: str, detail: str) -> None:
        self.fired.append(detail)

    async def resolve(self, target: str, detail: str) -> None:
        self.resolved.append(detail)


class Rig:
    """An engine on one target, with a hand-driven clock and reading."""

    def __init__(self, text: str) -> None:
        self.now = 1000.0
        self.reading = UNREADY
        self.alerts = Recorder()
        self.provider = ScriptedProvider(self._answer)
        self.engine = Engine(
            load_policy_str(text),
            provider_factory=lambda _spec: self.provider,
            alerter=self.alerts,
            clock=lambda: self.now,
        )

    def _answer(self, command: str | Sequence[str]) -> CommandResult:
        return self.reading if "get" in command else CommandResult(0, "", "")

    async def at(self, seconds: float, reading: CommandResult) -> TargetOutcome:
        self.now = 1000.0 + seconds
        self.reading = reading
        (outcome,) = await self.engine.run_cycle()
        return outcome

    def kinds(self) -> list[str]:
        return [e.kind for e in self.engine.events]


def _policy(grace: float | None = 20, *, max_attempts: int = 0) -> str:
    target: dict[str, object] = {
        "name": "orders",
        "provider": "k8s",
        "probe": {"type": "elpio-service", "params": {"name": "orders"}},
    }
    if grace is not None:
        target["unready_grace_s"] = grace
    if max_attempts:
        restart = {"type": "rollout-restart", "params": {"deployment": "orders"}}
        target["remediations"] = [{**restart, "autonomy": "auto", "max_attempts": max_attempts}]
    return json.dumps({"targets": [target]})  # JSON is valid YAML


async def test_recovery_within_the_delay_is_silent() -> None:
    rig = Rig(_policy(max_attempts=1))
    first = await rig.at(0, UNREADY)
    await rig.at(10, UNREADY)
    await rig.at(15, READY)

    assert not first.healthy and first.action is None and first.failures == 0
    assert rig.alerts.fired == [] and rig.alerts.resolved == []
    assert rig.kinds() == ["probe_fail", "probe_fail"]
    assert not any("restart" in c for c in rig.provider.commands)


async def test_outage_past_the_delay_alerts_once_and_resolves_once() -> None:
    rig = Rig(_policy())
    for t in (0, 19, 20, 50, 500):
        await rig.at(t, UNREADY)
    await rig.at(530, READY)
    await rig.at(560, READY)

    assert len(rig.alerts.fired) == 1
    assert len(rig.alerts.resolved) == 1


async def test_healthy_reading_resets_the_delay() -> None:
    rig = Rig(_policy())
    await rig.at(0, UNREADY)
    await rig.at(15, READY)
    await rig.at(30, UNREADY)
    await rig.at(45, UNREADY)
    assert rig.alerts.fired == []
    await rig.at(50, UNREADY)
    assert len(rig.alerts.fired) == 1


@pytest.mark.parametrize("unreadable", [UNREADABLE, CommandResult(0, "not json", "")])
async def test_read_error_alerts_at_once_before_the_delay(unreadable: CommandResult) -> None:
    rig = Rig(_policy())
    outcome = await rig.at(0, unreadable)

    assert outcome.unread and outcome.failures == 0
    assert len(rig.alerts.fired) == 1


async def test_read_error_during_the_delay_alerts_and_keeps_the_delay() -> None:
    rig = Rig(_policy())
    await rig.at(0, UNREADY)
    failed = await rig.at(10, UNREADABLE)
    assert failed.unread and failed.failures == 0
    assert len(rig.alerts.fired) == 1

    waiting = await rig.at(15, UNREADY)
    assert waiting.failures == 0 and len(rig.alerts.fired) == 1
    elapsed = await rig.at(20, UNREADY)
    assert elapsed.failures == 1  # still measured from the first reading
    assert len(rig.alerts.fired) == 2  # the first one only said "could not be read"


async def test_attempts_are_counted_only_after_the_delay() -> None:
    rig = Rig(_policy(max_attempts=2))
    for t in (0, 5, 10, 15):
        assert (await rig.at(t, UNREADY)).failures == 0

    first = await rig.at(20, UNREADY)
    assert first.action is not None and first.action.status is ActionStatus.waiting
    assert first.failures == 1
    second = await rig.at(25, UNREADY)
    assert second.action is not None and second.action.status is ActionStatus.applied
    assert ["rollout", "restart", "deployment/orders"] in rig.provider.commands


@pytest.mark.parametrize(("grace", "alerts"), [(None, 0), (0, 1)])
async def test_elpio_service_default_and_explicit_zero(grace: int | None, alerts: int) -> None:
    rig = Rig(_policy(grace))
    await rig.at(0, UNREADY)
    await rig.at(19, UNREADY)
    assert len(rig.alerts.fired) == alerts
    await rig.at(20, UNREADY)
    assert len(rig.alerts.fired) == 1


def test_only_elpio_service_has_a_default_delay() -> None:
    defaults = {name: cls.default_unready_grace_s for name, cls in PROBES.items()}
    assert {name: s for name, s in defaults.items() if s} == {"elpio-service": 20}


async def test_another_probe_alerts_at_once_by_default() -> None:
    rig = Rig("""
    targets:
      - name: web
        provider: k8s
        probe: {type: deployment, params: {name: web}}
    """)
    down = {"spec": {"replicas": 1}, "status": {}}
    await rig.at(0, CommandResult(0, json.dumps(down), ""))
    assert len(rig.alerts.fired) == 1


@pytest.mark.parametrize(
    ("probe", "body"),
    [
        ("{type: elpio-function, params: {name: x}}", {"status": {}}),
        ("{type: elpio-task, params: {name: x}}", {"status": {}}),
        ("{type: knative-service, params: {name: x}}", {"status": {}}),
        ("{type: keda-scaledobject, params: {name: x}}", {"status": {}}),
        ("{type: pod, params: {selector: app=x}}", {"items": []}),
        ("{type: deployment, params: {name: x}}", {"spec": {"replicas": 1}}),
        ("{type: pvc, params: {name: x}}", {"status": {"phase": "Pending"}}),
        (
            "{type: restart-count, params: {selector: app=x}}",
            {"items": [{"status": {"containerStatuses": [{"restartCount": 9}]}}]},
        ),
    ],
)
async def test_supported_probes_tell_not_ready_from_unreadable(
    probe: str, body: dict[str, object]
) -> None:
    policy = load_policy_str(
        f"targets:\n  - name: x\n    provider: k8s\n    probe: {probe}\n    unready_grace_s: 5\n"
    )
    built = build_probe(policy.targets[0].probe)

    read = await built.check(ScriptedProvider(fixed(0, json.dumps(body))))
    assert (read.healthy, read.state) == (False, NOT_READY)
    failed = await built.check(ScriptedProvider(fixed(1, "", "boom")))
    assert (failed.healthy, failed.state, failed.remediable) == (False, UNREAD, False)


@pytest.mark.parametrize("grace", [-1, float("inf")])
def test_negative_or_endless_delay_is_refused(grace: float) -> None:
    target = {"name": "o", "probe": {"type": "elpio-service", "params": {"name": "o"}}}
    with pytest.raises(ValidationError, match="unready_grace_s"):
        Policy.model_validate({"targets": [{**target, "unready_grace_s": grace}]})


@pytest.mark.parametrize(
    "probe",
    [
        {"type": "systemd", "params": {"unit": "nginx"}},
        {"type": "resource-usage", "params": {"selector": "app=x"}},
    ],
)
def test_delay_on_an_unsupported_probe_is_refused(probe: dict[str, object]) -> None:
    target = {"name": "t", "probe": probe}
    with pytest.raises(ValidationError, match="does not support"):
        Policy.model_validate({"targets": [{**target, "unready_grace_s": 5}]})
    Policy.model_validate({"targets": [{**target, "unready_grace_s": 0}]})


async def test_requested_stop_clears_the_delay() -> None:
    rig = Rig(_policy())
    await rig.at(0, UNREADY)
    await rig.engine.stop_target("orders")
    await rig.engine.start_target("orders")
    await rig.at(30, UNREADY)

    assert rig.alerts.fired == []


@pytest.mark.parametrize("removed", [True, False])
async def test_removed_or_changed_target_clears_the_delay(removed: bool) -> None:
    rig = Rig(_policy())
    await rig.at(0, UNREADY)
    original = load_policy_str(_policy())
    await rig.engine.apply_policy(Policy() if removed else load_policy_str(_policy(25)))
    if removed:
        await rig.engine.apply_policy(original)
    await rig.at(30, UNREADY)

    assert rig.alerts.fired == []


def test_cli_run_ignores_the_delay(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    async def kubectl(*_args: object, **_kw: object) -> CommandResult:
        return UNREADY

    alerts = Recorder()
    monkeypatch.setattr("spero.providers.kubernetes.run_local_async", kubectl)
    monkeypatch.setattr(cli, "make_alerter", lambda _settings: alerts)
    policy = tmp_path / "policy.yaml"
    policy.write_text(_policy())

    result = CliRunner().invoke(cli.app, ["run", "--policy", str(policy), "--no-store"])

    assert result.exit_code == 0, result.output
    assert len(alerts.fired) == 1
