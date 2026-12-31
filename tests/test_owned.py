# -#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#
# __creation__ = 2026-12-28
# __author__ = "jndjama (Joy Ndjama)"
# __copyright__ = "Copyright 2026 ALTIKVA."
# __licence__ = "Apache-2.0 (https://www.apache.org/licenses/LICENSE-2.0)"
# -#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#
# Description: Tests for owned processes, on real short-lived children: lifecycle
#              under the watch loop, process groups, policy refusals, secrets.

"""Tests for owned processes, on real short-lived children.

Every process signalled here was started by the test or by Spero under it.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import shlex
import signal
import stat
import subprocess
import sys
import time
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest
import yaml
from typer.testing import CliRunner

from spero.alerting.base import Alerter
from spero.api.supervisor import Supervisor
from spero.cli import _run_watch, app
from spero.config import Settings, settings
from spero.core.breaker import BreakerState, MemoryBreakerStore
from spero.core.engine import ActionStatus, Engine, TargetOutcome
from spero.core.models import Policy
from spero.core.policy import PolicyReloader
from spero.core.stop import MemoryStopStore, StopState
from spero.core.watch import watch
from spero.providers import make_provider
from spero.providers.owned import Child, OwnedProvider
from spero.store import init_db, make_engine, recent_events
from spero.store.breaker import SQLBreakerStore
from spero.store.state import open_state_store
from spero.store.stop import SQLStopStore

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="owned processes are POSIX only")

SECRET = "s3cr3t-value"

# Each script records the PID of its group leader, so a test can find what ran.
SERVER = 'echo $$ >> "$PIDS"; exec sleep 30'
CRASH = 'echo $$ >> "$PIDS"; exit 3'
CLEAN = 'echo $$ >> "$PIDS"; exit 0'
STUBBORN = "trap '' TERM; echo $$ >> \"$PIDS\"; while :; do sleep 0.1; done"
FAMILY = 'sleep 30 & echo $! >> "$KIDS"; echo $$ >> "$PIDS"; wait'
ORPHANS = 'sleep 30 & echo $! >> "$KIDS"; echo $$ >> "$PIDS"; exit "$CODE"'


class RecordingAlerter(Alerter):
    def __init__(self) -> None:
        self.fired: list[str] = []
        self.resolved: list[str] = []

    async def fire(self, target: str, detail: str) -> None:
        self.fired.append(detail)

    async def resolve(self, target: str, detail: str) -> None:
        self.resolved.append(detail)


def alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


async def until(condition: Callable[[], object], timeout: float = 10.0) -> None:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while not condition():
        assert loop.time() < deadline, "condition not reached in time"
        await asyncio.sleep(0.02)


@dataclass
class Box:
    """A directory for one test: the scripts' records, the log and the policies."""

    root: Path
    alerter: RecordingAlerter = field(default_factory=RecordingAlerter)
    outcomes: list[TargetOutcome] = field(default_factory=list)

    def pids(self, name: str = "api") -> list[int]:
        return _read_pids(self.root / f"{name}.pids")

    def kids(self, name: str = "api") -> list[int]:
        return _read_pids(self.root / f"{name}.kids")

    def target(
        self,
        script: str,
        name: str = "api",
        *,
        interval: int = 30,
        breaker: dict[str, Any] | None = None,
        env: dict[str, str] | None = None,
        **params: Any,
    ) -> dict[str, Any]:
        variables = {
            "PIDS": str(self.root / f"{name}.pids"),
            "KIDS": str(self.root / f"{name}.kids"),
            "TOKEN": SECRET,
            **(env or {}),
        }
        return {
            "name": name,
            "provider": "owned",
            "probe": {
                "type": "owned-process",
                "interval": interval,
                "params": {
                    "start": shlex.join(["/bin/sh", "-c", script]),
                    "log": str(self.root / f"{name}.log"),
                    "env": variables,
                    "stop_timeout_s": 1,
                    **params,
                },
            },
            "breaker": breaker or {"max_restarts": 3, "window_s": 60},
        }


