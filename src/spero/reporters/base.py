# -#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#
# __creation__ = 2026-12-30
# __author__ = "jndjama (Joy Ndjama)"
# __copyright__ = "Copyright 2026 ALTIKVA."
# __licence__ = "Apache-2.0 (https://www.apache.org/licenses/LICENSE-2.0)"
# -#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#
# Description: What the readers of agent sessions share: processes, JSON lines, entries.

"""What the readers of agent sessions share: processes, JSON lines, report entries."""

from __future__ import annotations

import contextlib
import hashlib
import hmac
import json
import os
import re
import secrets
import shutil
import subprocess
import time
from collections import deque
from collections.abc import Iterator, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Protocol

# On the first read of a conversation, how much of its end is looked at.
_FIRST_READ = 16 * 1024 * 1024
# The most places where a command is looked for in a command line, and letters hashed.
_MAX_TRIES = 200
_MAX_HASHED = 1_000_000


@dataclass(slots=True, frozen=True)
class Process:
    pid: int
    parent: int
    rss: int  # bytes
    started: float  # epoch seconds, to the second
    terminal: bool
    program: str


@dataclass(slots=True)
class Observed:
    """One session as read here. ``name`` is a folder name and stays out of alerts by default."""

    id: str
    tool: str
    state: str
    waiting_for: str | None = None
    since: float | None = None
    name: str | None = None
    account: str | None = None  # see Accounts
    metrics: dict[str, float] = field(default_factory=dict)

    def entry(self) -> dict[str, object]:
        """The session as the report describes it."""
        out: dict[str, object] = {"id": self.id, "tool": self.tool, "state": self.state}
        if self.waiting_for is not None:
            out["waiting_for"] = self.waiting_for
        if self.since is not None:
            out["since"] = datetime.fromtimestamp(self.since, UTC).isoformat()
        if self.name:
            out["name"] = self.name
        if self.account:
            out["account"] = self.account
        if self.metrics:
            out["metrics"] = self.metrics
        return out


class Reader(Protocol):
    remark: str | None  # what the person who runs the reporter should know, after a read

    def read(self, processes: dict[int, Process], now: float) -> list[Observed]: ...


def processes() -> dict[int, Process]:
    """Every process of the machine, without its arguments, which can hold a password.

    Raises OSError if ``ps`` does not answer.
    """
    try:
        done = subprocess.run(
            ["ps", "-A", "-ww", "-o", "pid=,ppid=,rss=,etime=,tty=,comm="],
            capture_output=True,
            text=True,
            errors="replace",
            timeout=15,
            check=True,
            env={**os.environ, "LC_ALL": "C"},
        )
    except subprocess.SubprocessError as exc:
        raise OSError(f"ps failed: {type(exc).__name__}") from exc
    now = time.time()
    found = {}
    for line in done.stdout.splitlines():
        try:
            pid, parent, rss, etime, tty, program = line.split(None, 5)
            found[int(pid)] = Process(
                int(pid),
                int(parent),
                int(rss) * 1024,
                now - _seconds(etime),
                "?" not in tty,
                os.path.basename(program.strip()),
            )
        except ValueError:
            continue
    if not found:
        raise OSError("ps returned nothing")
    return found


def command_lines(pids: Sequence[int]) -> list[str]:
    """The command lines of these processes. They stay in memory, and only to be compared.

    Never put one in a message, a log or a file.
    """
    if not pids:
        return []
    try:
        done = subprocess.run(
            ["ps", "-ww", "-o", "args=", "-p", ",".join(map(str, pids))],
            capture_output=True,
            text=True,
            errors="replace",
            timeout=15,
        )
    except (OSError, subprocess.SubprocessError):
        return []
    return done.stdout.splitlines()


def open_files(pids: Sequence[int]) -> set[str]:
    """The files these processes hold open, as far as they can be read."""
    if not pids:
        return set()
    if os.path.isdir("/proc/self/fd"):
        found = set()
        for pid in pids:
            with contextlib.suppress(OSError):
                for entry in os.scandir(f"/proc/{pid}/fd"):
                    with contextlib.suppress(OSError):
                        found.add(os.readlink(entry.path))
        return found
    lsof = shutil.which("lsof") or "/usr/sbin/lsof"  # not always in the path of a service
    try:
        done = subprocess.run(
            [lsof, "-w", "-n", "-P", "-l", "-F", "n", "-p", ",".join(map(str, pids))],
            capture_output=True,
            text=True,
            errors="replace",
            timeout=5,
        )
    except (OSError, subprocess.SubprocessError):
        return set()
    return {line[1:] for line in done.stdout.splitlines() if line.startswith("n/")}


def _seconds(etime: str) -> int:
    """``[[dd-]hh:]mm:ss`` in seconds."""
    days, _, rest = etime.rpartition("-")
    total = 0
    for part in rest.split(":"):
        total = total * 60 + int(part)
    return total + int(days or 0) * 86400


def descendants(
    roots: Sequence[int], processes: dict[int, Process], *, include_roots: bool = False
) -> list[Process]:
    """What these processes started, the closest first."""
    children: dict[int, list[int]] = {}
    for p in processes.values():
        children.setdefault(p.parent, []).append(p.pid)
    seen: dict[int, Process] = {}
    queue = deque(roots)
    while queue:
        pid = queue.popleft()
        if pid in seen or pid not in processes:
            continue
        seen[pid] = processes[pid]
        queue += children.get(pid, [])
    return [p for p in seen.values() if include_roots or p.pid not in roots]


