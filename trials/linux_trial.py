# -#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#
# __creation__ = 2026-12-28
# __author__ = "jndjama (Joy Ndjama)"
# __copyright__ = "Copyright 2026 ALTIKVA."
# __licence__ = "Apache-2.0 (https://www.apache.org/licenses/LICENSE-2.0)"
# -#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#
# Description: Trial of an installed spero with real processes, a full disk and
#              systemd. Run by hand on a throwaway machine, never by the test suite.

"""Usage: python linux_trial.py <spero binary> <empty output dir> [part ...]

Parts: ``lifecycle`` (any POSIX system), ``store`` (a full loop-mounted disk on
Linux as root, a read-only store elsewhere), ``stop`` (what a stop says about the
events still waiting for such a store, or for a locked one), ``serve`` (the limit on the events
that ``spero serve`` keeps in memory) and ``systemd`` (Linux as root: it
installs a ``spero`` user, ``/opt/spero`` and ``spero.service``, so use a machine
you can throw away). All of them by default.

Lines marked PASS or FAIL are checks, and one FAIL makes the exit code 1. Lines
marked SEEN are observations to read, with no expected value.
"""

from __future__ import annotations

import json
import os
import platform
import shutil
import signal
import sqlite3
import subprocess
import sys
import time
import urllib.request
from collections.abc import Callable
from pathlib import Path

LINUX = platform.system() == "Linux"
UNIT = "spero.service"
PORT = 18080
REPO = Path(__file__).resolve().parent.parent

# The supervised program. Every start appends its PID to <mode>.pids.
PROGRAM = """
import os, signal, subprocess, sys, time
mode = sys.argv[1]
os.chdir(os.path.dirname(os.path.abspath(__file__)))
def note(name, text):
    with open(name, "a") as f:
        f.write(text + "\\n")
def slow_exit(*_):
    note(mode + ".term", str(time.time()))
    time.sleep(2)
    note(mode + ".done", str(time.time()))
    sys.exit(0)
def child(kind):
    subprocess.Popen([sys.executable, os.path.abspath(__file__), kind], start_new_session=False)
    while not os.path.exists(kind + ".ready"):
        time.sleep(0.02)
if mode == "launcher":  # what a `respawn` start command does: leave a daemon and return
    subprocess.Popen([sys.executable, os.path.abspath(__file__), "daemon"], start_new_session=True,
                     stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    sys.exit(0)
if mode in ("slow", "daemon"):
    signal.signal(signal.SIGTERM, slow_exit)
if mode == "quick":
    signal.signal(signal.SIGTERM, lambda *_: os._exit(0))
if mode in ("stubborn", "kid"):
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
note(mode + ".pids", str(os.getpid()))
note(mode + ".ready", "")
if mode == "crash":
    sys.exit(3)
if mode == "clean":
    child("kid")
    sys.exit(0)
while True:
    time.sleep(1)
"""


class Report:
    def __init__(self, out: Path) -> None:
        self.file = out / "report.txt"
        self.failed = 0

    def line(self, text: str) -> None:
        print(text, flush=True)
        with self.file.open("a") as f:
            f.write(text + "\n")

    def title(self, text: str) -> None:
        self.line(f"\n== {text}")

    def check(self, ok: bool, text: str) -> None:
        self.failed += not ok
        self.line(f"{'PASS' if ok else 'FAIL'}  {text}")

    def seen(self, text: str) -> None:
        self.line(f"SEEN  {text}")


def pids(work: Path, mode: str) -> list[int]:
    file = work / f"{mode}.pids"
    return [int(p) for p in file.read_text().split()] if file.exists() else []


def alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def within(seconds: float, ready: Callable[[], bool]) -> float | None:
    """How long ``ready`` took to hold, or None."""
    start = time.monotonic()
    while time.monotonic() - start < seconds:
        if ready():
            return time.monotonic() - start
        time.sleep(0.05)
    return None


def took(value: float | None) -> str:
    return "never" if value is None else f"{value:.1f}s"


def survivors(work: Path) -> list[str]:
    found = []
    for file in sorted(work.glob("*.pids")):
        found += [f"{file.stem}:{p}" for p in pids(work, file.stem) if alive(p)]
    return found


def owned(work: Path, mode: str, *, stop_timeout: int = 10) -> str:
    return f"""  - name: {mode}
    provider: owned
    probe:
      type: owned-process
      interval: 5
      params:
        start: "{sys.executable} {work}/program.py {mode} --token=ARGSECRET"
        log: {work}/{mode}.log
        env: {{KEY: ENVSECRET}}
        stop_timeout_s: {stop_timeout}
    breaker: {{max_restarts: 2, window_s: 300}}
"""


