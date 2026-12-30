# -#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#
# __creation__ = 2026-12-30
# __author__ = "jndjama (Joy Ndjama)"
# __copyright__ = "Copyright 2026 ALTIKVA."
# __licence__ = "Apache-2.0 (https://www.apache.org/licenses/LICENSE-2.0)"
# -#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#
# Description: What the readers of agent sessions share: processes, JSON lines, entries.
# Description: Tests for `spero report`: Claude Code and Codex readers, hook, sending loop.

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path

import httpx
import pytest
from typer.testing import CliRunner

from spero.cli import app as cli
from spero.config import settings
from spero.core.sessions import parse_report
from spero.reporters import codex as codex_module
from spero.reporters.base import (
    JsonLines,
    Observed,
    Process,
    command_lines,
    fingerprint,
    label,
    mark_key,
    open_files,
    processes,
    runs,
    state_folder,
)
from spero.reporters.claude_code import ClaudeCode
from spero.reporters.codex import Codex, hook_config, hook_state
from spero.reporters.codex_hook import note, notes_folder
from spero.reporters.loop import Reporter, is_local

T0 = 1_800_000_000.0
SECRET = "SECRET-TEXT"


def at(when: float) -> str:
    return datetime.fromtimestamp(when, UTC).isoformat(timespec="milliseconds")[:-6] + "Z"


@pytest.fixture(autouse=True)
def _own_state(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))


def proc(pid: int, program: str, *, parent: int = 1, started: float = T0, mb: int = 100) -> Process:
    return Process(pid, parent, mb * 10**6, started, True, program)


def table(*found: Process) -> dict[int, Process]:
    return {p.pid: p for p in found}


