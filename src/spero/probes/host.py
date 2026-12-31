# -#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#
# __creation__ = 2026-06-03
# __author__ = "jndjama (Joy Ndjama)"
# __copyright__ = "Copyright 2026 ALTIKVA."
# __licence__ = "Apache-2.0 (https://www.apache.org/licenses/LICENSE-2.0)"
# -#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#
# Description: Host probes: process, systemd, port, disk.

"""Host probes: process, systemd, port, disk.

Each probe is read-only and speaks to the target only through ``provider.run``,
using argv-style commands (no shell): ``pgrep`` / ``systemctl is-active`` /
``ss`` or ``netstat`` (and ``ss -p`` or ``lsof`` plus ``ps`` to name a port's
holder) / ``df``, never a ``ps | awk`` pipeline or a grep over localized output.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass
from typing import ClassVar

from spero.probes.base import Probe, ProbeResult
from spero.providers.base import Provider
from spero.providers.command import NOT_FOUND_RC

_PGREP_NO_MATCH_RC = 1


class ProcessProbe(Probe):
    """Healthy iff at least one process matches.

    ``pgrep`` exits 1 when nothing matched. Any other failure (missing binary,
    process list refused, timeout, lost connection) means the processes could not
    be listed, which is not the same as "not running": the target is reported as
    not read, and a respawn cannot start a second copy of a process that is alive.
    """

    type: ClassVar[str] = "process"

    def __init__(self, name: str, user: str | None = None) -> None:
        self.pattern = name
        self.user = user

    async def check(self, provider: Provider) -> ProbeResult:
        cmd = ["pgrep", "-f"]
        if self.user:
            cmd = ["pgrep", "-u", self.user, "-f"]
        cmd.append(self.pattern)
        r = await provider.run(cmd, timeout=15)
        if r.ok:
            pids = r.stdout.split()
            return ProbeResult(True, f"{len(pids)} process(es) matching {self.pattern!r}")
        if r.returncode == _PGREP_NO_MATCH_RC:
            return ProbeResult(False, f"no process matching {self.pattern!r}")
        reason = r.stderr.strip() or f"rc={r.returncode}"
        return ProbeResult.unread(f"could not list processes with pgrep: {reason}")


class SystemdProbe(Probe):
    """Healthy iff ``systemctl is-active`` reports active.

    It prints the state of the unit whatever that is. Nothing printed means that
    systemd was not reached.
    """

    type: ClassVar[str] = "systemd"

    def __init__(self, unit: str) -> None:
        self.unit = unit

    async def check(self, provider: Provider) -> ProbeResult:
        r = await provider.run(["systemctl", "is-active", self.unit], timeout=15)
        state = r.stdout.strip()
        if not r.ok and not state:
            reason = r.stderr.strip() or f"rc={r.returncode}"
            return ProbeResult.unread(f"could not read {self.unit} with systemctl: {reason}")
        return ProbeResult(r.ok, f"{self.unit} is {state or 'active'}")


class PortProbe(Probe):
    """Healthy iff something is listening on the TCP port.

    Asks ``ss -ltnH`` and falls back to ``netstat -an`` where ``ss`` is missing
    (macOS, BSD, minimal Linux images). ``netstat`` lists every listening socket
    without privileges on both macOS and Linux, unlike ``lsof``, which only shows
    the calling user's processes. The tool that answered is remembered, so later
    checks go straight to it. When neither exists the result says the sockets
    could not be queried, which is not the same as "nothing listening".

    ``expect`` also checks who holds the port: a regular expression searched in
    the holder's command line (like ``pgrep -f``), or the PID of the process that
    should hold it. The holder comes from ``ss -ltnpH`` or, where ``ss`` is
    missing, ``lsof``, and its command line from ``ps``. Results name the
    holder by PID and short name only: the command line may carry secrets, so
    it is used for the match and nowhere else. Three states follow:
    ``free`` (nothing listening, remediable as usual), ``held_expected``
    (healthy) and ``held_other``. The last one is not remediable: restarting the
    expected process cannot bind the port, and killing whatever holds it is not
    a call Spero makes alone. A holder Spero cannot see (another user's socket
    without privileges) counts as ``held_other``.
    """

    type: ClassVar[str] = "port"

    def __init__(self, port: int, host: str | None = None, expect: str | int | None = None) -> None:
        self.port = int(port)
        self.host = host
        self.expect = expect
        self._expect_pid: int | None = None
        self._expect_re: re.Pattern[str] | None = None
        if expect is not None:
            # TypeError so build_probe reports it as bad params at policy load.
            if isinstance(expect, bool) or not isinstance(expect, str | int):
                raise TypeError("expect must be a command pattern (string) or a PID (integer)")
            if isinstance(expect, int):
                if expect <= 0:
                    raise TypeError(f"expect PID must be positive, got {expect}")
                self._expect_pid = expect
            else:
                try:
                    self._expect_re = re.compile(expect)
                except re.error as exc:
                    raise TypeError(f"expect is not a valid pattern: {exc}") from None
        self._tool: _SocketTool | None = None
        self._owner_tool: _OwnerTool | None = None

    async def check(self, provider: Provider) -> ProbeResult:
        failed = await self._query_listening(provider)
        if failed is not None:
            return failed
        if self.expect is None:
            return ProbeResult(True, f"listening on port {self.port}", state="listening")
        return await self._check_holder(provider)

    async def _query_listening(self, provider: Provider) -> ProbeResult | None:
        """None when something listens on the port, else the failed result."""
        tools = [self._tool] if self._tool is not None else list(_SOCKET_TOOLS)
        for tool in tools:
            r = await provider.run(list(tool.argv), timeout=15)
            if r.returncode == NOT_FOUND_RC:
                continue
            if not r.ok:
                return ProbeResult.unread(
                    f"could not query listening sockets with {tool.name}: {r.stderr.strip()}"
                )
            self._tool = tool
            if tool.listening_on(r.stdout, self.port, self.host):
                return None
            return ProbeResult(False, f"nothing listening on port {self.port}", state="free")
        self._tool = None
        names = " or ".join(t.name for t in _SOCKET_TOOLS)
        return ProbeResult.unread(
            f"cannot query listening sockets: {names} not found on the target"
        )

    async def _check_holder(self, provider: Provider) -> ProbeResult:
        holders, why = await self._query_holders(provider)
        if not holders:
            return ProbeResult(
                False,
                f"port {self.port} held by a process spero cannot identify ({why}), "
                f"expected {self._expect_text()}",
                state="held_other",
                remediable=False,
            )
        holders = await _with_command_lines(provider, holders)
        expected = [h for h in holders if self._is_expected(h)]
        if expected:
            return ProbeResult(
                True,
                f"port {self.port} held by the expected process ({_describe(expected)})",
                state="held_expected",
            )
        return ProbeResult(
            False,
            f"port {self.port} held by another process ({_describe(holders)}), "
            f"expected {self._expect_text()}",
            state="held_other",
            remediable=False,
        )

    async def _query_holders(self, provider: Provider) -> tuple[list[_Holder], str]:
        """The processes holding the port, or none and the reason they are unknown."""
        tools = [self._owner_tool] if self._owner_tool is not None else list(_OWNER_TOOLS)
        for tool in tools:
            r = await provider.run(tool.argv(self.port), timeout=15)
            if r.returncode == NOT_FOUND_RC:
                continue
            if r.returncode not in tool.ok_codes:
                return [], f"{tool.name} failed: {r.stderr.strip() or f'rc={r.returncode}'}"
            self._owner_tool = tool
            holders = tool.parse(r.stdout, self.port, self.host)
            return holders, f"no owner visible to {tool.name}; it may need privileges"
        self._owner_tool = None
        names = " or ".join(t.name for t in _OWNER_TOOLS)
        return [], f"{names} not found on the target to name the owner"

    def _is_expected(self, holder: _Holder) -> bool:
        if self._expect_pid is not None:
            return holder.pid == self._expect_pid
        assert self._expect_re is not None
        return bool(self._expect_re.search(holder.cmdline or holder.name))

    def _expect_text(self) -> str:
        if self._expect_pid is not None:
            return f"pid {self._expect_pid}"
        return f"a process matching {self.expect!r}"


class DiskProbe(Probe):
    """Healthy iff filesystem usage at ``path`` is at or below ``threshold_pct``.

    Measures filesystem usage, not hardware health. This is the probe the
    predictive layer forecasts against.
    """

    type: ClassVar[str] = "disk"

    def __init__(self, path: str, threshold_pct: int = 90) -> None:
        self.path = path
        self.threshold_pct = int(threshold_pct)

    async def check(self, provider: Provider) -> ProbeResult:
        r = await provider.run(["df", "-P", self.path], timeout=15)
        if not r.ok:
            return ProbeResult.unread(f"df failed for {self.path}: {r.stderr.strip()}")
        used = _parse_df_use_pct(r.stdout)
        if used is None:
            return ProbeResult.unread(f"could not parse df output for {self.path}")
        healthy = used <= self.threshold_pct
        return ProbeResult(healthy, f"{self.path} at {used}% (threshold {self.threshold_pct}%)")


def _bind_matches(bind: str, host: str | None) -> bool:
    return host is None or bind in (host, "*", "0.0.0.0", "[::]", "::")


def _listening_on(ss_output: str, port: int, host: str | None) -> bool:
    """Scan `ss -ltnH` output for a listening socket on the given port."""
    suffix = f":{port}"
    for line in ss_output.splitlines():
        cols = line.split()
        if len(cols) < 4:
            continue
        local = cols[3]  # Local Address:Port
        if local.endswith(suffix) and _bind_matches(local[: -len(suffix)], host):
            return True
    return False


def _listening_on_netstat(netstat_output: str, port: int, host: str | None) -> bool:
    """Scan `netstat -an` output for a TCP socket in LISTEN state on the given port.

    Linux writes the local address as ``0.0.0.0:8080`` or ``:::8080``; macOS and
    the BSDs write ``*.8080``, ``127.0.0.1.8080`` or ``::1.8080``.
    """
    for line in netstat_output.splitlines():
        cols = line.split()
        if len(cols) < 6 or not cols[0].startswith("tcp") or cols[-1] != "LISTEN":
            continue
        local = cols[3]
        cut = max(local.rfind(":"), local.rfind("."))
        if cut < 0 or local[cut + 1 :] != str(port):
            continue
        if _bind_matches(local[:cut], host):
            return True
    return False


@dataclass(frozen=True, slots=True)
class _SocketTool:
    name: str
    argv: tuple[str, ...]
    listening_on: Callable[[str, int, str | None], bool]


_SOCKET_TOOLS: tuple[_SocketTool, ...] = (
    _SocketTool("ss", ("ss", "-ltnH"), _listening_on),
    _SocketTool("netstat", ("netstat", "-an"), _listening_on_netstat),
)


@dataclass(frozen=True, slots=True)
class _Holder:
    """A process holding a listening socket.

    ``name`` is the short name from ``ss`` or ``lsof`` (the kernel's ``comm``) and
    is the only one shown in results. ``cmdline`` is the full command line from
    ``ps``, empty when unknown. It can carry another user's secrets
    (``--password=...``, a URL with credentials), so it only feeds the ``expect``
    match and never reaches a detail, an event or an alert.
    """

    pid: int
    name: str
    cmdline: str = ""


_SS_USER = re.compile(r'\("((?:[^"\\]|\\.)*)",pid=(\d+)')


def _holders_ss(ss_output: str, port: int, host: str | None) -> list[_Holder]:
    """Holders of the port from `ss -ltnpH` output.

    The process column reads ``users:(("nginx",pid=812,fd=6),("nginx",pid=813,fd=6))``.
    ``ss`` leaves it out for sockets of other users when run without privileges,
    which yields no holder rather than a wrong one.
    """
    suffix = f":{port}"
    holders: dict[int, _Holder] = {}
    for line in ss_output.splitlines():
        cols = line.split(maxsplit=5)
        if len(cols) < 4:
            continue
        local = cols[3]
        if not (local.endswith(suffix) and _bind_matches(local[: -len(suffix)], host)):
            continue
        for name, pid in _SS_USER.findall(line):
            holders.setdefault(int(pid), _Holder(int(pid), name))
    return list(holders.values())


def _holders_lsof(lsof_output: str, port: int, host: str | None) -> list[_Holder]:
    """Holders of the port from `lsof -nP -iTCP:<port> -sTCP:LISTEN -Fpcn` output.

    Field output: a ``p<pid>`` line opens each process, ``c<command>`` names it,
    and each of its sockets follows as ``f<fd>`` then ``n<address>:<port>``.
    """
    holders: dict[int, _Holder] = {}
    pid: int | None = None
    command = ""
    for line in lsof_output.splitlines():
        if not line:
            continue
        field, value = line[0], line[1:]
        if field == "p":
            pid = int(value) if value.isdigit() else None
            command = ""
        elif field == "c":
            command = value
        elif field == "n" and pid is not None:
            bind, sep, sock_port = value.rpartition(":")
            if sep and sock_port == str(port) and _bind_matches(bind, host):
                holders.setdefault(pid, _Holder(pid, command))
    return list(holders.values())


@dataclass(frozen=True, slots=True)
class _OwnerTool:
    name: str
    argv: Callable[[int], list[str]]
    parse: Callable[[str, int, str | None], list[_Holder]]
    # lsof exits 1 when it lists nothing, which here means "no visible owner".
    ok_codes: tuple[int, ...] = (0,)


_OWNER_TOOLS: tuple[_OwnerTool, ...] = (
    _OwnerTool("ss", lambda _port: ["ss", "-ltnpH"], _holders_ss),
    _OwnerTool(
        "lsof",
        lambda port: ["lsof", "-nP", f"-iTCP:{port}", "-sTCP:LISTEN", "-Fpcn"],
        _holders_lsof,
        ok_codes=(0, 1),
    ),
)


async def _with_command_lines(provider: Provider, holders: list[_Holder]) -> list[_Holder]:
    """Add each holder's full command line, from ``ps``, for the ``expect`` match.

    ``ss`` and ``lsof`` give the kernel's short name (15 characters on Linux), so
    a pattern written against the command line would miss. The command line is
    kept apart from the name and is never put in a result: it may hold secrets.
    When ``ps`` is not there or fails, the match falls back to the short name.
    """
    pids = ",".join(str(h.pid) for h in holders)
    r = await provider.run(["ps", "-o", "pid=,args=", "-p", pids], timeout=15)
    if not r.ok:
        return holders
    args: dict[int, str] = {}
    for line in r.stdout.splitlines():
        pid, _, cmdline = line.strip().partition(" ")
        if pid.isdigit() and cmdline.strip():
            args[int(pid)] = cmdline.strip()
    return [_Holder(h.pid, h.name, args.get(h.pid, "")) for h in holders]


def _describe(holders: list[_Holder]) -> str:
    return ", ".join(f"pid {h.pid}, {h.name!r}" for h in holders)


def _parse_df_use_pct(df_output: str) -> int | None:
    """Pull the use percentage from `df -P` output (last row, second-to-last col)."""
    lines = [ln for ln in df_output.splitlines() if ln.strip()]
    if len(lines) < 2:
        return None
    cols = lines[-1].split()
    for col in reversed(cols):
        if col.endswith("%") and col[:-1].isdigit():
            return int(col[:-1])
    return None
