# -#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#
# __creation__ = 2026-12-29
# __author__ = "jndjama (Joy Ndjama)"
# __copyright__ = "Copyright 2026 ALTIKVA."
# __licence__ = "Apache-2.0 (https://www.apache.org/licenses/LICENSE-2.0)"
# -#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#
# Description: Tests for the built-in investigator: its reads, its conversation with
#              the model (the real SDK over a scripted transport), and its limits.

from __future__ import annotations

import json
from collections.abc import Callable
from typing import Any

import pytest
from pydantic import ValidationError
from typer.testing import CliRunner

from _fakes import ScriptedProvider
from spero.ai import AnthropicLLM, LLMError
from spero.cli import app
from spero.config import settings
from spero.core.investigate import run_investigation
from spero.core.models import Policy, TargetPolicy
from spero.investigators import ClaudeInvestigator, Incident, Report, ReportStatus
from spero.investigators.claude import MAX_READ_CHARS, MAX_READS
from spero.investigators.reads import MAX_CHARS, MAX_LOGS, ReadError, reads_for
from spero.providers.command import CommandResult
from spero.providers.kubernetes import KubernetesProvider
from spero.store import Event, init_db, make_engine, session_scope

anthropic = pytest.importorskip("anthropic")
httpx2 = pytest.importorskip("httpx2")

REPORT = {"status": "completed", "summary": "The image cannot start."}
INCIDENT = Incident(
    id="i1",
    target="orders",
    provider="k8s:/shop",
    probe="deployment",
    detail="0/2 ready",
    detected_at="2026-12-29T10:00:00+00:00",
)
POD = {
    "metadata": {
        "name": "orders-7f-abc",
        "ownerReferences": [{"kind": "ReplicaSet", "name": "orders-7f"}],
    },
    "status": {
        "phase": "Running",
        "conditions": [{"type": "Ready", "status": "False", "reason": "ContainersNotReady"}],
        "containerStatuses": [
            {
                "name": "app",
                "restartCount": 7,
                "state": {"waiting": {"reason": "CrashLoopBackOff"}},
                "lastState": {"terminated": {"exitCode": 1, "message": "last log line"}},
            }
        ],
    },
}
DEPLOYMENT = {
    "metadata": {
        "name": "orders",
        "managedFields": [{"manager": "kubectl"}],
        "annotations": {"kubectl.kubernetes.io/last-applied-configuration": "s3cret-in-manifest"},
    },
    "spec": {
        "selector": {"matchLabels": {"app": "orders"}},
        "template": {
            "spec": {
                "containers": [
                    {
                        "name": "app",
                        "env": [
                            {"name": "DB_URL", "value": "s3cret-in-env"},
                            {"name": "KEY", "valueFrom": {"secretKeyRef": {"name": "db"}}},
                        ],
                    }
                ]
            }
        },
    },
}
EVENTS = {
    "items": [
        {
            "involvedObject": {"kind": kind, "name": name},
            "type": "Warning",
            "reason": reason,
            "message": reason,
            "lastTimestamp": "2026-12-29T09:59:00Z",
        }
        for kind, name, reason in (
            ("Pod", "orders-7f-abc", "BackOff"),
            ("ReplicaSet", "orders-7f", "FailedCreate"),
            ("Pod", "orders-6d4f8bbc5-x2x4z", "GonePod"),
            ("ReplicaSet", "orders-6d4f8bbc5", "GoneSet"),
            ("Pod", "billing-1", "NotOurs"),
            ("Deployment", "orders-admin", "NotOurs"),
            ("ReplicaSet", "orders-admin-6d4f8bbc5", "NotOurs"),
            ("Pod", "orders-admin-6d4f8bbc5-x2x4z", "NotOurs"),
        )
    ]
}


def _target(**investigate: object) -> TargetPolicy:
    return TargetPolicy.model_validate(
        {
            "name": "orders",
            "provider": "k8s:/shop",
            "probe": {"type": "deployment", "params": {"name": "orders"}},
            "investigate": {"by": "claude", **investigate},
        }
    )


WITH_LOGS = _target(reads=["kubernetes", "kubernetes-logs"])


class Kubectl(ScriptedProvider, KubernetesProvider):
    """A Kubernetes provider whose kubectl is scripted."""