def write_policy(path: Path, *targets: str) -> None:
    path.write_text("version: 1\ntargets:\n" + "".join(targets))


class Cli:
    """The spero command, with its store in ``work``."""

    def __init__(self, spero: str, work: Path, db: Path) -> None:
        self.spero, self.work = spero, work
        self.log = work / "watch.log"
        self.env = {**os.environ, "SPERO_DATABASE_URL": f"sqlite:///{db}", "NO_COLOR": "1"}

    def run(self, *args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [self.spero, *args], cwd=self.work, env=self.env, capture_output=True, text=True
        )

    def watch(self, policy: Path) -> subprocess.Popen[bytes]:
        return self.start("watch", "--policy", str(policy))

    def start(self, *args: str) -> subprocess.Popen[bytes]:
        with self.log.open("ab") as out:
            return subprocess.Popen(
                [self.spero, *args],
                cwd=self.work,
                env=self.env,
                stdout=out,
                stderr=subprocess.STDOUT,
            )


def lifecycle(spero: str, out: Path, report: Report) -> None:
    report.title("owned processes, from the command line")
    work = out / "lifecycle"
    work.mkdir()
    (work / "program.py").write_text(PROGRAM)
    policy = work / "policy.yaml"
    write_policy(
        policy,
        *(owned(work, m, stop_timeout=1) for m in ("plain", "crash", "clean", "stubborn")),
    )
    cli = Cli(spero, work, work / "state.db")
    where = ("--policy", str(policy))
    watch = cli.watch(policy)
    try:
        report.check(within(15, lambda: bool(pids(work, "plain"))) is not None, "a server starts")
        time.sleep(4)
        n = len(pids(work, "crash"))
        report.check(n == 3, f"a crash loop stops after 1 start and 2 restarts ({n} starts)")
        n = len(pids(work, "clean"))
        report.check(n == 1, f"a clean exit is not restarted ({n} starts)")
        report.check(
            not any(alive(p) for p in pids(work, "kid")), "what a clean exit left behind is stopped"
        )
        report.check(len(pids(work, "plain")) == 1, "the server still runs, started once")

        os.kill(pids(work, "plain")[-1], signal.SIGKILL)
        t = within(8, lambda: len(pids(work, "plain")) == 2)
        report.check(t is not None and t < 2, f"a killed server is restarted ({took(t)})")

        pid = pids(work, "plain")[-1]
        rc = cli.run("stop", "plain", *where).returncode
        t = within(8, lambda: not alive(pid))
        report.check(rc == 0 and t is not None and t < 2, f"spero stop ends it ({took(t)})")
        time.sleep(1.5)
        report.check(len(pids(work, "plain")) == 2, "it stays stopped")
        cli.run("start", "plain", *where)
        t = within(8, lambda: len(pids(work, "plain")) == 3)
        report.check(t is not None, f"spero start brings it back ({took(t)})")
        before = len(pids(work, "crash"))
        cli.run("reset", "crash")
        t = within(8, lambda: len(pids(work, "crash")) > before)
        report.check(t is not None, f"spero reset lets a tripped target start ({took(t)})")
    finally:
        watch.send_signal(signal.SIGTERM)
        rc = watch.wait(30)
    left = survivors(work)
    report.check(rc == 0 and not left, f"SIGTERM ends watch (code {rc}), survivors: {left}")
    text = cli.log.read_text() + (work / "state.db").read_bytes().decode("latin-1")
    report.check(
        not any(s in text for s in ("ENVSECRET", "ARGSECRET")), "no secret in the log or the store"
    )


class Disk:
    """A store location that can be made impossible to write, then writable again."""

    def __init__(self, work: Path) -> None:
        self.path = work / "disk"
        self.path.mkdir()
        self.real = LINUX and os.geteuid() == 0
        self.image = work / "disk.img"
        if self.real:
            with self.image.open("wb") as f:
                f.truncate(8 * 1024 * 1024)
            # -m 0: no blocks reserved for root, which would hide the full disk.
            subprocess.run(["mkfs.ext4", "-q", "-m", "0", str(self.image)], check=True)
            subprocess.run(["mount", "-o", "loop", str(self.image), str(self.path)], check=True)

    def fill(self) -> str:
        if not self.real:
            (self.path / "state.db").chmod(0o444)
            self.path.chmod(0o555)
            return "store made read-only (not a full disk)"
        for size in (65536, 4096, 512, 1):
            with (self.path / "ballast").open("ab", buffering=0) as f:
                try:
                    while f.write(b"x" * size):
                        pass
                except OSError:
                    pass
        os.sync()
        return f"{shutil.disk_usage(self.path).free} bytes free"

    def free(self) -> None:
        if self.real:
            (self.path / "ballast").unlink()
        else:
            self.path.chmod(0o755)
            (self.path / "state.db").chmod(0o644)

    def close(self) -> None:
        if self.real:
            subprocess.run(["umount", str(self.path)], check=False)


