# -#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#
# __creation__ = 2026-12-28
# __author__ = "jndjama (Joy Ndjama)"
# __copyright__ = "Copyright 2026 ALTIKVA."
# __licence__ = "Apache-2.0 (https://www.apache.org/licenses/LICENSE-2.0)"
# -#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#
# Description: The owned-process probe: the parameters of a supervised process.

"""The ``owned-process`` probe: what to start for a target Spero is the parent of.

It reads nothing from the target. Such a process is watched by being its parent
(see ``spero.providers.owned``), which only ``spero watch`` does.
"""

from __future__ import annotations

import math
import shlex
from collections.abc import Mapping
from typing import ClassVar

from spero.probes.base import Probe, ProbeResult
from spero.providers.base import Provider
from spero.providers.command import check_env_params
from spero.providers.owned import LaunchSpec


class OwnedProcessProbe(Probe):
    """A foreground process that Spero starts and keeps.

    ``start`` is tokenized argv-style, never handed to a shell. ``env`` and
    ``env_replace`` mean what they mean on the ``respawn`` remediation. Output is
    appended to ``log``. ``stop_timeout_s`` is how long the process group has to
    leave after SIGTERM before it is killed.
    """

    type: ClassVar[str] = "owned-process"

    def __init__(
        self,
        start: str,
        log: str,
        env: Mapping[str, str] | None = None,
        env_replace: bool = False,
        cwd: str | None = None,
        stop_timeout_s: float = 10,
    ) -> None:
        # TypeError so build_probe reports it as bad params at policy load. The
        # messages never quote a value: the command line may carry secrets.
        check_env_params(env, env_replace)
        if not isinstance(start, str) or not isinstance(log, str) or not log:
            raise TypeError("start and log must be non-empty strings")
        try:
            argv = shlex.split(start)
        except ValueError as exc:
            raise TypeError(f"start cannot be parsed: {exc}") from None
        if not argv:
            raise TypeError("start and log must be non-empty strings")
        if cwd is not None and not isinstance(cwd, str):
            raise TypeError("cwd must be a string")
        if (
            isinstance(stop_timeout_s, bool)
            or not isinstance(stop_timeout_s, int | float)
            or not math.isfinite(stop_timeout_s)
            or stop_timeout_s < 0
        ):
            raise TypeError("stop_timeout_s must be a number of seconds, 0 or more")
        self.spec = LaunchSpec(
            argv=tuple(argv),
            log=log,
            env=dict(env) if env is not None else None,
            env_replace=env_replace,
            cwd=cwd,
            stop_timeout_s=float(stop_timeout_s),
        )

    async def check(self, provider: Provider) -> ProbeResult:
        return ProbeResult(
            False,
            "not supervised in this mode: only `spero watch` starts it",
            state="unsupervised",
            remediable=False,
        )
