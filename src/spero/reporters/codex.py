# -#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#
# __creation__ = 2026-12-30
# __author__ = "jndjama (Joy Ndjama)"
# __copyright__ = "Copyright 2026 ALTIKVA."
# __licence__ = "Apache-2.0 (https://www.apache.org/licenses/LICENSE-2.0)"
# -#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#
# Description: Reads the Codex sessions of this machine.

"""Reads the Codex sessions of this machine.

Codex writes each session to ``<config>/sessions/<date>/rollout-*.jsonl``: when a turn
starts and ends, the calls to its tools, the token counters, and a reached account limit.
It does not write that it is waiting for a permission. A hook notes that
(``spero.reporters.codex_hook``), and has to be approved in Codex before it runs. Until
then a session with a call under way is ``unknown``: it could be waiting.

Nothing tells when the permission is given, so the process of the command is looked for:
the command lines of what Codex started since the request are compared in memory, and those
of other programs are never read.

Nothing tells either that a session was closed, but Codex keeps the file of an open one
open. A session whose file was seen open and no longer is leaves the list, and Spero notes
it as lost. Where open files cannot be read, one that did nothing for long leaves it too,
unless it waits.

Several sessions can share one Codex server, so no memory is reported.
"""

from __future__ import annotations

import contextlib
import json
import os
import re
import shlex
import sys
import tomllib
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

from spero.reporters.base import (
    Accounts,
    JsonLines,
    Observed,
    Process,
    command_lines,
    descendants,
    fingerprint,
    folder_name,
    is_under,
    mark_key,
    moment,
    number,
    open_files,
    read_json,
    runs,
)
from spero.reporters.codex_hook import notes_folder

TOOL = "codex"
HOOK_MODULE = "spero.reporters.codex_hook"
_EVENT = "PermissionRequest"
# For a session whose file was never seen open:
_IDLE_S = 3600  # an idle one leaves the list after this long
_SILENT_S = 24 * 3600  # and so does one said to be working that writes nothing
# A command starts before what it starts itself, so the first ones are enough.
_MAX_COMPARED = 200
_LIMIT_S = 7 * 24 * 3600  # the longest an account limit holds, when no hour was given
_ROLLOUT = re.compile(r"rollout-.*-([0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12})\.jsonl")
_NOT_A_PERSON = frozenset({"subagent", "guardian_review", "memory_consolidation"})


def hook_command() -> str:
    return shlex.join([sys.executable, "-I", "-m", HOOK_MODULE])


def hook_config() -> dict[str, object]:
    """What ``hooks.json`` needs for permissions to be seen."""
    entry = {"type": "command", "command": hook_command(), "timeout": 5}
    return {"hooks": {_EVENT: [{"hooks": [entry]}]}}


