# -#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#
# __creation__ = 2026-12-05
# __author__ = "jndjama (Joy Ndjama)"
# __copyright__ = "Copyright 2026 ALTIKVA."
# __licence__ = "Apache-2.0 (https://www.apache.org/licenses/LICENSE-2.0)"
# -#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#
# Description: Tests for requested stops: no probe, remediation or alert until started.

"""Tests for requested stops: no probe, remediation or alert until started."""

from __future__ import annotations

import asyncio
from collections.abc import Sequence
from functools import partial
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from typer.testing import CliRunner

from _fakes import ScriptedProvider, systemd_handler
from spero.alerting.base import Alerter
from spero.api.app import create_app
from spero.api.supervisor import Supervisor
from spero.core.breaker import BreakerState
from spero.core.engine import Engine
from spero.core.policy import load_policy_str
from spero.core.stop import MemoryStopStore, StopState, StopStore
from spero.providers.command import CommandResult
from spero.store import init_db, make_engine
from spero.store.breaker import SQLBreakerStore
from spero.store.stop import SQLStopStore

POLICY = """
targets:
  - name: web
    probe: {type: systemd, params: {unit: nginx.service}}
    remediations:
      - {type: restart, params: {unit: nginx.service}, autonomy: auto, max_attempts: 1}
"""


class RecordingAlerter(Alerter):
    def __init__(self) -> None:
        self.fired: list[str] = []
        self.resolved: list[str] = []

    async def fire(self, target: str, detail: str) -> None:
        self.fired.append(detail)

    async def resolve(self, target: str, detail: str) -> None:
        self.resolved.append(detail)


def _engine(store: StopStore, provider: ScriptedProvider, alerter: Alerter | None = None) -> Engine:
    return Engine(
        load_policy_str(POLICY),
        provider_factory=lambda _spec: provider,
        stop_store=store,
        alerter=alerter,
    )


def _restarts(provider: ScriptedProvider) -> int:
    return sum(1 for c in provider.commands if "restart" in list(c))


async def test_stopped_target_is_not_probed_remediated_or_alerted() -> None:
    provider = ScriptedProvider(systemd_handler(active=False))
    alerter = RecordingAlerter()
    engine = _engine(MemoryStopStore(), provider, alerter)
    assert await engine.stop_target("web", "maintenance") is True

    for _ in range(3):
        (o,) = await engine.run_cycle()
        assert o.stopped and o.healthy and o.action is None
        assert o.detail == "stopped on request: maintenance"
    assert provider.commands == []  # never probed
    assert alerter.fired == []
    assert [e.kind for e in engine.events] == ["stop"]  # recorded once


async def test_start_resumes_supervision() -> None:
    provider = ScriptedProvider(systemd_handler(active=False))
    alerter = RecordingAlerter()
    engine = _engine(MemoryStopStore(), provider, alerter)
    await engine.stop_target("web")
    await engine.run_cycle()

    assert await engine.start_target("web") is True
    assert await engine.start_target("web") is False
    (o,) = await engine.run_cycle()
    assert not o.stopped and not o.healthy
    assert o.action is not None and o.action.status.value == "applied"
    assert _restarts(provider) == 1
    assert len(alerter.fired) == 1
    assert "started: supervision resumed" in [e.detail for e in engine.events]


async def test_stop_resolves_an_open_alert_and_clears_the_counter() -> None:
    provider = ScriptedProvider(systemd_handler(active=False, restart_ok=False))
    alerter = RecordingAlerter()
    engine = _engine(MemoryStopStore(), provider, alerter)
    await engine.run_cycle()
    await engine.run_cycle()
    assert engine.failures("web") == 2 and len(alerter.fired) == 1

    await engine.stop_target("web")
    assert engine.failures("web") == 0
    assert alerter.resolved == ["stopped on request"]


