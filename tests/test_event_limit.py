# -#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#
# __creation__ = 2026-12-28
# __author__ = "jndjama (Joy Ndjama)"
# __copyright__ = "Copyright 2026 ALTIKVA."
# __licence__ = "Apache-2.0 (https://www.apache.org/licenses/LICENSE-2.0)"
# -#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#
# Description: Tests for the events kept in memory: the limit, what the log and the
#              API say about it, cancelled writes, the last write when the process
#              stops and what `spero top` shows.

"""Tests for the events kept in memory."""

from __future__ import annotations

import asyncio
import logging
import os
import sqlite3
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from functools import partial
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine as SAEngine
from sqlalchemy import event, select

from _fakes import ScriptedProvider, systemd_handler
from spero.api import create_app
from spero.api.supervisor import Supervisor
from spero.config import settings
from spero.core import engine as engine_module
from spero.core.engine import LAST_WRITE_S, Engine
from spero.core.policy import load_policy_str
from spero.core.watch import watch
from spero.store import init_db, make_engine, recent_events
from spero.store.db import session_scope
from spero.store.models import Event

LIMIT = 10
POLICY = """
targets:
  - name: web
    probe: {type: systemd, params: {unit: nginx.service}}
"""


@pytest.fixture
def limit(monkeypatch: pytest.MonkeyPatch) -> int:
    monkeypatch.setattr(engine_module, "MAX_EVENTS", LIMIT)
    return LIMIT


@pytest.fixture
def db(tmp_path: Path) -> SAEngine:
    store = make_engine(f"sqlite:///{tmp_path / 'spero.db'}")
    init_db(store)
    return store


def _engine() -> Engine:
    provider = ScriptedProvider(systemd_handler(active=False))
    return Engine(load_policy_str(POLICY), provider_factory=lambda _spec: provider)


def _record(engine: Engine, first: int, last: int) -> None:
    for i in range(first, last + 1):
        engine._record("local", "web", "info", str(i))


def _kept(engine: Engine) -> list[int]:
    return [int(e.detail) for e in engine.events]


def _details(db: SAEngine) -> list[str]:
    with session_scope(db) as session:
        return list(session.scalars(select(Event.detail).order_by(Event.id)))


def _stored(db: SAEngine) -> list[int]:
    return [int(d) for d in _details(db)]