def append(path: Path, *lines: dict[str, object]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a") as f:
        f.writelines(json.dumps(line) + "\n" for line in lines)


# -- Claude Code ---------------------------------------------------------------------


class Claude:
    """A Claude Code folder with one session, process 10."""

    ID = "a0de2aa3-0244-4ac7"

    def __init__(self, tmp_path: Path, skip: tuple[Path, ...] = ()) -> None:
        self.home = tmp_path / "claude"
        self.record = self.home / "sessions" / "10.json"
        self.record.parent.mkdir(parents=True)
        self.talk = self.home / "projects" / "-src-shop" / f"{self.ID}.jsonl"
        self.reader = ClaudeCode([self.home], skip)
        self.procs = table(proc(10, "claude"))

    def set(self, status: str, when: float = T0, **more: object) -> None:
        d = {"pid": 10, "sessionId": self.ID, "cwd": "/src/my shop", "startedAt": T0 * 1000}
        d |= {"status": status, "statusUpdatedAt": when * 1000, **more}
        self.record.write_text(json.dumps(d))

    def answer(self, when: float = T0, tokens: int = 1000, **more: object) -> None:
        usage = {"input_tokens": 10, "cache_read_input_tokens": tokens - 10, "output_tokens": 7}
        message = {"model": "claude-opus-4-8", "usage": usage, "content": SECRET}
        append(self.talk, {"type": "assistant", "timestamp": at(when), "message": message, **more})

    def read(self, now: float = T0) -> list[Observed]:
        return self.reader.read(self.procs, now)

    def one(self, now: float = T0) -> Observed:
        (session,) = self.read(now)
        return session


@pytest.mark.parametrize(
    ("record", "state", "waiting_for"),
    [
        ({"status": "busy"}, "working", None),
        ({"status": "shell"}, "working", None),
        ({"status": "idle"}, "idle", None),
        ({"status": "waiting", "waitingFor": "permission prompt"}, "waiting", "permission"),
        ({"status": "waiting", "waitingFor": "input needed"}, "waiting", "question"),
        ({"status": "waiting", "waitingFor": SECRET}, "waiting", "other"),
        ({"status": "waiting"}, "waiting", "other"),
        ({"status": "brand-new-state"}, "unknown", None),
        ({"status": "idle", "statusUpdatedAt": "yesterday"}, "unknown", None),
        ({"status": None}, "unknown", None),
    ],
)
def test_claude_states(
    tmp_path: Path, record: dict[str, object], state: str, waiting_for: str | None
) -> None:
    c = Claude(tmp_path)
    c.set(**record)  # type: ignore[arg-type]
    s = c.one()
    assert (s.id, s.state, s.waiting_for, s.name) == (c.ID, state, waiting_for, "my-shop")
    assert s.since == (T0 if state != "unknown" else None)


def test_claude_context_and_memory(tmp_path: Path) -> None:
    c = Claude(tmp_path)
    c.set("busy")
    c.procs = table(
        proc(10, "claude"), proc(11, "zsh", parent=10), proc(12, "x", parent=11), proc(13, "y")
    )
    c.answer(tokens=170_000)
    c.answer(tokens=5, isSidechain=True)  # a sub-agent has its own context
    assert c.one().metrics == {
        "rss_bytes": 300_000_000,
        "context_tokens": 170_000,
        "context_limit": 400_000,
    }
    append(c.talk, {"type": "system", "subtype": "compact_boundary"})
    assert "context_tokens" not in c.one().metrics
    c.answer(tokens=20_000)
    (c.home / "settings.json").write_text('{"autoCompactWindow": 150000}')
    metrics = c.one().metrics
    assert (metrics["context_tokens"], metrics["context_limit"]) == (20_000, 150_000)


def test_claude_account_limit(tmp_path: Path) -> None:
    c = Claude(tmp_path)
    c.set("idle")
    limit = {"isApiErrorMessage": True, "error": "rate_limit"}
    c.answer(**limit, quotaLimits={"resetsAt": T0 + 3600})
    assert (c.one().state, c.one().waiting_for) == ("waiting", "limit")
    assert c.one(now=T0 + 3601).state == "idle"
    c.answer(**limit)  # no hour given
    assert c.one(now=T0 + 9999).waiting_for == "limit"
    c.answer()
    assert c.one().state == "idle"


def test_claude_answers_of_a_sub_agent_do_not_count(tmp_path: Path) -> None:
    c = Claude(tmp_path)
    c.answer()
    c.set("idle")
    late = {"type": "assistant", "timestamp": at(T0 + 900), "isSidechain": True, "message": {}}
    append(c.talk.with_suffix("") / "subagents" / "agent-1.jsonl", late)
    append(c.talk, late)  # where older versions wrote them
    assert c.one(T0 + 901).state == "idle"


def test_accounts_are_numbers_that_last(tmp_path: Path) -> None:
    a, b = Claude(tmp_path / "a"), Claude(tmp_path / "b")
    for c, who in ((a, "uuid-a"), (b, "uuid-b")):
        c.set("idle")
        account = {"accountUuid": who, "emailAddress": "someone@example.com"}
        (c.home / ".claude.json").write_text(json.dumps({"oauthAccount": account}))
    limit = {"isApiErrorMessage": True, "error": "rate_limit"}
    a.answer(**limit)
    assert (a.one().account, b.one().account) == ("1", "2")
    b.reader = ClaudeCode([b.home])
    assert b.one().account == "2"  # after a restart
    (a.home / ".claude.json").write_text('{"oauthAccount": {"accountUuid": "uuid-new"}}')
    assert a.one().account == "1"  # the limit was that of the first account
    a.answer(T0 + 1)
    assert a.one().account == "3"
    (kept,) = (tmp_path / "state").rglob("accounts.json")
    assert "uuid" not in kept.read_text()
    assert "@" not in kept.read_text()


def test_claude_a_record_that_stopped_following_the_session_is_not_believed(tmp_path: Path) -> None:
    c = Claude(tmp_path)
    c.set("idle")
    c.answer(T0 + 100)
    assert c.one().state == "idle"
    c.answer(T0 + 200)
    s = c.one()
    assert (s.state, s.since) == ("unknown", T0 + 200)
    c.set("busy")
    assert c.one().state == "working"


def test_claude_ended_or_gone(tmp_path: Path) -> None:
    c = Claude(tmp_path)
    c.set("idle")
    c.one()
    c.record.unlink()  # a clean exit
    c.procs = table(proc(1, "init"))
    assert (c.one(T0 + 5).state, c.one(T0 + 9).since) == ("ended", T0 + 5)
    assert c.read(T0 + 700) == []
    c.set("idle")
    c.procs = table(proc(10, "claude"))
    c.one()
    c.procs = table(proc(1, "init"))  # killed: the record stays
    assert c.read() == []


def test_claude_a_reused_process_number_is_another_program(tmp_path: Path) -> None:
    c = Claude(tmp_path)
    c.set("waiting")
    c.procs = table(proc(10, "vim", started=T0 + 500))
    assert c.read(T0 + 501) == []


def test_claude_running_without_any_record_is_said(tmp_path: Path) -> None:
    c = Claude(tmp_path)
    assert c.read(T0 + 30) == []  # just started
    assert [s.state for s in c.read(T0 + 90)] == ["unknown"]
    c.procs = table(Process(10, 1, 1, T0, False, "claude"))
    assert c.read(T0 + 90) == []


def test_claude_running_from_a_folder_that_is_not_read_is_said(tmp_path: Path) -> None:
    c = Claude(tmp_path)
    c.set("idle")
    c.procs = table(proc(10, "claude"), proc(11, "claude", parent=10))
    assert (len(c.read(T0 + 90)), c.reader.remark) == (1, None)
    c.procs[12] = proc(12, "claude")
    assert [s.id for s in c.read(T0 + 90)] == [c.ID]
    assert c.reader.remark is not None
    assert "1 running" in c.reader.remark
    server = Server(c.read(T0 + 90))
    server.remark = c.reader.remark
    for when in (1, 2, 3):
        server.reporter.look(when)
    assert server.said.count(c.reader.remark) == 1


def test_sessions_under_a_skipped_folder_are_left_out(tmp_path: Path) -> None:
    c = Claude(tmp_path, skip=(tmp_path / "managed",))
    c.set("idle", cwd=str(tmp_path / "managed" / "x"))
    assert c.read(T0 + 90) == []
    c.set("idle", cwd=str(tmp_path / "managed-by-me"))
    assert len(c.read()) == 1


# -- Codex ---------------------------------------------------------------------------


class CodexHome:
    ID = "01a2c8f7-a4bb-7aa3-b4db-177681abb3f6"
    SHELL = "sleep 8 && touch 'x'"

    def __init__(self, tmp_path: Path) -> None:
        self.home = tmp_path / "codex"
        day = self.home / "sessions" / "2026" / "12" / "30"
        self.rollout = day / f"rollout-2026-12-30T22-00-02-{self.ID}.jsonl"
        self.now = T0
        self.procs = table(proc(20, "codex"))
        self.lines = {20: "codex app-server"}  # what `ps` says of each process
        self.asked: set[int] = set()
        self.held: set[str] = set()  # the files open in a Codex
        self.reader = self.restarted()
        self.log("session_meta", id=self.ID, cwd="/src/shop", thread_source="user")

    def restarted(self) -> Codex:
        return Codex(
            [self.home], command_lines=self.command_lines, open_files=lambda pids: self.held
        )

    def command_lines(self, pids: Sequence[int]) -> list[str]:
        self.asked |= set(pids)
        return [self.lines[pid] for pid in pids]

    def run(self, pid: int, line: str, parent: int = 20) -> None:
        self.procs[pid] = proc(pid, "bash", parent=parent, started=self.now)
        self.lines[pid] = line

    def gone(self) -> bool:
        return self.reader.read(self.procs, self.now) == []

    def log(self, kind: str, type: str | None = None, **payload: object) -> None:
        payload |= {"type": type} if type else {}
        append(self.rollout, {"timestamp": at(self.now), "type": kind, "payload": payload})

    def event(self, type: str, **payload: object) -> None:
        self.log("event_msg", type, **payload)

    def call(self, id: str, command: str) -> None:
        self.log(
            "response_item", "function_call", call_id=id, arguments=json.dumps({"cmd": command})
        )

    def output(self, id: str) -> None:
        self.log("response_item", "function_call_output", call_id=id, output=SECRET)

    def ask(self, command: str | None, pid: int | None = 20) -> None:
        asked = {"command": command} if command else {"path": SECRET}
        note(json.dumps({"session_id": self.ID, "tool_input": asked}), self.now, pid)
        os.utime(notes_folder() / f"{self.ID}.jsonl", (self.now, self.now))

    def one(self) -> tuple[str, str | None]:
        os.utime(self.rollout, (self.now, self.now))
        (s,) = self.reader.read(self.procs, self.now)
        self.last = s
        return s.state, s.waiting_for


@pytest.fixture
def codex(tmp_path: Path) -> CodexHome:
    return CodexHome(tmp_path)


def test_codex_a_permission_from_the_request_to_the_end(codex: CodexHome) -> None:
    codex.event("task_started")
    assert codex.one() == ("working", None)
    codex.now += 1
    codex.call("c1", codex.SHELL)
    codex.ask(codex.SHELL)
    assert codex.one() == ("waiting", "permission")
    assert codex.last.since == T0 + 1
    codex.now += 60  # given: nothing is written, but the command runs
    codex.run(21, f"/bin/bash -c {codex.SHELL}")
    assert codex.one() == ("working", None)
    del codex.procs[21]
    codex.output("c1")
    assert codex.one() == ("working", None)
    codex.event("task_complete")
    assert codex.one() == ("idle", None)
    assert codex.last.name == "shop"


def test_codex_another_command_under_way_does_not_hide_the_request(codex: CodexHome) -> None:
    codex.event("task_started")
    codex.call("c1", "make serve")
    codex.call("c2", "git push")
    codex.now += 1
    codex.ask("git push")
    codex.run(21, "bash -c make serve")
    assert codex.one() == ("waiting", "permission")
    codex.output("c2")
    assert codex.one() == ("working", None)


def test_codex_a_request_whose_codex_is_gone(codex: CodexHome) -> None:
    codex.event("task_started")
    codex.call("c1", codex.SHELL)
    codex.ask(codex.SHELL, pid=99)  # killed, while another Codex runs
    assert codex.gone()


def test_codex_a_request_that_is_not_a_command(codex: CodexHome) -> None:
    codex.event("task_started")
    codex.call("c1", "ls")
    codex.output("c1")
    codex.now += 1
    codex.call("c2", "")
    codex.ask(None)
    assert codex.one() == ("waiting", "permission")
    codex.now += 1
    codex.output("c2")
    assert codex.one() == ("working", None)


def test_codex_without_its_hook_a_call_under_way_is_unknown(codex: CodexHome) -> None:
    codex.event("task_started")
    codex.call("c1", "make")
    assert codex.one() == ("unknown", None)
    config = codex.home / "hooks.json"
    assert hook_state(codex.home) == "missing"
    config.write_text(json.dumps(hook_config()))
    assert hook_state(codex.home) == "unapproved"
    (codex.home / "config.toml").write_text(
        f'[hooks.state."{config}:permission_request:0:0"]\ntrusted_hash = "sha256:00"\n'
    )
    assert hook_state(codex.home) == "ready"
    assert codex.one() == ("working", None)


def test_codex_interrupt_limit_and_tokens(codex: CodexHome) -> None:
    codex.event("task_started")
    codex.call("c1", codex.SHELL)
    codex.ask(codex.SHELL)
    codex.event("turn_aborted")
    assert codex.one() == ("idle", None)
    codex.event("task_started")
    used = {"last_token_usage": {"total_tokens": 50100}, "model_context_window": 258400}
    codex.event("token_count", info=used)
    codex.event("token_count", info=None)
    codex.event("task_complete", error={"codex_error_info": "usage_limit_exceeded"})
    assert codex.one() == ("waiting", "limit")
    assert codex.last.metrics == {"context_tokens": 50100, "context_limit": 258400}
    codex.event("task_started")
    assert codex.one() == ("working", None)


def test_codex_that_is_over_leaves_the_list(codex: CodexHome) -> None:
    codex.event("task_started")
    codex.event("task_complete")
    codex.procs = table(proc(20, "codex", started=T0 + 100))  # restarted since
    assert codex.gone()
    codex.procs = table(proc(20, "codex"))
    assert codex.one() == ("idle", None)
    codex.now = T0 + 3601
    assert codex.gone()
    codex.event("task_started")
    assert codex.one() == ("working", None)
    codex.now += 25 * 3600
    assert codex.gone()


def test_codex_whose_file_was_let_go_is_over(codex: CodexHome) -> None:
    codex.procs[40] = proc(40, "codex", started=T0 - 9999)  # another one, older
    codex.event("task_started")
    codex.call("c1", "make")
    codex.held = {"/dev/null", os.path.realpath(codex.rollout)}
    assert codex.one() == ("unknown", None)
    codex.now += 30 * 3600
    assert not codex.gone()  # open, so not over
    codex.held = set()  # they could not be read this time
    assert not codex.gone()
    codex.held = {"/dev/null"}
    assert codex.gone()


def test_open_files_of_this_process(tmp_path: Path) -> None:
    path = tmp_path / "f"
    with path.open("w"):
        assert os.path.realpath(path) in open_files([os.getpid()])
    assert os.path.realpath(path) not in open_files([os.getpid()])
    assert open_files([]) == set()


@pytest.mark.parametrize("again", [False, True], ids=["same run", "reporter restarted"])
def test_codex_that_waits_stays_in_the_list(codex: CodexHome, again: bool) -> None:
    codex.event("task_started")
    codex.call("c1", codex.SHELL)
    codex.ask(codex.SHELL)
    assert codex.one() == ("waiting", "permission")
    for _ in range(3):
        codex.now += 2 * 24 * 3600
        if again:
            codex.reader = codex.restarted()
        (s,) = codex.reader.read(codex.procs, codex.now)
        assert (s.state, s.waiting_for, s.since) == ("waiting", "permission", T0)


def test_codex_account_limit_until_its_hour(codex: CodexHome) -> None:
    def reach(resets_at: int | None) -> None:
        window = {"used_percent": 100.0, "resets_at": resets_at}
        codex.event("task_started")
        codex.event("token_count", rate_limits={"primary": window, "secondary": None})
        codex.event("task_complete", error={"codex_error_info": "usage_limit_exceeded"})

    reach(int(T0) + 2 * 3600)
    codex.one()
    codex.now += 7000
    (s,) = codex.reader.read(codex.procs, codex.now)
    assert s.waiting_for == "limit"
    codex.now += 300
    assert codex.gone()
    reach(None)
    codex.one()
    codex.now += 6 * 24 * 3600
    assert not codex.gone()


def test_codex_compares_a_bounded_number_of_processes(codex: CodexHome) -> None:
    codex.event("task_started")
    codex.call("c1", codex.SHELL)
    codex.ask(codex.SHELL)
    codex.run(21, f"bash -c {codex.SHELL}")
    codex.now += 1
    for pid in range(1000, 2000):
        codex.run(pid, "cc -c x.c", parent=21)
    assert codex.one() == ("working", None)
    assert len(codex.asked) == 200


def test_codex_a_busy_build_does_not_hide_the_approved_command(codex: CodexHome) -> None:
    codex.event("task_started")
    codex.call("c1", "make")
    codex.call("c2", codex.SHELL)
    codex.ask(codex.SHELL)
    codex.run(21, "bash -c make")
    for pid in range(1000, 2000):
        codex.run(pid, "cc -c x.c", parent=21)
    assert codex.one() == ("waiting", "permission")
    codex.now += 60
    codex.run(22, f"bash -c {codex.SHELL}")
    assert codex.one() == ("working", None)


def test_codex_reads_only_the_commands_it_started_since_the_request(codex: CodexHome) -> None:
    codex.run(21, "bash -c old")
    codex.now += 60
    codex.event("task_started")
    codex.call("c1", codex.SHELL)
    codex.one()
    assert codex.asked == set()  # nothing to compare
    codex.ask(codex.SHELL)
    codex.run(22, "bash -c new")
    codex.run(30, f"mysql --password={SECRET}", parent=1)
    codex.one()
    assert codex.asked == {22}


def test_codex_sessions_of_sub_agents_are_not_listed(codex: CodexHome) -> None:
    other = codex.rollout.with_name(codex.rollout.name.replace("01a2c8f7", "01a2c8f8"))
    meta = {"id": "x", "thread_source": "subagent"}
    append(other, {"timestamp": at(T0), "type": "session_meta", "payload": meta})
    codex.event("task_started")
    codex.one()


def test_the_hook_keeps_no_text_and_never_fails(tmp_path: Path) -> None:
    def run(text: str) -> None:
        done = subprocess.run(
            [sys.executable, "-m", codex_module.HOOK_MODULE],
            input=text,
            capture_output=True,
            text=True,
            env={"XDG_STATE_HOME": str(tmp_path), "PYTHONPATH": ":".join(sys.path)},
        )
        assert (done.returncode, done.stdout, done.stderr) == (0, "", "")

    run("not json")
    run(json.dumps({"session_id": "../../etc/passwd", "tool_input": {}}))
    assert list(tmp_path.rglob("*.jsonl")) == []
    run(json.dumps({"session_id": CodexHome.ID, "tool_input": {"command": f"echo {SECRET}"}}))
    (written,) = tmp_path.rglob("*.jsonl")
    assert SECRET not in written.read_text()
    assert written.stat().st_mode & 0o077 == 0


def test_the_hook_loads_nothing_heavy() -> None:
    # Codex waits for it.
    code = "import sys, spero.reporters.codex_hook; print('httpx' in sys.modules, "
    code += "'pydantic' in sys.modules, 'sqlalchemy' in sys.modules)"
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True)
    assert out.stdout.split() == ["False"] * 3


