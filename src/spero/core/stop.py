# -#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#
# __creation__ = 2026-12-05
# __author__ = "jndjama (Joy Ndjama)"
# __copyright__ = "Copyright 2026 ALTIKVA."
# __licence__ = "Apache-2.0 (https://www.apache.org/licenses/LICENSE-2.0)"
# -#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#
# Description: Requested stops: a target an operator stopped on purpose is left alone.

"""Requested stops: a target an operator stopped on purpose is left alone.

``spero stop <target>`` marks a target as stopped. Until ``spero start <target>``
the engine neither probes it nor remediates it nor alerts on it, so stopping a
process for maintenance is not mistaken for a crash. ``policy.frozen`` still
freezes every action; this is the per-target switch.

The state goes through a :class:`StopStore`, so a stop survives a restart of the
daemon when the store is persistent.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol


@dataclass(slots=True, frozen=True)
class StopState:
    stopped_at: float  # epoch seconds
    reason: str = ""


class StopStore(Protocol):
    """Where requested stops live. Implementations are blocking; the engine calls
    them from a worker thread."""

    def get(self, target: str) -> StopState | None:
        """The stop of ``target``, or None when it is supervised."""
        ...

    def stop(self, target: str, state: StopState) -> bool:
        """Stop ``target``. Returns False if it was already stopped (state kept)."""
        ...

    def start(self, target: str) -> bool:
        """Resume ``target``. Returns False if it was not stopped."""
        ...

    def all(self) -> dict[str, StopState]:
        """Every stopped target."""
        ...


class MemoryStopStore:
    """Process-local store: the default, and what tests use."""

    def __init__(self) -> None:
        self._states: dict[str, StopState] = {}

    def get(self, target: str) -> StopState | None:
        return self._states.get(target)

    def stop(self, target: str, state: StopState) -> bool:
        if target in self._states:
            return False
        self._states[target] = state
        return True

    def start(self, target: str) -> bool:
        return self._states.pop(target, None) is not None

    def all(self) -> dict[str, StopState]:
        return dict(self._states)
