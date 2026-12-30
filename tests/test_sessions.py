# -#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#
# __creation__ = 2026-12-30
# __author__ = "jndjama (Joy Ndjama)"
# __copyright__ = "Copyright 2026 ALTIKVA."
# __licence__ = "Apache-2.0 (https://www.apache.org/licenses/LICENSE-2.0)"
# -#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#
# Description: Tests for agent session reports: reception, tokens, rules, alerts, CLI.

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError
from sqlalchemy.exc import OperationalError
from typer.testing import CliRunner

from spero.alerting.base import Alerter
from spero.api.app import create_app
from spero.api.supervisor import Supervisor
from spero.cli import app as cli
from spero.config import Settings, settings
from spero.core import sessions as core
from spero.core.models import Policy
from spero.core.policy import load_policy_str
from spero.core.session_watch import SessionWatch
from spero.core.sessions import SessionsSpec
from spero.store import init_db, make_engine
from spero.store.sessions import SQLSessionStore

T0 = 1_800_000_000.0


class Recorder(Alerter):
    def __init__(self) -> None:
        self.sent: list[tuple[str, str, str]] = []

    async def fire(self, target: str, detail: str) -> None:
        self.sent.append(("fire", target, detail))

    async def resolve(self, target: str, detail: str) -> None:
        self.sent.append(("resolve", target, detail))

    def take(self) -> list[tuple[str, str]]:
        """What was sent since the last call, without the details."""
        out = [(kind, target) for kind, target, _ in self.sent]
        self.sent.clear()
        return out


class Bench:
    """A SessionWatch on a real SQLite store, with a clock moved by hand."""

    def __init__(self, tmp_path: Path, spec: SessionsSpec) -> None:
        engine = make_engine(f"sqlite:///{tmp_path / 's.db'}")
        init_db(engine)
        self.store = SQLSessionStore(engine)
        self.token = self.store.add_machine("mac") or ""
        self.alerts = Recorder()
        self.now = T0
        self.watch = self.restarted(spec)

    def restarted(self, spec: SessionsSpec) -> SessionWatch:
        return SessionWatch(spec, self.store, alerter=self.alerts, clock=lambda: self.now)

    async def report(self, *entries: dict[str, object], machine: str = "mac") -> core.Receipt:
        data = {"version": 1, "sessions": list(entries)}
        receipt = await self.watch.receive(machine, data)
        assert receipt is not None
        await self.watch.check()
        return receipt

    def states(self) -> dict[str, str]:
        return {s.id: s.state for s in self.store.sessions()}


def at(when: float) -> str:
    return datetime.fromtimestamp(when, UTC).isoformat()


def one(id: str = "a1", state: str = "working", **fields: object) -> dict[str, object]:
    return {"id": id, "tool": "claude-code", "state": state, **fields}


def spec(**rule: object) -> SessionsSpec:
    return SessionsSpec.model_validate({"rules": [rule]})


# -- rules and alerts ----------------------------------------------------------------


async def test_waiting_alerts_after_the_limit_and_resolves_on_the_answer(tmp_path: Path) -> None:
    b = Bench(tmp_path, spec(waiting_s=300))
    waiting = one(state="waiting", waiting_for="permission", since=at(T0))
    await b.report(waiting)
    b.now += 299
    await b.report(waiting)
    assert b.alerts.sent == []
    b.now += 1
    await b.report(waiting)
    assert b.alerts.sent == [
        ("fire", "session/mac/a1/waiting", "claude-code: waiting for a permission for 5 min")
    ]
    b.now += 60
    await b.report(waiting)
    assert len(b.alerts.sent) == 1  # one alert, however long it lasts
    b.alerts.sent.clear()
    await b.report(one(state="working"))
    assert b.alerts.sent == [("resolve", "session/mac/a1/waiting", "back to normal")]


async def test_time_spent_without_a_report_does_not_count_as_waiting(tmp_path: Path) -> None:
    b = Bench(tmp_path, spec(waiting_s=300))
    await b.report(one(state="waiting", since=at(T0)))
    b.now += 8 * 3600  # the machine sleeps
    await b.watch.check()
    assert b.alerts.sent == []


async def test_memory_and_context_each_open_their_own_alert(tmp_path: Path) -> None:
    b = Bench(tmp_path, spec(rss_gb=4, context_percent=95))
    heavy = {"rss_bytes": 4.5e9, "context_tokens": 390_000, "context_limit": 400_000}
    await b.report(one(metrics=heavy))
    assert b.alerts.take() == [
        ("fire", "session/mac/a1/context"),
        ("fire", "session/mac/a1/memory"),
    ]
    await b.report(one(metrics={**heavy, "context_tokens": 20_000}))
    assert b.alerts.take() == [("resolve", "session/mac/a1/context")]