def _kubectl(argv: list[str]) -> CommandResult:
    line = " ".join(argv)
    if line.startswith("logs"):
        out = "2026-12-29T09:59:41Z KeyError: DB_URL password=hunter2"
    elif "events" in argv:
        out = json.dumps(EVENTS)
    elif "pods" in argv:
        assert "app=orders" in argv
        out = json.dumps({"items": [POD]})
    else:
        out = json.dumps(DEPLOYMENT)
    return CommandResult(0, out, "", line)


@pytest.fixture
def kubectl(monkeypatch: pytest.MonkeyPatch) -> ScriptedProvider:
    provider = Kubectl(_kubectl)
    monkeypatch.setattr("spero.investigators.reads.make_provider", lambda spec: provider)
    return provider


class Model:
    """The API behind the real SDK: gives one scripted answer per request."""

    def __init__(self, *turns: Any) -> None:
        self.turns = list(turns)
        self.requests: list[dict[str, Any]] = []

    def __call__(self, request: Any) -> Any:
        self.requests.append(json.loads(request.content))
        turn = self.turns.pop(0) if len(self.turns) > 1 else self.turns[0]
        if isinstance(turn, int):
            body = {"type": "error", "error": {"type": "x", "message": "invalid x-api-key"}}
            return httpx2.Response(turn, json=body)
        content, stop = turn
        return httpx2.Response(
            200,
            json={
                "id": "msg_1",
                "type": "message",
                "role": "assistant",
                "model": "m",
                "content": content,
                "stop_reason": stop,
                "stop_sequence": None,
                "usage": {
                    "input_tokens": 100,
                    "output_tokens": 10,
                    "cache_read_input_tokens": 50,
                    "cache_creation_input_tokens": 0,
                },
            },
        )

    def results(self, request: int) -> list[dict[str, Any]]:
        """What the last message of a request answered to the model's calls."""
        last = self.requests[request]["messages"][-1]["content"]
        return [b for b in last if b["type"] == "tool_result"]


def _use(*calls: tuple[str, dict[str, Any]]) -> tuple[list[dict[str, Any]], str]:
    blocks: list[dict[str, Any]] = [{"type": "thinking", "thinking": "", "signature": "sig"}]
    for i, (name, args) in enumerate(calls):
        blocks.append({"type": "tool_use", "id": f"t{i}", "name": name, "input": args})
    return blocks, "tool_use"


@pytest.fixture
def model(monkeypatch: pytest.MonkeyPatch) -> Callable[..., Model]:
    def script(*turns: Any) -> Model:
        fake = Model(*turns)

        def make_client(**kw: object) -> Any:
            transport = httpx2.MockTransport(fake)
            http = httpx2.AsyncClient(transport=transport)
            return anthropic.AsyncAnthropic(api_key="k", max_retries=0, http_client=http)

        monkeypatch.setattr("spero.investigators.claude.make_client", make_client)
        monkeypatch.setattr("spero.ai.llm.make_client", make_client)
        return fake

    return script


async def _run(target: TargetPolicy | None = None, *, redact: bool = True, **kw: Any) -> Report:
    return await run_investigation(
        ClaudeInvestigator(**kw), INCIDENT, target or WITH_LOGS, timeout=20, redact=redact
    )


# --- reads ------------------------------------------------------------------------


async def _read(
    name: str, target: TargetPolicy | None = None, *, redact: bool = True, **args: object
) -> str:
    read = next(r for r in reads_for(target or WITH_LOGS) if r.name == name)
    return await read.text(read.args.model_validate(args), redact=redact)


async def test_object_hides_environment_values_wherever_they_are(kubectl: object) -> None:
    text = await _read("kubernetes_object")
    assert "DB_URL" in text
    assert "secretKeyRef" in text
    assert "s3cret" not in text
    assert "managedFields" not in text


async def test_pods_are_found_through_the_deployment(kubectl: object) -> None:
    text = await _read("kubernetes_pods")
    assert "CrashLoopBackOff" in text
    assert "exitCode: 1" in text


async def test_events_of_other_services_are_left_out(kubectl: object) -> None:
    text = await _read("kubernetes_events")
    assert "BackOff" in text
    assert "FailedCreate" in text
    assert "GonePod" in text
    assert "GoneSet" in text
    assert "NotOurs" not in text


