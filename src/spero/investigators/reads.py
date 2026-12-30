# -#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#
# __creation__ = 2026-12-29
# __author__ = "jndjama (Joy Ndjama)"
# __copyright__ = "Copyright 2026 ALTIKVA."
# __licence__ = "Apache-2.0 (https://www.apache.org/licenses/LICENSE-2.0)"
# -#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#
# Description: The closed list of reads a built-in investigator can ask Spero for.

"""The closed list of reads a built-in investigator can ask Spero for.

The model picks a read by name and Spero runs it. The policy fixes the target, so
nothing the model sends can name another object, namespace or cluster: its arguments
are a number of lines and the like. Every read is bounded, and none writes.
"""

from __future__ import annotations

import json
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

import yaml
from pydantic import BaseModel, ConfigDict, Field

from spero.core.models import TargetPolicy
from spero.probes import build_probe
from spero.providers.base import Provider
from spero.providers.host import make_provider
from spero.providers.kubernetes import KubernetesProvider

MAX_CHARS = 20_000  # of one read, handed to the model
_TIMEOUT_S = 30
_MASK = "***"


class ReadError(Exception):
    """The read did not work. The message goes to the model."""


class NoArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")


@dataclass(frozen=True, slots=True)
class Read:
    """One thing that can be read about the target."""

    name: str
    description: str
    run: Callable[[Any], Awaitable[str]]
    args: type[BaseModel] = NoArgs


def cut(text: str, *, keep_end: bool = False) -> str:
    """``text`` within the limit of one read, saying so when something is missing."""
    if len(text) <= MAX_CHARS:
        return text
    missing = len(text) - MAX_CHARS
    if keep_end:
        return f"[{missing} earlier characters cut]\n{text[-MAX_CHARS:]}"
    return f"{text[:MAX_CHARS]}\n[{missing} characters cut]"


def reads_for(target: TargetPolicy) -> list[Read]:
    """The reads the policy allows on ``target``."""
    from spero.investigators.cloud_run import cloud_run_reads

    asked = target.investigate
    found: list[Read] = []
    provider = make_provider(target.provider) if target.provider != "owned" else None
    if isinstance(provider, KubernetesProvider):
        found += _Kubernetes(target, provider).reads(asked.reads if asked is not None else None)
    if asked is not None and asked.cloud_run is not None:
        found += cloud_run_reads(asked.cloud_run)
    return found


# --- Kubernetes -------------------------------------------------------------------


class LogArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")

    lines: int = Field(default=200, ge=1, le=500, description="How many of the latest lines.")
    previous: bool = Field(
        default=False,
        description="Read the previous container instead of the current one, after a crash.",
    )


