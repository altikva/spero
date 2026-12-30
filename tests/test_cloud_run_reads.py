# -#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#
# __creation__ = 2026-12-29
# __author__ = "jndjama (Joy Ndjama)"
# __copyright__ = "Copyright 2026 ALTIKVA."
# __licence__ = "Apache-2.0 (https://www.apache.org/licenses/LICENSE-2.0)"
# -#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#
# Description: Tests for the Cloud Run readings: what is asked of Google Cloud, what is
#              left out of the answers, and what the policy allows.

from __future__ import annotations

import json
from collections.abc import Callable
from typing import Any

import httpx
import pytest
from pydantic import ValidationError

from spero.core.models import CloudRunScope, Policy, TargetPolicy
from spero.investigators import cloud_run
from spero.investigators.reads import ReadError, reads_for

SERVICE = {
    "updateTime": "2026-12-29T09:50:00Z",
    "latestReadyRevision": "projects/p/locations/r/services/orders/revisions/orders-1",
    "latestCreatedRevision": "projects/p/locations/r/services/orders/revisions/orders-2",
    "terminalCondition": {
        "type": "Ready",
        "state": "CONDITION_FAILED",
        "message": "orders-2 is not ready",
    },
    "conditions": [{"type": "RoutesReady", "state": "CONDITION_SUCCEEDED"}],
    "trafficStatuses": [{"revision": "orders-1", "percent": 100}],
    "creator": "someone@example.com",
}
REVISIONS = {
    "revisions": [
        {
            "name": f".../revisions/orders-{n}",
            "createTime": f"2026-12-2{n}T00:00:00Z",
            "creator": "someone@example.com",
            "containers": [
                {
                    "image": f"orders:{n}",
                    "env": [{"name": "DB_URL", "value": "s3cret"}],
                    "resources": {"limits": {"memory": "512Mi"}},
                }
            ],
        }
        for n in (1, 2)
    ]
}
LOGS = {
    "entries": [  # newest first, as asked
        {
            "timestamp": "2026-12-29T10:00:02.5Z",
            "severity": "ERROR",
            "resource": {"labels": {"revision_name": "orders-2"}},
            "jsonPayload": {"message": "KeyError: DB_URL"},
        },
        {
            "timestamp": "2026-12-29T10:00:01Z",
            "severity": "WARNING",
            "httpRequest": {
                "requestMethod": "GET",
                "requestUrl": "https://orders.example/pay?token=abc",
                "status": 503,
                "remoteIp": "203.0.113.9",
                "userAgent": "curl",
            },
        },
        {"timestamp": "2026-12-29T10:00:00Z", "textPayload": "x" * 3000},
    ]
}
SERIES = {
    "timeSeries": [
        {
            "metric": {"labels": {"response_code_class": "5xx"}},
            "points": [
                {"interval": {"endTime": "T2"}, "value": {"int64Value": "9"}},
                {"interval": {"endTime": "T1"}, "value": {"int64Value": "0"}},
            ],
        }
    ]
}


class Google:
    """Google Cloud's APIs, answering from the constants above."""

    def __init__(self) -> None:
        self.requests: list[httpx.Request] = []
        self.answer: Callable[[httpx.Request], httpx.Response] | None = None

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if self.answer is not None:
            return self.answer(request)
        path = request.url.path
        body = (
            LOGS
            if path.endswith("entries:list")
            else SERIES
            if path.endswith("timeSeries")
            else REVISIONS
            if path.endswith("revisions")
            else SERVICE
        )
        return httpx.Response(200, json=body)


@pytest.fixture
def google(monkeypatch: pytest.MonkeyPatch) -> Google:
    fake = Google()
    real = httpx.AsyncClient
    monkeypatch.setattr(
        cloud_run.httpx,
        "AsyncClient",
        lambda **kw: real(transport=httpx.MockTransport(fake), **kw),
    )
    monkeypatch.setattr(
        cloud_run, "_google_signer", lambda: lambda method, url: {"authorization": "Bearer t"}
    )
    return fake


def _scope(**kw: object) -> dict[str, object]:
    base = {"project": "my-project", "region": "europe-west1", "service": "orders"}
    return {**base, "reads": ["logs", "metrics", "revisions"], **kw}


async def _read(kind: str, **args: object) -> str:
    reads = cloud_run.cloud_run_reads(CloudRunScope.model_validate(_scope()))
    read = next(r for r in reads if r.name == f"cloud_run_{kind}")
    return await read.run(read.args.model_validate(args))


async def test_logs_are_asked_for_one_service_and_a_bounded_window(google: Google) -> None:
    await _read("logs", from_minutes_ago=30, min_severity="ERROR", contains="KeyError", entries=5)
    request = google.requests[0]
    assert request.headers["authorization"] == "Bearer t"
    sent = json.loads(request.content)
    assert sent["resourceNames"] == ["projects/my-project"]
    assert sent["pageSize"] == 5
    for part in (
        'resource.labels.service_name="orders"',
        'resource.labels.location="europe-west1"',
        "timestamp>=",
        "timestamp<=",
        "severity>=ERROR",
        '"KeyError"',
    ):
        assert part in sent["filter"]


