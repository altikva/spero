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

import asyncio
import json
import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

import yaml
from pydantic import BaseModel, ConfigDict, Field

from spero.ai.redact import redact as scrub
from spero.core.models import TargetPolicy
from spero.probes import build_probe
from spero.providers.base import Provider
from spero.providers.host import make_provider
from spero.providers.kubernetes import KubernetesProvider

MAX_CHARS = 20_000  # of one read, handed to the model
MAX_LOGS = 6  # containers whose log one read returns
_MAX_ERROR = 500
# What is masked before the cut. A program can log megabytes, and masking holds the loop.
_MAX_RAW = 10 * MAX_CHARS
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
    # The text, whole and unmasked: :meth:`text` masks and cuts it. A list shares the
    # limit equally, so that one long part cannot push the others out.
    run: Callable[[Any], Awaitable[str | list[str]]]
    args: type[BaseModel] = NoArgs
    keep_end: bool = False  # what to keep of a text that is too long
    max_line: int | None = None  # characters of one line

    async def text(self, args: BaseModel, *, redact: bool) -> str:
        """Read, then mask, then cut. Raises :class:`ReadError`, masked too.

        In that order: a secret cut in two is no longer recognized.
        """
        try:
            found = await self.run(args)
        except ReadError as exc:
            why = scrub(str(exc)) if redact else str(exc)
            raise ReadError(why[:_MAX_ERROR]) from None
        parts = [found] if isinstance(found, str) else found
        return "\n\n".join(
            _bound(
                p,
                MAX_CHARS // len(parts),
                keep_end=self.keep_end,
                redact=redact,
                max_line=self.max_line,
            )
            for p in parts
        )


def ends(text: str, limit: int) -> str:
    """``text`` cut in its middle: the error of a stack trace is at its end."""
    if len(text) <= limit:
        return text
    head = limit // 3
    return f"{text[:head]} [cut] {text[head - limit :]}"


