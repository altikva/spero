# -#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#
# __creation__ = 2026-12-28
# __author__ = "jndjama (Joy Ndjama)"
# __copyright__ = "Copyright 2026 ALTIKVA."
# __licence__ = "Apache-2.0 (https://www.apache.org/licenses/LICENSE-2.0)"
# -#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#
# Description: Tests for a store that cannot be written or read: refusal at startup, memory
#              fallback, and no remediation while the breaker cannot be saved.

"""Tests for a store that cannot be written or read."""

from __future__ import annotations

import asyncio
import os
import sqlite3
from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager, contextmanager
from pathlib import Path

import pytest
from fastapi import FastAPI
from sqlalchemy import Engine as SAEngine
from sqlalchemy import event
from typer.testing import CliRunner

from _fakes import ScriptedProvider, systemd_handler
from spero.alerting.base import Alerter
from spero.config import Settings, settings
from spero.core.breaker import BreakerState
from spero.core.engine import ActionStatus, Engine, TargetOutcome
from spero.core.policy import load_policy_str
from spero.core.stop import StopState
from spero.store import init_db, make_engine, recent_events
from spero.store.breaker import SQLBreakerStore
from spero.store.state import StoreUnavailable, open_state_store, open_writable_store
from spero.store.stop import SQLStopStore

POLICY = """
targets:
  - name: web
    probe: {type: systemd, params: {unit: nginx.service}}
    breaker: {max_restarts: 50, window_s: 3600}
    remediations:
      - {type: restart, params: {unit: nginx.service}, autonomy: auto, max_attempts: 1}
"""
WITHOUT_BREAKER = POLICY.replace("    breaker: {max_restarts: 50, window_s: 3600}\n", "")

# File permissions do not bind root: the store would stay writable.
needs_permissions = pytest.mark.skipif(
    hasattr(os, "geteuid") and os.geteuid() == 0,
    reason="root ignores file permissions",
)


class RecordingAlerter(Alerter):
    def __init__(self) -> None:
        self.fired: list[str] = []

    async def fire(self, target: str, detail: str) -> None:
        self.fired.append(detail)

    async def resolve(self, target: str, detail: str) -> None:
        pass


class Store:
    """A SQLite store on disk and a failing target supervised over it."""

    def __init__(self, tmp_path: Path, policy: str = POLICY, *, timeout: float = 5) -> None:
        self.dir = tmp_path / "state"
        self.dir.mkdir()
        self.path = self.dir / "spero.db"
        self.db = make_engine(f"sqlite:///{self.path}?timeout={timeout}")
        init_db(self.db)
        self.provider = ScriptedProvider(systemd_handler(active=False, restart_ok=True))
        self.alerter = RecordingAlerter()
        self.engine = Engine(
            load_policy_str(policy),
            provider_factory=lambda _spec: self.provider,
            breaker_store=SQLBreakerStore(self.db),
            stop_store=SQLStopStore(self.db),
            alerter=self.alerter,
        )

    def restarts(self) -> int:
        return sum("restart" in c for c in self.provider.commands)

    def counted(self) -> int:
        return len(SQLBreakerStore(self.db).load("web").restarts)

    async def cycles(self, n: int) -> list[TargetOutcome]:
        return [(await self.engine.run_cycle())[0] for _ in range(n)]


def _statuses(outcomes: list[TargetOutcome]) -> set[ActionStatus]:
    return {o.action.status for o in outcomes if o.action is not None}


@contextmanager
def _chmod(path: Path, mode: int, db: SAEngine) -> Iterator[None]:
    before = path.stat().st_mode
    path.chmod(mode)
    db.dispose()  # a connection opened before keeps the rights it had
    try:
        yield
    finally:
        path.chmod(before)


@contextmanager
def _locked(store: Store, begin: str) -> Iterator[None]:
    other = sqlite3.connect(store.path, isolation_level=None)
    other.execute(begin)
    try:
        yield
    finally:
        other.execute("rollback")
        other.close()


