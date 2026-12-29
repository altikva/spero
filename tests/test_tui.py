# -#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#
# __creation__ = 2026-06-05
# __author__ = "jndjama (Joy Ndjama)"
# __copyright__ = "Copyright 2026 ALTIKVA."
# __licence__ = "Apache-2.0 (https://www.apache.org/licenses/LICENSE-2.0)"
# -#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#
# Description: Tests for the Textual spero top app (skipped when textual is absent).

"""Tests for the Textual `spero top` app; skipped when the tui extra is not installed."""

from __future__ import annotations

from functools import partial
from pathlib import Path

import pytest

from _fakes import ScriptedProvider, systemd_handler
from spero.core.breaker import BreakerState
from spero.core.engine import Engine
from spero.core.models import (
    Autonomy,
    BreakerSpec,
    Policy,
    ProbeSpec,
    RemediationSpec,
    TargetPolicy,
)
from spero.core.stop import StopState
from spero.store import init_db, make_engine
from spero.store.breaker import SQLBreakerStore
from spero.store.stop import SQLStopStore

pytest.importorskip("textual")


@pytest.fixture(autouse=True)
def database_url(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> str:
    """Point the app's store at a throwaway database, never the default one."""
    from spero.config import settings

    url = f"sqlite:///{tmp_path / 'spero.db'}"
    monkeypatch.setattr(settings, "database_url", url)
    return url


def _policy() -> Policy:
    return Policy(
        targets=[
            TargetPolicy(
                name="nginx",
                provider="local",
                probe=ProbeSpec(type="systemd", params={"unit": "nginx.service"}),
            )
        ]
    )


async def test_app_mounts_and_keys_work() -> None:
    from spero.tui import SperoTopApp

    app = SperoTopApp(_policy(), interval=999, store=False)
    async with app.run_test() as pilot:
        await pilot.pause()
        from textual.widgets import DataTable

        table = app.query_one("#targets", DataTable)
        assert table.row_count == 1  # one target row

        assert app.policy.frozen is False
        await pilot.press("f")
        assert app.policy.frozen is True

        assert app.paused is False
        await pilot.press("p")
        assert app.paused is True

        await pilot.press("q")


async def test_logs_opens_a_screen() -> None:
    from spero.tui import InspectScreen, SperoTopApp

    app = SperoTopApp(_policy(), interval=999, store=False)
    async with app.run_test() as pilot:
        await pilot.pause()
        await pilot.press("l")  # the host target has no pods; the screen shows the reason
        await app.workers.wait_for_complete()
        await pilot.pause()
        assert isinstance(app.screen, InspectScreen)
        await pilot.press("q")


async def test_follow_opens_a_screen() -> None:
    from spero.tui import FollowScreen, SperoTopApp

    app = SperoTopApp(_policy(), interval=999, store=False)
    async with app.run_test() as pilot:
        await pilot.pause()
        app.action_follow()  # host target is not streamable; the pane shows the error
        await pilot.pause()
        assert isinstance(app.screen, FollowScreen)


async def test_remote_app_renders_from_fake_api() -> None:
    # SperoRemoteApp polls /status + /events; stub its httpx client so no network.
    import httpx

    from spero.tui import SperoRemoteApp

    status = {
        "frozen": False,
        "targets": [
            {
                "target": "orders",
                "provider": "k8s:/orders",
                "probe": "deployment",
                "healthy": True,
                "failures": 0,
                "detail": "1/1 available",
                "action": None,
            }
        ],
    }

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/status":
            return httpx.Response(200, json=status)
        if request.url.path.startswith("/logs/"):
            return httpx.Response(200, json={"logs": "line one\nline two"})
        return httpx.Response(200, json={"events": []})

    app = SperoRemoteApp("http://test", interval=999)
    async with app.run_test() as pilot:
        # Replace the real client with one backed by the in-memory handler.
        app._client = httpx.AsyncClient(
            base_url="http://test", transport=httpx.MockTransport(handler)
        )
        await app._poll()
        await pilot.pause()
        table = app.query_one("#targets")
        assert table.row_count == 1
        await pilot.press("p")
        assert app.paused is True
        app.paused = False

        from spero.tui import InspectScreen

        await pilot.press("l")  # fetch /logs/orders from the mock and show it
        await app.workers.wait_for_complete()
        await pilot.pause()
        assert isinstance(app.screen, InspectScreen)
        await pilot.press("q")


async def test_app_shows_a_stopped_target_and_does_not_probe_it(
    database_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    from textual.widgets import DataTable

    from spero import tui

    provider = ScriptedProvider(systemd_handler(active=False))
    monkeypatch.setattr(tui, "Engine", partial(Engine, provider_factory=lambda _spec: provider))
    db = make_engine(database_url)
    init_db(db)
    SQLStopStore(db).stop("nginx", StopState(stopped_at=1.0, reason="upgrade"))

    app = tui.SperoTopApp(_policy(), interval=999, store=False)
    async with app.run_test() as pilot:
        await app.workers.wait_for_complete()
        await pilot.pause()
        table = app.query_one("#targets", DataTable)
        assert str(table.get_row("nginx")[3]) == "stopped"
        assert str(table.get_row("nginx")[6]) == "stopped on request: upgrade"
        assert provider.commands == []

        SQLStopStore(db).start("nginx")  # `spero start` while the dashboard runs
        app.action_refresh()
        await app.workers.wait_for_complete()
        await pilot.pause()
        assert str(table.get_row("nginx")[3]) == "DOWN"
        assert provider.commands


async def test_app_keeps_a_tripped_breaker_until_reset(
    database_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    from textual.widgets import DataTable

    from spero import tui

    provider = ScriptedProvider(systemd_handler(active=False))
    monkeypatch.setattr(tui, "Engine", partial(Engine, provider_factory=lambda _spec: provider))
    db = make_engine(database_url)
    init_db(db)
    breakers = SQLBreakerStore(db)
    breakers.save("nginx", BreakerState(tripped_at=1.0, detail="tripped earlier"))
    policy = _policy()
    policy.targets[0].breaker = BreakerSpec(max_restarts=3, window_s=60)
    policy.targets[0].remediations = [
        RemediationSpec(
            type="restart",
            params={"unit": "nginx.service"},
            autonomy=Autonomy.auto,
            max_attempts=1,
        )
    ]

    app = tui.SperoTopApp(policy, interval=999, store=False)
    async with app.run_test() as pilot:
        await app.workers.wait_for_complete()
        await pilot.pause()
        table = app.query_one("#targets", DataTable)
        assert str(table.get_row("nginx")[5]) == "restart:tripped"
        assert not any("restart" in c for c in provider.commands)

        breakers.reset("nginx")  # `spero reset` while the dashboard runs
        app.action_refresh()
        await app.workers.wait_for_complete()
        await pilot.pause()
        assert str(table.get_row("nginx")[5]) == "restart:applied"
        assert sum("restart" in c for c in provider.commands) == 1


async def test_remote_app_shows_a_stopped_target() -> None:
    from textual.widgets import DataTable

    from spero.tui import SperoRemoteApp

    app = SperoRemoteApp("http://127.0.0.1:9", interval=999)
    app.paused = True  # no polling: the status is painted directly
    async with app.run_test() as pilot:
        app._repaint({"targets": [{"target": "orders", "healthy": True, "stopped": True}]})
        await pilot.pause()
        assert str(app.query_one("#targets", DataTable).get_row("orders")[3]) == "stopped"


def _fake_top_app(monkeypatch, *, run, return_code=0):
    from spero import tui

    reported = []

    class FakeEngine:
        def report_lost(self):
            reported.append(True)

    class FakeApp:
        def __init__(self, policy, *, interval, store):
            self.engine = FakeEngine()
            self.return_code = return_code

        def run(self):
            run()

    monkeypatch.setattr(tui, "SperoTopApp", FakeApp)
    return tui, reported


def test_run_top_app_reports_lost_when_the_screen_raises(monkeypatch) -> None:
    def crash():
        raise KeyboardInterrupt

    tui, reported = _fake_top_app(monkeypatch, run=crash)
    with pytest.raises(KeyboardInterrupt):
        tui.run_top_app(_policy(), interval=999, store=True)
    assert reported == [True]


def test_run_top_app_returns_the_apps_return_code(monkeypatch) -> None:
    tui, reported = _fake_top_app(monkeypatch, run=lambda: None, return_code=1)
    assert tui.run_top_app(_policy(), interval=999, store=True) == 1
    assert reported == [True]