# -- shared --------------------------------------------------------------------------


def test_fingerprint_recognises_a_command_in_a_process() -> None:
    key = mark_key()
    assert key == mark_key()
    mark = fingerprint("cat <<'E'\nhello $USER\nE", key)
    assert mark is not None
    assert "hello" not in mark
    assert runs(mark, "/bin/bash -lc cat <<'E' hello $USER E", key)
    assert runs(mark, "/bin/bash -lc cat <<'E'\\012hello $USER\\012E", key)
    assert not runs(mark, "/bin/bash -lc cat <<'E' hello E", key)
    assert fingerprint("  ", key) is fingerprint(None, key) is None
    assert mark != fingerprint("cat <<'E'\nhello $USER\nE", b"another machine")
    assert (state_folder() / "key").stat().st_mode & 0o777 == 0o600


def test_looking_for_a_long_command_is_bounded() -> None:
    key = mark_key()
    long = "a" * 60_000
    mark = fingerprint(long, key)
    assert mark is not None
    assert runs(mark, f"bash -c {long}", key)
    began = time.perf_counter()
    assert not runs(mark, "b" * 120_000, key)
    assert time.perf_counter() - began < 0.5


def test_the_hook_does_not_wait_for_a_slow_ps(tmp_path: Path) -> None:
    slow = tmp_path / "bin" / "ps"
    slow.parent.mkdir()
    slow.write_text("#!/bin/sh\nexec sleep 20\n")
    slow.chmod(0o755)
    asked = {"session_id": CodexHome.ID, "tool_input": {"command": "ls"}}
    began = time.monotonic()
    done = subprocess.run(
        [sys.executable, "-I", "-m", codex_module.HOOK_MODULE],
        input=json.dumps(asked),
        env={**os.environ, "PATH": f"{slow.parent}:{os.environ['PATH']}"},
        text=True,
        timeout=20,
    )
    assert time.monotonic() - began < 4.5
    assert done.returncode == 0
    (written,) = notes_folder().iterdir()
    assert json.loads(written.read_text())["pid"] is None