def store(spero: str, out: Path, report: Report) -> None:
    work = out / "store"
    work.mkdir()
    disk = Disk(work)
    report.title("a store that cannot be written: " + ("full disk" if disk.real else "read-only"))
    (work / "restart.py").write_text(
        f"open({str(work / 'restarts')!r}, 'a').write('x')\n", encoding="utf-8"
    )
    up = work / "up"
    up.touch()
    policy = work / "policy.yaml"
    write_policy(
        policy,
        f"""  - name: web
    probe: {{type: command, interval: 1, params: {{command: "test -f {up}"}}}}
    remediations:
      - type: respawn
        autonomy: auto
        max_attempts: 1
        params: {{start: "{sys.executable} {work}/restart.py"}}
    breaker: {{max_restarts: 2, window_s: 300}}
""",
    )

    def restarts() -> int:
        file = work / "restarts"
        return len(file.read_text()) if file.exists() else 0

    cli = Cli(spero, work, disk.path / "state.db")
    watch = cli.watch(policy)
    try:
        report.check(within(15, (disk.path / "state.db").exists) is not None, "watch is running")
        time.sleep(2)
        report.seen(disk.fill())
        up.unlink()  # the target goes down while nothing can be saved
        time.sleep(8)
        report.check(restarts() == 0, f"no restart that cannot be counted ({restarts()} seen)")
        report.check(watch.poll() is None, "watch keeps running")
        text = cli.log.read_text()
        report.check("withheld" in text, "the action shows as withheld")
        refused = cli.run("run", "--policy", str(policy))
        report.check(refused.returncode != 0, f"spero run refuses to start: {refused.returncode}")
        report.seen(" ".join((refused.stdout + refused.stderr).split())[-200:])
        disk.free()
        time.sleep(8)
        report.check(restarts() == 2, f"then 2 restarts and the breaker trips ({restarts()} seen)")
    finally:
        watch.send_signal(signal.SIGTERM)
        report.check(watch.wait(30) == 0, "watch stops cleanly")
        if disk.path.stat().st_mode & 0o200 == 0:
            disk.free()
        disk.close()


def stop(spero: str, out: Path, report: Report) -> None:
    report.title("events waiting for the store when watch stops")
    for case in ("unwritable", "back in time", "locked"):
        work = out / f"stop-{case.replace(' ', '-')}"
        work.mkdir()
        disk = Disk(work)
        db = disk.path / "state.db"
        policy = work / "policy.yaml"
        # Counted by the probe itself: what watch prints comes after the write.
        (work / "probe.sh").write_text(f"echo x >> {work}/checks\nexit 1\n")
        write_policy(
            policy,
            f"""  - name: web
    probe: {{type: command, interval: 1, params: {{command: "sh {work}/probe.sh"}}}}
""",
        )
        cli = Cli(spero, work, db)
        watch = cli.watch(policy)
        other = None
        try:
            time.sleep(4)
            if case == "locked":
                other = sqlite3.connect(db, isolation_level=None)
                other.execute("BEGIN IMMEDIATE")
            else:
                disk.fill()
            time.sleep(4)
            if case == "back in time":
                disk.free()
        finally:
            begin = time.monotonic()
            watch.send_signal(signal.SIGTERM)
            rc = watch.wait(30)
            seconds = time.monotonic() - begin
        if other is not None:
            other.execute("ROLLBACK")
            other.close()
        if case == "unwritable":
            disk.free()
        report.check(rc == 0 and seconds < 5, f"{case}: watch ends (code {rc}, {seconds:.1f}s)")
        text = cli.log.read_text()
        seen = len((work / "checks").read_text().split())
        with sqlite3.connect(db) as store_db:
            kept = store_db.execute("select count(*) from events").fetchone()[0]
        lines = [ln for ln in text.splitlines() if "stopped before the store" in ln]
        lost = int(lines[0].split("last events: ")[1].split()[0]) if lines else 0
        report.check(
            kept + lost == seen and len(lines) == (0 if case == "back in time" else 1),
            f"{case}: {seen} events, {kept} stored, {lost} said to be lost",
        )
        store_db.close()
        disk.close()


