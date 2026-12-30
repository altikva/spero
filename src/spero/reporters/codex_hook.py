# -#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#
# __creation__ = 2026-12-30
# __author__ = "jndjama (Joy Ndjama)"
# __copyright__ = "Copyright 2026 ALTIKVA."
# __licence__ = "Apache-2.0 (https://www.apache.org/licenses/LICENSE-2.0)"
# -#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#
# Description: Codex hook: notes that a permission is being asked, without its text.

"""Codex hook: notes that a permission is being asked, without its text.

Codex runs this on ``PermissionRequest`` and waits for it, so it only uses the standard
library. It prints nothing and always succeeds: it must not change what Codex does.
"""

from __future__ import annotations

import contextlib
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path

from spero.reporters.base import fingerprint, mark_key, state_folder

# Codex waits for the hook and gives it 5 seconds. The note matters more than the number.
_PS_S = 2.0


def notes_folder() -> Path:
    return state_folder() / "codex"


def codex_process() -> int | None:
    """The Codex that runs this hook, directly or through a shell."""
    done = subprocess.run(
        ["ps", "-A", "-o", "pid=,ppid=,comm="], capture_output=True, text=True, timeout=_PS_S
    )
    parents: dict[int, tuple[int, str]] = {}
    for line in done.stdout.splitlines():
        with contextlib.suppress(ValueError):
            pid, parent, program = line.split(None, 2)
            parents[int(pid)] = (int(parent), os.path.basename(program.strip()))
    current = os.getppid()
    for _ in range(4):
        above, program = parents.get(current, (0, ""))
        if program == "codex":
            return current
        current = above
    return None


def note(text: str, now: float, pid: int | None = None) -> None:
    data = json.loads(text)
    session = data["session_id"]
    if not re.fullmatch(r"[0-9A-Za-z-]{8,64}", session):
        return
    asked = data.get("tool_input")
    mark = None
    if isinstance(asked, dict):
        with contextlib.suppress(OSError):
            mark = fingerprint(asked.get("command"), mark_key())
    folder = notes_folder()
    folder.mkdir(parents=True, exist_ok=True, mode=0o700)
    line = json.dumps({"at": now, "mark": mark, "pid": pid}) + "\n"
    fd = os.open(folder / f"{session}.jsonl", os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    try:
        os.write(fd, line.encode())
    finally:
        os.close(fd)


if __name__ == "__main__":
    with contextlib.suppress(Exception):
        now = time.time()
        text = sys.stdin.read()
        codex = None
        with contextlib.suppress(OSError, subprocess.SubprocessError):
            codex = codex_process()
        note(text, now, codex)