def _losses(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [r.getMessage() for r in caplog.records if "lost" in r.getMessage()]


@contextmanager
def _unwritable(db: SAEngine, during: Callable[[], None] | None = None) -> Iterator[None]:
    """Fail every insert, running ``during`` while the write is under way."""

    def fail(conn, cursor, statement, parameters, context, executemany) -> None:  # type: ignore[no-untyped-def]
        if statement.startswith("INSERT"):
            if during is not None:
                during()
            raise sqlite3.OperationalError("database or disk is full")

    event.listen(db, "before_cursor_execute", fail)
    try:
        yield
    finally:
        event.remove(db, "before_cursor_execute", fail)


def test_the_limit_is_ten_thousand() -> None:
    engine = _engine()
    _record(engine, 1, 10_001)
    assert _kept(engine) == list(range(2, 10_002))
    assert engine.dropped == 1


async def test_without_a_store_the_newest_events_are_kept(
    limit: int, caplog: pytest.LogCaptureFixture
) -> None:
    engine = _engine()
    for _ in range(limit + 5):  # one probe_fail each, the target keeps failing
        await engine.run_cycle()
    assert [e.detail.split("]")[0] for e in engine.events] == [f"[{n}" for n in range(6, 16)]
    assert engine.dropped == 5
    assert _losses(caplog) == [
        "too many events in memory: dropping the oldest, 1 lost since the start"
    ]
    assert caplog.records[-1].levelno == logging.WARNING


def test_the_log_speaks_again_every_further_limit(
    limit: int, caplog: pytest.LogCaptureFixture
) -> None:
    engine = _engine()
    _record(engine, 1, limit + 3 * limit)
    assert [int(line.split()[-5]) for line in _losses(caplog)] == [1, 11, 21]


async def test_kept_events_are_stored_in_order_once_the_store_is_back(
    limit: int, db: SAEngine, caplog: pytest.LogCaptureFixture
) -> None:
    engine = _engine()
    with _unwritable(db):
        _record(engine, 1, 6)
        await engine.persist(db)
        _record(engine, 7, 14)
        await engine.persist(db)
    await engine.persist(db)
    assert _stored(db) == list(range(5, 15))
    assert engine.events == []
    assert engine.dropped == 4
    assert _losses(caplog)[-1] == "events can be stored again: 4 lost meanwhile"


async def test_events_recorded_during_a_failed_write_count_against_the_limit(
    limit: int, db: SAEngine, caplog: pytest.LogCaptureFixture
) -> None:
    engine = _engine()
    _record(engine, 1, 8)
    with _unwritable(db, during=lambda: _record(engine, 9, 13)):
        await engine.persist(db)
    assert _kept(engine) == list(range(4, 14))
    assert engine.dropped == 3
    await engine.persist(db)
    assert _stored(db) == list(range(4, 14))
    assert _losses(caplog)[-1] == "events can be stored again: 3 lost meanwhile"


async def test_each_outage_reports_its_own_losses(
    limit: int, db: SAEngine, caplog: pytest.LogCaptureFixture
) -> None:
    engine = _engine()
    for first in (1, 101):
        _record(engine, first, first + 3)
        with _unwritable(db):
            await engine.persist(db)
            _record(engine, first + 4, first + 11)
        await engine.persist(db)
    assert [line for line in _losses(caplog) if "meanwhile" in line] == [
        "events can be stored again: 2 lost meanwhile",
        "events can be stored again: 2 lost meanwhile",
    ]
    assert engine.dropped == 4


async def test_a_writable_store_loses_nothing(
    limit: int, db: SAEngine, caplog: pytest.LogCaptureFixture
) -> None:
    engine = _engine()
    for start in range(1, 4 * limit, limit):
        _record(engine, start, start + limit - 1)
        await engine.persist(db)
    assert _stored(db) == list(range(1, 4 * limit + 1))
    assert engine.dropped == 0
    assert _losses(caplog) == []


def test_events_since_goes_on_once_the_limit_is_reached(limit: int) -> None:
    engine = _engine()
    _record(engine, 1, limit)
    events, seen = engine.events_since(0)
    assert len(events) == limit
    _record(engine, limit + 1, limit + 2)
    events, seen = engine.events_since(seen)
    assert [e.detail for e in events] == ["11", "12"]
    assert engine.events_since(seen) == ([], seen)
    _record(engine, 13, 40)  # more than the limit since the last read
    events, seen = engine.events_since(seen)
    assert [int(e.detail) for e in events] == list(range(31, 41))


def test_api_reports_what_was_dropped(limit: int) -> None:
    supervisor = Supervisor(load_policy_str(POLICY))
    api = TestClient(create_app(supervisor=supervisor))  # no `with`: nothing is probed
    assert api.get("/events").json() == {"events": [], "dropped": 0}
    _record(supervisor.engine, 1, limit + 3)
    body = api.get("/events", params={"limit": 10**30}).json()
    assert [e["detail"] for e in body["events"]] == [str(i) for i in range(4, 14)]
    assert body["events"][0] == {"node": "local", "target": "web", "kind": "info", "detail": "4"}
    assert body["dropped"] == 3


async def test_top_still_shows_new_events_at_the_limit(
    limit: int, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pytest.importorskip("textual")
    from textual.widgets import RichLog

    from spero import tui

    provider = ScriptedProvider(systemd_handler(active=True))
    monkeypatch.setattr(tui, "Engine", partial(Engine, provider_factory=lambda _spec: provider))
    monkeypatch.setattr(tui, "MAX_EVENTS", limit)
    monkeypatch.setattr(settings, "database_url", f"sqlite:///{tmp_path / 'spero.db'}")

    app = tui.SperoTopApp(load_policy_str(POLICY), interval=999, store=False)
    async with app.run_test() as pilot:
        await app.workers.wait_for_complete()
        await pilot.pause()
        log = app.query_one("#events", RichLog)

        def shown() -> list[str]:
            return [line.text.split()[-1] for line in log.lines]

        for first, last in ((1, limit), (11, 12), (13, 13)):
            _record(app.engine, first, last)
            app._drain_events()
            await pilot.pause()
            assert shown() == [str(i) for i in range(last - limit + 1, last + 1)]


@contextmanager
def _held(db: SAEngine, *, fail: bool) -> Iterator[tuple[threading.Event, threading.Event]]:
    """Hold the first insert until released, then let it through or fail it."""
    started, release = threading.Event(), threading.Event()

    def hold(conn, cursor, statement, parameters, context, executemany) -> None:  # type: ignore[no-untyped-def]
        if statement.startswith("INSERT") and not started.is_set():
            started.set()
            release.wait(5)
            if fail:
                raise sqlite3.OperationalError("database is locked")

    event.listen(db, "before_cursor_execute", hold)
    try:
        yield started, release
    finally:
        release.set()
        event.remove(db, "before_cursor_execute", hold)


async def _cancelled_during_the_write(
    engine: Engine, db: SAEngine, started: threading.Event
) -> None:
    caller = asyncio.create_task(engine.persist(db))
    assert await asyncio.to_thread(started.wait, 5)
    caller.cancel()
    with pytest.raises(asyncio.CancelledError):
        await caller


async def test_a_cancelled_persist_whose_write_fails_keeps_the_batch(
    limit: int, db: SAEngine, caplog: pytest.LogCaptureFixture
) -> None:
    engine = _engine()
    _record(engine, 1, 8)
    with _held(db, fail=True) as (started, release):
        await _cancelled_during_the_write(engine, db, started)
        _record(engine, 9, 13)
        release.set()
        await asyncio.gather(*engine._flushes)
    assert _kept(engine) == list(range(4, 14))
    assert engine.dropped == 3
    assert any("cannot store events" in r.getMessage() for r in caplog.records)
    await engine.persist(db)
    assert _stored(db) == list(range(4, 14))
    assert _losses(caplog)[-1] == "events can be stored again: 3 lost meanwhile"


async def test_a_cancelled_persist_whose_write_succeeds_stores_the_batch_once(
    db: SAEngine,
) -> None:
    engine = _engine()
    _record(engine, 1, 3)
    with _held(db, fail=False) as (started, release):
        await _cancelled_during_the_write(engine, db, started)
        release.set()
        await engine.persist(db)
    assert _stored(db) == [1, 2, 3]
    assert engine.events == []


async def test_callers_of_a_slow_store_share_the_next_flush(db: SAEngine) -> None:
    engine = _engine()
    _record(engine, 1, 3)
    with _held(db, fail=False) as (started, release):
        await _cancelled_during_the_write(engine, db, started)
        for i in range(4, 9):
            _record(engine, i, i)
            caller = asyncio.create_task(engine.persist(db))
            await asyncio.sleep(0)
            caller.cancel()
        assert len(engine._flushes) == 2  # the write, and one waiting for it
        _record(engine, 9, 9)  # after the last one asked
        release.set()
        await asyncio.gather(*engine._flushes)
    assert _stored(db) == list(range(1, 9))
    assert _kept(engine) == [9]


async def test_top_with_a_writable_store_shows_the_events_it_stores(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pytest.importorskip("textual")
    from textual.widgets import RichLog

    from spero import tui

    provider = ScriptedProvider(systemd_handler(active=False))
    monkeypatch.setattr(tui, "Engine", partial(Engine, provider_factory=lambda _spec: provider))
    monkeypatch.setattr(settings, "database_url", f"sqlite:///{tmp_path / 'spero.db'}")

    app = tui.SperoTopApp(load_policy_str(POLICY), interval=999, store=True)
    async with app.run_test() as pilot:
        await app.workers.wait_for_complete()
        await pilot.pause()
        shown = "".join(line.text for line in app.query_one("#events", RichLog).lines)
        assert "probe_fail" in shown
        assert len(recent_events(app.store_engine)) == 1
        assert app.engine.events == []


async def test_fallback_top_with_a_writable_store_shows_the_events_it_stores(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from spero import dashboard

    provider = ScriptedProvider(systemd_handler(active=False))
    monkeypatch.setattr(
        dashboard, "Engine", partial(Engine, provider_factory=lambda _spec: provider)
    )
    monkeypatch.setattr(settings, "database_url", f"sqlite:///{tmp_path / 'spero.db'}")
    painted: list[list[str]] = []
    render = dashboard._render_top

    def capture(policy, outcomes, events, paused=False):  # type: ignore[no-untyped-def]
        painted.append([e.detail.split("]")[0] for e in events])
        return render(policy, outcomes, events, paused)

    async def refresh_twice(events: list[asyncio.Event], timeout: float | None) -> None:
        if len(painted) == 3:
            events[0].set()

    monkeypatch.setattr(dashboard, "_render_top", capture)
    monkeypatch.setattr(dashboard, "_wait_first", refresh_twice)
    await dashboard.run_top(load_policy_str(POLICY), interval=999, store=True)

    # The first frame is painted before any check, then one per refresh.
    assert painted == [[], ["[1"], ["[1", "[2"]]
    assert len(recent_events(make_engine(settings.database_url))) == 2


# -- the last write, when the process stops ----------------------------------


@contextmanager
def _locked(db: SAEngine) -> Iterator[None]:
    """Another program holds the database: a write waits, then fails after 5 s."""
    other = sqlite3.connect(str(db.url.database), isolation_level=None)
    other.execute("BEGIN IMMEDIATE")
    try:
        yield
    finally:
        other.execute("ROLLBACK")
        other.close()


def _stop_lines(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [r.getMessage() for r in caplog.records if r.getMessage().startswith("stopped before")]


async def _stopped_watch(engine: Engine, db: SAEngine | None) -> float:
    """Run ``watch`` on a policy already told to stop. Returns how long it took."""
    stop = asyncio.Event()
    stop.set()
    start = time.monotonic()
    await watch(engine, load_policy_str("targets: []"), store_engine=db, stop=stop)
    return time.monotonic() - start


async def test_a_stop_says_how_many_events_the_store_did_not_take(
    db: SAEngine, caplog: pytest.LogCaptureFixture
) -> None:
    engine = _engine()
    _record(engine, 1, 3)
    await engine.persist(db)
    _record(engine, 4, 8)
    with _unwritable(db):
        await _stopped_watch(engine, db)
    assert _stop_lines(caplog) == [
        "stopped before the store could take the last events: 5 lost, 5 since the start"
    ]
    assert caplog.records[-1].levelno == logging.ERROR
    assert _stored(db) == [1, 2, 3]


async def test_events_lost_at_the_stop_add_to_those_dropped_before(
    limit: int, db: SAEngine, caplog: pytest.LogCaptureFixture
) -> None:
    engine = _engine()
    _record(engine, 1, limit + 4)
    with _unwritable(db):
        await _stopped_watch(engine, db)
    assert _stop_lines(caplog) == [
        "stopped before the store could take the last events: 10 lost, 14 since the start"
    ]
    assert engine.dropped == 14


async def test_a_store_back_before_the_stop_takes_everything(
    db: SAEngine, caplog: pytest.LogCaptureFixture
) -> None:
    engine = _engine()
    _record(engine, 1, 5)
    with _unwritable(db):
        await engine.persist(db)
    await _stopped_watch(engine, db)
    assert _stored(db) == [1, 2, 3, 4, 5]
    assert engine.dropped == 0
    assert _stop_lines(caplog) == []


async def test_a_blocked_store_does_not_hold_the_stop(
    db: SAEngine, caplog: pytest.LogCaptureFixture
) -> None:
    engine = _engine()
    _record(engine, 1, 4)
    with _locked(db):
        writing = asyncio.create_task(engine.persist(db))
        await asyncio.sleep(0.2)
        _record(engine, 5, 7)  # four being written, three waiting behind them
        took = await _stopped_watch(engine, db)
        writing.cancel()
    assert LAST_WRITE_S <= took < LAST_WRITE_S + 1
    assert _stop_lines(caplog) == [
        "stopped before the store could take the last events: 7 lost, 7 since the start"
    ]
    # The write under way now gets its lock: it must not store what was counted lost.
    for thread in threading.enumerate():
        if thread.name == "spero-events":
            await asyncio.to_thread(thread.join, 6)
    assert _stored(db) == []


@pytest.mark.parametrize("taken", [True, False])
async def test_events_being_committed_at_the_stop_are_not_said_lost(
    db: SAEngine, caplog: pytest.LogCaptureFixture, taken: bool
) -> None:
    started, release = threading.Event(), threading.Event()

    def hold(_conn: object) -> None:
        if not started.is_set():
            started.set()
            release.wait(5)
            if not taken:
                raise sqlite3.OperationalError("disk I/O error")

    engine = _engine()
    _record(engine, 1, 4)
    event.listen(db, "commit", hold)
    writing = asyncio.create_task(engine.persist(db))
    assert await asyncio.to_thread(started.wait, 5)
    _record(engine, 5, 7)  # four being committed, three waiting behind them
    await _stopped_watch(engine, db)
    writing.cancel()
    release.set()
    for thread in threading.enumerate():
        if thread.name == "spero-events":
            await asyncio.to_thread(thread.join, 6)
    assert _stored(db) == ([1, 2, 3, 4] if taken else [])
    assert engine.dropped == 3
    assert [m for m in caplog.messages if m.startswith("stopped")] == [
        "stopped while the store was taking events: 4 may be stored or lost",
        "stopped before the store could take the last events: 3 lost, 3 since the start",
    ]


async def test_a_slow_store_that_answers_in_time_loses_nothing(
    db: SAEngine, caplog: pytest.LogCaptureFixture
) -> None:
    engine = _engine()
    _record(engine, 1, 4)
    with _held(db, fail=False) as (started, release):
        writing = asyncio.create_task(engine.persist(db))
        assert await asyncio.to_thread(started.wait, 5)
        _record(engine, 5, 7)
        asyncio.get_running_loop().call_later(0.3, release.set)
        await _stopped_watch(engine, db)
        await writing
    assert _stored(db) == [1, 2, 3, 4, 5, 6, 7]
    assert _stop_lines(caplog) == []


async def test_a_stop_without_a_store_says_nothing(caplog: pytest.LogCaptureFixture) -> None:
    engine = _engine()
    _record(engine, 1, 5)
    await _stopped_watch(engine, None)
    assert len(engine.events) == 5
    assert engine.dropped == 0
    assert caplog.records == []


@pytest.mark.skipif(os.name != "posix", reason="stops the process with SIGTERM")
def test_the_process_ends_while_the_store_is_blocked(db: SAEngine, tmp_path: Path) -> None:
    checks = tmp_path / "checks"
    script = tmp_path / "probe.sh"
    script.write_text(f"echo x >> {checks}\nexit 1\n")
    policy = tmp_path / "policy.yaml"
    policy.write_text(
        "targets:\n  - name: web\n"
        f'    probe: {{type: command, interval: 1, params: {{command: "sh {script}"}}}}\n'
    )
    process = subprocess.Popen(
        [
            sys.executable,
            "-c",
            "from spero.cli import app; app()",
            "watch",
            "--policy",
            str(policy),
        ],
        env={**os.environ, "SPERO_DATABASE_URL": str(db.url)},
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )
    try:
        deadline = time.monotonic() + 20
        while not _details(db) and time.monotonic() < deadline:
            time.sleep(0.05)
        with _locked(db):
            time.sleep(1.5)
            process.terminate()
            start = time.monotonic()
            output, _ = process.communicate(timeout=15)
            took = time.monotonic() - start
    finally:
        process.kill()
    assert process.returncode == 0
    assert took < LAST_WRITE_S + 2
    lost = int(output.split("last events: ")[1].split()[0])
    assert lost >= 1
    assert len(_details(db)) + lost == len(checks.read_text().split())


async def test_top_reports_what_it_lost_once_the_screen_is_gone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    pytest.importorskip("textual")
    from spero import tui

    provider = ScriptedProvider(systemd_handler(active=False))
    monkeypatch.setattr(tui, "Engine", partial(Engine, provider_factory=lambda _spec: provider))
    monkeypatch.setattr(settings, "database_url", f"sqlite:///{tmp_path / 'spero.db'}")
    app = tui.SperoTopApp(load_policy_str(POLICY), interval=999, store=True)
    assert app.store_engine is not None
    with _unwritable(app.store_engine):
        async with app.run_test() as pilot:
            await app.workers.wait_for_complete()
            await pilot.pause()
    assert _stop_lines(caplog) == []
    app.engine.report_lost()
    assert _stop_lines(caplog) == [
        "stopped before the store could take the last events: 1 lost, 1 since the start"
    ]
