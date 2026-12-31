# -#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#
# __creation__ = 2026-06-03
# __author__ = "jndjama (Joy Ndjama)"
# __copyright__ = "Copyright 2026 ALTIKVA."
# __licence__ = "Apache-2.0 (https://www.apache.org/licenses/LICENSE-2.0)"
# -#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#
# Description: Declarative policy model: targets -> probe -> remediations.

"""Declarative policy model: targets -> probe -> remediations.

A `Policy` is the whole supervised surface; `frozen` is the global action freeze
that blocks every remediation.
"""

from __future__ import annotations

from enum import StrEnum
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, JsonValue, field_validator, model_validator

from spero.core.sessions import SessionsSpec


class Autonomy(StrEnum):
    """How much a remediation may act on its own.

    suggest -> propose only, a human always approves
    gated   -> low-risk acts automatically, high-risk needs approval (default policy)
    auto    -> acts without approval where policy allows
    """

    suggest = "suggest"
    gated = "gated"
    auto = "auto"


class ProbeSpec(BaseModel):
    type: str
    params: dict[str, object] = Field(default_factory=dict)
    interval: int = 30  # seconds between checks


class RemediationSpec(BaseModel):
    type: str
    params: dict[str, object] = Field(default_factory=dict)
    autonomy: Autonomy = Autonomy.suggest
    # consecutive failures required before this remediation becomes eligible
    max_attempts: int = 2


class BackoffSpec(BaseModel):
    """Delay between restarts inside the breaker window: after the first restart
    the next remediation waits ``initial_s``, then ``initial_s * factor``, and so
    on, never more than ``max_s``."""

    initial_s: float = Field(gt=0)
    factor: float = Field(default=2.0, ge=1)
    max_s: float = Field(gt=0)

    @model_validator(mode="after")
    def _max_not_below_initial(self) -> BackoffSpec:
        if self.max_s < self.initial_s:
            raise ValueError("backoff.max_s must be at least backoff.initial_s")
        return self

    def delay_after(self, restarts: int) -> float:
        """Wait required once ``restarts`` restarts sit inside the window."""
        if restarts < 1:
            return 0.0
        try:
            return min(self.initial_s * self.factor ** (restarts - 1), self.max_s)
        except OverflowError:  # the power outgrew a float, so the cap applies
            return self.max_s


class BreakerSpec(BaseModel):
    """Crash-loop breaker: after ``max_restarts`` successful remediations within
    ``window_s`` seconds, the next failure trips it and remediation stops until a
    human resets the target."""

    max_restarts: int = Field(ge=1)
    window_s: int = Field(ge=1)
    backoff: BackoffSpec | None = None


class InvestigatorSpec(BaseModel):
    """Who looks for the cause of a failure. Declared once, named by the targets."""

    type: str
    params: dict[str, object] = Field(default_factory=dict)
    timeout_s: float = Field(default=900, gt=0, allow_inf_nan=False)

    @model_validator(mode="after")
    def _validate_buildable(self) -> InvestigatorSpec:
        from spero.investigators import build_investigator

        build_investigator(self)  # raises on unknown type / bad params
        return self


class InvestigationLimits(BaseModel):
    """Bounds shared by every target of the policy."""

    concurrent: int = Field(default=2, ge=1)
    per_day: int = Field(default=3, ge=0)


class CloudRunScope(BaseModel):
    """The Cloud Run service behind a target, and what may be read about it."""

    model_config = ConfigDict(extra="forbid")

    # These go into URLs and filters: only what Google Cloud allows in such a name.
    project: str = Field(pattern=r"^[a-z][a-z0-9-]{4,28}[a-z0-9]$")
    region: str = Field(pattern=r"^[a-z]+(-[a-z]+)+[0-9]{1,2}$")
    service: str = Field(pattern=r"^[a-z]([a-z0-9-]{0,61}[a-z0-9])?$")
    # No default: logs are more sensitive than metrics, so the policy has to choose.
    reads: list[Literal["logs", "metrics", "revisions"]] = Field(min_length=1)
    # Read the logs through this view, so that IAM can grant one service's logs only.
    # Unset: the whole project's, filtered by Spero.
    log_view: str | None = Field(
        default=None,
        pattern=r"^projects/[a-z][a-z0-9-]{4,28}[a-z0-9]/locations/[a-z0-9-]{1,63}"
        r"/buckets/[A-Za-z0-9_.-]{1,100}/views/[A-Za-z0-9_.-]{1,100}$",
    )

    @model_validator(mode="after")
    def _view_is_for_logs(self) -> CloudRunScope:
        if self.log_view is not None and "logs" not in self.reads:
            raise ValueError("log_view has no effect unless reads names logs")
        return self


