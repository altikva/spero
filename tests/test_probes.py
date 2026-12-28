# -#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#
# __creation__ = 2026-06-03
# __author__ = "jndjama (Joy Ndjama)"
# __copyright__ = "Copyright 2026 ALTIKVA."
# __licence__ = "Apache-2.0 (https://www.apache.org/licenses/LICENSE-2.0)"
# -#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#
# Description: Tests for host probes, driven by a scripted provider.

"""Tests for host probes, driven by a scripted provider."""

from __future__ import annotations

from collections.abc import Sequence

import pytest

from _fakes import ScriptedProvider, fixed
from spero.probes import build_probe
from spero.probes.host import (
    DiskProbe,
    PortProbe,
    ProcessProbe,
    SystemdProbe,
    _holders_lsof,
    _holders_ss,
    _listening_on_netstat,
)
from spero.providers.command import NOT_FOUND_RC, CommandResult

SS_OUTPUT = (
    "LISTEN 0      4096   0.0.0.0:8080   0.0.0.0:*\n"
    "LISTEN 0      128       [::]:22         [::]:*\n"
)
DF_OUTPUT = (
    "Filesystem 1024-blocks  Used Available Capacity Mounted on\n"
    "/dev/sda1      1000000 500000    500000      50% /data\n"
)


async def test_process_probe_healthy() -> None:
    probe = ProcessProbe(name="redis-server")
    r = await probe.check(ScriptedProvider(fixed(0, "111\n222\n")))
    assert r.healthy
    assert "2 process" in r.detail


async def test_process_probe_unhealthy() -> None:
    r = await ProcessProbe(name="redis").check(ScriptedProvider(fixed(1)))
    assert not r.healthy
    assert r.remediable


@pytest.mark.parametrize(
    ("rc", "stderr"),
    [
        (3, "pgrep: Cannot get process list"),
        (124, "timed out after 15s"),
        (127, "FileNotFoundError: pgrep"),
        (255, ""),
    ],
)
async def test_process_probe_that_cannot_list_is_not_remediable(rc: int, stderr: str) -> None:
    r = await ProcessProbe(name="redis").check(ScriptedProvider(fixed(rc, "", stderr)))
    assert (r.healthy, r.state, r.remediable) == (False, "unknown", False)
    assert (stderr or "rc=255") in r.detail


async def test_process_probe_with_user_builds_command() -> None:
    provider = ScriptedProvider(fixed(0, "1\n"))
    await ProcessProbe(name="java", user="hdfs").check(provider)
    assert provider.commands == [["pgrep", "-u", "hdfs", "-f", "java"]]


async def test_systemd_probe() -> None:
    assert (await SystemdProbe("nginx.service").check(ScriptedProvider(fixed(0, "active")))).healthy
    assert not (
        await SystemdProbe("nginx.service").check(ScriptedProvider(fixed(3, "inactive")))
    ).healthy


async def test_port_probe() -> None:
    assert (await PortProbe(port=8080).check(ScriptedProvider(fixed(0, SS_OUTPUT)))).healthy
    assert not (await PortProbe(port=9999).check(ScriptedProvider(fixed(0, SS_OUTPUT)))).healthy


NETSTAT_DARWIN = (
    "Active Internet connections (including servers)\n"
    "Proto Recv-Q Send-Q  Local Address          Foreign Address        (state)\n"
    "tcp4       0      0  127.0.0.1.8080         *.*                    LISTEN\n"
    "tcp46      0      0  *.5000                 *.*                    LISTEN\n"
    "tcp6       0      0  ::1.631                *.*                    LISTEN\n"
    "tcp4       0      0  192.168.1.10.52344     17.57.146.20.9090      ESTABLISHED\n"
    "udp4       0      0  *.7070                 *.*\n"
)
NETSTAT_LINUX = (
    "Active Internet connections (servers and established)\n"
    "Proto Recv-Q Send-Q Local Address           Foreign Address         State\n"
    "tcp        0      0 0.0.0.0:22              0.0.0.0:*               LISTEN\n"
    "tcp        0      0 127.0.0.1:6379          0.0.0.0:*               LISTEN\n"
    "tcp        0      0 10.0.0.5:22             10.0.0.9:51000          ESTABLISHED\n"
    "tcp6       0      0 :::80                   :::*                    LISTEN\n"
)


def _without_ss(netstat_output: str) -> ScriptedProvider:
    def handler(command: str | Sequence[str]) -> CommandResult:
        if command[0] == "ss":
            return CommandResult(NOT_FOUND_RC, "", "ss: not found", "ss -ltnH")
        return CommandResult(0, netstat_output, "", "netstat -an")

    return ScriptedProvider(handler)


@pytest.mark.parametrize(
    ("port", "host", "healthy"),
    [
        (8080, None, True),
        (8080, "127.0.0.1", True),
        (8080, "10.0.0.1", False),
        (5000, "10.0.0.1", True),  # bound to every address
        (631, "::1", True),
        (9090, None, False),  # remote port of an established connection
        (52344, None, False),  # local port, but not listening
        (7070, None, False),  # udp, not tcp
        (80, None, False),
    ],
)
def test_netstat_darwin_parsing(port: int, host: str | None, healthy: bool) -> None:
    assert _listening_on_netstat(NETSTAT_DARWIN, port, host) is healthy