def _read_pids(path: Path) -> list[int]:
    if not path.exists():
        return []
    return [int(line) for line in path.read_text().split()]


def policy(*targets: dict[str, Any], **extra: Any) -> Policy:
    return Policy.model_validate({"targets": list(targets), **extra})


@pytest.fixture
def box(tmp_path: Path) -> Box:
    return Box(tmp_path)


@contextlib.asynccontextmanager
async def watching(
    box: Box, pol: Policy, *, engine: Engine | None = None, **kwargs: Any
) -> AsyncIterator[Engine]:
    engine = engine or Engine(pol, alerter=box.alerter, owned=OwnedProvider())
    stop = asyncio.Event()
    task = asyncio.create_task(
        watch(engine, pol, stop=stop, on_outcome=box.outcomes.append, **kwargs)
    )
    try:
        yield engine
    finally:
        stop.set()
        await asyncio.wait_for(task, timeout=15)


def events(engine: Engine) -> list[str]:
    return [f"{e.kind}: {e.detail}" for e in engine.events]


# -- lifecycle ---------------------------------------------------------------


async def test_a_server_stays_up_past_the_probe_interval(box: Box) -> None:
    async with watching(box, policy(box.target(SERVER, interval=1))) as engine:
        await until(box.pids)
        await asyncio.sleep(2.5)
        assert len(box.pids()) == 1
        assert alive(box.pids()[0])
        assert box.alerter.fired == []
        assert not any(e.startswith("probe_fail") for e in events(engine))


async def test_a_crash_is_restarted_within_a_second(box: Box) -> None:
    async with watching(box, policy(box.target(SERVER, interval=1))):
        await until(box.pids)
        os.kill(box.pids()[0], signal.SIGKILL)
        await until(lambda: len(box.pids()) == 2, timeout=1.0)
        await until(lambda: box.alerter.fired)  # sent once the process is started
        assert len(box.alerter.fired) == 1
        assert "was killed by SIGKILL" in box.alerter.fired[0]
        assert box.alerter.resolved == []  # not before it has stayed up
        await until(lambda: box.alerter.resolved)
        assert len(box.alerter.fired) == 1


async def test_the_breaker_stops_a_crash_loop_until_reset(box: Box) -> None:
    pol = policy(box.target(CRASH, breaker={"max_restarts": 2, "window_s": 60}))
    async with watching(box, pol) as engine:
        await until(lambda: any(e.startswith("breaker: tripped") for e in events(engine)))
        await asyncio.sleep(1.2)
        assert len(box.pids()) == 3  # the first start and two restarts
        assert sum("breaker tripped" in a for a in box.alerter.fired) == 1
        last = box.outcomes[-1]
        assert last.action is not None and last.action.status is ActionStatus.tripped

        engine.breaker_store.reset("api")
        await until(lambda: len(box.pids()) == 6)


async def test_backoff_delays_the_next_restart(box: Box) -> None:
    breaker = {"max_restarts": 3, "window_s": 60, "backoff": {"initial_s": 1.5, "max_s": 1.5}}
    async with watching(box, policy(box.target(CRASH, breaker=breaker))):
        await until(lambda: len(box.pids()) == 2)
        await asyncio.sleep(0.8)
        assert len(box.pids()) == 2
        await until(lambda: len(box.pids()) == 3, timeout=3.0)


async def test_a_requested_stop_is_not_restarted(box: Box) -> None:
    async with watching(box, policy(box.target(SERVER))) as engine:
        await until(box.pids)
        await engine.stop_target("api")
        await until(lambda: not alive(box.pids()[0]), timeout=2.0)
        await asyncio.sleep(1.2)
        assert len(box.pids()) == 1
        assert box.alerter.fired == []

        await engine.start_target("api")
        await until(lambda: len(box.pids()) == 2)


