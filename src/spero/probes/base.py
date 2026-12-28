# -#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#
# __creation__ = 2026-06-03
# __author__ = "jndjama (Joy Ndjama)"
# __copyright__ = "Copyright 2026 ALTIKVA."
# __licence__ = "Apache-2.0 (https://www.apache.org/licenses/LICENSE-2.0)"
# -#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#
# Description: The Probe interface: ask a provider whether a target is healthy.

"""The Probe interface: ask a provider whether a target is healthy."""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass
from typing import ClassVar

from spero.providers.base import Provider

# The target answered, and said it is not ready. Any other failed result means it
# could not be read, which is never delayed.
NOT_READY = "not_ready"


@dataclass(slots=True)
class ProbeResult:
    """What a probe saw.

    ``state`` names the probe-specific state when a probe has more than "up" and
    "down" to say (the port probe: ``free``, ``held_expected``, ``held_other``).
    ``remediable`` is false when the failure is one no remediation may act on:
    the engine then alerts and records a ``conflict`` event, and runs nothing.
    """

    healthy: bool
    detail: str = ""
    state: str = ""
    remediable: bool = True

    @classmethod
    def read(cls, healthy: bool, detail: str) -> ProbeResult:
        """The result of a status that was actually read, ready or not."""
        return cls(healthy, detail, state="" if healthy else NOT_READY)


class Probe(ABC):
    """Checks one target's health through a provider.

    Host probes (process, systemd, port, disk, http) land in Phase 1; the
    Kubernetes probes (pod-ready, restart-count, OOMKilled, PVC-usage) in Phase 2.
    """

    type: ClassVar[str] = ""
    # True when the probe reports NOT_READY apart from "could not be read", which
    # is what a policy needs to set ``unready_grace_s`` above 0 on it.
    reads_readiness: ClassVar[bool] = False
    default_unready_grace_s: ClassVar[float] = 0

    @abstractmethod
    async def check(self, provider: Provider) -> ProbeResult:
        raise NotImplementedError

    def object_ref(self) -> list[str] | None:
        """kubectl args naming the underlying object(s), for `get <ref> -o yaml`.

        Returns None when there is no single inspectable Kubernetes object (host and
        data-infra probes). Used by `spero top` to show a target's YAML on demand.
        """
        return None

    def pod_ref(self) -> list[str] | None:
        """kubectl reference to the target's pod(s): a ``-l <selector>`` pair or a
        ``<kind>/<name>`` workload that resolves to pods.

        Shared by the log view (`kubectl logs <ref>`) and the local exec convenience
        (`kubectl exec -it <pod>`). Returns None when the target has no pods to stream
        or shell into: host/data-infra probes, and CRDs (KEDA, elpio) whose backing
        workload is not directly addressable from the probe spec alone.
        """
        return None