async def test_log_arguments_are_bounded(kubectl: ScriptedProvider) -> None:
    await _read("kubernetes_logs", lines=500, previous=True)
    assert "--previous" in kubectl.commands[-1]
    for bad in ({"lines": 501}, {"lines": 0}, {"namespace": "kube-system"}):
        with pytest.raises(ValidationError):
            await _read("kubernetes_logs", **bad)


def _logs_of(pods: list[dict[str, Any]], log: Callable[[str, str], CommandResult]) -> Any:
    """kubectl for a deployment with these pods; ``log`` gets a pod and a container."""

    def answer(argv: list[str]) -> CommandResult:
        if argv[0] == "logs":
            return log(argv[1].removeprefix("pod/"), argv[argv.index("-c") + 1])
        if "pods" in argv:
            return CommandResult(0, json.dumps({"items": pods}), "", "")
        return _kubectl(argv)

    return answer


def _pod(name: str, *, ready: bool = True, **restarts: int) -> dict[str, Any]:
    return {
        "metadata": {"name": name},
        "status": {
            "conditions": [{"type": "Ready", "status": str(ready)}],
            "containerStatuses": [
                {"name": c, "restartCount": n, "ready": ready} for c, n in restarts.items()
            ],
        },
    }


@pytest.fixture
def cluster(monkeypatch: pytest.MonkeyPatch) -> Callable[..., ScriptedProvider]:
    def script(pods: list[dict[str, Any]], log: Any) -> ScriptedProvider:
        provider = Kubectl(_logs_of(pods, log))
        monkeypatch.setattr("spero.investigators.reads.make_provider", lambda spec: provider)
        return provider

    return script


async def test_the_crashing_replica_is_read_and_not_drowned(cluster: Any) -> None:
    def log(pod: str, container: str) -> CommandResult:
        text = "Traceback: DB_URL" if pod == "orders-c" else "fine\n" * 20_000
        return CommandResult(0, text, "", "")

    pods = [_pod("orders-a", app=0), _pod("orders-b", app=0), _pod("orders-c", ready=False, app=9)]
    cluster(pods, log)
    text = await _read("kubernetes_logs")
    assert text.startswith("--- orders-c/app\nTraceback: DB_URL\n--- end of orders-c/app")
    assert "--- end of orders-a/app" in text
    assert "earlier characters cut" in text
    assert len(text) < MAX_CHARS + 500

    only = await _read("kubernetes_logs", pod="orders-c")
    assert "orders-a" not in only
    with pytest.raises(ReadError, match="not a pod of the target"):
        await _read("kubernetes_logs", pod="billing-1")


async def test_one_container_without_a_log_does_not_hide_the_others(cluster: Any) -> None:
    def log(pod: str, container: str) -> CommandResult:
        if container == "sidecar":
            return CommandResult(1, "", "container is waiting to start: password=hunter2", "")
        return CommandResult(0, "KeyError: DB_URL", "", "")

    kubectl = cluster([_pod("orders-a", app=3, sidecar=0)], log)
    text = await _read("kubernetes_logs")
    assert "KeyError" in text
    assert "could not be read: container is waiting" in text
    assert "hunter2" not in text
    # Only a container that restarted has a previous one.
    kubectl.commands.clear()
    assert "sidecar" not in await _read("kubernetes_logs", previous=True)
    assert sum(c[0] == "logs" for c in kubectl.commands) == 1