@pytest.mark.parametrize(
    ("port", "host", "healthy"),
    [
        (22, None, True),
        (22, "10.0.0.5", True),
        (6379, "127.0.0.1", True),
        (6379, "10.0.0.5", False),
        (80, None, True),
        (51000, None, False),
        (8080, None, False),
    ],
)
def test_netstat_linux_parsing(port: int, host: str | None, healthy: bool) -> None:
    assert _listening_on_netstat(NETSTAT_LINUX, port, host) is healthy


async def test_port_probe_falls_back_to_netstat_and_remembers_it() -> None:
    provider = _without_ss(NETSTAT_DARWIN)
    probe = PortProbe(port=8080)
    assert (await probe.check(provider)).healthy
    assert (await probe.check(provider)).healthy
    assert provider.commands == [["ss", "-ltnH"], ["netstat", "-an"], ["netstat", "-an"]]


async def test_port_probe_nothing_listening_via_netstat() -> None:
    r = await PortProbe(port=9999).check(_without_ss(NETSTAT_DARWIN))
    assert not r.healthy
    assert r.detail == "nothing listening on port 9999"


async def test_port_probe_reports_missing_tools_distinctly() -> None:
    provider = ScriptedProvider(fixed(NOT_FOUND_RC, "", "not found"))
    r = await PortProbe(port=8080).check(provider)
    assert not r.healthy
    assert r.detail.startswith("cannot query listening sockets")
    assert "ss or netstat" in r.detail
    assert provider.commands == [["ss", "-ltnH"], ["netstat", "-an"]]


async def test_port_probe_tool_error_is_not_nothing_listening() -> None:
    r = await PortProbe(port=8080).check(ScriptedProvider(fixed(1, "", "permission denied")))
    assert not r.healthy
    assert "could not query listening sockets with ss" in r.detail


# Captured `ss -ltnpH` (Linux, as root): the process column names every holder.
SS_P_OUTPUT = (
    "LISTEN 0      511          0.0.0.0:8080      0.0.0.0:*    "
    'users:(("nginx",pid=812,fd=6),("nginx",pid=813,fd=6))\n'
    "LISTEN 0      4096       127.0.0.1:6379      0.0.0.0:*    "
    'users:(("redis-server",pid=640,fd=7))\n'
    "LISTEN 0      128             [::]:22           [::]:*    "
    'users:(("sshd",pid=501,fd=4))\n'
)
# The same as a user without privileges: other users' holders are left out.
SS_P_UNPRIVILEGED = (
    "LISTEN 0      511          0.0.0.0:8080      0.0.0.0:*\n"
    "LISTEN 0      4096       127.0.0.1:6379      0.0.0.0:*\n"
)
# Captured `lsof -nP -iTCP:8080 -sTCP:LISTEN -Fpcn` (macOS).
LSOF_8080 = "p4211\ncnode\nf23\nn*:8080\np4300\ncpython3.1\nf5\nn127.0.0.1:8080\n"


def test_ss_holder_parsing() -> None:
    assert [(h.pid, h.name) for h in _holders_ss(SS_P_OUTPUT, 8080, None)] == [
        (812, "nginx"),
        (813, "nginx"),
    ]
    assert [h.pid for h in _holders_ss(SS_P_OUTPUT, 6379, "127.0.0.1")] == [640]
    assert _holders_ss(SS_P_OUTPUT, 6379, "10.0.0.5") == []
    assert _holders_ss(SS_P_OUTPUT, 9999, None) == []
    assert _holders_ss(SS_P_UNPRIVILEGED, 8080, None) == []


def test_lsof_holder_parsing() -> None:
    assert [(h.pid, h.name) for h in _holders_lsof(LSOF_8080, 8080, None)] == [
        (4211, "node"),
        (4300, "python3.1"),
    ]
    assert [h.pid for h in _holders_lsof(LSOF_8080, 8080, "10.0.0.1")] == [4211]
    assert _holders_lsof(LSOF_8080, 9090, None) == []
    assert _holders_lsof("", 8080, None) == []


def _host(
    *,
    ss: bool = True,
    holders: str = SS_P_OUTPUT,
    listening: str = SS_OUTPUT,
    ps: str | None = None,
    lsof: str = "",
) -> ScriptedProvider:
    """A target where `ss` (or netstat and lsof) and `ps` answer from captured output."""

    def handler(command: str | Sequence[str]) -> CommandResult:
        argv = list(command)
        if argv[0] == "ss":
            if not ss:
                return CommandResult(NOT_FOUND_RC, "", "ss: not found", "ss")
            return CommandResult(0, holders if "-ltnpH" in argv else listening, "", "ss")
        if argv[0] == "netstat":
            return CommandResult(0, NETSTAT_DARWIN, "", "netstat")
        if argv[0] == "lsof":
            return CommandResult(0 if lsof else 1, lsof, "", "lsof")
        if argv[0] == "ps":
            if ps is None:
                return CommandResult(NOT_FOUND_RC, "", "ps: not found", "ps")
            return CommandResult(0, ps, "", "ps")
        raise AssertionError(f"unexpected command {argv}")

    return ScriptedProvider(handler)


