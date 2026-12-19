# -#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#
# __creation__ = 2026-06-03
# __author__ = "jndjama (Joy Ndjama)"
# __copyright__ = "Copyright 2026 ALTIKVA."
# __licence__ = "Apache-2.0 (https://www.apache.org/licenses/LICENSE-2.0)"
# -#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#
# Description: Tests for the supervision engine: counting, escalation, autonomy gating, freeze.

"""Tests for the supervision engine: counting, escalation, autonomy gating, freeze."""

from __future__ import annotations

from _fakes import ScriptedProvider, systemd_handler
from spero.alerting.base import Alerter
from spero.core.engine import ActionStatus, Engine
from spero.core.models import RemediationSpec, TargetPolicy
from spero.core.policy import load_policy_str
from spero.providers.command import CommandResult


def _policy(autonomy: str = "auto", max_attempts: int = 1, frozen: bool = False) -> str:
    return f"""
    frozen: {str(frozen).lower()}
    targets:
      - name: web
        provider: local
        probe: {{type: systemd, params: {{unit: nginx.service}}}}
        remediations:
          - type: restart
            params: {{unit: nginx.service}}
            autonomy: {autonomy}
            max_attempts: {max_attempts}
    """


def _engine(policy_yaml: str, provider: ScriptedProvider, **kw: object) -> Engine:
    return Engine(load_policy_str(policy_yaml), provider_factory=lambda _spec: provider, **kw)


async def test_healthy_target_no_action() -> None:
    provider = ScriptedProvider(systemd_handler(active=True))
    engine = _engine(_policy(), provider)
    (outcome,) = await engine.run_cycle()
    assert outcome.healthy
    assert outcome.failures == 0
    assert outcome.action is None


async def test_waiting_below_threshold() -> None:
    provider = ScriptedProvider(systemd_handler(active=False))
    engine = _engine(_policy(max_attempts=2), provider)
    (outcome,) = await engine.run_cycle()
    assert not outcome.healthy
    assert outcome.failures == 1
    assert outcome.action is not None
    assert outcome.action.status is ActionStatus.waiting
    # no restart was attempted
    assert all("restart" not in c for c in provider.commands)


async def test_auto_remediation_applies() -> None:
    provider = ScriptedProvider(systemd_handler(active=False, restart_ok=True))
    engine = _engine(_policy(autonomy="auto", max_attempts=1), provider)
    (outcome,) = await engine.run_cycle()
    assert outcome.action is not None
    assert outcome.action.status is ActionStatus.applied
    assert ["systemctl", "restart", "nginx.service"] in provider.commands
    # The audit trail attributes an auto action to the policy.
    rem = [e for e in engine.events if e.kind == "remediation"]
    assert rem and "[auto (policy)]" in rem[-1].detail


async def test_applied_action_attributes_the_approver() -> None:
    provider = ScriptedProvider(systemd_handler(active=False, restart_ok=True))

    async def approve(_t: object, _s: object) -> bool:
        return True

    engine = _engine(
        _policy(autonomy="gated", max_attempts=1), provider, approver=approve, approver_name="ops"
    )
    await engine.run_cycle()
    rem = [e for e in engine.events if e.kind == "remediation"]
    assert rem and "approved by ops" in rem[-1].detail


async def test_gated_waits_for_approval_by_default() -> None:
    provider = ScriptedProvider(systemd_handler(active=False))
    engine = _engine(_policy(autonomy="gated", max_attempts=1), provider)
    (outcome,) = await engine.run_cycle()
    assert outcome.action is not None
    assert outcome.action.status is ActionStatus.awaiting_approval
    assert all("restart" not in c for c in provider.commands)


async def test_gated_runs_when_approved() -> None:
    provider = ScriptedProvider(systemd_handler(active=False))

    async def approve(_t: TargetPolicy, _s: RemediationSpec) -> bool:
        return True

    engine = _engine(_policy(autonomy="gated", max_attempts=1), provider, approver=approve)
    (outcome,) = await engine.run_cycle()
    assert outcome.action is not None
    assert outcome.action.status is ActionStatus.applied


async def test_suggest_never_acts() -> None:
    provider = ScriptedProvider(systemd_handler(active=False))
    engine = _engine(_policy(autonomy="suggest", max_attempts=1), provider)
    (outcome,) = await engine.run_cycle()
    assert outcome.action is not None
    assert outcome.action.status is ActionStatus.suggested
    assert all("restart" not in c for c in provider.commands)