async def test_a_clean_exit_is_not_restarted_and_alerts_once(box: Box) -> None:
    async with watching(box, policy(box.target(CLEAN))) as engine:
        await until(lambda: box.alerter.fired)
        await asyncio.sleep(1.2)
        assert len(box.pids()) == 1
        [alert] = box.alerter.fired
        assert "will not be restarted" in alert
        assert "`spero start api`" in alert
        assert box.outcomes[-1].healthy is False

        assert await engine.start_target("api") is True
        await until(lambda: len(box.pids()) == 2)


async def test_a_clean_exit_outlives_the_daemon(box: Box) -> None:
    db = make_engine(f"sqlite:///{box.root / 'spero.db'}")
    init_db(db)
    pol = policy(box.target(CLEAN))

    def engine() -> Engine:
        return Engine(pol, alerter=box.alerter, owned=OwnedProvider(), stop_store=SQLStopStore(db))

    async with watching(box, pol, engine=engine()):
        await until(lambda: box.alerter.fired)
    async with watching(box, pol, engine=engine()):
        await until(lambda: len(box.alerter.fired) == 2)
        await asyncio.sleep(1.2)
        assert len(box.pids()) == 1
        assert "will not be restarted" in box.alerter.fired[1]

        assert SQLStopStore(db).start("api") is True
        await until(lambda: len(box.pids()) == 2, timeout=2.0)