class JsonLines:
    """The new objects of a JSON lines file that another program appends to."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self._offset = -1

    def new(self, *needles: bytes) -> Iterator[dict[str, Any]]:
        """Objects of the lines added since the last call that hold one of ``needles``.

        Raises OSError if the file cannot be read.
        """
        with self.path.open("rb") as f:
            size = f.seek(0, os.SEEK_END)
            skip_partial = False
            if self._offset < 0 or size < self._offset:  # first read, or written over
                self._offset = max(0, size - _FIRST_READ)
                skip_partial = self._offset > 0
            f.seek(self._offset)
            for line in f:
                if not line.endswith(b"\n"):
                    break  # still being written
                self._offset += len(line)
                if skip_partial:
                    skip_partial = False
                    continue
                if not any(n in line for n in needles):
                    continue
                try:
                    data = json.loads(line)
                except (ValueError, RecursionError):
                    continue
                if isinstance(data, dict):
                    yield data


def read_json(path: Path) -> dict[str, Any]:
    """The object in a JSON file, empty if there is none to read."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, RecursionError):
        return {}
    return data if isinstance(data, dict) else {}


def state_folder() -> Path:
    """Where the reporter keeps what it needs from one run to the next."""
    state = os.environ.get("XDG_STATE_HOME") or Path.home() / ".local" / "state"
    return Path(state) / "spero"


class Accounts:
    """Gives each account of this machine a number: 1 for the first one seen, then 2.

    Only the number is reported. The file that keeps them in order holds hashes.
    """

    def __init__(self) -> None:
        self.path = state_folder() / "accounts.json"
        self._known: list[str] = []

    def number(self, owner: str) -> str:
        mark = hashlib.sha256(owner.encode()).hexdigest()
        if mark not in self._known:
            kept = read_json(self.path).get("accounts")
            if isinstance(kept, list) and len(kept) >= len(self._known):
                self._known = [str(m) for m in kept]
        if mark not in self._known:
            self._known.append(mark)
            with contextlib.suppress(OSError):  # the numbers then last as long as this run
                self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
                draft = self.path.with_suffix(f".{os.getpid()}")
                draft.write_text(json.dumps({"accounts": self._known}), encoding="utf-8")
                draft.replace(self.path)
        return str(self._known.index(mark) + 1)


def number(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value) if 0 <= value < 2**53 else None


def moment(value: object) -> float | None:
    """An ISO 8601 date with its zone, as epoch seconds."""
    try:
        parsed = datetime.fromisoformat(str(value))
        return parsed.timestamp() if parsed.tzinfo is not None else None
    except (ValueError, OverflowError):
        return None


def label(text: object) -> str | None:
    """Text cut down to what a report accepts in a name."""
    return re.sub(r"[^A-Za-z0-9.]+", "-", str(text)).strip("-")[:64] or None


def folder_name(cwd: object) -> str | None:
    return label(os.path.basename(cwd.rstrip("/"))) if isinstance(cwd, str) else None


def is_under(cwd: object, folders: Sequence[Path]) -> bool:
    if not isinstance(cwd, str) or not cwd:
        return False
    real = Path(os.path.realpath(cwd))
    return any(real.is_relative_to(os.path.realpath(folder)) for folder in folders)


def _letters(text: str) -> str:
    # ps rewrites line breaks and drops quotes: only letters and digits compare.
    return "".join(c for c in re.sub(r"\\0?1[0-5]", "", text) if c.isalnum())


def mark_key() -> bytes:
    """The secret of this machine that goes into every mark, made on first use.

    A plain hash of a short command could be guessed. Raises OSError without a key.
    """
    path = state_folder() / "key"
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    draft = path.with_name(f"key.{os.getpid()}")
    if not path.exists():
        fd = os.open(draft, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        try:
            os.write(fd, secrets.token_bytes(32))
        finally:
            os.close(fd)
        with contextlib.suppress(FileExistsError):  # another program was first
            os.link(draft, path)
        draft.unlink()
    key = path.read_bytes()
    if len(key) != 32:
        raise OSError(f"{path} is not a key")
    return key


def _digest(letters: str, key: bytes) -> str:
    return hmac.digest(key, letters.encode(), "sha256").hex()


def fingerprint(command: object, key: bytes) -> str | None:
    """A mark that recognises a command later without keeping its text."""
    if isinstance(command, list):
        command = " ".join(str(part) for part in command)
    if not isinstance(command, str) or not (letters := _letters(command)):
        return None
    return f"{len(letters)}:{_digest(letters, key)}"


def runs(mark: str, args: str, key: bytes) -> bool:
    """Whether a process command line ends with the command with that fingerprint.

    A shell gets the command as its last argument. A little may follow it, so a few
    other places are tried, fewer for a long command: this runs at every look.
    """
    length, _, digest = mark.partition(":")
    letters, size = _letters(args), int(length)
    last = len(letters) - size
    tries = min(_MAX_TRIES, 1 + _MAX_HASHED // max(size, 1))
    return any(
        hmac.compare_digest(_digest(letters[i : i + size], key), digest)
        for i in range(last, max(-1, last - tries), -1)
    )
