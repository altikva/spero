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
import threading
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
        {"timestamp": "2026-12-29T10:00:00Z", "textPayload": "x " * 1500},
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
    return await read.text(read.args.model_validate(args), redact=True)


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
    await reads[0].text(reads[0].args.model_validate({}), redact=True)
    sent = json.loads(google.requests[0].content)
    assert sent["resourceNames"] == [view]
    assert 'resource.labels.service_name="orders"' in sent["filter"]


async def test_logs_are_short_lines_in_order_without_the_caller(google: Google) -> None:
    lines = (await _read("logs")).splitlines()
    assert len(lines) == 3
    assert " [cut] " in lines[0]
    assert "GET /pay 503" in lines[1]
    assert "KeyError: DB_URL" in lines[2]
    assert "orders-2" in lines[2]
    for hidden in ("token=abc", "203.0.113.9", "curl"):
        assert hidden not in "".join(lines)


def _say(google: Google, *payloads: object) -> None:
    entries = [
        {"textPayload" if isinstance(p, str) else "jsonPayload": p, "timestamp": "T"}
        for p in payloads
    ]
    google.answer = lambda request: httpx.Response(200, json={"entries": entries})


@pytest.mark.parametrize(
    "payload",
    [
        '203.0.113.9:0 - "GET /pay?code=HIDE HTTP/1.1" 500',
        "GET https://orders.example/pay?code=HIDE&state=HIDE from 2001:db8::9",
        "GET /pay?HIDE 500 [203.0.113.9]",
        r'{"url": "/pay?code=HIDE\u0026state=HIDE", "ip": "203.0.113.9"}',
        {"msg": "GET /pay?code=HIDE", "client": "::ffff:203.0.113.9"},
        {"request": {"query_string": "code=HIDE", "path": "/pay", "ip": "2001:db8::9"}},
    ],
)
async def test_callers_are_left_out_of_any_payload(google: Google, payload: object) -> None:
    _say(google, payload)
    text = await _read("logs")
    assert "/pay" in text
    for hidden in ("HIDE", "203.0.113", "2001:db8"):
        assert hidden not in text


async def test_what_explains_a_failure_is_kept(google: Google) -> None:
    said = "10:00:01 v1.2.3 connect 10.8.0.5:5432 refused, [::1]:8080 up, why? std::bad_alloc"
    _say(google, said)
    assert said in await _read("logs")


async def test_an_entry_is_masked_before_it_is_cut(google: Google) -> None:
    long = "a " * 480 + "eyJhbGciOiJIUzI1NiJ9." + "b" * 60 + "." + "c" * 60
    _say(google, long, {"password": "hunter2 secret", "msg": "KeyError"}, "d" * 300_000)
    text = await _read("logs")
    assert "eyJ" not in text
    assert "hunter2" not in text
    assert "KeyError" in text
    assert max(len(line) for line in text.splitlines()) <= 1000 + len(" [cut] ")


async def test_nothing_found_does_not_read_as_no_error(google: Google) -> None:
    google.answer = lambda request: httpx.Response(200, json={})
    assert "min_severity DEFAULT" in await _read("logs")
    assert await _read("logs", min_severity="DEFAULT") == "no entry found, at any severity"


@pytest.mark.parametrize(("pages", "says_unfinished"), [(3, False), (50, True)])
async def test_an_unfinished_search_goes_on_then_says_so(
    google: Google, pages: int, says_unfinished: bool
) -> None:
    def answer(request: httpx.Request) -> httpx.Response:
        page = int(json.loads(request.content).get("pageToken", "1"))
        if page < pages:
            return httpx.Response(200, json={"nextPageToken": str(page + 1)})
        return httpx.Response(200, json={"entries": [{"textPayload": "KeyError"}]})

    google.answer = answer
    text = await _read("logs", min_severity="ERROR")
    assert ("did not finish" in text) is says_unfinished
    assert ("KeyError" in text) is not says_unfinished
    assert ("no entry found at ERROR or above" in text) is says_unfinished
    assert len(google.requests) == min(pages, 5)
    sent = [json.loads(r.content) for r in google.requests]
    assert len({(s["filter"], s["pageSize"]) for s in sent}) == 1


async def test_an_unfinished_search_says_so_when_the_text_is_cut(google: Google) -> None:
    page = {"entries": [{"textPayload": "y " * 450}] * 10, "nextPageToken": "more"}
    google.answer = lambda request: httpx.Response(200, json=page)
    text = await _read("logs", entries=200)
    assert "earlier characters cut" in text
    assert "did not finish" in text.splitlines()[-1]


async def test_both_ends_of_a_long_entry_are_kept(google: Google) -> None:
    middle = '  File "/app/main.py", line 3, in pay\n'
    for count in (60, 5000):
        _say(google, f"Traceback\n{middle * count}KeyError: 'DB_URL'")
        line = (await _read("logs")).splitlines()[0]
        assert "Traceback" in line
        assert line.endswith("KeyError: 'DB_URL'")
        assert len(line) < 1100


async def test_the_end_of_a_long_entry_is_masked_with_what_precedes_it(google: Google) -> None:
    key = (
        "x " * 4000 + "-----BEGIN PRIVATE KEY-----\n" + "QUJD\n" * 600 + "-----END PRIVATE KEY-----"
    )
    _say(google, key, {"msg": "x " * 5000, "password": "HIDE " * 3000})
    text = await _read("logs")
    assert "QUJD" not in text
    assert "HIDE" not in text


async def test_the_latest_revisions_are_found_on_any_page(google: Google) -> None:
    def answer(request: httpx.Request) -> httpx.Response:
        if not request.url.path.endswith("revisions"):
            return httpx.Response(200, json=SERVICE)
        page = int(request.url.params.get("pageToken", "1"))
        one = {"name": f"r/orders-{page}", "createTime": f"2026-12-0{page}T00:00:00Z"}
        body = {"revisions": [one]}
        if page < last:
            body["nextPageToken"] = str(page + 1)  # type: ignore[assignment]
        return httpx.Response(200, json=body)

    google.answer = answer
    last = 3
    text = await _read("revisions")
    assert text.index("orders-3") < text.index("name: orders-1")
    assert "not_listed" not in text
    last = 99
    assert "not_listed" in await _read("revisions")


async def test_credentials_that_do_not_answer_end_the_reading(
    google: Google, monkeypatch: pytest.MonkeyPatch
) -> None:
    release = threading.Event()
    monkeypatch.setattr(cloud_run, "_TIMEOUT_S", 0.05)
    monkeypatch.setattr(cloud_run, "_google_signer", lambda: lambda m, u: release.wait(5))
    try:
        with pytest.raises(ReadError, match=r"no answer after 0\.05 s"):
            await _read("logs")
    finally:
        release.set()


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