async def test_port_probe_three_states_by_pattern() -> None:
    ps = "  812 nginx: master process /usr/sbin/nginx\n  813 nginx: worker process\n"
    free = await PortProbe(port=9999, expect="nginx").check(_host(ps=ps))
    assert (free.healthy, free.state, free.remediable) == (False, "free", True)

    mine = await PortProbe(port=8080, expect="nginx: master").check(_host(ps=ps))
    assert (mine.healthy, mine.state) == (True, "held_expected")
    assert "held by the expected process (pid 812" in mine.detail

    other = await PortProbe(port=8080, expect="gunicorn").check(_host(ps=ps))
    assert (other.healthy, other.state, other.remediable) == (False, "held_other", False)
    assert other.detail.startswith("port 8080 held by another process (pid 812, ")
    assert "/usr/sbin" not in other.detail  # the command line is matched, never shown
    assert "expected a process matching 'gunicorn'" in other.detail


@pytest.mark.parametrize("expect", ["redis-server", "gunicorn"])
async def test_port_probe_never_shows_the_command_line(expect: str) -> None:
    ps = "640 /usr/bin/redis-server --token=s3cr3t --requirepass hunter2\n"
    r = await PortProbe(port=6379, expect=expect).check(_host(listening=SS_P_OUTPUT, ps=ps))
    assert r.state == ("held_expected" if expect == "redis-server" else "held_other")
    assert "pid 640, 'redis-server'" in r.detail
    assert "s3cr3t" not in r.detail
    assert "hunter2" not in r.detail


async def test_port_probe_matches_the_command_line_not_only_the_name() -> None:
    ps = "640 /usr/bin/redis-server --port 6379 --token=s3cr3t\n"
    r = await PortProbe(port=6379, expect="--port 6379").check(_host(listening=SS_P_OUTPUT, ps=ps))
    assert r.state == "held_expected"
    assert "s3cr3t" not in r.detail


async def test_port_probe_expect_pid() -> None:
    assert (await PortProbe(port=22, expect=501).check(_host())).state == "held_expected"
    r = await PortProbe(port=22, expect=502).check(_host())
    assert r.state == "held_other"
    assert "(pid 501, 'sshd'), expected pid 502" in r.detail


async def test_port_probe_without_ps_matches_the_short_name() -> None:
    provider = _host(ps=None)
    assert (await PortProbe(port=8080, expect="^nginx$").check(provider)).healthy
    assert ["ps", "-o", "pid=,args=", "-p", "812,813"] in provider.commands


async def test_port_probe_holder_spero_cannot_see_is_not_expected() -> None:
    r = await PortProbe(port=8080, expect="nginx").check(_host(holders=SS_P_UNPRIVILEGED))
    assert (r.healthy, r.state, r.remediable) == (False, "held_other", False)
    assert "cannot identify (no owner visible to ss" in r.detail


async def test_port_probe_holder_via_lsof_where_ss_is_missing() -> None:
    provider = _host(ss=False, lsof=LSOF_8080, ps="4211 node /srv/app/server.js\n")
    probe = PortProbe(port=8080, expect="server\\.js")
    assert (await probe.check(provider)).state == "held_expected"
    await probe.check(provider)
    tools = [c[0] for c in provider.commands]
    # ss is tried once for each query, then the tools that answered are remembered.
    assert tools == ["ss", "netstat", "ss", "lsof", "ps", "netstat", "lsof", "ps"]


async def test_port_probe_without_expect_asks_nothing_more() -> None:
    provider = _host()
    r = await PortProbe(port=8080).check(provider)
    assert (r.healthy, r.state) == (True, "listening")
    assert provider.commands == [["ss", "-ltnH"]]


@pytest.mark.parametrize("expect", [True, 0, -3, 1.5, "(unclosed", ["nginx"]])
def test_port_probe_rejects_a_bad_expect(expect: object) -> None:
    from spero.core.models import ProbeSpec

    with pytest.raises(ValueError, match="bad params for probe 'port'"):
        build_probe(ProbeSpec(type="port", params={"port": 8080, "expect": expect}))


async def test_disk_probe_under_and_over_threshold() -> None:
    assert (await DiskProbe("/data", 90).check(ScriptedProvider(fixed(0, DF_OUTPUT)))).healthy
    assert not (await DiskProbe("/data", 40).check(ScriptedProvider(fixed(0, DF_OUTPUT)))).healthy


async def test_build_probe_from_spec() -> None:
    from spero.core.models import ProbeSpec

    probe = build_probe(ProbeSpec(type="disk", params={"path": "/data", "threshold_pct": 80}))
    assert isinstance(probe, DiskProbe)
    assert probe.threshold_pct == 80


def test_build_probe_unknown() -> None:
    import pytest

    from spero.core.models import ProbeSpec

    with pytest.raises(ValueError, match="unknown probe"):
        build_probe(ProbeSpec(type="nope"))