async def test_stop_while_the_probe_runs_is_not_taken_for_a_crash() -> None:
    store = MemoryStopStore()

    def handler(command: str | Sequence[str]) -> CommandResult:
        # The operator stops the target and kills it while the probe is in flight.
        store.stop("web", StopState(stopped_at=1.0))
        return systemd_handler(active=False)(command)

    provider = ScriptedProvider(handler)
    alerter = RecordingAlerter()
    (o,) = await _engine(store, provider, alerter).run_cycle()
    assert o.stopped and o.action is None
    assert _restarts(provider) == 0
    assert alerter.fired == []


async def test_stop_set_by_another_process_survives_a_daemon_restart(tmp_path: Path) -> None:
    db = make_engine(f"sqlite:///{tmp_path / 'spero.db'}")
    init_db(db)
    # `spero stop web` writes the store directly; the daemon reads it at each check.
    assert SQLStopStore(db).stop("web", StopState(stopped_at=1.0, reason="deploy")) is True
    assert SQLStopStore(db).stop("web", StopState(stopped_at=2.0)) is False

    provider = ScriptedProvider(systemd_handler(active=False))
    (o,) = await _engine(SQLStopStore(db), provider).run_cycle()
    assert o.stopped

    restarted = _engine(SQLStopStore(db), provider)
    (o,) = await restarted.run_cycle()
    assert o.stopped and o.detail == "stopped on request: deploy"
    assert provider.commands == []

    assert SQLStopStore(db).start("web") is True
    assert SQLStopStore(db).start("web") is False
    (o,) = await restarted.run_cycle()
    assert not o.stopped and _restarts(provider) == 1


def test_sql_store_lists_stopped_targets(tmp_path: Path) -> None:
    db = make_engine(f"sqlite:///{tmp_path / 'spero.db'}")
    init_db(db)
    store = SQLStopStore(db)
    store.stop("a", StopState(stopped_at=1_000.0, reason="r"))
    assert store.all() == {"a": StopState(stopped_at=1_000.0, reason="r")}
    assert store.get("b") is None


def test_api_stop_and_start() -> None:
    sup = Supervisor(load_policy_str(POLICY), stop_store=MemoryStopStore())
    # No `with`: the background watch loop does not start.
    api = TestClient(create_app(supervisor=sup))

    r = api.post("/targets/web/stop", params={"reason": "maintenance"})
    assert r.status_code == 200
    assert r.json() == {"target": "web", "stopped": True, "changed": True}
    assert api.post("/targets/web/stop").json()["changed"] is False
    (t,) = api.get("/status").json()["targets"]
    assert t["stopped"] is True and t["detail"] == "stopped on request: maintenance"
    assert 'spero_target_stopped{target="web"} 1' in api.get("/metrics").text

    r = api.post("/targets/web/start")
    assert r.json() == {"target": "web", "stopped": False, "changed": True}
    (t,) = api.get("/status").json()["targets"]
    assert t["stopped"] is False

    assert api.post("/targets/missing/stop").status_code == 404
    assert api.post("/targets/missing/start").status_code == 404


def test_api_stop_503_without_supervisor() -> None:
    assert TestClient(create_app()).post("/targets/web/stop").status_code == 503


@pytest.fixture
def cli_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[str, SQLStopStore]:
    from spero.config import settings

    url = f"sqlite:///{tmp_path / 'spero.db'}"
    monkeypatch.setattr(settings, "database_url", url)
    policy = tmp_path / "policy.yaml"
    policy.write_text(POLICY)
    db = make_engine(url)
    init_db(db)
    return str(policy), SQLStopStore(db)


def test_stop_and_start_commands(cli_env: tuple[str, SQLStopStore]) -> None:
    from spero.cli import app

    policy, store = cli_env
    runner = CliRunner()
    result = runner.invoke(app, ["stop", "web", "--reason", "upgrade", "--policy", policy])
    assert result.exit_code == 0, result.output
    stopped = store.get("web")
    assert stopped is not None and stopped.reason == "upgrade"

    result = runner.invoke(app, ["status", "--policy", policy])
    assert result.exit_code == 0, result.output
    assert "stopped" in result.output

    result = runner.invoke(app, ["start", "web", "--policy", policy])
    assert result.exit_code == 0, result.output
    assert store.get("web") is None