async def test_freeze_blocks_action() -> None:
    provider = ScriptedProvider(systemd_handler(active=False))
    engine = _engine(_policy(autonomy="auto", max_attempts=1, frozen=True), provider)
    (outcome,) = await engine.run_cycle()
    assert outcome.action is not None
    assert outcome.action.status is ActionStatus.frozen
    assert all("restart" not in c for c in provider.commands)


async def test_failure_count_accumulates_across_cycles() -> None:
    provider = ScriptedProvider(systemd_handler(active=False))
    engine = _engine(_policy(autonomy="auto", max_attempts=3), provider)
    await engine.run_cycle()
    await engine.run_cycle()
    (outcome,) = await engine.run_cycle()
    assert outcome.failures == 3
    # threshold reached on the third cycle
    assert outcome.action is not None
    assert outcome.action.status is ActionStatus.applied


async def test_counter_resets_after_apply_no_runaway() -> None:
    # With max_attempts=2 and a persistently-down target, the engine applies on the
    # threshold cycle, then must WAIT again next cycle (counter reset), not re-fire.
    provider = ScriptedProvider(systemd_handler(active=False, restart_ok=True))
    engine = _engine(_policy(autonomy="auto", max_attempts=2), provider)
    o1 = (await engine.run_cycle())[0]
    o2 = (await engine.run_cycle())[0]
    o3 = (await engine.run_cycle())[0]
    assert o1.action and o1.action.status is ActionStatus.waiting
    assert o2.action and o2.action.status is ActionStatus.applied
    assert o3.action and o3.action.status is ActionStatus.waiting  # reset, not re-fired


async def test_escalation_picks_last_eligible_in_order() -> None:
    policy = """
    targets:
      - name: web
        provider: local
        probe: {type: systemd, params: {unit: nginx.service}}
        remediations:
          - {type: restart, params: {unit: nginx.service}, autonomy: suggest, max_attempts: 1}
          - {type: kill, params: {name: nginx}, autonomy: suggest, max_attempts: 1}
    """
    provider = ScriptedProvider(systemd_handler(active=False))
    engine = _engine(policy, provider)
    (outcome,) = await engine.run_cycle()
    # both eligible at n=1; the more-escalated (last) one is selected
    assert outcome.action is not None
    assert outcome.action.remediation == "kill"


async def test_one_raising_target_does_not_break_others() -> None:
    from _fakes import ScriptedProvider as SP

    def boom(_cmd: object) -> None:
        raise RuntimeError("provider exploded")

    good = ScriptedProvider(systemd_handler(active=True))
    bad = SP(boom)  # its .run raises

    def factory(spec: str):  # type: ignore[no-untyped-def]
        return bad if spec.startswith("ssh") else good

    policy = """
    targets:
      - {name: ok, provider: local, probe: {type: systemd, params: {unit: a.service}}}
      - {name: broken, provider: ssh:web-01, probe: {type: systemd, params: {unit: b.service}}}
    """
    engine = Engine(load_policy_str(policy), provider_factory=factory)
    outcomes = {o.target: o for o in await engine.run_cycle()}
    assert outcomes["ok"].healthy
    assert not outcomes["broken"].healthy
    assert outcomes["broken"].detail.startswith("error")


class SpyAlerter(Alerter):
    def __init__(self) -> None:
        self.fired: list[str] = []
        self.resolved: list[str] = []

    async def fire(self, target: str, detail: str) -> None:
        self.fired.append(target)

    async def resolve(self, target: str, detail: str) -> None:
        self.resolved.append(target)


async def test_alert_fires_then_resolves() -> None:
    alerter = SpyAlerter()
    # unhealthy on cycle 1, healthy on cycle 2
    states = iter([False, True])
    provider = ScriptedProvider(lambda cmd: systemd_handler(active=next(states))(cmd))
    engine = _engine(_policy(autonomy="suggest"), provider, alerter=alerter)
    await engine.run_cycle()
    await engine.run_cycle()
    assert alerter.fired == ["web"]
    assert alerter.resolved == ["web"]


def _port_policy(remediation: str = "respawn", autonomy: str = "auto") -> str:
    params = "{start: /usr/sbin/nginx}" if remediation == "respawn" else "{name: nginx}"
    return f"""
    targets:
      - name: web
        provider: local
        probe: {{type: port, params: {{port: 8080, expect: nginx}}}}
        remediations:
          - type: {remediation}
            params: {params}
            autonomy: {autonomy}
            max_attempts: 1
    """