def fetch(path: str) -> dict[str, object]:
    with urllib.request.urlopen(f"http://127.0.0.1:{PORT}{path}", timeout=20) as answer:
        body: dict[str, object] = json.load(answer)
        return body


def memory(pid: int) -> str:
    status = Path(f"/proc/{pid}/status")
    if not status.exists():
        return "unknown"
    line = next(ln for ln in status.read_text().splitlines() if ln.startswith("VmRSS"))
    return f"{int(line.split()[1]) // 1024} MB"


def serve(spero: str, out: Path, report: Report) -> None:
    report.title("spero serve past the limit on the events kept in memory")
    work = out / "serve"
    work.mkdir()
    policy = work / "policy.yaml"
    # Two events per check: the failure, and the action it suggests.
    targets = [
        f"""  - name: down-{i}
    probe: {{type: command, interval: 1, params: {{command: "false"}}}}
    remediations:
      - {{type: respawn, autonomy: suggest, params: {{start: "true"}}}}
"""
        for i in range(200)
    ]
    write_policy(policy, *targets)
    cli = Cli(spero, work, work / "state.db")
    server = cli.start("serve", "--policy", str(policy), "--port", str(PORT))

    def answers(path: str) -> dict[str, object] | None:
        try:
            return fetch(path)
        except OSError:
            return None

    def dropped() -> int:
        return int(str((answers("/events?limit=1") or {}).get("dropped", -1)))

    try:
        up = within(30, lambda: answers("/health") is not None or server.poll() is not None)
        if up is None or server.poll() is not None:
            report.check(False, "it does not answer, see serve/watch.log")
            return
        report.check(dropped() == 0, "nothing is lost at first")
        t = within(240, lambda: dropped() > 0)
        report.check(t is not None, f"the limit is reached ({took(t)})")
        before = memory(server.pid)
        body = fetch("/events?limit=20000")
        events, first = body["events"], int(str(body["dropped"]))
        assert isinstance(events, list)
        report.check(len(events) == 10_000, f"10,000 events are kept ({len(events)})")
        time.sleep(10)
        report.check(dropped() > first, f"the count goes on ({first}, then {dropped()})")
        n = len(fetch("/events?limit=20000")["events"])  # type: ignore[arg-type]
        report.check(n == 10_000, f"still 10,000 events ({n})")
        report.seen(f"memory at the limit: {before}, 10 s later: {memory(server.pid)}")
        lines = [ln for ln in cli.log.read_text().splitlines() if "lost since the start" in ln]
        report.check(len(lines) in (1, 2), f"the log says so without repeating itself: {lines}")
    finally:
        server.send_signal(signal.SIGTERM)
        report.seen(f"exit code after SIGTERM: {server.wait(30)}")


def sh(*args: str, check: bool = True) -> str:
    done = subprocess.run(args, capture_output=True, text=True)
    if check and done.returncode:
        raise RuntimeError(f"{args[0]} failed: {done.stderr.strip()}")
    return done.stdout


def systemd(spero: str, out: Path, report: Report) -> None:
    """The unit from deploy/, installed the way its header says."""
    prefix = Path("/opt/spero/.venv")
    if not Path(spero).is_relative_to(prefix):
        raise SystemExit(f"the systemd part needs spero installed in {prefix}")
    home = Path("/var/lib/spero")
    if subprocess.run(["id", "spero"], capture_output=True).returncode:
        sh("useradd", "--system", "--home", str(home), "--shell", "/usr/sbin/nologin", "spero")
    sh("install", "-d", "-o", "spero", "-g", "spero", str(home), "/etc/spero")
    shutil.copy(REPO / "deploy" / UNIT, f"/etc/systemd/system/{UNIT}")
    for mode in ("control-group", "mixed"):
        systemd_stop(mode, home, out, report)