async def test_top_dashboard_reads_the_stop_store(
    cli_env: tuple[str, SQLStopStore], monkeypatch: pytest.MonkeyPatch
) -> None:
    from rich.console import Console

    from spero import dashboard

    _, store = cli_env
    store.stop("web", StopState(stopped_at=1.0))
    provider = ScriptedProvider(systemd_handler(active=False))
    monkeypatch.setattr(
        dashboard, "Engine", partial(Engine, provider_factory=lambda _spec: provider)
    )
    frames: list[str] = []
    render = dashboard._render_top

    def capture(*args: object) -> object:
        group = render(*args)  # type: ignore[arg-type]
        console = Console(width=200)
        with console.capture() as cap:
            console.print(group)
        frames.append(cap.get())
        return group

    probes: list[int] = []

    async def next_refresh(events: list[asyncio.Event], timeout: float | None) -> None:
        probes.append(len(provider.commands))
        if len(probes) == 1:
            store.start("web")  # `spero start` while the dashboard runs
        else:
            events[0].set()  # the dashboard's stop event: leave the loop

    monkeypatch.setattr(dashboard, "_render_top", capture)
    monkeypatch.setattr(dashboard, "_wait_first", next_refresh)
    await dashboard.run_top(load_policy_str(POLICY), interval=999, store=False)

    _, stopped, started = frames  # the first frame is painted before any check
    assert "stopped on request" in stopped and "DOWN" not in stopped
    assert "DOWN" in started
    assert probes[0] == 0 and probes[1] > 0


async def test_top_keeps_a_tripped_breaker_until_reset(
    cli_env: tuple[str, SQLStopStore], monkeypatch: pytest.MonkeyPatch
) -> None:
    from rich.console import Console

    from spero import dashboard

    _, store = cli_env
    breakers = SQLBreakerStore(store.engine)
    breakers.save("web", BreakerState(tripped_at=1.0, detail="tripped earlier"))
    provider = ScriptedProvider(systemd_handler(active=False))
    monkeypatch.setattr(
        dashboard, "Engine", partial(Engine, provider_factory=lambda _spec: provider)
    )
    frames: list[str] = []
    render = dashboard._render_top

    def capture(*args: object) -> object:
        group = render(*args)  # type: ignore[arg-type]
        console = Console(width=200)
        with console.capture() as cap:
            console.print(group)
        frames.append(cap.get())
        return group

    restarts: list[int] = []

    async def next_refresh(events: list[asyncio.Event], timeout: float | None) -> None:
        restarts.append(sum("restart" in c for c in provider.commands))
        if len(restarts) == 1:
            breakers.reset("web")  # `spero reset` while the dashboard runs
        else:
            events[0].set()  # the dashboard's stop event: leave the loop

    monkeypatch.setattr(dashboard, "_render_top", capture)
    monkeypatch.setattr(dashboard, "_wait_first", next_refresh)
    breaker_policy = POLICY.replace(
        "    remediations:", "    breaker: {max_restarts: 3, window_s: 60}\n    remediations:"
    )
    await dashboard.run_top(load_policy_str(breaker_policy), interval=999, store=False)

    _, tripped, reset = frames  # the first frame is painted before any check
    assert "restart:tripped" in tripped
    assert "restart:applied" in reset
    assert restarts == [0, 1]


def test_top_remote_renders_a_stopped_target() -> None:
    from rich.console import Console

    from spero.dashboard import _render_remote

    status = {"targets": [{"target": "web", "healthy": True, "stopped": True}]}
    console = Console(width=200)
    with console.capture() as cap:
        console.print(_render_remote(status, []))
    out = cap.get()
    assert "stopped" in out and "healthy" not in out


def test_stop_command_rejects_an_unknown_target(cli_env: tuple[str, SQLStopStore]) -> None:
    from spero.cli import app

    policy, store = cli_env
    result = CliRunner().invoke(app, ["stop", "nope", "--policy", policy])
    assert result.exit_code == 1
    assert "unknown target" in result.output
    assert store.all() == {}
