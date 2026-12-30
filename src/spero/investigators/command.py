# -#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#
# __creation__ = 2026-12-29
# __author__ = "jndjama (Joy Ndjama)"
# __copyright__ = "Copyright 2026 ALTIKVA."
# __licence__ = "Apache-2.0 (https://www.apache.org/licenses/LICENSE-2.0)"
# -#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#
# Description: Investigator that runs an external program: incident on stdin, report on stdout.

"""An external program as investigator.

The incident is written to its standard input as JSON, and its standard output
has to be one report. It runs without a shell and gets only the environment the
policy gives it, so Spero's own secrets (API keys, store URL, alert channels) do
not reach it unless they are named.

When the investigation ends, is stopped or runs out of time, the program is killed
with its process group. A process that left the group (``setsid``, a daemon, a
container started through a daemon) is out of reach and goes on.
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import shlex
import signal
from collections.abc import Mapping, Sequence
from typing import ClassVar

from spero.investigators.base import Incident, InvalidReport, Investigator, Report
from spero.providers.command import check_env_params

MAX_OUTPUT = 1_000_000  # bytes read from stdout before giving up
_ERROR_TAIL = 500  # bytes of stderr quoted when the program fails


class InvestigationError(Exception):
    """The program could not be run, or did not return a report."""


class CommandInvestigator(Investigator):
    type: ClassVar[str] = "command"

    def __init__(
        self,
        command: str | Sequence[str],
        env: Mapping[str, str] | None = None,
        pass_env: Sequence[str] = (),
        cwd: str | None = None,
    ) -> None:
        check_env_params(env, False)
        if isinstance(command, str):
            try:
                argv = shlex.split(command)
            except ValueError as exc:
                raise TypeError(f"command cannot be split into arguments: {exc}") from None
        else:
            argv = list(command)
        if not argv or not all(isinstance(a, str) for a in argv):
            raise TypeError("command must be a command line or a list of strings")
        if isinstance(pass_env, str) or not all(isinstance(n, str) for n in pass_env):
            raise TypeError("pass_env must be a list of variable names")
        self.argv = argv
        self.env = dict(env or {})
        self.pass_env = tuple(pass_env)
        self.cwd = cwd

    def _environment(self) -> dict[str, str]:
        passed = {n: os.environ[n] for n in self.pass_env if n in os.environ}
        return {**passed, **self.env}

    async def investigate(self, incident: Incident) -> Report:
        program = os.path.basename(self.argv[0])
        try:
            process = await asyncio.create_subprocess_exec(
                *self.argv,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                cwd=self.cwd,
                env=self._environment(),
                start_new_session=True,
            )
        except (OSError, ValueError) as exc:
            reason = exc.strerror if isinstance(exc, OSError) and exc.strerror else str(exc)
            raise InvestigationError(f"could not start {program}: {reason}") from None
        try:
            out, err = await self._talk(process, incident.model_dump_json().encode())
            code = await process.wait()
        finally:
            await _end(process)
        if len(out) > MAX_OUTPUT:
            raise InvestigationError(f"{program} wrote more than {MAX_OUTPUT} bytes")
        if code != 0:
            tail = err.decode(errors="replace").strip()
            raise InvestigationError(f"{program} exited with code {code}: {tail or 'no message'}")
        try:
            return Report.parse(out)
        except InvalidReport as exc:
            raise InvestigationError(f"{program} did not return a valid report: {exc}") from None

    async def _talk(self, process: asyncio.subprocess.Process, data: bytes) -> tuple[bytes, bytes]:
        assert process.stdin is not None
        assert process.stdout is not None
        assert process.stderr is not None

        async def send(stdin: asyncio.StreamWriter) -> None:
            try:
                stdin.write(data)
                await stdin.drain()
                stdin.close()
            except (BrokenPipeError, ConnectionResetError):
                pass  # it does not read its input, which is its choice

        _, out, err = await asyncio.gather(
            send(process.stdin), _read(process.stdout), _tail(process.stderr)
        )
        return out, err


async def _read(stream: asyncio.StreamReader) -> bytes:
    """Everything up to one byte over the limit, which is enough to notice it."""
    data = bytearray()
    while chunk := await stream.read(65536):
        if len(data) <= MAX_OUTPUT:  # keep draining, or the program would block
            data += chunk[: MAX_OUTPUT + 1 - len(data)]
    return bytes(data)


async def _tail(stream: asyncio.StreamReader) -> bytes:
    data = b""
    while chunk := await stream.read(65536):
        data = (data + chunk)[-_ERROR_TAIL:]
    return data


async def _end(process: asyncio.subprocess.Process) -> None:
    """Kill the program, if it still runs, and whatever it left in its group."""
    if hasattr(os, "killpg"):
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.killpg(process.pid, signal.SIGKILL)
    elif process.returncode is None:
        process.kill()
    await process.wait()