def systemd_stop(mode: str, home: Path, out: Path, report: Report) -> None:
    report.title(f"systemctl stop with KillMode={mode}")
    work = home / f"trial-{mode}"
    work.mkdir()
    (work / "program.py").write_text(PROGRAM)
    write_policy(
        Path("/etc/spero/policy.yaml"),
        owned(work, "slow"),
        owned(work, "quick"),
        owned(work, "stubborn", stop_timeout=4),
        f"""  - name: daemon
    probe: {{type: command, interval: 2, params: {{command: "test -f {work}/daemon.ready"}}}}
    remediations:
      - type: respawn
        autonomy: auto
        max_attempts: 1
        params: {{start: "{sys.executable} {work}/program.py launcher"}}
    breaker: {{max_restarts: 2, window_s: 300}}
""",
    )
    sh("chown", "-R", "spero:spero", str(work))
    drop_in = Path(f"/etc/systemd/system/{UNIT}.d")
    drop_in.mkdir(exist_ok=True)
    (drop_in / "trial.conf").write_text(f"[Service]\nKillMode={mode}\n")
    sh("systemctl", "daemon-reload")
    (home / "spero.db").unlink(missing_ok=True)  # the other mode's restarts and exits
    since = f"@{int(time.time())}"
    sh("systemctl", "restart", UNIT)
    programs = ("slow", "quick", "stubborn", "daemon")
    try:
        up = within(30, lambda: all((work / f"{p}.ready").exists() for p in programs))
        report.check(up is not None, f"the unit starts everything ({took(up)})")
        old = pids(work, "slow")
        if old:
            os.kill(old[-1], signal.SIGKILL)
            t = within(8, lambda: len(pids(work, "slow")) == 2)
            report.check(t is not None, f"a killed server is restarted ({took(t)})")
            time.sleep(1)
        starts = {p: len(pids(work, p)) for p in programs}
        begin = time.time()
        sh("systemctl", "stop", UNIT, check=False)
        report.seen(f"systemctl stop took {time.time() - begin:.1f}s")
        left = survivors(work)
        report.check(not left, f"nothing survives: {left}")
        again = {p: len(pids(work, p)) for p in programs}
        report.check(starts == again, f"nothing is restarted during the stop: {starts} {again}")
        for p in ("slow", "daemon"):
            asked, done = (work / f"{p}.term").exists(), (work / f"{p}.done").exists()
            text = "ended on its own terms" if done else "was killed"
            report.seen(f"{p}: {'got SIGTERM' if asked else 'got no SIGTERM'}, {text}")
        # A server told to stop along with Spero must not pass for one that chose to
        # exit, which would keep it down until `spero start`.
        sh("systemctl", "start", UNIT)
        for p in ("slow", "quick", "stubborn"):
            t = within(15, lambda p=p: len(pids(work, p)) > starts[p])
            report.check(t is not None, f"{p} comes back when the unit starts again ({took(t)})")
        sh("systemctl", "stop", UNIT, check=False)
        report.check(not survivors(work), f"nothing survives a second stop: {survivors(work)}")
        result = sh("systemctl", "show", UNIT, "-p", "Result", "-p", "ExecMainStatus")
        report.seen(" ".join(result.split()))
    finally:
        sh("systemctl", "kill", "-s", "SIGKILL", UNIT, check=False)
        sh("systemctl", "reset-failed", UNIT, check=False)
        journal = sh("journalctl", "-u", UNIT, "--since", since, "--no-pager", check=False)
        (out / f"journal-{mode}.txt").write_text(journal)
        (out / f"files-{mode}.txt").write_text(sh("ls", "-la", str(work), check=False))
    report.check(
        not any(s in journal for s in ("ENVSECRET", "ARGSECRET")), "no secret in the journal"
    )


PARTS = {
    "lifecycle": lifecycle,
    "store": store,
    "stop": stop,
    "serve": serve,
    "systemd": systemd,
}


def main() -> int:
    if len(sys.argv) < 3 or not set(sys.argv[3:]) <= set(PARTS):
        print(__doc__)
        return 2
    spero, out = str(Path(sys.argv[1]).absolute()), Path(sys.argv[2]).absolute()
    out.mkdir(parents=True, exist_ok=True)
    report = Report(out)
    version = subprocess.run([spero, "--version"], capture_output=True, text=True).stdout
    report.line(f"{' '.join(version.split()[-2:])} on {platform.platform()}")
    for name in sys.argv[3:] or list(PARTS):
        try:
            PARTS[name](spero, out, report)
        except Exception as exc:  # the other parts are still worth running
            report.check(False, f"{name} did not finish: {type(exc).__name__}: {exc}")
    report.line(f"\n{report.failed} failed")
    return 1 if report.failed else 0


if __name__ == "__main__":
    sys.exit(main())