def test_json_lines_reads_only_what_is_new(tmp_path: Path) -> None:
    path = tmp_path / "f.jsonl"
    lines = JsonLines(path)
    append(path, {"a": 1}, {"b": 1})
    assert list(lines.new(b'"a"')) == [{"a": 1}]
    with path.open("a") as f:
        f.write('{"a": 2')
    assert list(lines.new(b'"a"')) == []  # half a line
    with path.open("a") as f:
        f.write('}\n["a"]\n{"a" oops\n')
    assert list(lines.new(b'"a"')) == [{"a": 2}]
    path.write_text('{"a": 3}\n')  # written over
    assert list(lines.new(b'"a"')) == [{"a": 3}]


def test_processes_keeps_no_argument(monkeypatch: pytest.MonkeyPatch) -> None:
    with subprocess.Popen(["sleep", "30.123"]) as p:
        try:
            assert "30.123" not in repr(processes()[p.pid])
            assert command_lines([p.pid]) == ["sleep 30.123"]
        finally:
            p.kill()
    assert command_lines([]) == []
    monkeypatch.setenv("PATH", "")
    assert command_lines([os.getpid()]) == []
    with pytest.raises(OSError, match="ps"):
        processes()


def test_processes_sees_this_one() -> None:
    me = processes()[os.getpid()]
    assert me.rss > 10**6
    assert me.parent == os.getppid()