@contextmanager
def _disk_full(store: Store, only: str = "") -> Iterator[None]:
    """Fail every write (or those whose parameters mention ``only``) as a full disk does."""

    def fail(conn, cursor, statement, parameters, context, executemany) -> None:  # type: ignore[no-untyped-def]
        if statement.startswith(("INSERT", "UPDATE", "DELETE")) and only in str(parameters):
            raise sqlite3.OperationalError("database or disk is full")

    event.listen(store.db, "before_cursor_execute", fail)
    try:
        yield
    finally:
        event.remove(store.db, "before_cursor_execute", fail)


Breaking = Callable[[Store], AbstractContextManager[None]]

READ_ONLY = [
    pytest.param(lambda s: _chmod(s.path, 0o444, s.db), id="file", marks=needs_permissions),
    pytest.param(lambda s: _chmod(s.dir, 0o555, s.db), id="directory", marks=needs_permissions),
]
BROKEN_LATER = [
    *READ_ONLY,
    pytest.param(lambda s: _chmod(s.path, 0, s.db), id="unreadable", marks=needs_permissions),
    pytest.param(lambda s: _locked(s, "begin immediate"), id="locked-for-writing"),
    pytest.param(lambda s: _locked(s, "begin exclusive"), id="locked"),
    pytest.param(_disk_full, id="disk-full"),
]


@pytest.mark.parametrize("breaking", READ_ONLY)
async def test_read_only_store_means_no_restart_and_one_alert(
    tmp_path: Path, breaking: Breaking
) -> None:
    store = Store(tmp_path)
    with breaking(store):
        outcomes = await store.cycles(10)
    assert store.restarts() == 0
    assert _statuses(outcomes) == {ActionStatus.withheld}
    assert [o.failures for o in outcomes] == list(range(1, 11))  # supervision goes on
    (alert,) = store.alerter.fired
    assert "breaker state cannot be used" in alert


@pytest.mark.parametrize("breaking", BROKEN_LATER)
async def test_store_broken_while_running_withholds_then_resumes(
    tmp_path: Path, breaking: Breaking
) -> None:
    store = Store(tmp_path, timeout=0.05)
    assert _statuses(await store.cycles(2)) == {ActionStatus.applied}
    alerts = len(store.alerter.fired)

    with breaking(store):
        outcomes = await store.cycles(10)
    assert store.restarts() == 2
    assert _statuses(outcomes) == {ActionStatus.withheld}
    (alert,) = store.alerter.fired[alerts:]
    assert "no remediation runs" in alert

    # No dispose here: the engine has to notice by itself that the store is back.
    assert _statuses(await store.cycles(2)) == {ActionStatus.applied}
    assert store.restarts() == 4
    assert store.counted() == 4


async def test_restart_that_cannot_be_counted_does_not_run(tmp_path: Path) -> None:
    store = Store(tmp_path)
    with _disk_full(store, only="'web'"):  # the check passes, saving the target fails
        outcomes = await store.cycles(10)
    assert store.restarts() == 0
    assert _statuses(outcomes) == {ActionStatus.withheld}
    assert sum("no remediation runs" in a for a in store.alerter.fired) == 1


async def test_failed_restart_is_not_counted(tmp_path: Path) -> None:
    store = Store(tmp_path)
    store.provider = ScriptedProvider(systemd_handler(active=False, restart_ok=False))
    assert _statuses(await store.cycles(3)) == {ActionStatus.failed}
    assert store.counted() == 0


async def test_no_restart_while_the_stops_cannot_be_read(tmp_path: Path) -> None:
    """A stop recorded meanwhile could be missed, even with a readable breaker."""

    class Unreadable(SQLStopStore):
        def get(self, target: str) -> StopState | None:
            raise OSError("cannot read")

    store = Store(tmp_path)
    store.engine.stop_store = Unreadable(store.db)
    outcomes = await store.cycles(10)
    assert store.restarts() == 0
    assert _statuses(outcomes) == {ActionStatus.withheld}
    (alert,) = store.alerter.fired
    assert "recorded stops cannot be read" in alert

    store.engine.stop_store = SQLStopStore(store.db)
    assert _statuses(await store.cycles(1)) == {ActionStatus.applied}


