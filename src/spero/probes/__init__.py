# -#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#
# __creation__ = 2026-06-03
# __author__ = "jndjama (Joy Ndjama)"
# __copyright__ = "Copyright 2026 ALTIKVA."
# __licence__ = "Apache-2.0 (https://www.apache.org/licenses/LICENSE-2.0)"
# -#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#
# Description: Probes: HOW you know a target is healthy, plus a registry to build from policy.

"""Probes: HOW you know a target is healthy, plus a registry to build from policy."""

from __future__ import annotations

from spero.core.models import ProbeSpec
from spero.probes.base import Probe, ProbeResult
from spero.probes.datainfra import (
    ClickHouseProbe,
    CommandProbe,
    HttpProbe,
    KafkaProbe,
    PostgresProbe,
    TrinoProbe,
)
from spero.probes.elpio import (  # EXPERIMENTAL: elpio day-2 supervision
    ElpioFunctionProbe,
    ElpioServiceProbe,
    ElpioTaskProbe,
)
from spero.probes.host import DiskProbe, PortProbe, ProcessProbe, SystemdProbe
from spero.probes.keda import KedaScaledObjectProbe  # EXPERIMENTAL: elpio serverless seam spike
from spero.probes.knative import KnativeServiceProbe  # EXPERIMENTAL: Knative Service supervision
from spero.probes.kubernetes import (
    CertExpiryProbe,
    DeploymentProbe,
    PodReadyProbe,
    PvcProbe,
    RestartCountProbe,
)
from spero.probes.owned import OwnedProcessProbe
from spero.probes.resources import ResourceUsageProbe

PROBES: dict[str, type[Probe]] = {
    cls.type: cls
    for cls in (
        ProcessProbe,
        SystemdProbe,
        PortProbe,
        DiskProbe,
        PodReadyProbe,
        DeploymentProbe,
        RestartCountProbe,
        PvcProbe,
        CertExpiryProbe,
        ResourceUsageProbe,
        KedaScaledObjectProbe,
        ElpioServiceProbe,
        ElpioFunctionProbe,
        ElpioTaskProbe,
        KnativeServiceProbe,
        HttpProbe,
        CommandProbe,
        PostgresProbe,
        KafkaProbe,
        TrinoProbe,
        ClickHouseProbe,
        OwnedProcessProbe,
    )
}


def build_probe(spec: ProbeSpec) -> Probe:
    """Construct a Probe from a policy ProbeSpec."""
    try:
        cls = PROBES[spec.type]
    except KeyError:
        raise ValueError(f"unknown probe type: {spec.type!r} (have {sorted(PROBES)})") from None
    try:
        return cls(**spec.params)
    except TypeError as exc:
        raise ValueError(f"bad params for probe {spec.type!r}: {exc}") from exc


__all__ = [
    "PROBES",
    "CertExpiryProbe",
    "ClickHouseProbe",
    "CommandProbe",
    "DeploymentProbe",
    "DiskProbe",
    "ElpioFunctionProbe",
    "ElpioServiceProbe",
    "ElpioTaskProbe",
    "HttpProbe",
    "KafkaProbe",
    "KedaScaledObjectProbe",
    "KnativeServiceProbe",
    "OwnedProcessProbe",
    "PodReadyProbe",
    "PortProbe",
    "PostgresProbe",
    "Probe",
    "ProbeResult",
    "ProcessProbe",
    "PvcProbe",
    "ResourceUsageProbe",
    "RestartCountProbe",
    "SystemdProbe",
    "TrinoProbe",
    "build_probe",
]
