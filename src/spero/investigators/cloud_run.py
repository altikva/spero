# -#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#
# __creation__ = 2026-12-29
# __author__ = "jndjama (Joy Ndjama)"
# __copyright__ = "Copyright 2026 ALTIKVA."
# __licence__ = "Apache-2.0 (https://www.apache.org/licenses/LICENSE-2.0)"
# -#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#
# Description: Read-only readings of one Cloud Run service: logs, metrics, revisions.

"""Readings of one Cloud Run service, through Google Cloud's REST APIs.

The policy names the project, the region and the service, and which of the three kinds
of reading is allowed. The model only picks a time window, a severity, a word to look
for or a metric from a list. Credentials are Google's application default ones: what
they may do is decided by IAM, so give them the few permissions the README lists.
"""

from __future__ import annotations

import asyncio
import functools
import ipaddress
import json
import re
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any, Literal
from urllib.parse import urlsplit

import httpx
import yaml
from pydantic import BaseModel, ConfigDict, Field, model_validator

from spero.core.models import CloudRunScope
from spero.investigators.reads import NoArgs, Read, ReadError, ends, scrub

# The one scope that every kind of application default credentials accepts.
_SCOPE = "https://www.googleapis.com/auth/cloud-platform"
_LOGGING = "https://logging.googleapis.com/v2"
_MONITORING = "https://monitoring.googleapis.com/v3"
_RUN = "https://run.googleapis.com/v2"
_TIMEOUT_S = 30.0
_MAX_LINE = 1000
_MAX_ENTRY = 8000  # of one entry, before it is cut to a line
_MAX_SEARCHES = 5  # calls for one reading of the logs
_MAX_PAGES = 10  # of 100 revisions
_MAX_POINTS = 60  # per series


class _Window(BaseModel):
    model_config = ConfigDict(extra="forbid")

    from_minutes_ago: int = Field(default=60, ge=1, le=10_080, description="Start, up to 7 days.")
    to_minutes_ago: int = Field(default=0, ge=0, description="End. 0 is now.")

    @model_validator(mode="after")
    def _in_order(self) -> _Window:
        if self.to_minutes_ago >= self.from_minutes_ago:
            raise ValueError("to_minutes_ago must be smaller than from_minutes_ago")
        return self

    def bounds(self) -> tuple[str, str]:
        now = datetime.now(UTC)
        start = now - timedelta(minutes=self.from_minutes_ago)
        end = now - timedelta(minutes=self.to_minutes_ago)
        return _stamp(start), _stamp(end)


class LogArgs(_Window):
    min_severity: Literal["DEFAULT", "INFO", "WARNING", "ERROR", "CRITICAL"] = Field(
        default="WARNING",
        description="DEFAULT means every entry, those without a severity included.",
    )
    # Goes into a filter between quotes, hence nothing that could close them.
    contains: str = Field(
        default="",
        max_length=100,
        pattern=r'^[^"\\\x00-\x1f]*$',
        description="Only the entries with this text. No quote nor backslash.",
    )
    entries: int = Field(default=100, ge=1, le=200, description="How many of the latest entries.")


MetricName = Literal["requests", "latency_p95", "instances", "memory_p95", "cpu_p95"]

# metric type, aligner, reducer, label to group by
_METRICS: dict[str, tuple[str, str, str, str]] = {
    "requests": ("request_count", "ALIGN_DELTA", "REDUCE_SUM", "response_code_class"),
    "latency_p95": ("request_latencies", "ALIGN_DELTA", "REDUCE_PERCENTILE_95", ""),
    "instances": ("container/instance_count", "ALIGN_MAX", "REDUCE_SUM", "state"),
    "memory_p95": ("container/memory/utilizations", "ALIGN_DELTA", "REDUCE_PERCENTILE_95", ""),
    "cpu_p95": ("container/cpu/utilizations", "ALIGN_DELTA", "REDUCE_PERCENTILE_95", ""),
}


class MetricArgs(_Window):
    metric: MetricName = Field(
        description="requests: count per step by response class. latency_p95: milliseconds. "
        "instances: count by state. memory_p95 and cpu_p95: share of the limit, from 0 to 1."
    )