async def test_logs_go_through_the_named_view_and_stay_filtered(google: Google) -> None:
    view = "projects/my-project/locations/europe-west1/buckets/orders/views/orders-only"
    reads = cloud_run.cloud_run_reads(CloudRunScope.model_validate(_scope(log_view=view)))
    await reads[0].run(reads[0].args.model_validate({}))
    sent = json.loads(google.requests[0].content)
    assert sent["resourceNames"] == [view]
    assert 'resource.labels.service_name="orders"' in sent["filter"]


async def test_logs_are_short_lines_in_order_without_the_caller(google: Google) -> None:
    lines = (await _read("logs")).splitlines()
    assert len(lines) == 3
    assert lines[0].endswith("[cut]")
    assert "GET /pay 503" in lines[1]
    assert "KeyError: DB_URL" in lines[2]
    assert "orders-2" in lines[2]
    for hidden in ("token=abc", "203.0.113.9", "curl"):
        assert hidden not in "".join(lines)


@pytest.mark.parametrize(
    ("kind", "args"),
    [
        ("logs", {"contains": '" OR resource.type="gce_instance'}),
        ("logs", {"contains": "back\\slash"}),
        ("logs", {"entries": 201}),
        ("logs", {"project": "other-project"}),
        ("logs", {"from_minutes_ago": 10_081}),
        ("logs", {"from_minutes_ago": 5, "to_minutes_ago": 5}),
        ("metrics", {"metric": "billing"}),
        ("revisions", {"service": "other"}),
    ],
)
async def test_the_model_cannot_widen_a_reading(
    google: Google, kind: str, args: dict[str, object]
) -> None:
    with pytest.raises(ValidationError):
        await _read(kind, **args)
    assert google.requests == []


async def test_metrics(google: Google) -> None:
    text = await _read("metrics", metric="requests", from_minutes_ago=180, to_minutes_ago=60)
    assert text.splitlines()[1:] == ["5xx:", "  T1 0", "  T2 9"]
    query = google.requests[0].url.params
    assert query["aggregation.alignmentPeriod"] == "120s"
    assert 'service_name="orders"' in query["filter"]
    google.answer = lambda request: httpx.Response(200, json={})
    assert "not the same as zero" in await _read("metrics", metric="latency_p95")


async def test_revisions_leave_out_values_and_people(google: Google) -> None:
    text = await _read("revisions")
    assert "orders-2 is not ready" in text
    assert "RoutesReady" not in text
    assert text.index("orders:2") < text.index("orders:1")
    assert "512Mi" in text
    for hidden in ("s3cret", "DB_URL", "someone"):
        assert hidden not in text


async def test_a_refusal_is_explained(google: Google) -> None:
    google.answer = lambda request: httpx.Response(
        403, json={"error": {"message": "Permission denied"}}
    )
    with pytest.raises(ReadError, match=r"answered 403: Permission denied"):
        await _read("logs")
    google.answer = lambda request: httpx.Response(200, text="<html>")
    with pytest.raises(ReadError, match="JSON"):
        await _read("logs")


async def test_missing_credentials_are_explained(monkeypatch: pytest.MonkeyPatch) -> None:
    def none() -> Any:
        raise RuntimeError("could not find default credentials")

    monkeypatch.setattr(cloud_run, "_google_signer", none)
    with pytest.raises(ReadError, match="no Google Cloud credentials"):
        await _read("logs")


def _target(investigate: dict[str, object]) -> dict[str, object]:
    return {
        "name": "orders",
        "probe": {"type": "http", "params": {"url": "https://orders.example"}},
        "investigate": {"by": "who", **investigate},
    }


def test_only_the_allowed_kinds_are_offered() -> None:
    target = TargetPolicy.model_validate(_target({"cloud_run": _scope(reads=["metrics"])}))
    assert [r.name for r in reads_for(target)] == ["cloud_run_metrics"]


@pytest.mark.parametrize(
    "bad",
    [
        {"reads": []},
        {"reads": ["secrets"]},
        {"project": 'p" OR "'},
        {"region": "../global"},
        {"service": "a/b"},
        {"organization": "x"},
        {"log_view": "projects/my-project"},
        {"log_view": "projects/my-project/locations/eu/buckets/b/views/v/../w"},
        {
            "log_view": "projects/my-project/locations/eu/buckets/b/views/v",
            "reads": ["metrics"],
        },
    ],
)
def test_a_bad_scope_is_refused_at_load(bad: dict[str, object]) -> None:
    with pytest.raises(ValidationError):
        CloudRunScope.model_validate(_scope(**bad))


def test_the_kinds_have_to_be_chosen() -> None:
    scope = _scope()
    del scope["reads"]
    with pytest.raises(ValidationError):
        CloudRunScope.model_validate(scope)


def test_a_scope_is_refused_on_a_program() -> None:
    target = _target({"cloud_run": _scope()})
    who = {"type": "command", "params": {"command": "true"}}
    with pytest.raises(ValidationError, match="cannot enforce"):
        Policy.model_validate({"investigators": {"who": who}, "targets": [target]})
    Policy.model_validate({"investigators": {"who": {"type": "claude"}}, "targets": [target]})