async def test_the_containers_left_out_are_named(cluster: Any) -> None:
    pods = [_pod(f"orders-{n}", app=0) for n in range(MAX_LOGS + 2)]
    kubectl = cluster(pods, lambda pod, container: CommandResult(0, "fine", "", ""))
    text = await _read("kubernetes_logs", lines=60)
    assert f"[2 more containers not read: orders-{MAX_LOGS}/app" in text
    logs = [c for c in kubectl.commands if c[0] == "logs"]
    assert len(logs) == MAX_LOGS
    assert logs[0][logs[0].index("--tail") + 1] == str(60 // MAX_LOGS)


async def test_a_reading_is_masked_before_it_is_cut(cluster: Any) -> None:
    # The cut falls inside the value: cut first, its end would go out as is.
    end = "\n--- end of orders-a/app"
    tail = "b " * ((MAX_CHARS - len(end)) // 2 - 4)
    cluster(
        [_pod("orders-a", app=0)],
        lambda pod, container: CommandResult(
            0, "a " * 500 + "password=hunter2secret " + tail, "", ""
        ),
    )
    raw = await _read("kubernetes_logs", redact=False)
    assert "password" not in raw  # the case is the right one
    assert "secret" in raw
    text = await _read("kubernetes_logs")
    assert "secret" not in text
    assert "earlier characters cut" in text


async def test_a_huge_log_is_trimmed_at_a_line_before_it_is_masked(cluster: Any) -> None:
    log = "password=" + "hunter2 secret " * 40_000 + "\nthe end"
    cluster([_pod("orders-a", app=0)], lambda pod, container: CommandResult(0, log, "", ""))
    text = await _read("kubernetes_logs")
    assert "secret" not in text
    assert "the end" in text


async def test_arguments_and_probe_headers_are_masked(monkeypatch: pytest.MonkeyPatch) -> None:
    container = {
        "name": "app",
        "command": ["/bin/orders", "-pS3CRET", "--key=S3CRET"],
        "args": ["--verbose", "-c", "curl -u ana:S3CRET x"],
        "livenessProbe": {
            "httpGet": {"httpHeaders": [{"name": "X-Key", "value": "S3CRET"}], "path": "/up"},
        },
    }
    data = {"spec": {"template": {"spec": {"containers": [container]}}}}
    provider = Kubectl(lambda argv: CommandResult(0, json.dumps(data), "", ""))
    monkeypatch.setattr("spero.investigators.reads.make_provider", lambda spec: provider)
    text = await _read("kubernetes_object", redact=False)
    assert "S3CRET" not in text
    for kept in ("/bin/orders", "--key=***", "--verbose", "X-Key", "/up"):
        assert kept in text


async def test_the_selector_keeps_all_its_conditions(cluster: Any) -> None:
    provider = cluster([], lambda pod, container: CommandResult(0, "", "", ""))
    selector = {
        "matchLabels": {"app": "orders"},
        "matchExpressions": [
            {"key": "tier", "operator": "In", "values": ["web", "api"]},
            {"key": "canary", "operator": "DoesNotExist"},
        ],
    }
    first = provider._handler

    def answer(argv: list[str]) -> CommandResult:
        if "deployment/orders" in argv:
            return CommandResult(0, json.dumps({"spec": {"selector": selector}}), "", "")
        return first(argv)

    provider._handler = answer
    await _read("kubernetes_logs")
    assert "app=orders,tier in (web,api),!canary" in provider.commands[-1]
    selector["matchExpressions"] = [{"key": "tier", "operator": "Near"}]
    with pytest.raises(ReadError, match="unknown selector operator"):
        await _read("kubernetes_logs")


@pytest.mark.parametrize(
    ("reads", "names"),
    [
        (None, {"object", "pods", "events"}),  # logs have to be asked for
        (["kubernetes"], {"object", "pods", "events"}),
        (["kubernetes", "kubernetes-logs"], {"object", "pods", "events", "logs"}),
        (["kubernetes-logs"], {"logs"}),
        ([], set()),
    ],
)
def test_the_policy_says_what_may_be_read(reads: object, names: set[str]) -> None:
    found = {r.name.removeprefix("kubernetes_") for r in reads_for(_target(reads=reads))}
    assert found == names


async def test_without_logs_the_last_words_of_a_container_are_not_shown(kubectl: object) -> None:
    # terminationMessagePolicy: FallbackToLogsOnError puts the end of the log there.
    assert "last log line" in await _read("kubernetes_pods", WITH_LOGS)
    text = await _read("kubernetes_pods", _target())
    assert "last log line" not in text
    assert "exitCode: 1" in text


def test_a_secret_and_a_host_offer_no_read() -> None:
    cert = {"type": "cert-expiry", "params": {"secret": "tls"}}
    assert reads_for(TargetPolicy(name="c", provider="k8s:/shop", probe=cert)) == []
    unit = {"type": "systemd", "params": {"unit": "web.service"}}
    assert reads_for(TargetPolicy(name="w", probe=unit)) == []


# --- conversation -----------------------------------------------------------------


async def test_reads_then_reports(kubectl: object, model: Callable[..., Model]) -> None:
    first = _use(("kubernetes_pods", {}), ("kubernetes_logs", {"lines": 50}))
    api = model(first, _use(("submit_report", {**REPORT, "probable_cause": "DB_URL is unset"})))
    report = await _run()
    assert report.status is ReportStatus.completed
    assert report.probable_cause == "DB_URL is unset"
    assert report.usage is not None
    assert (report.usage.turns, report.usage.input_tokens) == (2, 300)
    assert (report.usage.cached_tokens, report.usage.output_tokens) == (100, 20)

    sent = api.requests[0]
    assert sent["model"] == "claude-opus-5-5"
    assert "tool_choice" not in sent
    assert "0/2 ready" in sent["messages"][0]["content"]
    # The model's blocks go back unchanged, and both answers in one message.
    assert api.requests[1]["messages"][1]["content"] == first[0]
    pods, logs = api.results(1)
    assert "CrashLoopBackOff" in pods["content"]
    assert "KeyError" in logs["content"]
    assert "hunter2" not in logs["content"]


async def test_redaction_can_be_turned_off(kubectl: object, model: Callable[..., Model]) -> None:
    api = model(_use(("kubernetes_logs", {})), _use(("submit_report", REPORT)))
    await _run(redact=False)
    assert "hunter2" in api.results(1)[0]["content"]


async def test_what_cannot_be_read_is_told_to_the_model(
    model: Callable[..., Model], monkeypatch: pytest.MonkeyPatch
) -> None:
    provider = Kubectl(lambda argv: CommandResult(1, "", "Forbidden: pods/log", ""))
    monkeypatch.setattr("spero.investigators.reads.make_provider", lambda spec: provider)
    calls = _use(("kubernetes_logs", {}), ("kubernetes_logs", {"lines": 9999}), ("delete_pod", {}))
    api = model(calls, _use(("submit_report", REPORT)))
    assert (await _run()).status is ReportStatus.completed
    denied, bad, unknown = api.results(1)
    assert all(r["is_error"] for r in (denied, bad, unknown))
    assert "Forbidden" in denied["content"]
    assert "lines" in bad["content"]
    assert "unknown tool" in unknown["content"]


async def test_an_invalid_report_can_be_corrected(
    kubectl: object, model: Callable[..., Model]
) -> None:
    api = model(
        _use(("submit_report", {"status": "failed", "summary": ""})),
        _use(("submit_report", {**REPORT, "summary": "x" * 5000})),
        _use(("submit_report", REPORT)),
    )
    assert (await _run()).status is ReportStatus.completed
    assert "status" in api.results(1)[0]["content"]
    assert "summary" in api.results(2)[0]["content"]


async def test_a_plain_answer_is_sent_back_once(
    kubectl: object, model: Callable[..., Model]
) -> None:
    api = model(([{"type": "text", "text": "It is the image."}], "end_turn"))
    report = await _run()
    assert report.status is ReportStatus.failed
    assert len(api.requests) == 2


@pytest.mark.parametrize("stop", ["refusal", "max_tokens"])
async def test_a_call_cut_short_is_not_run(
    kubectl: ScriptedProvider, model: Callable[..., Model], stop: str
) -> None:
    model((_use(("kubernetes_logs", {}))[0], stop))
    report = await _run()
    assert report.status is ReportStatus.failed
    assert stop in report.summary
    assert kubectl.commands == []


async def test_one_turn_cannot_ask_for_everything(
    kubectl: ScriptedProvider, model: Callable[..., Model]
) -> None:
    api = model(_use(*[("kubernetes_pods", {})] * 40), _use(("submit_report", REPORT)))
    await _run()
    results = api.results(1)
    assert len(results) == 40  # every call needs an answer
    assert [r["is_error"] for r in results] == [False] * MAX_READS + [True] * (40 - MAX_READS)
    assert "readings per turn" in results[-1]["content"]
    assert sum("pods" in c for c in kubectl.commands) == MAX_READS


async def test_the_text_of_one_turn_is_bounded(cluster: Any, model: Callable[..., Model]) -> None:
    cluster([_pod("orders-a", app=0)], lambda p, c: CommandResult(0, "word " * 9000, "", ""))
    calls = [("kubernetes_logs", {})] * 3 + [("kubernetes_pods", {})]
    api = model(_use(*calls), _use(("submit_report", REPORT)))
    await _run()
    results = api.results(1)
    assert [r["is_error"] for r in results] == [False, False, True, False]
    assert "too much text" in results[2]["content"]
    assert sum(len(r["content"]) for r in results) < MAX_READ_CHARS + 500


async def test_turns_and_tokens_are_bounded(kubectl: object, model: Callable[..., Model]) -> None:
    api = model(_use(("kubernetes_pods", {})))
    report = await _run(max_turns=3)
    assert report.status is ReportStatus.failed
    assert len(api.requests) == 3
    assert "last turn" in api.requests[2]["messages"][-1]["content"][-1]["text"]

    api = model(_use(("kubernetes_pods", {})))
    report = await _run(max_tokens=100)
    assert "no report" in report.summary
    assert len(api.requests) == 2


async def test_an_api_error_is_a_failed_report(
    kubectl: object, model: Callable[..., Model]
) -> None:
    model(401)
    report = await _run()
    assert report.status is ReportStatus.failed
    assert report.summary == "AuthenticationError (401): invalid x-api-key"


# --- policy -----------------------------------------------------------------------


def _policy(type_: str, params: dict[str, object], **investigate: object) -> dict[str, object]:
    target = _target(**investigate).model_dump(exclude_none=True)
    return {"investigators": {"claude": {"type": type_, "params": params}}, "targets": [target]}


def test_reads_are_refused_where_they_would_not_bind() -> None:
    Policy.model_validate(_policy("claude", {}, reads=["kubernetes"]))
    with pytest.raises(ValidationError, match="cannot enforce"):
        Policy.model_validate(_policy("command", {"command": "true"}, reads=["kubernetes"]))


@pytest.mark.parametrize("params", [{"effort": "huge"}, {"max_turns": 1}, {"shell": True}])
def test_bad_params_are_refused_at_load(params: dict[str, object]) -> None:
    with pytest.raises(ValidationError):
        Policy.model_validate(_policy("claude", params))


# --- diagnose and ask -------------------------------------------------------------


async def test_a_model_that_fails_says_so(model: Callable[..., Model]) -> None:
    model(401)
    with pytest.raises(LLMError, match="invalid x-api-key"):
        await AnthropicLLM().complete("why?")
    model(([], "refusal"))
    with pytest.raises(LLMError, match="refusal"):
        await AnthropicLLM().complete("why?")
    api = model(([{"type": "text", "text": "disk full"}], "end_turn"))
    assert await AnthropicLLM().complete("why?") == "disk full"
    assert api.requests[-1]["model"] == "claude-sonnet-4-6"  # an upgrade changes no bill


def test_one_setting_changes_every_model(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "ai_model", "claude-haiku-5-5")
    assert ClaudeInvestigator().model == "claude-haiku-5-5"
    assert ClaudeInvestigator(model="claude-opus-5-5").model == "claude-opus-5-5"
    assert AnthropicLLM(api_key="k").model == "claude-haiku-5-5"


def test_diagnose_reports_a_bad_key(
    model: Callable[..., Model], monkeypatch: pytest.MonkeyPatch, tmp_path: Any
) -> None:
    url = f"sqlite:///{tmp_path}/s.db"
    engine = make_engine(url)
    init_db(engine)
    with session_scope(engine) as session:
        session.add(Event(node="local", kind="probe_fail", target="web", detail="down"))
    monkeypatch.setattr(settings, "database_url", url)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "bad")
    model(401)
    result = CliRunner().invoke(app, ["diagnose", "web"])
    assert result.exit_code == 1
    assert "invalid x-api-key" in result.output
    assert "No model configured" not in result.output


def test_google_cloud_needs_a_project(monkeypatch: pytest.MonkeyPatch) -> None:
    pytest.importorskip("google.auth")
    monkeypatch.setattr(settings, "ai_platform", "vertex")
    with pytest.raises(LLMError, match="SPERO_AI_PROJECT"):
        AnthropicLLM()
    monkeypatch.setattr(settings, "ai_project", "p")
    assert isinstance(AnthropicLLM()._client, anthropic.AsyncAnthropicVertex)