def cloud_run_reads(scope: CloudRunScope) -> list[Read]:
    """The readings the policy allows on the service."""
    service = _CloudRun(scope)
    every = {
        "logs": Read(
            "cloud_run_logs",
            "Log entries of the Cloud Run service, oldest first: application output, requests "
            "and platform messages. Plain text that the service prints usually has no severity, "
            "a stack trace included: only min_severity DEFAULT shows it.",
            service.read_logs,
            LogArgs,
            keep_end=True,
            max_line=_MAX_LINE,
        ),
        "metrics": Read(
            "cloud_run_metrics",
            "One metric of the Cloud Run service over time. Only requests that reached a "
            "container are counted. Compare with an earlier window to know what is usual.",
            service.read_metrics,
            MetricArgs,
        ),
        "revisions": Read(
            "cloud_run_revisions",
            "State of the Cloud Run service and its latest revisions: when each was created, "
            "whether it became ready and why not, image, limits, traffic.",
            service.read_revisions,
        ),
    }
    return [read for kind, read in every.items() if kind in scope.reads]


class _CloudRun:
    def __init__(self, scope: CloudRunScope) -> None:
        self.scope = scope
        self._session = _Session()

    async def read_logs(self, args: LogArgs) -> str:
        start, end = args.bounds()
        parts = [
            'resource.type="cloud_run_revision"',
            f'resource.labels.service_name="{self.scope.service}"',
            f'resource.labels.location="{self.scope.region}"',
            f'timestamp>="{start}"',
            f'timestamp<="{end}"',
        ]
        if args.min_severity != "DEFAULT":
            parts.append(f"severity>={args.min_severity}")
        if args.contains:
            parts.append(f'"{args.contains}"')
        entries, complete = await self._search(" AND ".join(parts), args.entries)
        # In a thread: an entry can be large, and masking it takes a while.
        lines = await asyncio.to_thread(lambda: [_entry(e) for e in reversed(entries)])
        if not entries and args.min_severity == "DEFAULT":
            lines.append("no entry found, at any severity")
        elif not entries:
            lines.append(
                f"no entry found at {args.min_severity} or above. This does not mean that nothing "
                "went wrong: entries without a severity, such as a printed stack trace, are not "
                "counted here. Read again with min_severity DEFAULT."
            )
        if not complete:
            # Last: a text that is too long loses its beginning.
            lines.append(
                "The search did not finish: older entries that match may exist. "
                "Read again with a shorter window."
            )
        return "\n".join(lines)

    async def _search(self, query: str, wanted: int) -> tuple[list[dict[str, Any]], bool]:
        """The latest entries, and whether the search went to its end or found enough.

        Cloud Logging can answer with few entries, or none, before it has looked
        everywhere: it then gives a token to go on with.
        """
        found: list[dict[str, Any]] = []
        body: dict[str, Any] = {
            "resourceNames": [self.scope.log_view or f"projects/{self.scope.project}"],
            "filter": query,
            "orderBy": "timestamp desc",
            "pageSize": wanted,
        }
        for _ in range(_MAX_SEARCHES):
            page = await self._session.call("POST", f"{_LOGGING}/entries:list", json=body)
            found += page.get("entries") or []
            if len(found) >= wanted or not page.get("nextPageToken"):
                return found[:wanted], True
            body = {**body, "pageToken": str(page["nextPageToken"])}
        return found, False

    async def read_metrics(self, args: MetricArgs) -> str:
        name, aligner, reducer, label = _METRICS[args.metric]
        start, end = args.bounds()
        length = args.from_minutes_ago - args.to_minutes_ago
        step = max(1, -(-length // _MAX_POINTS))  # minutes, rounded up
        params = {
            "filter": f'metric.type="run.googleapis.com/{name}" '
            'AND resource.type="cloud_run_revision" '
            f'AND resource.labels.service_name="{self.scope.service}" '
            f'AND resource.labels.location="{self.scope.region}"',
            "interval.startTime": start,
            "interval.endTime": end,
            "aggregation.alignmentPeriod": f"{step * 60}s",
            "aggregation.perSeriesAligner": aligner,
            "aggregation.crossSeriesReducer": reducer,
        }
        if label:
            params["aggregation.groupByFields"] = f"metric.label.{label}"
        data = await self._session.call(
            "GET", f"{_MONITORING}/projects/{self.scope.project}/timeSeries", params=params
        )
        series = data.get("timeSeries") or []
        if not series:
            return "no data for this window (which is not the same as zero)"
        lines = [f"{args.metric}, one value every {step} min, time is the end of the step"]
        for one in series:
            labels = (one.get("metric") or {}).get("labels") or {}
            lines.append(f"{labels.get(label, 'all') if label else 'all'}:")
            lines += [
                f"  {_get(p, 'interval', 'endTime')} {_number(p.get('value') or {})}"
                for p in reversed(one.get("points") or [])
            ]
        return "\n".join(lines)

    async def read_revisions(self, _: NoArgs) -> str:
        scope = self.scope
        url = f"{_RUN}/projects/{scope.project}/locations/{scope.region}/services/{scope.service}"
        service, listed = await asyncio.gather(
            self._session.call("GET", url),
            self._list_revisions(f"{url}/revisions"),
        )
        found, complete = listed
        revisions = sorted(found, key=lambda r: r.get("createTime") or "", reverse=True)
        # Named one by one: a revision also holds environment values and people's addresses.
        shown: dict[str, Any] = {
            "service": {
                "updated": service.get("updateTime"),
                "latest_ready_revision": _last(service.get("latestReadyRevision")),
                "latest_created_revision": _last(service.get("latestCreatedRevision")),
                "conditions": _conditions(
                    [service.get("terminalCondition"), *(service.get("conditions") or [])]
                ),
                "traffic": [
                    {"revision": _last(t.get("revision")) or "latest", "percent": t.get("percent")}
                    for t in service.get("trafficStatuses") or []
                ],
            },
            "revisions": [
                {
                    "name": _last(r.get("name")),
                    "created": r.get("createTime"),
                    "conditions": _conditions(r.get("conditions") or []),
                    "scaling": r.get("scaling"),
                    "timeout": r.get("timeout"),
                    "max_concurrent_requests": r.get("maxInstanceRequestConcurrency"),
                    "containers": [
                        {
                            "name": c.get("name"),
                            "image": c.get("image"),
                            "limits": (c.get("resources") or {}).get("limits"),
                        }
                        for c in r.get("containers") or []
                    ],
                }
                for r in revisions[:10]
            ],
        }
        if not complete:
            shown["not_listed"] = "there are more revisions, some of which may be more recent"
        return yaml.safe_dump(shown, sort_keys=False, allow_unicode=True, width=float("inf"))

    async def _list_revisions(self, url: str) -> tuple[list[dict[str, Any]], bool]:
        """The revisions, and whether these are all. The API promises no order."""
        found: list[dict[str, Any]] = []
        params = {"pageSize": "100"}
        for _ in range(_MAX_PAGES):
            page = await self._session.call("GET", url, params=params)
            found += page.get("revisions") or []
            if not page.get("nextPageToken"):
                return found, True
            params = {**params, "pageToken": str(page["nextPageToken"])}
        return found, False


class _Session:
    """Calls with the application default credentials, loaded at the first one."""

    def __init__(self) -> None:
        self._sign: Callable[[str, str], dict[str, str]] | None = None
        self._lock = asyncio.Lock()

    async def call(self, method: str, url: str, **kw: Any) -> dict[str, Any]:
        async with self._lock:  # one refresh of the token, not one per reading
            try:
                headers = await asyncio.wait_for(
                    asyncio.to_thread(self._headers, method, url), _TIMEOUT_S
                )
            except TimeoutError:
                raise ReadError(
                    f"no Google Cloud credentials: no answer after {_TIMEOUT_S:g} s"
                ) from None
        try:
            async with httpx.AsyncClient(timeout=_TIMEOUT_S) as client:
                r = await client.request(method, url, headers=headers, **kw)
        except httpx.HTTPError as exc:
            raise ReadError(f"{urlsplit(url).netloc}: {type(exc).__name__}") from None
        try:
            data = r.json()
        except ValueError:
            data = None
        if r.status_code != 200:
            said = _get(data, "error", "message") or r.reason_phrase
            raise ReadError(f"{urlsplit(url).netloc} answered {r.status_code}: {said}")
        if not isinstance(data, dict):
            raise ReadError(f"{urlsplit(url).netloc} did not return a JSON object")
        return data

    def _headers(self, method: str, url: str) -> dict[str, str]:
        try:
            if self._sign is None:
                self._sign = _google_signer()
            return self._sign(method, url)
        except ImportError:
            raise ReadError("Google Cloud needs an extra: pip install 'spero[gcp]'") from None
        except Exception as exc:
            raise ReadError(f"no Google Cloud credentials: {type(exc).__name__}: {exc}") from None


def _google_signer() -> Callable[[str, str], dict[str, str]]:
    import google.auth  # imported lazily so the dependency stays optional
    from google.auth.transport.requests import Request

    credentials, _ = google.auth.default(scopes=[_SCOPE])
    request = functools.partial(Request(), timeout=_TIMEOUT_S)

    def sign(method: str, url: str) -> dict[str, str]:
        headers: dict[str, str] = {}
        credentials.before_request(request, method, url, headers)  # refreshes when needed
        return headers

    return sign


def _stamp(when: datetime) -> str:
    return when.strftime("%Y-%m-%dT%H:%M:%SZ")


def _get(data: Any, *path: str) -> Any:
    for key in path:
        if not isinstance(data, dict):
            return None
        data = data.get(key)
    return data


def _last(name: str | None) -> str | None:
    return name.rsplit("/", 1)[-1] if name else None


def _number(value: dict[str, Any]) -> str:
    if "doubleValue" in value:
        return f"{value['doubleValue']:.4g}"
    return str(value.get("int64Value", "?"))


def _conditions(conditions: list[Any]) -> list[dict[str, Any]]:
    """Those that say something: not the ones that simply hold."""
    return [
        {
            "type": c.get("type"),
            "state": c.get("state"),
            "reason": c.get("reason") or c.get("revisionReason") or c.get("executionReason"),
            "message": c.get("message"),
            "since": c.get("lastTransitionTime"),
        }
        for c in conditions
        if c and (c.get("state") != "CONDITION_SUCCEEDED" or c.get("message"))
    ]


def _entry(entry: dict[str, Any]) -> str:
    """One line for a log entry, without public addresses nor query strings."""
    parts = [
        str(entry.get("timestamp") or "")[:23],
        str(entry.get("severity") or "DEFAULT"),
        str(_get(entry, "resource", "labels", "revision_name") or "-"),
    ]
    http = entry.get("httpRequest")
    if isinstance(http, dict):
        path = urlsplit(str(http.get("requestUrl") or "")).path
        parts.append(
            f"{http.get('requestMethod')} {path} {http.get('status')} {http.get('latency') or ''}"
        )
    said = ""
    if entry.get("textPayload"):
        said = str(entry["textPayload"])
    elif entry.get("jsonPayload"):
        said = json.dumps(_without_queries(entry["jsonPayload"]), ensure_ascii=False)
    elif isinstance(audit := entry.get("protoPayload"), dict):
        said = f"{audit.get('methodName')} {_get(audit, 'status', 'message') or ''}"
    said = _without_callers(said)
    if len(said) > _MAX_ENTRY:  # masked whole: what is left of a cut secret is not recognized
        said = ends(scrub(said), _MAX_ENTRY)
    parts.append(said)
    return " ".join(" ".join(parts).splitlines())


# Up to a quote, escaped or not, or a space: a URL inside a sentence or a JSON string.
_WORD = re.compile(r"""(?:[^\s"'<>\\]|\\(?!["']))+""")
_IPV4 = re.compile(r"(?<![\w.])\d{1,3}(?:\.\d{1,3}){3}(?![\w]|\.\d)")
_IPV6 = re.compile(r"(?<![\w:.])[0-9A-Fa-f]{0,4}(?::[0-9A-Fa-f]{0,4}){2,7}(?![\w:])")
# Those of the service's own network say where it failed to connect, not who called.
_OWN_NETWORKS = [
    ipaddress.ip_network(n)
    for n in (
        "0.0.0.0/8",
        "10.0.0.0/8",
        "127.0.0.0/8",
        "169.254.0.0/16",
        "172.16.0.0/12",
        "192.168.0.0/16",
        "::/127",
        "fc00::/7",
        "fe80::/10",
    )
]


def _without_callers(text: str) -> str:
    """Without the public IP addresses and the query strings that can be recognized."""
    text = _WORD.sub(_without_query, text)
    return _IPV6.sub(_without_address, _IPV4.sub(_without_address, text))


def _without_query(word: re.Match[str]) -> str:
    before, mark, query = word[0].partition("?")
    if mark and ("=" in query or (query and "/" in before)):
        return f"{before}?[query]"
    return word[0]


def _without_address(found: re.Match[str]) -> str:
    try:
        address = ipaddress.ip_address(found[0])
    except ValueError:  # a time, a version
        return found[0]
    own = any(address in n for n in _OWN_NETWORKS if n.version == address.version)
    return found[0] if own else "[IP]"


def _without_queries(data: Any) -> Any:
    """Without the fields that hold a query string on its own."""
    if isinstance(data, list):
        return [_without_queries(v) for v in data]
    if not isinstance(data, dict):
        return data
    return {
        k: "[query]"
        if re.sub(r"[^a-z]", "", str(k).lower()) in ("querystring", "queryparams", "rawquery")
        else _without_queries(v)
        for k, v in data.items()
    }