@needs_permissions
async def test_recorded_stop_holds_while_the_store_cannot_be_read(tmp_path: Path) -> None:
    store = Store(tmp_path)
    SQLStopStore(store.db).stop("web", StopState(stopped_at=1.0))
    (first,) = await store.cycles(1)
    with _chmod(store.path, 0, store.db):
        (then,) = await store.cycles(1)
    assert first.stopped and then.stopped
    assert store.provider.commands == []


@needs_permissions
async def test_target_without_breaker_is_restarted_as_before(tmp_path: Path) -> None:
    store = Store(tmp_path, WITHOUT_BREAKER)
    with _chmod(store.path, 0o444, store.db):
        assert _statuses(await store.cycles(2)) == {ActionStatus.applied}
    assert store.restarts() == 2


async def test_events_wait_for_a_writable_store(tmp_path: Path) -> None:
    store = Store(tmp_path)
    with _disk_full(store):
        await store.cycles(1)
        await store.engine.persist(store.db)  # does not raise
    assert store.engine.events
    await store.engine.persist(store.db)
    assert store.engine.events == []
    assert recent_events(store.db)


@pytest.fixture
def default_store(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    """The default location, holding a stop and a tripped breaker, then made read-only."""
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(settings, "database_url", Settings.model_fields["database_url"].default)
    db = make_engine(settings.database_url)
    init_db(db)
    SQLStopStore(db).stop("idle", StopState(stopped_at=1.0, reason="upgrade"))
    SQLBreakerStore(db).save("web", BreakerState(tripped_at=1.0, detail="tripped earlier"))
    db.dispose()
    (tmp_path / "policy.yaml").write_text(
        POLICY
        + """\
  - name: idle
    probe: {type: systemd, params: {unit: idle.service}}
"""
    )
    path = tmp_path / "spero.db"
    path.chmod(0o444)
    try:
        yield tmp_path / "policy.yaml"
    finally:
        path.chmod(0o644)


@needs_permissions
def test_fallback_keeps_the_recorded_stop_and_tripped_breaker(
    default_store: Path, caplog: pytest.LogCaptureFixture
) -> None:
    stores = open_state_store()
    assert stores.engine is None
    assert stores.breakers.load("web").tripped
    stop = stores.stops.get("idle")
    assert stop is not None and stop.reason == "upgrade"
    assert "SPERO_DATABASE_URL" in caplog.text


def _serve(policy: Path, monkeypatch: pytest.MonkeyPatch) -> Engine:
    """Run `spero serve` up to uvicorn and hand back the engine it supervises with."""
    from spero.api import supervisor
    from spero.cli import app

    built: list[supervisor.Supervisor] = []

    class Recording(supervisor.Supervisor):
        def __init__(self, *args, **kwargs) -> None:  # type: ignore[no-untyped-def]
            super().__init__(*args, **kwargs)
            built.append(self)

    served: list[FastAPI] = []
    monkeypatch.setattr(supervisor, "Supervisor", Recording)
    monkeypatch.setattr("uvicorn.run", lambda api, **_kw: served.append(api))
    result = CliRunner().invoke(app, ["serve", "--policy", str(policy)])
    assert result.exit_code == 0, result.output
    assert served
    return built[0].engine


def _cycles(engine: Engine, n: int) -> list[list[TargetOutcome]]:
    async def run() -> list[list[TargetOutcome]]:
        return [await engine.run_cycle() for _ in range(n)]

    return asyncio.run(run())


@needs_permissions
def test_serve_on_a_read_only_store_honours_stop_and_breaker(
    default_store: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    engine = _serve(default_store, monkeypatch)
    provider = ScriptedProvider(systemd_handler(active=False))
    engine.provider_factory = lambda _spec: provider
    ((web, idle),) = _cycles(engine, 1)
    assert web.action is not None and web.action.status is ActionStatus.tripped
    assert idle.stopped
    assert not any("restart" in c or "idle.service" in c for c in provider.commands)


def test_serve_breaker_in_memory_stops_at_max_restarts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "database_url", f"sqlite:///{tmp_path / 'spero.db'}")
    policy = tmp_path / "policy.yaml"
    policy.write_text(POLICY.replace("max_restarts: 50", "max_restarts: 2"))
    engine = _serve(policy, monkeypatch)
    provider = ScriptedProvider(systemd_handler(active=False, restart_ok=True))
    engine.provider_factory = lambda _spec: provider
    outcomes = [o for (o,) in _cycles(engine, 10)]
    assert sum("restart" in c for c in provider.commands) == 2
    assert outcomes[-1].action is not None
    assert outcomes[-1].action.status is ActionStatus.tripped


@pytest.fixture
def no_long_running(monkeypatch: pytest.MonkeyPatch) -> None:
    """A command that starts anyway fails the test instead of supervising forever."""

    def started(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("the command started")

    monkeypatch.setattr("spero.core.watch.watch", started)
    monkeypatch.setattr("uvicorn.run", started)
    monkeypatch.setattr("textual.app.App.run", started)


@needs_permissions
@pytest.mark.usefixtures("no_long_running")
@pytest.mark.parametrize("command", [["run"], ["watch"], ["top", "--store"]])
def test_commands_that_need_the_store_refuse_to_start(
    default_store: Path, command: list[str]
) -> None:
    _assert_refused(command, default_store, "sqlite:///spero.db")


@needs_permissions
@pytest.mark.usefixtures("no_long_running")
@pytest.mark.parametrize("command", [["run"], ["watch"], ["serve"], ["top"]])
def test_configured_location_refuses_to_start(
    default_store: Path, monkeypatch: pytest.MonkeyPatch, command: list[str]
) -> None:
    url = f"sqlite:///{default_store.parent / 'spero.db'}"
    monkeypatch.setattr(settings, "database_url", url)
    _assert_refused(command, default_store, url)


def _assert_refused(command: list[str], policy: Path, url: str) -> None:
    from spero.cli import app

    result = CliRunner().invoke(app, [*command, "--policy", str(policy)])
    assert result.exit_code == 1
    assert isinstance(result.exception, SystemExit)  # no traceback
    line = result.stderr.strip().splitlines()[-1]
    assert line.startswith("spero: cannot write the state store")
    assert url in line and "SPERO_DATABASE_URL" in line


@needs_permissions
def test_startup_check_sees_a_read_only_directory(
    default_store: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    directory = default_store.parent
    (directory / "spero.db").chmod(0o644)  # only the directory is read-only
    directory.chmod(0o555)
    try:
        with pytest.raises(StoreUnavailable):
            open_writable_store()
    finally:
        directory.chmod(0o755)


def test_refusal_hides_the_password(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    url = f"sqlite://user:hunter2@/{tmp_path}/missing/spero.db?password=hunter2"
    monkeypatch.setattr(settings, "database_url", url)
    with pytest.raises(StoreUnavailable) as refused:
        open_writable_store()
    assert "hunter2" not in str(refused.value)


@needs_permissions
def test_status_works_on_a_read_only_store(default_store: Path) -> None:
    from spero.cli import app

    result = CliRunner().invoke(app, ["status", "--policy", str(default_store)])
    assert result.exit_code == 0, result.output
    assert "tripped" in result.output and "stopped" in result.output


def test_check_leaves_a_writable_store_unchanged(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "spero.db"
    monkeypatch.setattr(settings, "database_url", f"sqlite:///{path}")
    open_writable_store().dispose()  # creates the tables
    before = path.read_bytes()
    open_writable_store().dispose()
    assert path.read_bytes() == before