class InvestigateSpec(BaseModel):
    """Ask for an investigation when an alert opens on the target."""

    by: str  # a name under the policy's ``investigators``
    cooldown_s: float = Field(default=3600, ge=0, allow_inf_nan=False)
    # Handed to the investigator as is, to help it find the service.
    context: dict[str, JsonValue] = Field(default_factory=dict)
    # What an investigator built into Spero may read here. Unset: "kubernetes" only.
    # Logs can hold personal data and go to the model's provider: they are asked for.
    reads: list[Literal["kubernetes", "kubernetes-logs"]] | None = None
    cloud_run: CloudRunScope | None = None


class TargetPolicy(BaseModel):
    name: str
    # "local", "owned", "ssh:[user@]host[:port]" or "k8s:[context][/namespace]"
    provider: str = "local"
    probe: ProbeSpec
    remediations: list[RemediationSpec] = Field(default_factory=list)
    breaker: BreakerSpec | None = None
    # Seconds a target must read as not ready, without interruption, before it is
    # acted on. Unset takes the probe's default.
    unready_grace_s: float | None = Field(default=None, ge=0, allow_inf_nan=False)
    investigate: InvestigateSpec | None = None
    # Reached over the network of this machine. Unset: true for ssh: and k8s: providers.
    needs_network: bool | None = None

    @property
    def uses_network(self) -> bool:
        if self.needs_network is not None:
            return self.needs_network
        return self.provider.startswith(("ssh:", "k8s:"))

    @property
    def investigate_by(self) -> str:
        return self.investigate.by if self.investigate is not None else ""

    @field_validator("provider")
    @classmethod
    def _validate_provider(cls, value: str) -> str:
        # Deferred import keeps the core layer from hard-importing providers.
        from spero.providers.host import parse_provider_spec

        parse_provider_spec(value)  # raises ValueError on an unknown/garbage spec
        return value

    @model_validator(mode="after")
    def _validate_buildable(self) -> TargetPolicy:
        """Fail at load if a probe/remediation type or its params are wrong, and
        require the remediation list to be a coherent escalation ladder
        (non-decreasing ``max_attempts``, so 'most-escalated eligible' is well-defined).
        """
        from spero.probes import build_probe
        from spero.remediations import build_remediation

        probe = build_probe(self.probe)  # raises on unknown type / bad params
        self._validate_owned()
        if self.unready_grace_s and not probe.reads_readiness:
            raise ValueError(
                f"target {self.name!r} sets unready_grace_s, which probe {self.probe.type!r} "
                "does not support: it cannot tell 'not ready' from 'could not be read' "
                "(remove it or set 0)"
            )
        last = 0
        for spec in self.remediations:
            rem = build_remediation(spec)
            if getattr(rem, "env", None) is not None and self.provider != "local":
                raise ValueError(
                    f"remediation {spec.type!r} sets env, which only the 'local' provider "
                    f"supports (target {self.name!r} uses {self.provider!r})"
                )
            if getattr(rem, "destructive", False) and spec.autonomy is Autonomy.auto:
                raise ValueError(
                    f"remediation {spec.type!r} is destructive; autonomy 'auto' is not allowed "
                    "(use 'gated' so a human or the AI approver gates it, or 'suggest')"
                )
            if spec.max_attempts < last:
                raise ValueError(
                    f"remediation {spec.type!r} has max_attempts={spec.max_attempts} below a "
                    f"prior one ({last}); list them gentlest-first with non-decreasing thresholds"
                )
            last = spec.max_attempts
        return self

    def _validate_owned(self) -> None:
        """An owned process is its own provider, probe and remediation, and it is
        restarted at once, so it has to be bounded."""
        owned = self.provider == "owned"
        if owned != (self.probe.type == "owned-process"):
            raise ValueError(
                f"target {self.name!r}: provider 'owned' and probe 'owned-process' go together"
            )
        if not owned:
            return
        if self.needs_network:
            raise ValueError(
                f"target {self.name!r}: an owned process runs on this machine, "
                "needs_network has no effect on it"
            )
        if self.remediations:
            raise ValueError(
                f"target {self.name!r}: an owned process takes no remediations, "
                "restarting it is what the target means"
            )
        if self.breaker is None:
            raise ValueError(
                f"target {self.name!r}: an owned process needs a breaker, "
                "so that restarts cannot loop without end"
            )