def hook_state(folder: Path) -> str:
    """``missing``, ``unapproved`` or ``ready``.

    Codex also refuses a hook that changed after its approval. It asks again by itself
    then, and that case is not seen here.
    """
    try:
        config = tomllib.loads((folder / "config.toml").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        config = {}
    states = _dict(_dict(config.get("hooks")).get("state"))
    result = "missing"
    for path, data in (
        (folder / "hooks.json", read_json(folder / "hooks.json")),
        (folder / "config.toml", config),
    ):
        groups = _dict(data.get("hooks")).get(_EVENT)
        for g, group in enumerate(groups if isinstance(groups, list) else []):
            handlers = _dict(group).get("hooks")
            for h, handler in enumerate(handlers if isinstance(handlers, list) else []):
                if HOOK_MODULE not in str(_dict(handler).get("command")):
                    continue
                state = _dict(states.get(f"{path}:permission_request:{g}:{h}"))
                if state.get("trusted_hash") and state.get("enabled") is not False:
                    return "ready"
                result = "unapproved"
    return result


def _dict(value: object) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


class Rollout:
    """What the reader keeps of a session file."""

    def __init__(self, path: Path, key: bytes | None) -> None:
        self.key = key
        self.lines = JsonLines(path)
        self.meta = _first_line(path)
        self.turn_at: float | None = None  # start of the turn under way
        self.last_at = 0.0
        self.limited = False
        self.limit_until: float | None = None
        self.size = -1  # of the file at the last read
        self.held = False  # a Codex was seen with the file open
        self.calls: dict[str, tuple[float, str | None]] = {}  # under way: when, and its mark
        self.marks: set[str | None] = set()  # of every call of the turn
        self.answered_at = 0.0  # the last time a call ended
        self.metrics: dict[str, float] = {}

    @property
    def for_a_person(self) -> bool:
        return self.meta.get("thread_source") not in _NOT_A_PERSON

    def update(self, size: int) -> None:
        if size == self.size:
            return
        self.size = size
        for d in self.lines.new(b'"event_msg"', b"_call"):
            payload, at = _dict(d.get("payload")), moment(d.get("timestamp"))
            if at is None:
                continue
            self.last_at = max(self.last_at, at)
            kind = str(payload.get("type"))
            if d.get("type") == "event_msg":
                self._event(kind, payload, at)
            elif d.get("type") == "response_item" and isinstance(payload.get("call_id"), str):
                self._call(kind, payload, at)

    def _event(self, kind: str, payload: dict[str, Any], at: float) -> None:
        if kind in ("task_started", "task_complete", "turn_aborted"):
            self.turn_at = at if kind == "task_started" else None
            self.calls.clear()
            self.marks.clear()
            error = _dict(payload.get("error")).get("codex_error_info")
            self.limited = error == "usage_limit_exceeded"
        elif kind == "token_count":
            limits = _dict(payload.get("rate_limits"))
            windows = [_dict(limits.get(k)) for k in ("primary", "secondary")]
            full = [w for w in windows if (number(w.get("used_percent")) or 0) >= 100]
            self.limit_until = max((number(w.get("resets_at")) or 0 for w in full), default=0)
            info = _dict(payload.get("info"))
            used = number(_dict(info.get("last_token_usage")).get("total_tokens"))
            window = number(info.get("model_context_window"))
            if used is not None and window:
                self.metrics = {"context_tokens": used, "context_limit": window}

    def held_back(self, now: float) -> bool:
        """An account limit still applies."""
        return self.limited and now < (self.limit_until or self.last_at + _LIMIT_S)

    def _call(self, kind: str, payload: dict[str, Any], at: float) -> None:
        if kind.endswith("_output"):
            self.calls.pop(payload["call_id"], None)
            self.answered_at = at
        elif kind.endswith("_call"):
            if self.turn_at is None:  # the turn began before the part that was read
                self.turn_at = at
            mark = _mark(payload, self.key) if self.key else None
            self.calls[payload["call_id"]] = (at, mark)
            self.marks.add(mark)


def _mark(payload: dict[str, Any], key: bytes) -> str | None:
    command: object = payload.get("input")
    try:
        arguments = _dict(json.loads(payload["arguments"]))
        command = arguments.get("cmd", arguments.get("command"))
    except (KeyError, TypeError, ValueError, RecursionError):
        pass
    return fingerprint(command, key)


def _first_line(path: Path) -> dict[str, Any]:
    try:
        with path.open("rb") as f:
            return _dict(_dict(json.loads(f.readline(4 * 1024 * 1024))).get("payload"))
    except (OSError, ValueError, RecursionError):
        return {}


class Codex:
    def __init__(
        self,
        folders: Sequence[Path],
        skip: Sequence[Path] = (),
        notes: Path | None = None,
        command_lines: Callable[[Sequence[int]], list[str]] = command_lines,
        open_files: Callable[[Sequence[int]], set[str]] = open_files,
    ) -> None:
        self.folders = folders
        self.skip = skip
        self.notes = notes or notes_folder()
        self.remark: str | None = None
        self.command_lines = command_lines
        self.open_files = open_files
        self._rollouts: dict[Path, Rollout] = {}
        self._accounts = Accounts()
        self.key: bytes | None = None
        with contextlib.suppress(OSError):  # a request is then over when a call ends
            self.key = mark_key()

    def read(self, processes: dict[int, Process], now: float) -> list[Observed]:
        servers = [p for p in processes.values() if p.program == "codex"]
        # A file last written before every running Codex started is of a Codex that is gone.
        oldest = min((p.started for p in servers), default=float("inf"))
        held = self.open_files([p.pid for p in servers])
        found: dict[str, Observed] = {}
        recent = set()
        for folder in self.folders:
            approved = hook_state(folder) == "ready"
            # Its file with the account also holds its keys, so it is not opened.
            account = self._accounts.number(f"{TOOL}:{folder}")
            for path in (folder / "sessions").glob("*/*/*/rollout-*.jsonl"):
                match = _ROLLOUT.fullmatch(path.name)
                try:
                    stat = path.stat()
                    if match is None or stat.st_mtime + 5 < oldest:
                        continue
                    recent.add(path)
                    rollout = self._rollouts.get(path)
                    if rollout is None:
                        rollout = self._rollouts[path] = Rollout(path, self.key)
                    rollout.update(stat.st_size)
                except OSError:
                    continue
                if not rollout.for_a_person or is_under(rollout.meta.get("cwd"), self.skip):
                    continue
                if os.path.realpath(path) in held:
                    rollout.held = True
                elif rollout.held and held:
                    continue  # closed or killed, whatever other Codex runs
                session = self._session(match[1], rollout, servers, processes, approved, now)
                if session is not None:
                    session.account = account
                    found[session.id] = session
        for path in self._rollouts.keys() - recent:
            del self._rollouts[path]
        self._forget_old_notes({s.id for s in found.values() if s.state == "waiting"}, now)
        return list(found.values())

    def _session(
        self,
        id: str,
        r: Rollout,
        servers: list[Process],
        processes: dict[int, Process],
        approved: bool,
        now: float,
    ) -> Observed | None:
        """The session, or None if it is probably over."""
        s = Observed(id, TOOL, "idle", since=r.last_at, name=folder_name(r.meta.get("cwd")))
        s.metrics = dict(r.metrics)
        if r.turn_at is None:
            if r.held_back(now):
                s.state, s.waiting_for = "waiting", "limit"
            elif not r.held and now - r.last_at > _IDLE_S:
                return None
            return s
        silent = not r.held and now - r.last_at > _SILENT_S
        s.state, s.since = "working", r.turn_at
        if not r.calls:
            return None if silent else s
        notes = self._requests(id)
        if not approved and not notes:
            s.state, s.since = "unknown", min(at for at, _ in r.calls.values())
            return None if silent else s
        under_way = {mark for _, mark in r.calls.values()}
        children = descendants([p.pid for p in servers], processes)
        for at, mark, pid in sorted(notes, key=lambda n: n[0]):
            if at < r.turn_at - 1:
                continue
            if pid is not None and (pid not in processes or processes[pid].started > at + 2):
                return None  # its Codex is gone, others may run
            if mark is None or self.key is None or mark not in r.marks:
                # Asked by a sub-agent, or for something that is not a command.
                pending = at > r.answered_at
            else:
                since = [p for p in children if p.started >= at - 2]
                since = sorted(since, key=lambda p: p.started)[:_MAX_COMPARED]
                pending = mark in under_way and not any(
                    runs(mark, line, self.key)
                    for line in self.command_lines([p.pid for p in since])
                )
            if pending:
                s.state, s.waiting_for, s.since = "waiting", "permission", at
                return s
        return None if silent else s

    def _requests(self, id: str) -> list[tuple[float, str | None, int | None]]:
        try:
            lines = (self.notes / f"{id}.jsonl").read_text(encoding="utf-8").splitlines()
        except OSError:
            return []
        out: list[tuple[float, str | None, int | None]] = []
        for line in lines:
            try:
                d = _dict(json.loads(line))
            except ValueError:
                continue
            at, mark, pid = number(d.get("at")), d.get("mark"), number(d.get("pid"))
            if at is not None:
                valid = isinstance(mark, str) and re.fullmatch(r"\d{1,9}:[0-9a-f]{64}", mark)
                out.append((at, mark if valid else None, int(pid) if pid else None))
        return out

    def _forget_old_notes(self, waiting: set[str], now: float) -> None:
        for path in self.notes.glob("*.jsonl"):
            try:
                if path.stem not in waiting and now - path.stat().st_mtime > _SILENT_S:
                    path.unlink()
            except OSError:
                continue