async def test_memory_around_the_limit_does_not_flood(tmp_path: Path) -> None:
    b = Bench(tmp_path, spec(rss_gb=4))
    for gb in (4.1, 3.9, 4.1, 3.7):
        await b.report(one(metrics={"rss_bytes": gb * 1e9}))
    assert b.alerts.take() == [("fire", "session/mac/a1/memory")]
    await b.report(one(metrics={"rss_bytes": 3.5e9}))
    assert b.alerts.take() == [("resolve", "session/mac/a1/memory")]


async def test_no_default_limit(tmp_path: Path) -> None:
    b = Bench(tmp_path, spec())
    full = {"rss_bytes": 9e10, "context_tokens": 400_000, "context_limit": 400_000}
    await b.report(one(state="waiting", since=at(T0 - 9999), metrics=full))
    await b.report()
    assert b.alerts.sent == []


@pytest.mark.parametrize(
    ("fields", "key", "text"),
    [
        (
            {"state": "waiting", "waiting_for": "limit"},
            "session/mac/limit/claude-code/default",
            "3 claude-code sessions held back by an account limit",
        ),
        (
            {"state": "unknown"},
            "session/mac/unknown",
            "the state of 3 sessions cannot be read",
        ),
    ],
)
async def test_what_hits_every_session_at_once_gives_one_alert(
    tmp_path: Path, fields: dict[str, object], key: str, text: str
) -> None:
    b = Bench(tmp_path, spec(waiting_s=300))
    await b.report(*(one(f"a{i}", since=at(T0 - 400), **fields) for i in range(3)))
    assert b.alerts.sent == [("fire", key, text)]
    b.alerts.sent.clear()
    await b.report(one("a0", since=at(T0 - 400), **fields), one("a1"), one("a2"))
    assert b.alerts.sent == []  # one is still held back
    await b.report(one("a0"), one("a1"), one("a2"))
    assert b.alerts.sent == [("resolve", key, "back to normal")]


async def test_each_account_has_its_own_limit_alert(tmp_path: Path) -> None:
    b = Bench(tmp_path, spec(waiting_s=300))
    held = {"state": "waiting", "waiting_for": "limit", "since": at(T0 - 400)}
    key = "session/mac/limit/claude-code"
    await b.report(one("a", account="1", **held), one("b", account="2"))
    text = "1 claude-code session held back by a limit of account 1"
    assert b.alerts.sent == [("fire", f"{key}/1", text)]
    b.alerts.sent.clear()
    second = one("b", account="2", **held)
    await b.report(one("a", account="1", **held), second)
    assert b.alerts.take() == [("fire", f"{key}/2")]
    await b.report(one("a", account="1"), second)
    assert b.alerts.sent[-1] == ("resolve", f"{key}/1", "back to normal")


async def test_an_unreadable_session_opens_no_waiting_alert_and_closes_none(tmp_path: Path) -> None:
    b = Bench(tmp_path, spec(waiting_s=300, rss_gb=4))
    asks = one("a", "waiting", waiting_for="permission", since=at(T0 - 400))
    held = one("b", "waiting", waiting_for="limit", since=at(T0 - 400), account="1")
    heavy = one("c", metrics={"rss_bytes": 5e9})
    await b.report(asks, held, heavy)
    assert len(b.alerts.take()) == 3
    lost_sight = [one(id, "unknown", since=at(T0 - 400), account="1") for id in "abc"]
    await b.report(*lost_sight, one("d", "unknown", since=at(T0 - 400)))
    assert b.alerts.take() == [("fire", "session/mac/unknown")]
    await b.report(one("a"), one("b", account="1"), one("c", metrics={"rss_bytes": 1e9}))
    assert {event for event, _ in b.alerts.take()} == {"resolve"}
    assert b.watch.store.snapshot().open_alerts == set()


SECRET = "hunter2-not-for-sale"


