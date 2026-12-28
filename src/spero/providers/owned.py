# -#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#
# __creation__ = 2026-12-28
# __author__ = "jndjama (Joy Ndjama)"
# __copyright__ = "Copyright 2026 ALTIKVA."
# __licence__ = "Apache-2.0 (https://www.apache.org/licenses/LICENSE-2.0)"
# -#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#
# Description: Owned processes: the provider that spawns supervised processes, keeps
#              their handles and stops their process groups (POSIX only).

"""The provider that runs processes as their parent.

Unlike ``local``, which runs one command and returns one result, this provider is
long-lived: it keeps a handle on each process it started, is told when it exits,
and stops it with everything it started.

Each child runs in its own session, so its process group holds only itself and its
descendants, and a Ctrl-C in the supervisor's terminal does not reach it. Signals
go to those groups and to nothing else: no process is ever looked up by name or
command line.

A group is stopped once: on request, or as soon as its leader ends for any reason,
taking what the leader left behind with it. It is then forgotten and never
signalled again, since a reaped leader and an empty group free that number for the
system to give to another program.

Nothing here reports the command line or an environment value: results carry the
program name, the PID and the variable names.
"""

from __future__ import annotations

import asyncio
import logging
import os
import signal
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field

from spero.providers.base import Provider
from spero.providers.command import NOT_FOUND_RC, CommandResult, prepare_env

logger = logging.getLogger(__name__)

OWNED = "owned"

_GROUP_POLL_S = 0.02
# How long a group may take to vanish after SIGKILL before it is given up on: a
# process in uninterruptible sleep, or a zombie nobody reaps, can stay for ever.
_KILL_WAIT_S = 2.0


@dataclass(slots=True, frozen=True)
class LaunchSpec:
    """How to start one owned process. ``env`` values may be secrets."""

    argv: tuple[str, ...] = field(repr=False)  # may carry secrets, like env
    log: str
    env: Mapping[str, str] | None = field(default=None, repr=False)
    env_replace: bool = False
    cwd: str | None = None
    stop_timeout_s: float = 10.0

    @property
    def program(self) -> str:
        return os.path.basename(self.argv[0])

    def env_note(self) -> str:
        """The variable names set on the process, never the values."""
        if self.env is None:
            return ""
        mode = "replaced" if self.env_replace else "merged"
        return f" (env {mode}: {', '.join(sorted(self.env)) or 'none'})"


@dataclass(slots=True, eq=False)
class Child:
    """A process this provider started, and the process group it leads."""

    spec: LaunchSpec
    process: asyncio.subprocess.Process
    # Whatever the caller wants to find again, to tell a stale child from a current one.
    tag: object = field(default=None, repr=False)
    started_at: float = 0.0
    # Set once the process has ended *and* its group has been dealt with.
    exit_code: int | None = None  # negative: killed by that signal
    reported: bool = False  # the caller has dealt with the exit
    group_gone: bool = False  # nothing left to signal, ever
    cleanup: asyncio.Task[bool] | None = None
    waiter: asyncio.Task[None] | None = None

    @property
    def pid(self) -> int:
        return self.process.pid

    @property
    def running(self) -> bool:
        return self.process.returncode is None

    @property
    def ended(self) -> bool:
        return self.exit_code is not None

    def describe(self) -> str:
        return f"{self.spec.program} (pid {self.pid})"


@dataclass(slots=True)
class StartResult:
    child: Child | None
    error: str = ""


def describe_exit(code: int) -> str:
    if code >= 0:
        return f"exited with code {code}"
    try:
        name = signal.Signals(-code).name
    except ValueError:
        name = f"signal {-code}"
    return f"was killed by {name}"


def _signal_group(pgid: int, sig: int) -> bool:
    """Send ``sig`` to the group. False when the group no longer exists."""
    try:
        os.killpg(pgid, sig)
    except ProcessLookupError:
        return False
    except PermissionError:
        # It exists and refuses: a member changed user, or (macOS) only an
        # unreaped zombie is left.
        return True
    return True