def _bound(
    text: str, limit: int, *, keep_end: bool, redact: bool, max_line: int | None = None
) -> str:
    """``text`` masked, then cut to ``limit``, saying so when something is missing."""
    missing = 0
    if len(text) > _MAX_RAW:
        # Up to a whole line: what is left of a cut one could hold half a secret.
        whole = len(text)
        if keep_end:
            text = text[-_MAX_RAW:].partition("\n")[2]
        else:
            text = text[:_MAX_RAW].rpartition("\n")[0]
        missing = whole - len(text)
    if redact:
        text = scrub(text)
    if max_line is not None:
        text = "\n".join(ends(line, max_line) for line in text.split("\n"))
    if len(text) > limit:
        missing += len(text) - limit
        text = text[-limit:] if keep_end else text[:limit]
    if not missing:
        return text
    if keep_end:
        return f"[{missing} earlier characters cut]\n{text}"
    return f"{text}\n[{missing} characters cut]"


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

    lines: int = Field(
        default=200, ge=1, le=500, description="How many of the latest lines, over all containers."
    )
    previous: bool = Field(
        default=False,
        description="Read the previous container instead of the current one, after a crash.",
    )
    pod: str = Field(
        default="",
        max_length=253,
        description="Only this pod of the target. Default: the pods in the worst state first.",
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
                    "Values of environment variables, arguments and probe headers are masked.",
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
                    keep_end=True,
                )
            )
        if self.pods and self.logs:
            found.append(
                Read(
                    "kubernetes_logs",
                    f"Latest log lines of the pods, up to {MAX_LOGS} containers at once, the "
                    "worst first.",
                    self.read_logs,
                    LogArgs,
                    keep_end=True,
                )
            )
        return found

    async def _kubectl(self, *args: str) -> str:
        r = await self.provider.run([*args], timeout=_TIMEOUT_S)
        if not r.ok:
            raise ReadError(r.stderr.strip() or f"kubectl {args[0]} failed")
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
        return _yaml(data)

    async def _pod_items(self) -> list[dict[str, Any]]:
        assert self.pods is not None
        ref = self.pods
        if ref[0] != "-l":  # a workload: its own selector names its pods
            workload = await self._get(ref[0])
            selector = _selector(_dig(workload, "spec", "selector"))
            if not selector:
                raise ReadError(f"{ref[0]} has no label selector")
            ref = ["-l", selector]
        items = (await self._get("pods", *ref)).get("items")
        return [i for i in items if isinstance(i, dict)] if isinstance(items, list) else []

    async def read_pods(self, _: NoArgs) -> str:
        pods = [_pod_state(p) for p in await self._pod_items()]
        if not pods:
            return "no pod matches"
        return _yaml(pods)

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
        # Pods and replica sets that are gone by now: the names Kubernetes generates only,
        # since "orders-admin" is another service.
        former = re.compile(rf"{re.escape(self.object[1])}-{_GENERATED}")
        found = []
        for e in items:
            name = str(_dig(e, "involvedObject", "name"))
            if name not in names and not former.fullmatch(name):
                continue
            at = e.get("lastTimestamp") or e.get("eventTime") or ""
            found.append(
                f"{at} {e.get('type')} {e.get('reason')} "
                f"{_dig(e, 'involvedObject', 'kind')}/{name} x{e.get('count') or 1}: "
                f"{e.get('message')}"
            )
        return "\n".join(sorted(found)[-100:]) or "no event"

    async def read_logs(self, args: LogArgs) -> str | list[str]:
        pods = await self._pod_items()
        if args.pod:
            pods = [p for p in pods if _dig(p, "metadata", "name") == args.pod]
            if not pods:
                raise ReadError(f"{args.pod} is not a pod of the target")
        found = [c for p in sorted(pods, key=_trouble, reverse=True) for c in _containers(p)]
        if args.previous:
            found = [(pod, c) for pod, c in found if c.get("restartCount")]
        if not found:
            return "no container has restarted" if args.previous else "no container to read"
        chosen = found[:MAX_LOGS]
        # One by one: kubectl gives up on a whole pod when one container has no log yet.
        logs = await asyncio.gather(
            *(self._container_log(pod, str(c.get("name")), args, len(chosen)) for pod, c in chosen)
        )
        if len(found) > len(chosen):
            left = ", ".join(f"{pod}/{c.get('name')}" for pod, c in found[MAX_LOGS:][:20])
            logs.append(f"[{len(found) - len(chosen)} more containers not read: {left}]")
        return list(logs)

    async def _container_log(self, pod: str, container: str, args: LogArgs, share: int) -> str:
        lines = max(1, args.lines // share)
        which = f"{pod}/{container}" + (" (previous)" if args.previous else "")
        try:
            out = await self._kubectl(
                "logs",
                f"pod/{pod}",
                "-c",
                container,
                "--tail",
                str(lines),
                "--timestamps=true",
                *(["--previous"] if args.previous else []),
            )
        except ReadError as exc:
            out = f"could not be read: {exc}"
        # The name comes last too: the start is what a long log loses.
        return f"--- {which}\n{out.rstrip() or 'no log output'}\n--- end of {which}"


# A pod template hash, with a pod's own suffix or not; or a number (stateful set, job).
_SAFE = "[bcdfghjklmnpqrstvwxz2456789]"
_GENERATED = rf"(?:{_SAFE}{{6,10}}|\d+)(?:-{_SAFE}{{5}})?"


def _selector(selector: Any) -> str:
    """A workload's selector as kubectl takes it, with all its conditions."""
    parts = [f"{k}={v}" for k, v in (_dig(selector, "matchLabels") or {}).items()]
    for one in _dig(selector, "matchExpressions") or []:
        key, values = one.get("key"), ",".join(one.get("values") or [])
        forms = {
            "In": f"{key} in ({values})",
            "NotIn": f"{key} notin ({values})",
            "Exists": f"{key}",
            "DoesNotExist": f"!{key}",
        }
        if one.get("operator") not in forms:  # leaving it out would widen the selection
            raise ReadError(f"unknown selector operator {one.get('operator')}")
        parts.append(forms[one["operator"]])
    return ",".join(parts)


def _containers(pod: dict[str, Any]) -> list[tuple[str, dict[str, Any]]]:
    """The pod's containers, those that ended well while starting it left out."""
    name, status = str(_dig(pod, "metadata", "name")), pod.get("status") or {}
    init = [
        c
        for c in status.get("initContainerStatuses") or []
        if _dig(c, "state", "terminated", "exitCode") != 0
    ]
    both = [*init, *(status.get("containerStatuses") or [])]
    return [(name, c) for c in sorted(both, key=lambda c: bool(c.get("ready")))]


def _trouble(pod: dict[str, Any]) -> tuple[bool, int]:
    """Higher for a pod in a worse state: not ready first, then the most restarts."""
    status = pod.get("status") or {}
    ready = any(
        c.get("type") == "Ready" and c.get("status") == "True"
        for c in status.get("conditions") or []
    )
    restarts = sum(c.get("restartCount") or 0 for c in status.get("containerStatuses") or [])
    return (not ready, restarts)


def _yaml(data: Any) -> str:
    # One value per line, however long: a folded one could split a secret from its key.
    return yaml.safe_dump(data, sort_keys=False, allow_unicode=True, width=float("inf"))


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
    """Without bookkeeping, nor the values of environment variables, arguments and headers."""
    if isinstance(data, list):
        return [_masked(v) for v in data]
    if not isinstance(data, dict):
        return data
    out = {}
    for key, value in data.items():
        if key == "managedFields" or key.endswith("/last-applied-configuration"):
            continue  # the second repeats the whole manifest, values included
        if key in ("env", "httpHeaders") and isinstance(value, list):
            value = [{**v, "value": _MASK} if _has_value(v) else v for v in value]
        if key in ("command", "args") and isinstance(value, list):
            value = [
                v if key == "command" and i == 0 else _masked_argument(v)
                for i, v in enumerate(value)
            ]
        out[key] = _masked(value)
    return out


def _masked_argument(value: Any) -> str:
    """The name of an option, without its value. Anything else can be a secret."""
    option = re.match(r"(--[A-Za-z][\w.-]*)(=?)|-[A-Za-z]$", str(value))
    if option is None:
        return _MASK
    return f"{option[1]}={_MASK}" if option[2] else option[0]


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