async def test_a_secret_goes_nowhere(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    b = Bench(tmp_path, spec(waiting_s=300))
    waiting = one("a", "waiting", waiting_for="permission", since=at(T0 - 400))
    receipt = await b.report(
        {**waiting, "command": f"login {SECRET}", "prompt": SECRET},
        one("b", name=f"login {SECRET}"),
        one("c", account=f"{SECRET}@example.com"),
    )
    assert len(b.alerts.sent) == 1
    kept = b"".join(p.read_bytes() for p in tmp_path.rglob("*") if p.is_file())
    assert SECRET.encode() not in kept
    assert SECRET not in f"{receipt} {b.alerts.sent} {caplog.text}"


async def test_the_first_matching_rule_applies(tmp_path: Path) -> None:
    rules = SessionsSpec.model_validate(
        {"rules": [{"match": {"tool": "codex"}, "waiting_s": 9000}, {"waiting_s": 60}]}
    )
    b = Bench(tmp_path, rules)
    since = at(T0 - 600)
    codex = {**one("c", "waiting", since=since), "tool": "codex"}
    await b.report(codex, one("a", "waiting", since=since))
    assert b.alerts.take() == [("fire", "session/mac/a/waiting")]


async def test_the_name_is_shown_only_on_request(tmp_path: Path) -> None:
    rules = spec(waiting_s=60)
    b = Bench(tmp_path, rules)
    entry = one("a", "waiting", since=at(T0 - 600), name="secret-client")
    await b.report(entry)
    assert "secret-client" not in str(b.alerts.sent)
    rules.show_names = True
    await b.report({**entry, "id": "b"})
    assert "claude-code secret-client" in str(b.alerts.sent)


async def test_open_alerts_survive_a_restart(tmp_path: Path) -> None:
    rules = spec(waiting_s=60)
    b = Bench(tmp_path, rules)
    await b.report(one(state="waiting", since=at(T0 - 600)))
    assert b.alerts.take() == [("fire", "session/mac/a1/waiting")]
    b.watch = b.restarted(rules)
    await b.watch.check()
    assert b.alerts.take() == []  # not sent twice
    b.watch = b.restarted(spec())
    await b.watch.check()
    assert b.alerts.take() == [("resolve", "session/mac/a1/waiting")]  # nor left open


async def test_a_failing_channel_does_not_stop_the_checks(tmp_path: Path) -> None:
    b = Bench(tmp_path, spec(waiting_s=60))

    async def broken(target: str, detail: str) -> None:
        raise OSError("no route")

    b.alerts.fire = broken  # type: ignore[method-assign]
    await b.report(one(state="waiting", since=at(T0 - 600)))
    assert b.store.snapshot().open_alerts == {"session/mac/a1/waiting"}


async def test_an_alert_that_did_not_go_through_is_sent_again(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    b = Bench(tmp_path, spec(waiting_s=60))
    tried: list[float] = []
    secret = "https://hooks.example.com/T0/secret"

    async def broken(target: str, detail: str) -> bool:
        tried.append(b.now - T0)
        if len(tried) == 1:
            raise OSError(f"cannot reach {secret}")
        return False

    works, b.alerts.fire = b.alerts.fire, broken  # type: ignore[method-assign]
    waiting = one(state="waiting", since=at(T0 - 600))
    await b.report(waiting)
    for _ in range(400):
        b.now += 5
        await b.watch.check()
    assert tried == [0, 30, 90, 210, 450, 930]
    assert "giving up" in caplog.text
    assert secret not in caplog.text

    await b.report(one(state="working"))
    assert b.alerts.take() == [("resolve", "session/mac/a1/waiting")]
    waiting["since"] = at(b.now - 600)
    await b.report(waiting)
    b.alerts.fire = works  # type: ignore[method-assign]
    b.now += 30
    await b.watch.check()
    assert b.alerts.take() == [("fire", "session/mac/a1/waiting")]

    b.alerts.fire = broken  # type: ignore[method-assign]
    await b.report(waiting, one("a2", "waiting", since=at(b.now - 600)))
    await b.report(waiting, one("a2"))
    assert b.alerts.take() == []  # nobody heard of a2, so nothing says it is over


@pytest.mark.parametrize("ahead", [300, -300])
async def test_a_wrong_clock_does_not_move_a_wait(tmp_path: Path, ahead: int) -> None:
    b = Bench(tmp_path, spec(waiting_s=200))
    since = at(T0 + ahead)
    for _ in range(11):
        data = {"version": 1, "sent_at": at(b.now + ahead + b.now % 3)}
        data["sessions"] = [one("a", "waiting", since=since)]
        await b.watch.receive("mac", data)
        await b.watch.check()
        assert [s.since for s in b.store.sessions()] == [T0]
        b.now += 50
    assert b.alerts.take() == [("fire", "session/mac/a/waiting")]
    with pytest.raises(core.InvalidSessionReport, match="sent_at"):
        await b.watch.receive("mac", {**data, "sent_at": "noon"})


async def test_the_alert_of_a_lost_session_says_so(tmp_path: Path) -> None:
    b = Bench(tmp_path, spec(waiting_s=60))
    await b.report(one("a", "waiting", since=at(T0 - 600)))
    b.alerts.sent.clear()
    await b.report()
    assert b.alerts.sent == [("resolve", "session/mac/a/waiting", "gone without saying it ended")]


async def test_a_silent_machine_gives_one_alert(tmp_path: Path) -> None:
    rules = SessionsSpec.model_validate({"machine_silent_s": 300, "rules": [{"waiting_s": 60}]})
    b = Bench(tmp_path, rules)
    b.store.add_machine("never-reported")
    await b.report(one("a"), one("b", "waiting"))
    for _ in range(10):
        b.now += 30
        await b.watch.check()
    assert b.alerts.sent == [("fire", "session/mac/silent", "no report for 5 min")]
    b.alerts.sent.clear()
    await b.report(one("a"))
    assert b.alerts.take() == [("resolve", "session/mac/silent")]


async def test_silence_is_not_counted_while_spero_was_not_listening(tmp_path: Path) -> None:
    rules = SessionsSpec.model_validate({"machine_silent_s": 300})
    b = Bench(tmp_path, rules)
    await b.report(one("a"))
    b.now += 8 * 3600  # this host slept
    await b.watch.check()
    b.now += 8 * 3600  # Spero was stopped
    b.watch = b.restarted(rules)
    await b.watch.check()
    assert b.alerts.sent == []


# -- the list ------------------------------------------------------------------------


async def test_a_session_that_leaves_the_list_is_lost(tmp_path: Path) -> None:
    b = Bench(tmp_path, spec(lost=True))
    await b.report(one("a"), one("b"), one("c"))
    await b.report(one("a"), one("b", "ended"), one("c", "stopped"))
    await b.report()
    assert b.states() == {"a": "lost", "b": "ended", "c": "stopped"}
    assert b.alerts.take() == [("fire", "session/mac/a/lost")]
    await b.report(one("a"))
    assert b.states()["a"] == "working"
    assert b.alerts.take() == [("resolve", "session/mac/a/lost")]


async def test_finished_sessions_are_forgotten_and_not_brought_back(tmp_path: Path) -> None:
    b = Bench(tmp_path, spec())
    ended = one("a", "ended", since=at(T0))
    await b.report(ended, one("b"))
    b.now += 24 * 3600 - 1
    await b.report(ended, one("b"))
    assert set(b.states()) == {"a", "b"}
    b.now += 2
    await b.report(ended, one("b"))
    assert set(b.states()) == {"b"}


async def test_ended_closes_the_alert(tmp_path: Path) -> None:
    b = Bench(tmp_path, spec(waiting_s=60))
    await b.report(one(state="waiting", since=at(T0 - 600)))
    b.alerts.sent.clear()
    await b.report(one(state="ended"))
    assert b.alerts.sent == [("resolve", "session/mac/a1/waiting", "session over")]


async def test_a_machine_only_speaks_for_itself(tmp_path: Path) -> None:
    b = Bench(tmp_path, spec())
    b.store.add_machine("other")
    await b.report(one("a", "waiting"))
    await b.report(one("a", "ended"), machine="other")
    await b.report(machine="other")
    assert {(s.machine, s.state) for s in b.store.sessions()} == {
        ("mac", "waiting"),
        ("other", "ended"),
    }


async def test_since_is_kept_while_the_state_holds_and_never_ahead(tmp_path: Path) -> None:
    b = Bench(tmp_path, spec())
    await b.report(one("a", "waiting"), one("b", since=at(T0 + 5000)))
    b.now += 100
    await b.report(one("a", "waiting"), one("b", since=at(T0 + 5000)))
    assert {s.id: s.since for s in b.store.sessions()} == {"a": T0, "b": T0}
    await b.report(one("a", "waiting", waiting_for="question"), one("b"))
    assert {s.id: s.since for s in b.store.sessions()}["a"] == T0 + 100


@pytest.mark.parametrize(
    ("bad", "field"),
    [
        ({"id": "a b"}, "id"),
        ({"id": "x" * 65}, "id"),
        ({"id": "a\n"}, "id"),
        ({"tool": "rm -rf /"}, "tool"),
        ({"name": "hello there"}, "name"),
        ({"state": "lost"}, "state"),
        ({"waiting_for": "sk-secret"}, "waiting_for"),
        ({"since": "2026-12-30T10:00:00"}, "since"),
        ({"since": "0001-01-01T00:00:00+14:00"}, "since"),
        ({"metrics": {"rss_bytes": -1}}, "metrics.rss_bytes"),
        ({"metrics": {"rss_bytes": float("nan")}}, "metrics.rss_bytes"),
    ],
)
async def test_a_bad_session_is_refused_alone(
    tmp_path: Path, bad: dict[str, object], field: str
) -> None:
    b = Bench(tmp_path, spec())
    receipt = await b.report({**one("bad"), **bad}, one("good"))
    assert receipt.accepted == 1
    assert [r["index"] for r in receipt.refused] == [0]
    reason = str(receipt.refused[0]["reason"])
    assert reason.startswith(f"{field}: ")
    assert "sk-secret" not in reason
    assert "rm -rf" not in reason
    assert set(b.states()) == {"good"}


async def test_a_refused_session_is_not_lost(tmp_path: Path) -> None:
    b = Bench(tmp_path, spec(lost=True))
    await b.report(one("a"))
    await b.report(one("a", "no-such-state"))
    assert b.states() == {"a": "working"}
    assert b.alerts.sent == []


async def test_duplicates_and_unknown_fields(tmp_path: Path) -> None:
    b = Bench(tmp_path, spec())
    receipt = await b.report(one("a", prompt="text", metrics={"cost": "x"}), one("a", "ended"))
    assert receipt.refused == [{"index": 1, "reason": "id: already in this report"}]
    assert b.states() == {"a": "working"}


async def test_the_number_of_kept_sessions_is_bounded(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(core, "MAX_KEPT", 5)
    b = Bench(tmp_path, spec())
    for i in range(4):
        b.now += 1
        await b.report(*(one(f"r{i}-{j}") for j in range(3)))
    states = b.states()
    assert len(states) == 5
    assert {id for id, state in states.items() if state == "working"} == {"r3-0", "r3-1", "r3-2"}


def test_a_misspelled_limit_is_refused() -> None:
    with pytest.raises(ValidationError):
        load_policy_str("sessions: {rules: [{waiting: 300}]}")
    assert load_policy_str("targets: []").sessions is None


# -- over HTTP -----------------------------------------------------------------------


class Http:
    def __init__(self, b: Bench, api_token: str = "") -> None:
        supervisor = Supervisor(Policy(), sessions=b.watch)
        self.client = TestClient(create_app(Settings(api_token=api_token), supervisor=supervisor))

    def post(self, token: str, body: object = None, **kwargs: object):  # type: ignore[no-untyped-def]
        if body is not None:
            kwargs["json"] = body
        headers = {"Authorization": f"Bearer {token}"}
        return self.client.post("/sessions/report", headers=headers, **kwargs)  # type: ignore[arg-type]


REPORT = {"version": 1, "sessions": [one()]}


def test_report_then_list(tmp_path: Path) -> None:
    b = Bench(tmp_path, spec())
    http = Http(b)
    r = http.post(b.token, {"version": 1, "sessions": [one(metrics={"rss_bytes": 5}), {}]})
    assert r.status_code == 200
    assert r.json() == {"accepted": 1, "refused": [{"index": 1, "reason": "id: Field required"}]}
    (listed,) = http.client.get("/sessions").json()["sessions"]
    assert (listed["machine"], listed["id"], listed["state"]) == ("mac", "a1", "working")
    assert listed["metrics"] == {"rss_bytes": 5}


def test_the_two_kinds_of_token_do_not_mix(tmp_path: Path) -> None:
    b = Bench(tmp_path, spec())
    http = Http(b, api_token="admin")
    machine = {"Authorization": f"Bearer {b.token}"}
    for path in ("/status", "/events", "/sessions", "/targets"):
        assert http.client.get(path, headers=machine).status_code == 401
    assert http.client.post("/targets/x/stop", headers=machine).status_code == 401
    assert http.post("admin", REPORT).status_code == 401
    assert http.client.post("/sessions/report", json=REPORT).status_code == 401
    assert http.post(b.token, REPORT).status_code == 200


def test_the_address_does_not_exist_without_a_token_or_a_policy_block(tmp_path: Path) -> None:
    b = Bench(tmp_path, spec())
    b.store.remove_machine("mac")
    nowhere = Http(b).client.post("/nowhere")
    without_token = Http(b).post(b.token, REPORT)
    without_block = TestClient(create_app(supervisor=Supervisor(Policy()))).post("/sessions/report")
    without_supervisor = TestClient(create_app()).post("/sessions/report")
    for r in (without_token, without_block, without_supervisor):
        assert (r.status_code, r.json()) == (nowhere.status_code, nowhere.json()) == (404, r.json())


@pytest.mark.parametrize(
    ("content", "status"),
    [
        (b"{", 422),
        (b"[" * 100_000, 422),
        (b"[]", 422),
        (b'{"version": 2, "sessions": []}', 422),
        (b'{"version": 1}', 422),
        (b'{"version": 1, "sessions": [' + b"1," * 500 + b"1]}", 422),
        (b" " * (256 * 1024 + 1), 413),
        (b'{"version": 1, "sessions": [1, null, "x", []]}', 200),
    ],
)
def test_bodies_that_are_not_a_report(tmp_path: Path, content: bytes, status: int) -> None:
    b = Bench(tmp_path, spec())
    assert Http(b).post(b.token, content=content).status_code == status


def test_reports_are_rate_limited_per_machine(tmp_path: Path) -> None:
    b = Bench(tmp_path, spec())
    other = b.store.add_machine("other") or ""
    http = Http(b)
    codes = [http.post(b.token, REPORT).status_code for _ in range(61)]
    assert codes == [200] * 60 + [429]
    assert http.post(other, REPORT).status_code == 200


def test_a_store_that_fails_answers_503(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    b = Bench(tmp_path, spec())

    def locked(*_: object) -> bool:
        raise OperationalError("x", {}, Exception("database is locked"))

    monkeypatch.setattr(b.store, "record", locked)
    assert Http(b).post(b.token, REPORT).status_code == 503


async def test_the_supervisor_runs_the_checks(tmp_path: Path) -> None:
    b = Bench(tmp_path, spec(waiting_s=60))
    supervisor = Supervisor(Policy(), sessions=b.watch)
    await supervisor.start()
    try:
        entry = one(state="waiting", since=at(T0 - 600))
        await b.watch.receive("mac", {"version": 1, "sessions": [entry]})
        async with asyncio.timeout(3):  # woken by the report, well before the next tick
            while not b.alerts.sent:
                await asyncio.sleep(0.01)
    finally:
        await supervisor.stop()


# -- commands ------------------------------------------------------------------------


def test_token_commands(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "database_url", f"sqlite:///{tmp_path / 'cli.db'}")
    run = CliRunner().invoke
    added = run(cli, ["token", "add", "mac"])
    assert added.exit_code == 0
    token = added.stdout.strip()
    store = SQLSessionStore(make_engine(settings.database_url))
    assert store.machine_for(token) == "mac"
    assert token.encode() not in (tmp_path / "cli.db").read_bytes()
    assert run(cli, ["token", "add", "mac"]).exit_code == 1
    assert run(cli, ["token", "add", "my mac"]).exit_code == 1
    assert "never" in run(cli, ["token", "list"]).stdout
    assert "no agent session" in run(cli, ["sessions"]).stdout
    assert run(cli, ["token", "revoke", "mac"]).exit_code == 0
    assert run(cli, ["token", "revoke", "mac"]).exit_code == 1
    assert store.machine_for(token) is None


async def test_revoking_closes_the_alerts(tmp_path: Path) -> None:
    b = Bench(tmp_path, spec(waiting_s=60))
    await b.report(one(state="waiting", since=at(T0 - 600)))
    b.alerts.sent.clear()
    b.store.remove_machine("mac")
    assert await b.watch.receive("mac", REPORT) is None
    await b.watch.check()
    assert b.alerts.take() == [("resolve", "session/mac/a1/waiting")]
    assert b.states() == {}


def test_serve_refuses_a_store_it_cannot_use(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Without a store there is no token, so the block would silently receive nothing.
    import spero.cli as cli_module
    from spero.store.state import StoreUnavailable

    def unusable(*, required: bool = False) -> object:
        assert required
        raise StoreUnavailable("cannot write the state store")

    monkeypatch.setattr(cli_module, "open_state_store", unusable)
    policy = tmp_path / "p.yaml"
    policy.write_text("sessions: {rules: []}")
    assert CliRunner().invoke(cli, ["serve", "--policy", str(policy)]).exit_code == 1
