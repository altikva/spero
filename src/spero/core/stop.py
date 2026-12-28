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

The store also remembers the owned processes that exited cleanly: like a stopped
target, one is left alone until ``spero start``.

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
        """Resume ``target``, forgetting a clean exit too.

        Returns False if it was neither stopped nor exited.
        """
        ...

    def record_clean_exit(self, target: str, exited_at: float) -> None:
        """Remember that the process of ``target`` exited with code 0."""
        ...

    def clean_exit(self, target: str) -> float | None:
        """When ``target`` exited cleanly, or None if it did not."""
        ...

    def all(self) -> dict[str, StopState]:
        """Every stopped target."""
        ...


class MemoryStopStore:
    """Process-local store: the default, and what tests use."""

    def __init__(self) -> None:
        self._states: dict[str, StopState] = {}
        self._exits: dict[str, float] = {}

    def get(self, target: str) -> StopState | None:
        return self._states.get(target)

    def stop(self, target: str, state: StopState) -> bool:
        if target in self._states:
            return False
        self._states[target] = state
        return True

    def start(self, target: str) -> bool:
        stopped = self._states.pop(target, None) is not None
        exited = self._exits.pop(target, None) is not None
        return stopped or exited

    def record_clean_exit(self, target: str, exited_at: float) -> None:
        self._exits[target] = exited_at

    def clean_exit(self, target: str) -> float | None:
        return self._exits.get(target)

    def all(self) -> dict[str, StopState]:
        return dict(self._states)