def _open_log(path: str) -> int:
    """Open the log for appending; a file created here is readable by its owner only."""
    flags = os.O_WRONLY | os.O_APPEND
    try:
        fd = os.open(path, flags | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        return os.open(path, flags | os.O_CREAT, 0o600)
    os.fchmod(fd, 0o600)  # the umask may have removed owner bits
    return fd


def _why(exc: Exception) -> str:
    # The exception text can quote the path or the arguments: keep the reason only.
    reason = getattr(exc, "strerror", None)
    return f"{type(exc).__name__}: {reason}" if reason else type(exc).__name__


class OwnedProvider(Provider):
    """Keeps one child per key (the target name). Use from a single event loop."""

    name = OWNED

    def __init__(self) -> None:
        self._children: dict[str, Child] = {}
        # Every group not dealt with yet, including one being stopped and so no
        # longer in the table: shutdown must not leave that one half done.
        self._groups: set[Child] = set()
        # Told the key of a child that exited on its own.
        self.on_exit: Callable[[str], None] | None = None
        self.closed = False

    async def run(
        self,
        command: str | Sequence[str],
        *,
        timeout: float | None = None,
        retries: int = 0,
        cwd: str | None = None,
        env: Mapping[str, str] | None = None,
        env_replace: bool = False,
    ) -> CommandResult:
        return CommandResult(
            NOT_FOUND_RC, "", "the owned provider runs no commands, it only supervises processes"
        )

    def child(self, key: str) -> Child | None:
        return self._children.get(key)

    async def start(self, key: str, spec: LaunchSpec, *, tag: object = None) -> StartResult:
        """Start the process of ``key``, stopping what is left of its previous one.

        Never raises for a command that cannot be started: the reason comes back.
        """
        await self.stop(key)
        if self.closed:
            return StartResult(None, "supervision is shutting down")
        if os.name != "posix":
            return StartResult(None, "owned processes need a POSIX system")
        try:
            log_fd = _open_log(spec.log)
        except (OSError, ValueError) as exc:
            return StartResult(None, f"cannot open the log file: {_why(exc)}")
        try:
            process = await asyncio.create_subprocess_exec(
                *spec.argv,
                stdin=asyncio.subprocess.DEVNULL,
                stdout=log_fd,
                stderr=log_fd,
                cwd=spec.cwd,
                env=prepare_env(spec.env, spec.env_replace),
                start_new_session=True,
            )
        except (OSError, ValueError) as exc:
            return StartResult(None, _why(exc))
        finally:
            os.close(log_fd)
        child = Child(spec, process, tag=tag, started_at=time.time())
        child.waiter = asyncio.create_task(self._wait(key, child))
        self._children[key] = child
        self._groups.add(child)
        if self.closed:  # shutdown began while the process was being spawned
            await self.stop(key)
            return StartResult(None, "supervision is shutting down")
        return StartResult(child)

    async def _wait(self, key: str, child: Child) -> None:
        code = await child.process.wait()
        await asyncio.shield(self._cleanup(child))
        child.exit_code = code
        # A child being stopped has already left the table: its exit is expected.
        if self._children.get(key) is child and self.on_exit is not None:
            self.on_exit(key)

    async def stop(self, key: str) -> Child | None:
        """Stop the process group of ``key`` and forget it.

        Returns the child when there was still something to stop.
        """
        child = self._children.pop(key, None)
        if child is None or child.group_gone:
            return None
        return child if await asyncio.shield(self._cleanup(child)) else None

    async def close(self) -> dict[str, Child]:
        """Stop every child, all at once, and wait for the stops already under way.

        Returns the children that were still in the table and had to be stopped.
        """
        self.closed = True
        children, self._children = self._children, {}
        live = list(self._groups)
        try:
            signalled = await asyncio.gather(*(self._cleanup(c) for c in live))
        except asyncio.CancelledError:
            for child in live:
                if not child.group_gone:
                    _signal_group(child.pid, signal.SIGKILL)
            raise
        sent = {child for child, was_sent in zip(live, signalled, strict=True) if was_sent}
        return {key: c for key, c in children.items() if c in sent}

    def _cleanup(self, child: Child) -> asyncio.Task[bool]:
        """The one termination of the child's group, started by whoever asks first."""
        if child.cleanup is None:
            child.cleanup = asyncio.create_task(self._terminate(child))
        return child.cleanup

    async def _terminate(self, child: Child) -> bool:
        """SIGTERM the group, then SIGKILL what is left after ``stop_timeout_s``.

        Returns False when the group was already gone.
        """
        # start_new_session makes the child the leader, so its PID names the group.
        sent = _signal_group(child.pid, signal.SIGTERM)
        if sent and not await self._wait_gone(child, child.spec.stop_timeout_s):
            _signal_group(child.pid, signal.SIGKILL)
            if not await self._wait_gone(child, _KILL_WAIT_S):
                logger.warning("process group of %s is still there after SIGKILL", child.describe())
        child.group_gone = True
        self._groups.discard(child)
        return sent

    async def _wait_gone(self, child: Child, timeout: float) -> bool:
        """Wait for the child to be reaped and its group to be empty."""
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        while True:
            if not child.running and not _signal_group(child.pid, 0):
                return True
            if loop.time() >= deadline:
                return False
            await asyncio.sleep(_GROUP_POLL_S)