async def test_stop_and_start_from_another_process(box: Box) -> None:
    url = f"sqlite:///{box.root / 'spero.db'}"
    db = make_engine(url)
    init_db(db)
    pol = policy(box.target(SERVER))
    file = box.root / "policy.yaml"
    file.write_text(yaml.safe_dump(pol.model_dump(mode="json")))
    engine = Engine(pol, owned=OwnedProvider(), stop_store=SQLStopStore(db))

    async def spero(command: str) -> None:
        process = await asyncio.create_subprocess_exec(
            sys.executable,
            *["-m", "spero.cli", command, "api", "--policy", str(file)],
            env={**os.environ, "SPERO_DATABASE_URL": url},
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        assert await process.wait() == 0

    async with watching(box, pol, engine=engine):
        await until(box.pids)
        await spero("stop")
        await until(lambda: not alive(box.pids()[0]), timeout=2.0)
        await spero("start")
        await until(lambda: len(box.pids()) == 2, timeout=2.0)


async def test_a_command_that_cannot_start_is_a_crash(box: Box) -> None:
    target = box.target(SERVER)
    target["probe"]["params"]["start"] = f"/no/such/program --password {SECRET}"
    async with watching(box, policy(target)) as engine:
        await until(lambda: any(e.startswith("breaker: tripped") for e in events(engine)))
        assert "could not start program" in box.alerter.fired[0]
        assert "FileNotFoundError" in box.alerter.fired[0]
        assert SECRET not in "\n".join(events(engine) + box.alerter.fired)


async def test_an_unwritable_log_is_a_crash(box: Box) -> None:
    target = box.target(SERVER, log=str(box.root / "missing" / "api.log"))
    async with watching(box, policy(target)) as engine:
        await until(lambda: any(e.startswith("breaker: tripped") for e in events(engine)))
        assert "cannot open the log file" in box.alerter.fired[0]
        assert box.pids() == []


async def test_output_is_appended_to_a_private_log(box: Box) -> None:
    script = 'echo out; echo err >&2; echo $$ >> "$PIDS"; exec sleep 30'
    log = box.root / "api.log"
    for round_ in (1, 2):
        async with watching(box, policy(box.target(script))):
            await until(lambda round_=round_: len(box.pids()) == round_)
    assert log.read_text().split() == ["out", "err", "out", "err"]
    assert stat.S_IMODE(log.stat().st_mode) == 0o600


async def test_env_replace_and_cwd(box: Box) -> None:
    script = 'echo "${HOME:-unset} $PWD" > seen; echo $$ >> "$PIDS"; exec sleep 30'
    target = box.target(script, env_replace=True, cwd=str(box.root))
    async with watching(box, policy(target)):
        await until(box.pids)
    home, cwd = (box.root / "seen").read_text().split()
    assert home == "unset"
    assert Path(cwd).resolve() == box.root.resolve()


# -- process groups ----------------------------------------------------------


async def test_shutdown_leaves_no_child_behind(box: Box) -> None:
    pol = policy(
        box.target(SERVER, "plain"),
        box.target(STUBBORN, "stubborn"),
        box.target(FAMILY, "family"),
    )
    async with watching(box, pol) as engine:
        await until(lambda: all(box.pids(n) for n in ("plain", "stubborn", "family")))
        started = time.monotonic()
    pids = box.pids("plain") + box.pids("stubborn") + box.pids("family") + box.kids("family")
    await until(lambda: not any(alive(p) for p in pids), timeout=2.0)
    # One stop timeout in all: the children are stopped together.
    assert time.monotonic() - started < 3.0
    assert sum("shutting down" in e for e in events(engine)) == 3
    assert box.alerter.fired == []


async def test_shutdown_finishes_a_stop_already_under_way(box: Box) -> None:
    pol = policy(box.target(STUBBORN, stop_timeout_s=6))
    async with watching(box, pol) as engine:
        await until(box.pids)
        await engine.stop_target("api")
        await asyncio.sleep(1.0)  # the watch loop is now waiting out the stop
        assert alive(box.pids()[0])
    await until(lambda: not alive(box.pids()[0]), timeout=2.0)


async def test_stop_also_stops_what_the_child_started(box: Box) -> None:
    async with watching(box, policy(box.target(FAMILY))) as engine:
        await until(box.pids)
        await engine.stop_target("api")
        await until(lambda: not alive(box.pids()[0]) and not alive(box.kids()[0]), timeout=2.0)


@pytest.mark.parametrize("code", ["0", "3"])
async def test_what_a_child_leaves_behind_is_stopped_at_once(
    box: Box, monkeypatch: pytest.MonkeyPatch, code: str
) -> None:
    target = box.target(ORPHANS, env={"CODE": code}, breaker={"max_restarts": 1, "window_s": 60})
    ended = "will not be restarted" if code == "0" else "breaker tripped"
    async with watching(box, policy(target)) as engine:
        await until(lambda: any(ended in a for a in box.alerter.fired))
        await until(lambda: not any(alive(p) for p in box.kids()), timeout=2.0)

        # The group is forgotten: its number may belong to someone else by now.
        signalled: list[tuple[int, int]] = []
        monkeypatch.setattr(os, "killpg", lambda pgid, sig: signalled.append((pgid, sig)))
        await engine.stop_target("api")
        await asyncio.sleep(1.2)
    assert signalled == []


async def test_a_process_spero_did_not_start_is_never_signalled(box: Box) -> None:
    pol = policy(box.target(SERVER))
    twin = subprocess.Popen(
        shlex.split(pol.targets[0].probe.params["start"]),  # type: ignore[arg-type]
        env={**os.environ, "PIDS": str(box.root / "twin.pids")},
        start_new_session=True,
    )
    try:
        async with watching(box, pol) as engine:
            await until(box.pids)
            await engine.stop_target("api")
            await until(lambda: not alive(box.pids()[0]), timeout=2.0)
            await engine.start_target("api")
            await until(lambda: len(box.pids()) == 2)
        assert twin.poll() is None
    finally:
        twin.kill()
        twin.wait()


# -- freeze and reload -------------------------------------------------------


class Reloading:
    """A policy file under watch, rewritten and reloaded on demand."""

    def __init__(self, box: Box, pol: Policy) -> None:
        self.path = box.root / "policy.yaml"
        self.write(pol)
        self.reloader = PolicyReloader(self.path)
        self.now = asyncio.Event()

    def write(self, pol: Policy) -> None:
        self.path.write_text(yaml.safe_dump(pol.model_dump(mode="json")))

    async def apply(self, pol: Policy) -> None:
        self.write(pol)
        self.now.set()
        await until(lambda: not self.now.is_set())


async def test_reload_keeps_stops_and_replaces_children(box: Box) -> None:
    kept = box.target(SERVER, "kept")
    removed = box.target(SERVER, "removed")
    changed = box.target(SERVER, "changed")
    pol = policy(kept, removed, changed)
    reload = Reloading(box, pol)
    async with watching(box, pol, reloader=reload.reloader, reload_now=reload.now):
        await until(lambda: all(box.pids(n) for n in ("kept", "removed", "changed")))
        await reload.apply(policy(kept, box.target(SERVER, "changed", env={"MODE": "new"})))
        await until(lambda: len(box.pids("changed")) == 2)
        assert not alive(box.pids("changed")[0])
        await until(lambda: not alive(box.pids("removed")[0]), timeout=2.0)
        assert alive(box.pids("kept")[0])
        assert len(box.pids("kept")) == 1
        assert box.alerter.fired == []


async def test_a_target_can_move_between_local_and_owned(box: Box) -> None:
    owned = box.target(SERVER)
    local = {"name": "api", "probe": {"type": "process", "params": {"name": "none"}}}
    reload = Reloading(box, policy(local))
    async with watching(box, policy(local), reloader=reload.reloader, reload_now=reload.now):
        await reload.apply(policy(owned))
        await until(box.pids)
        await reload.apply(policy(local))
        await until(lambda: not alive(box.pids()[0]), timeout=2.0)


async def test_the_freeze_starts_nothing_and_stops_nothing(box: Box) -> None:
    pol = policy(box.target(SERVER), frozen=True)
    reload = Reloading(box, pol)
    async with watching(box, pol, reloader=reload.reloader, reload_now=reload.now) as engine:
        await until(lambda: box.alerter.fired)
        await asyncio.sleep(1.2)
        assert box.pids() == []
        assert sum("frozen" in e for e in events(engine)) == 1

        await reload.apply(policy(box.target(SERVER)))
        await until(box.pids)
        first = box.pids()[0]

        # Frozen and changed: the old process is left as it is.
        newer = box.target(SERVER, env={"MODE": "new"})
        await reload.apply(policy(newer, frozen=True))
        await asyncio.sleep(1.2)
        assert box.pids() == [first]
        assert alive(first)

        # The thaw applies the new settings, with nothing else to do.
        await reload.apply(policy(newer))
        await until(lambda: len(box.pids()) == 2)
        assert not alive(first)


async def test_a_crash_under_freeze_waits_for_the_thaw(box: Box) -> None:
    pol = policy(box.target(SERVER))
    reload = Reloading(box, pol)
    async with watching(box, pol, reloader=reload.reloader, reload_now=reload.now):
        await until(box.pids)
        await reload.apply(policy(box.target(SERVER), frozen=True))
        os.kill(box.pids()[0], signal.SIGKILL)
        await until(lambda: box.alerter.fired)
        await asyncio.sleep(1.2)
        assert len(box.pids()) == 1
        await reload.apply(policy(box.target(SERVER)))
        await until(lambda: len(box.pids()) == 2)


async def test_a_lasting_error_is_recorded_once(box: Box) -> None:
    class BrokenProvider(OwnedProvider):
        def child(self, key: str) -> Child | None:
            raise RuntimeError("unexpected")

    pol = policy(box.target(SERVER))
    engine = Engine(pol, owned=BrokenProvider())
    async with watching(box, pol, engine=engine):
        await asyncio.sleep(1.7)
    assert events(engine) == ["error: RuntimeError: unexpected"]
    assert box.pids() == []


# -- a store that fails ------------------------------------------------------


class FlakyBreakers(MemoryBreakerStore):
    broken = False

    def save(self, target: str, state: BreakerState) -> None:
        if self.broken:
            raise OSError("disk full")
        super().save(target, state)

    def check_writable(self) -> None:
        if self.broken:
            raise OSError("disk full")


class FlakyStops(MemoryStopStore):
    broken: tuple[str, ...] = ()

    def clean_exit(self, target: str) -> float | None:
        if "read" in self.broken:
            raise OSError("cannot read")
        return super().clean_exit(target)

    def record_clean_exit(self, target: str, exited_at: float) -> None:
        if "write" in self.broken:
            raise OSError("cannot write")
        super().record_clean_exit(target, exited_at)


async def test_nothing_starts_while_the_breaker_cannot_be_saved(box: Box) -> None:
    breakers = FlakyBreakers()
    breakers.broken = True
    pol = policy(box.target(SERVER))
    engine = Engine(pol, alerter=box.alerter, owned=OwnedProvider(), breaker_store=breakers)
    async with watching(box, pol, engine=engine):
        await until(lambda: box.alerter.fired)
        await asyncio.sleep(1.2)
        assert box.pids() == []
        [alert] = box.alerter.fired
        assert "breaker state cannot be used (disk full)" in alert
        action = box.outcomes[-1].action
        assert action is not None and action.status is ActionStatus.withheld

        breakers.broken = False
        await until(box.pids)


async def test_a_crash_is_not_restarted_while_the_breaker_cannot_be_saved(box: Box) -> None:
    breakers = FlakyBreakers()
    pol = policy(box.target(SERVER))
    engine = Engine(pol, alerter=box.alerter, owned=OwnedProvider(), breaker_store=breakers)
    async with watching(box, pol, engine=engine):
        await until(box.pids)
        breakers.broken = True
        os.kill(box.pids()[0], signal.SIGKILL)
        await until(lambda: box.alerter.fired)
        await asyncio.sleep(1.2)
        assert len(box.pids()) == 1
        [alert] = box.alerter.fired
        assert "was killed by SIGKILL" in alert
        assert "breaker state cannot be used" in alert

        breakers.broken = False
        await until(lambda: len(box.pids()) == 2)
        assert len(breakers.load("api").restarts) == 1


@pytest.mark.parametrize("broken", [("write",), ("write", "read"), ("read",)])
async def test_a_clean_exit_holds_while_the_store_fails(box: Box, broken: tuple[str, ...]) -> None:
    stops = FlakyStops()
    pol = policy(box.target('echo $$ >> "$PIDS"; sleep 0.5; exit 0'))
    engine = Engine(pol, alerter=box.alerter, owned=OwnedProvider(), stop_store=stops)
    async with watching(box, pol, engine=engine):
        await until(box.pids)
        stops.broken = broken
        await until(lambda: any("will not be restarted" in a for a in box.alerter.fired))
        await asyncio.sleep(1.2)
        assert len(box.pids()) == 1

        stops.broken = ()
        await asyncio.sleep(1.2)
        assert len(box.pids()) == 1
        assert stops.clean_exit("api") is not None  # written once the store takes it


@pytest.mark.skipif(
    hasattr(os, "geteuid") and os.geteuid() == 0, reason="root ignores file permissions"
)
def test_the_memory_fallback_keeps_clean_exits(box: Box, monkeypatch: pytest.MonkeyPatch) -> None:
    state_dir = box.root / "state"
    state_dir.mkdir()
    monkeypatch.chdir(state_dir)
    monkeypatch.setattr(settings, "database_url", Settings.model_fields["database_url"].default)
    db = make_engine(settings.database_url)
    init_db(db)
    SQLStopStore(db).record_clean_exit("api", 1_000.0)
    db.dispose()

    (state_dir / "spero.db").chmod(0o444)
    state_dir.chmod(0o555)
    try:
        state = open_state_store()
    finally:
        state_dir.chmod(0o755)
    assert state.engine is None
    assert state.stops.clean_exit("api") == 1_000.0


# -- the other commands ------------------------------------------------------


async def test_an_engine_without_the_provider_starts_nothing(box: Box) -> None:
    engine = Engine(policy(box.target(SERVER)), alerter=box.alerter)
    [outcome] = await engine.run_cycle()
    assert outcome.unsupervised
    assert "not supervised in this mode" in outcome.detail
    assert box.alerter.fired == []
    assert events(engine) == []
    assert box.pids() == []


async def test_serve_reports_it_as_not_supervised(box: Box) -> None:
    sup = Supervisor(policy(box.target(SERVER, interval=1)), alerter=box.alerter)
    await sup.start()
    try:
        await until(lambda: sup.latest)
    finally:
        await sup.stop()
    [status] = sup.status()["targets"]  # type: ignore[misc]
    assert status["supervised"] is False
    assert status["healthy"] is None
    assert 'spero_target_healthy{target="api"}' not in sup.metrics()
    assert box.alerter.fired == []
    assert box.pids() == []


@pytest.mark.parametrize(
    "command", [["run", "--no-store"], ["heal", "api", "--yes"]], ids=["run", "heal"]
)
def test_one_shot_commands_start_nothing(box: Box, command: list[str]) -> None:
    file = box.root / "policy.yaml"
    file.write_text(yaml.safe_dump(policy(box.target(SERVER)).model_dump(mode="json")))
    result = CliRunner().invoke(app, [*command, "--policy", str(file)])
    assert result.exit_code == 0, result.output
    assert "supervised" in result.output
    assert box.pids() == []


def test_owned_has_no_provider_outside_watch() -> None:
    with pytest.raises(ValueError, match="spero watch"):
        make_provider("owned")


@pytest.mark.parametrize("has_owned", [True, False], ids=["owned", "other"])
async def test_no_store_opens_the_state_store_for_owned_targets_only(
    box: Box, monkeypatch: pytest.MonkeyPatch, has_owned: bool
) -> None:
    db = box.root / "state.db"
    monkeypatch.setattr(settings, "database_url", f"sqlite:///{db}")

    async def fake_watch(*_args: object, **_kwargs: object) -> None:
        return None

    monkeypatch.setattr("spero.core.watch.watch", fake_watch)
    other = {"name": "web", "probe": {"type": "systemd", "params": {"unit": "a"}}}
    pol = policy(box.target(SERVER) if has_owned else other)
    await _run_watch(pol, ai_approve=False, store=False)
    assert db.exists() is has_owned


async def test_no_store_writes_no_events(box: Box, monkeypatch: pytest.MonkeyPatch) -> None:
    db = box.root / "state.db"
    monkeypatch.setattr(settings, "database_url", f"sqlite:///{db}")
    task = asyncio.create_task(
        _run_watch(policy(box.target(SERVER)), ai_approve=False, store=False)
    )
    await until(box.pids)
    os.kill(os.getpid(), signal.SIGTERM)
    await asyncio.wait_for(task, timeout=10)
    engine = make_engine(f"sqlite:///{db}")
    assert recent_events(engine) == []
    assert SQLBreakerStore(engine).load("api").restarts == []


@contextlib.asynccontextmanager
async def cli_watch_without_store(
    box: Box, pol: Policy, capsys: pytest.CaptureFixture[str]
) -> AsyncIterator[tuple[Callable[[Policy], None], Callable[[str], bool]]]:
    """``spero watch --no-store`` in this process, reloaded with a real SIGHUP.

    Yields how to reload a new policy, and whether something has been printed.
    """
    file = box.root / "policy.yaml"
    file.write_text(yaml.safe_dump(pol.model_dump(mode="json")))
    printed: list[str] = []

    def said(text: str) -> bool:
        printed.append(capsys.readouterr().out)
        return text in " ".join("".join(printed).split())  # the console wraps lines

    def reload(new: Policy) -> None:
        file.write_text(yaml.safe_dump(new.model_dump(mode="json")))
        os.kill(os.getpid(), signal.SIGHUP)

    task = asyncio.create_task(
        _run_watch(pol, ai_approve=False, store=False, policy_path=str(file))
    )
    # Printed once the signal handlers are in: an earlier SIGHUP would kill pytest.
    await until(lambda: said("spero watching"))
    try:
        yield reload, said
    finally:
        os.kill(os.getpid(), signal.SIGTERM)
        await asyncio.wait_for(task, timeout=15)


async def test_no_store_refuses_a_reload_that_brings_the_first_owned_target(
    box: Box, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    db = box.root / "state.db"
    monkeypatch.setattr(settings, "database_url", f"sqlite:///{db}")
    disk = {"name": "root", "probe": {"type": "disk", "params": {"path": "/"}}}
    async with cli_watch_without_store(box, policy(disk), capsys) as (reload, said):
        reload(policy(disk, box.target(SERVER)))
        await until(lambda: said("policy reload skipped, kept the current"))
        assert said("restart `spero watch`")
        await asyncio.sleep(1.2)
        assert box.pids() == []
        assert not said("policy reloaded")
    assert not db.exists()


async def test_no_store_accepts_a_reload_when_it_started_with_an_owned_target(
    box: Box, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    url = f"sqlite:///{box.root / 'state.db'}"
    monkeypatch.setattr(settings, "database_url", url)
    first = box.target(SERVER)
    async with cli_watch_without_store(box, policy(first), capsys) as (reload, said):
        await until(box.pids)
        reload(policy(first, box.target(SERVER, "second")))
        await until(lambda: box.pids("second"))
        assert said("policy reloaded")
        # The added target is within reach of a stop made through the store.
        SQLStopStore(make_engine(url)).stop("second", StopState(stopped_at=time.time()))
        await until(lambda: not alive(box.pids("second")[0]), timeout=2.0)
        assert alive(box.pids()[0])


# -- refusals and secrets ----------------------------------------------------


def _without(key: str) -> Callable[[dict[str, Any]], None]:
    return lambda target: target.pop(key)


@pytest.mark.parametrize(
    ("change", "message"),
    [
        (lambda t: t.update(provider="local"), "go together"),
        (
            lambda t: t.update(probe={"type": "process", "params": {"name": "x"}}),
            "go together",
        ),
        (
            lambda t: t.update(remediations=[{"type": "respawn", "params": {"start": "x"}}]),
            "takes no remediations",
        ),
        (_without("breaker"), "needs a breaker"),
        (lambda t: t.update(unready_grace_s=5), "does not support"),
        (lambda t: t["probe"]["params"].update(start=""), "non-empty"),
        (lambda t: t["probe"]["params"].update(start=f"a '{SECRET}"), "cannot be parsed"),
        (lambda t: t["probe"]["params"].update(env={"A": 1}), "mapping of strings"),
        (lambda t: t["probe"]["params"].update(stop_timeout_s=-1), "stop_timeout_s"),
        (lambda t: t["probe"]["params"].update(cwd=3), "cwd"),
    ],
)
def test_refused_when_the_policy_is_loaded(
    box: Box, change: Callable[[dict[str, Any]], object], message: str
) -> None:
    target = box.target(SERVER)
    change(target)
    with pytest.raises(ValueError, match=message) as refused:
        policy(target)
    assert SECRET not in str(refused.value)


async def test_no_value_or_command_line_reaches_events_alerts_or_logs(
    box: Box, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    script = f'echo $$ >> "$PIDS"; : --password={SECRET}-argument; exit 3'
    breaker = {"max_restarts": 1, "window_s": 60}
    async with watching(box, policy(box.target(script, breaker=breaker))) as engine:
        await until(lambda: any("breaker tripped" in a for a in box.alerter.fired))
    seen = "\n".join(
        [
            *events(engine),
            *box.alerter.fired,
            *(o.detail for o in box.outcomes),
            *(o.action.detail for o in box.outcomes if o.action),
            caplog.text,
        ]
    )
    assert SECRET not in seen
    assert "--password" not in seen
    assert "env merged: CODE" not in seen
    assert "env merged: KIDS, PIDS, TOKEN" in seen
    assert f"sh (pid {box.pids()[0]})" in seen
    assert "exited with code 3" in seen