def _port_holder(holder: str | None) -> ScriptedProvider:
    """Port 8080 is free (None) or held by ``holder``, seen through ss and ps."""

    def handler(command: object) -> CommandResult:
        argv = list(command)  # type: ignore[call-overload]
        if argv[:2] == ["ss", "-ltnH"]:
            out = "LISTEN 0 511 0.0.0.0:8080 0.0.0.0:*\n" if holder else ""
            return CommandResult(0, out, "")
        if argv[:2] == ["ss", "-ltnpH"]:
            return CommandResult(
                0, f'LISTEN 0 511 0.0.0.0:8080 0.0.0.0:* users:(("{holder}",pid=77,fd=6))\n', ""
            )
        if argv[0] == "ps":
            return CommandResult(0, f"77 /usr/bin/{holder} --port 8080 --token=s3cr3t\n", "")
        return CommandResult(0, "", "")  # a remediation

    return ScriptedProvider(handler)


async def test_port_held_by_another_process_is_never_remediated() -> None:
    alerter = SpyAlerter()
    provider = _port_holder("python3")
    engine = _engine(_port_policy(), provider, alerter=alerter)
    o1, o2 = (await engine.run_cycle())[0], (await engine.run_cycle())[0]
    for o in (o1, o2):
        assert not o.healthy
        assert o.failures == 0
        assert o.action is not None and o.action.status is ActionStatus.withheld
    assert all(c[0] in ("ss", "ps") for c in provider.commands)  # nothing started
    conflicts = [e for e in engine.events if e.kind == "conflict"]
    assert len(conflicts) == 2
    assert "held by another process (pid 77, 'python3')" in conflicts[0].detail
    assert not [e for e in engine.events if e.kind in ("probe_fail", "remediation")]
    assert not [e for e in engine.events if "s3cr3t" in e.detail]
    assert alerter.fired == ["web"]  # one alert, not one per cycle


async def test_kill_is_withheld_too() -> None:
    provider = _port_holder("python3")
    engine = _engine(_port_policy("kill", autonomy="gated"), provider, approver=_approve_all)
    (o,) = await engine.run_cycle()
    assert o.action is not None and o.action.status is ActionStatus.withheld
    assert not [c for c in provider.commands if c[0] == "pkill"]


async def _approve_all(_t: object, _s: object) -> bool:
    return True


async def test_port_states_are_distinct_in_events() -> None:
    alerter = SpyAlerter()
    holders = iter([None, "python3", "nginx"])
    current: list[ScriptedProvider] = []

    def factory(_spec: str) -> ScriptedProvider:
        current.append(_port_holder(next(holders)))
        return current[-1]

    policy = load_policy_str(_port_policy(autonomy="suggest"))
    engine = Engine(policy, provider_factory=factory, alerter=alerter)
    free, other, mine = [(await engine.run_cycle())[0] for _ in range(3)]

    assert (free.healthy, free.action and free.action.status) == (False, ActionStatus.suggested)
    assert other.action is not None and other.action.status is ActionStatus.withheld
    assert mine.healthy
    kinds = [(e.kind, e.detail) for e in engine.events if e.kind != "remediation"]
    assert kinds[0] == ("probe_fail", "[1] nothing listening on port 8080")
    assert kinds[1][0] == "conflict" and "held by another process" in kinds[1][1]
    assert kinds[2][0] == "info" and "held by the expected process (pid 77" in kinds[2][1]
    # The free port alerted, and the port taken by another process alerted again.
    assert alerter.fired == ["web", "web"]
    assert alerter.resolved == ["web"]


async def test_stopped_target_whose_port_is_held_records_no_conflict() -> None:
    from spero.core.stop import MemoryStopStore, StopState

    store = MemoryStopStore()
    alerter = SpyAlerter()
    inner = _port_holder("python3")

    def handler(command: object) -> CommandResult:
        # The operator stops the target while the probe is in flight.
        store.stop("web", StopState(stopped_at=1.0))
        return inner._handler(command)  # type: ignore[arg-type]

    provider = ScriptedProvider(handler)
    engine = _engine(_port_policy(), provider, alerter=alerter, stop_store=store)
    for _ in range(2):  # in flight once, then stopped before any probe
        (o,) = await engine.run_cycle()
        assert o.stopped and o.healthy and o.action is None
    assert not [e for e in engine.events if e.kind in ("conflict", "probe_fail", "remediation")]
    assert alerter.fired == []