class NetworkSpec(BaseModel):
    """How to know that this machine has lost its network: ask points outside of it."""

    model_config = ConfigDict(extra="forbid")

    # Checked from this machine. A single one that goes down would be taken for a cut.
    references: list[ProbeSpec] = Field(min_length=2)

    @model_validator(mode="after")
    def _validate_references(self) -> NetworkSpec:
        from spero.probes import build_probe

        seen: list[tuple[str, dict[str, object]]] = []
        for spec in self.references:
            build_probe(spec)  # raises on unknown type / bad params
            if spec.type == "owned-process":
                raise ValueError("network.references: an owned process is no reference point")
            if (spec.type, spec.params) in seen:
                raise ValueError("network.references: the same reference point is given twice")
            seen.append((spec.type, spec.params))
        return self


class Policy(BaseModel):
    # A load error is logged, and returned by the API: it must not quote the input,
    # which holds env values and command lines.
    model_config = ConfigDict(hide_input_in_errors=True)

    version: int = 1
    frozen: bool = False  # global action freeze
    targets: list[TargetPolicy] = Field(default_factory=list)
    investigators: dict[str, InvestigatorSpec] = Field(default_factory=dict)
    investigation_limits: InvestigationLimits = Field(default_factory=InvestigationLimits)
    # Agent sessions reported by other machines, handled by `spero serve` only.
    sessions: SessionsSpec | None = None
    # Without it, a cut of this machine's network is one failure per target.
    network: NetworkSpec | None = None

    @model_validator(mode="after")
    def _references_are_not_targets(self) -> Policy:
        """The outage of a target must not be taken for a cut."""
        for spec in self.network.references if self.network is not None else []:
            for target in self.targets:
                if (target.probe.type, target.probe.params) == (spec.type, spec.params):
                    raise ValueError(
                        f"network.references has the probe of target {target.name!r}: "
                        "a reference point must be outside of what is watched"
                    )
        return self

    @model_validator(mode="after")
    def _unique_target_names(self) -> Policy:
        names = [t.name for t in self.targets]
        dupes = {n for n in names if names.count(n) > 1}
        if dupes:
            raise ValueError(f"duplicate target names: {sorted(dupes)}")
        return self

    @model_validator(mode="after")
    def _known_investigators(self) -> Policy:
        for target in self.targets:
            if target.investigate is not None and target.investigate.by not in self.investigators:
                raise ValueError(
                    f"target {target.name!r} asks for investigator {target.investigate.by!r}, "
                    f"which the policy does not declare (has {sorted(self.investigators)})"
                )
        return self

    @model_validator(mode="after")
    def _reads_are_enforced(self) -> Policy:
        """``reads`` and ``cloud_run`` bind Spero's own investigators, not a program."""
        from spero.investigators import INVESTIGATORS

        for target in self.targets:
            asked = target.investigate
            if asked is None or (asked.reads is None and asked.cloud_run is None):
                continue
            field = "reads" if asked.reads is not None else "cloud_run"
            type_ = self.investigators[asked.by].type
            if not INVESTIGATORS[type_].reads_targets:
                raise ValueError(
                    f"target {target.name!r} sets investigate.{field}, which Spero cannot enforce "
                    f"on an investigator of type {type_!r}: limit the program itself"
                )
        return self