class _Kubernetes:
    def __init__(self, target: TargetPolicy, provider: Provider) -> None:
        probe = build_probe(target.probe)
        self.provider = provider
        self.object = probe.object_ref()
        self.pods = probe.pod_ref()
        self.logs = False

    def reads(self, allowed: list[Any] | None) -> list[Read]:
        found: list[Read] = []
        if allowed is None:
            allowed = ["kubernetes"]
        self.logs = "kubernetes-logs" in allowed
        # A secret (the certificate probe) has nothing to show that could be sent.
        if self.object and self.object[0] != "secret" and "kubernetes" in allowed:
            found.append(
                Read(
                    "kubernetes_object",
                    "The Kubernetes object that is supervised, as YAML: spec and status. "
                    "Values of environment variables are masked.",
                    self.read_object,
                )
            )
            if self.pods:
                found.append(
                    Read(
                        "kubernetes_pods",
                        "State of each pod: phase, restarts, why a container waits or how it "
                        "last ended (exit code, OOMKilled), image.",
                        self.read_pods,
                    )
                )
            found.append(
                Read(
                    "kubernetes_events",
                    "Latest Kubernetes events about the object and its pods: scheduling, "
                    "image pulls, failed probes, evictions.",
                    self.read_events,
                )
            )
        if self.pods and self.logs:
            found.append(
                Read(
                    "kubernetes_logs",
                    "Latest log lines of the pods, all containers.",
                    self.read_logs,
                    LogArgs,
                )
            )
        return found

    async def _kubectl(self, *args: str) -> str:
        r = await self.provider.run([*args], timeout=_TIMEOUT_S)
        if not r.ok:
            raise ReadError(r.stderr.strip()[:500] or f"kubectl {args[0]} failed")
        return r.stdout

    async def _get(self, *args: str) -> dict[str, Any]:
        out = await self._kubectl("get", *args, "-o", "json")
        try:
            data = json.loads(out)
        except json.JSONDecodeError:
            raise ReadError("kubectl did not return JSON") from None
        if not isinstance(data, dict):
            raise ReadError("kubectl did not return an object")
        return data if self.logs else _without_last_words(data)

    async def read_object(self, _: NoArgs) -> str:
        assert self.object is not None
        data = _masked(await self._get(*self.object))
        return cut(yaml.safe_dump(data, sort_keys=False, allow_unicode=True))

    async def _pod_items(self) -> list[dict[str, Any]]:
        assert self.pods is not None
        ref = self.pods
        if ref[0] != "-l":  # a workload: its own selector names its pods
            workload = await self._get(ref[0])
            labels = _dig(workload, "spec", "selector", "matchLabels")
            if not isinstance(labels, dict) or not labels:
                raise ReadError(f"{ref[0]} has no label selector")
            ref = ["-l", ",".join(f"{k}={v}" for k, v in labels.items())]
        items = (await self._get("pods", *ref)).get("items")
        return [i for i in items if isinstance(i, dict)] if isinstance(items, list) else []

    async def read_pods(self, _: NoArgs) -> str:
        pods = [_pod_state(p) for p in await self._pod_items()]
        if not pods:
            return "no pod matches"
        return cut(yaml.safe_dump(pods, sort_keys=False, allow_unicode=True))

    async def read_events(self, _: NoArgs) -> str:
        assert self.object is not None
        names = {self.object[1]} if self.object[1] != "-l" else set()
        if self.pods:
            pods = await self._pod_items()
            names |= {str(_dig(p, "metadata", "name")) for p in pods}
            # Its replica sets, which report what stops a pod from being created.
            names |= {
                str(owner.get("name"))
                for p in pods
                for owner in _dig(p, "metadata", "ownerReferences") or []
                if isinstance(owner, dict)
            }
        items = (await self._get("events")).get("items") or []
        prefix = f"{self.object[1]}-" if self.object[1] != "-l" else None
        found = []
        for e in items:
            name = str(_dig(e, "involvedObject", "name"))
            if name not in names and not (prefix and name.startswith(prefix)):
                continue
            at = e.get("lastTimestamp") or e.get("eventTime") or ""
            found.append(
                f"{at} {e.get('type')} {e.get('reason')} "
                f"{_dig(e, 'involvedObject', 'kind')}/{name} x{e.get('count') or 1}: "
                f"{e.get('message')}"
            )
        return cut("\n".join(sorted(found)[-100:]), keep_end=True) or "no event"

    async def read_logs(self, args: LogArgs) -> str:
        assert self.pods is not None
        previous = ["--previous"] if args.previous else []
        out = await self._kubectl(
            "logs",
            *self.pods,
            "--tail",
            str(args.lines),
            "--all-containers=true",
            "--prefix=true",
            "--timestamps=true",
            *previous,
        )
        return cut(out, keep_end=True) or "no log output"


def _without_last_words(data: Any) -> Any:
    """Without what ended containers left as message: Kubernetes can put their log there."""
    if isinstance(data, list):
        return [_without_last_words(v) for v in data]
    if not isinstance(data, dict):
        return data
    out = {k: _without_last_words(v) for k, v in data.items()}
    ended = out.get("terminated")
    if isinstance(ended, dict) and "message" in ended:
        ended["message"] = "[not shown: logs are not allowed]"
    return out


def _dig(data: Any, *path: str) -> Any:
    for key in path:
        if not isinstance(data, dict):
            return None
        data = data.get(key)
    return data


def _masked(data: Any) -> Any:
    """Without the values of environment variables, wherever they are, nor bookkeeping."""
    if isinstance(data, list):
        return [_masked(v) for v in data]
    if not isinstance(data, dict):
        return data
    out = {}
    for key, value in data.items():
        if key == "managedFields" or key.endswith("/last-applied-configuration"):
            continue  # the second repeats the whole manifest, values included
        if key == "env" and isinstance(value, list):
            value = [{**v, "value": _MASK} if _has_value(v) else v for v in value]
        out[key] = _masked(value)
    return out


def _has_value(entry: Any) -> bool:
    return isinstance(entry, dict) and "value" in entry


def _pod_state(pod: dict[str, Any]) -> dict[str, Any]:
    status = pod.get("status") or {}
    containers = [
        {
            "name": c.get("name"),
            "image": c.get("image"),
            "ready": c.get("ready"),
            "restarts": c.get("restartCount"),
            "state": c.get("state"),
            "last_state": c.get("lastState"),
        }
        for key in ("initContainerStatuses", "containerStatuses")
        for c in status.get(key) or []
    ]
    not_true = [c for c in status.get("conditions") or [] if c.get("status") != "True"]
    return {
        "name": _dig(pod, "metadata", "name"),
        "created": _dig(pod, "metadata", "creationTimestamp"),
        "phase": status.get("phase"),
        "reason": status.get("reason"),
        "conditions_not_met": not_true,
        "containers": containers,
    }