@pytest.mark.parametrize(
    ("text", "expected"), [("my_shop (2)", "my-shop-2"), ("é", None), ("a" * 80, "a" * 64)]
)
def test_label(text: str, expected: str | None) -> None:
    assert label(text) == expected


# -- sending -------------------------------------------------------------------------


class Server:
    def __init__(self, sessions: list[Observed]) -> None:
        self.status = 200
        self.got: list[dict[str, object]] = []
        self.said: list[str] = []
        self.sessions = sessions
        self.remark: str | None = None
        self.reporter = Reporter(
            [self],
            url="http://127.0.0.1:1/",
            token="t0ken",
            say=self.said.append,
            transport=httpx.MockTransport(self.answer),
            list_processes=dict,
        )

    def read(self, processes: dict[int, Process], now: float) -> list[Observed]:
        return list(self.sessions)

    def answer(self, request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/sessions/report"
        assert request.headers["authorization"] == "Bearer t0ken"
        self.got.append(json.loads(request.content))
        return httpx.Response(self.status, json={"accepted": 1, "refused": []})


def test_sends_on_a_change_and_every_minute() -> None:
    s = Observed("a", "codex", "idle", metrics={"rss_bytes": 1})
    server = Server([s])
    look = server.reporter.look
    look(100)
    s.metrics = {"rss_bytes": 2}
    look(102)
    assert len(server.got) == 1  # a number that moves is not a change
    s.state = "waiting"
    look(104)
    assert len(server.got) == 2
    look(154)
    assert len(server.got) == 3
    assert server.said == ["reporting to http://127.0.0.1:1/sessions/report"]


def test_a_server_that_does_not_answer_is_said_once_and_tried_again() -> None:
    server = Server([Observed("a", "codex", "idle")])
    server.status = 401
    for now in range(100, 130, 2):
        server.reporter.look(now)
    assert len(server.got) == 3
    assert len(server.said) == 1
    assert "spero token add" in server.said[0]
    server.status = 200
    server.reporter.look(130)
    assert len(server.said) == 2


def test_sends_nothing_when_the_sessions_cannot_be_read() -> None:
    server = Server([])

    def broken() -> dict[int, Process]:
        raise OSError("ps failed")

    server.reporter.list_processes = broken
    server.reporter.look(100)
    assert server.got == []
    assert "ps failed" in server.said[0]


def test_what_is_sent_fits_the_format(tmp_path: Path) -> None:
    c = Claude(tmp_path)
    c.set("waiting", waitingFor="permission prompt")
    c.answer()
    server = Server(c.read())
    server.reporter.look(1)
    accepted, refused, _ = parse_report(server.got[0])
    assert (len(accepted), refused, accepted[0].account) == (1, [], "1")
    assert SECRET not in json.dumps(server.got)
    server.reporter.names = False
    assert "my-shop" not in json.dumps(server.reporter.report())


def test_is_local() -> None:
    assert is_local("http://127.0.0.1:8800")
    assert is_local("http://localhost")
    assert is_local("http://[::1]:1")
    assert not is_local("http://127.0.0.1.example.com")


def test_report_command(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    c = Claude(tmp_path)
    # Not the real ones: agents may be running where the tests do.
    monkeypatch.setitem(Reporter.__init__.__kwdefaults__, "list_processes", lambda: {})
    run = CliRunner().invoke
    nowhere = ["--claude-dir", str(c.home), "--codex-dir", str(tmp_path / "none")]
    printed = run(cli, ["report", "--print", *nowhere])
    assert json.loads(printed.stdout[printed.stdout.index("{") :])["sessions"] == []
    monkeypatch.setattr(settings, "report_token", "")
    assert run(cli, ["report", *nowhere]).exit_code == 1
    assert "codex_hook" in run(cli, ["report", "--codex-hook"]).stdout
