# -#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#
# __creation__ = 2026-06-03
# __author__ = "jndjama (Joy Ndjama)"
# __copyright__ = "Copyright 2026 ALTIKVA."
# __licence__ = "Apache-2.0 (https://www.apache.org/licenses/LICENSE-2.0)"
# -#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#
# Description: The `spero` command line. Typer for structure, rich for output, questionary for the
#              human-in-the-loop approvals on gated remediations.

"""The `spero` command line. Typer for structure, rich for output, questionary
for the human-in-the-loop approvals on gated remediations."""

from __future__ import annotations

import asyncio
import contextlib
import os
import re
import time
from collections.abc import Coroutine, Iterator
from pathlib import Path
from typing import Annotated

import questionary
import typer
from rich.console import Console
from rich.markup import escape
from rich.panel import Panel
from rich.table import Table
from sqlalchemy import Engine as SAEngine

from spero import __version__
from spero.ai import (
    AIApprover,
    LLMError,
    NullLLM,
    diagnose_failure,
    forecast_threshold_crossing,
    nl_query,
    parse_pct,
)
from spero.ai.llm import LLMClient
from spero.alerting import make_alerter
from spero.config import settings
from spero.core.breaker import BreakerStore
from spero.core.engine import INCIDENT_EVENTS, ActionStatus, Engine, TargetOutcome, deny_all
from spero.core.investigate import (
    Investigation,
    Investigations,
    iso,
    run_investigation,
)
from spero.core.models import Autonomy, InvestigatorSpec, Policy, RemediationSpec, TargetPolicy
from spero.core.policy import load_policy
from spero.core.session_watch import SessionWatch
from spero.core.sessions import LABEL_PATTERN, duration
from spero.core.stop import StopState, StopStore
from spero.investigators import IncidentEvent, Report, ReportStatus, build_investigator
from spero.probes import build_probe
from spero.providers.host import make_provider
from spero.providers.owned import OWNED, OwnedProvider
from spero.remediations import build_remediation
from spero.store import Event, init_db, make_engine, recent_events
from spero.store.breaker import SQLBreakerStore
from spero.store.investigations import SQLInvestigationStore, to_timestamp
from spero.store.sessions import SQLSessionStore
from spero.store.state import StoreUnavailable, open_state_store, open_writable_store
from spero.store.stop import SQLStopStore
from spero.ui import BANNER, STATUS_STYLE

app = typer.Typer(add_completion=False, help="Spero - self-healing supervision agent.")
token_app = typer.Typer(help="Tokens of the machines that report their agent sessions.")
app.add_typer(token_app, name="token")
console = Console()
# Banner header goes to stderr so stdout stays clean for piping/parsing
# (e.g. `spero version`, table/JSON output), while still showing in a terminal.
err_console = Console(stderr=True)

_EXAMPLES = (
    "[cyan]spero status[/]                 show targets from the active policy\n"
    "[cyan]spero run[/]                    run one supervision cycle\n"
    "[cyan]spero watch[/]                  supervise continuously until Ctrl-C\n"
    "[cyan]spero heal[/] nginx             probe a target, walk its remediations\n"
    "[cyan]spero stop[/] nginx             stop supervising a target on purpose\n"
    '[cyan]spero ask[/] "what flapped?"    natural-language query over events\n'
    "[cyan]spero serve[/]                  run the control-plane API on :8800"
)


def _version_callback(value: bool) -> None:
    if value:
        typer.echo(f"spero {__version__}")
        raise typer.Exit()


@app.callback(invoke_without_command=True)
def _root(
    ctx: typer.Context,
    version: bool = typer.Option(
        False,
        "--version",
        callback=_version_callback,
        is_eager=True,
        help="Show the version and exit.",
    ),
) -> None:
    # Every invocation gets the banner as a header (like `cgh`). Bare `spero` then
    # greets with the full landing screen and exits 0, rather than Typer's default
    # "Missing command" usage error.
    if ctx.invoked_subcommand is not None:
        err_console.print(BANNER, style="bold cyan")  # header before the subcommand's output
        return
    console.print(BANNER, style="bold cyan")
    console.print(
        f"  [bold]v{__version__}[/]  ---  Self-healing supervision agent for Linux and Kubernetes\n"
    )
    typer.echo(ctx.get_help())
    console.print(Panel(_EXAMPLES, title="Examples", border_style="dim", expand=False))
    raise typer.Exit()


@app.command()
def version() -> None:
    """Show the Spero version."""
    console.print(f"[bold]spero[/] {__version__}")


@app.command()
def status(
    policy: str = typer.Option(settings.policy_path, help="Path to the policy file."),
) -> None:
    """Show the supervised targets declared in a policy."""
    p = load_policy(policy)
    if p.frozen:
        console.print("[yellow]action freeze is ON - no remediations will run[/]")
    table = Table(title="Spero targets")
    table.add_column("Target", style="bold")
    table.add_column("Provider")
    table.add_column("Probe")
    table.add_column("Autonomy")
    table.add_column("Breaker")
    table.add_column("Supervision")
    store_engine = _store_engine()
    breakers = SQLBreakerStore(store_engine) if any(t.breaker for t in p.targets) else None
    stop_store = SQLStopStore(store_engine)
    stops = stop_store.all()
    for t in p.targets:
        autonomy = ", ".join(sorted({r.autonomy.value for r in t.remediations})) or "-"
        supervision = "[yellow]stopped[/]" if t.name in stops else "on"
        if t.provider == OWNED and t.name not in stops:
            exited = stop_store.clean_exit(t.name) is not None
            supervision = "[yellow]exited[/]" if exited else "watch only"
        table.add_row(
            t.name, t.provider, t.probe.type, autonomy, _breaker_cell(t, breakers), supervision
        )
    console.print(table)


def _breaker_cell(t: TargetPolicy, breakers: SQLBreakerStore | None) -> str:
    if t.breaker is None or breakers is None:
        return "-"
    state = breakers.load(t.name)
    if state.tripped:
        return "[bold red]tripped[/]"
    state.prune(t.breaker, time.time())
    return f"{len(state.restarts)}/{t.breaker.max_restarts} in {t.breaker.window_s}s"


@app.command()
def reset(
    target: str = typer.Argument(..., help="Target whose restart breaker to reset."),
) -> None:
    """Reset a target's crash-loop breaker so remediation resumes.

    Clears the restart history too. A running daemon picks it up at the target's
    next check.
    """
    if SQLBreakerStore(_store_engine()).reset(target):
        console.print(f"[green]breaker reset[/] for {target}")
    else:
        console.print(f"[dim]{target}: breaker was not tripped (restart history cleared)[/]")


@app.command()
def stop(
    target: str = typer.Argument(..., help="Target to stop supervising."),
    reason: str = typer.Option("", help="Why it is stopped, kept in the audit trail."),
    policy: str = typer.Option(settings.policy_path, help="Path to the policy file."),
) -> None:
    """Stop supervising a target on purpose, until `spero start`.

    A stopped target is not probed, remediated or alerted on, so stopping its
    process is not taken for a crash. The stop is kept in the store: a running
    daemon picks it up at the target's next check, and a restarted one keeps it.
    """
    _require_target(policy, target)
    state = StopState(stopped_at=time.time(), reason=reason)
    if SQLStopStore(_store_engine()).stop(target, state):
        console.print(f"[yellow]stopped[/] {target}: no probe, remediation or alert until started")
    else:
        console.print(f"[dim]{target} was already stopped[/]")


@app.command()
def start(
    target: str = typer.Argument(..., help="Target to supervise again."),
    policy: str = typer.Option(settings.policy_path, help="Path to the policy file."),
) -> None:
    """Resume supervising a target stopped with `spero stop`.

    A running daemon picks it up at the target's next check.
    """
    _require_target(policy, target)
    if SQLStopStore(_store_engine()).start(target):
        console.print(f"[green]started[/] {target}: supervision resumes at its next check")
    else:
        console.print(f"[dim]{target} was not stopped[/]")


def _require_target(policy: str, target: str) -> None:
    names = [t.name for t in load_policy(policy).targets]
    if target not in names:
        console.print(f"[red]unknown target[/] {target!r} (policy has: {', '.join(names) or '-'})")
        raise typer.Exit(1)


@app.command()
def run(
    policy: str = typer.Option(settings.policy_path, help="Path to the policy file."),
    ai_approve: bool = typer.Option(
        False, "--ai-approve", help="Let the AI approve gated remediations (agentic mode)."
    ),
    store: bool = typer.Option(True, help="Persist events to the store."),
) -> None:
    """Run one supervision cycle over the policy.

    Unattended, gated actions wait for a human by default; pass --ai-approve to let
    the configured model decide them.
    """
    p = load_policy(policy)
    with _refuse_unusable_store():
        asyncio.run(_run_once(p, ai_approve=ai_approve, store=store))


async def _run_once(policy_obj: object, *, ai_approve: bool, store: bool) -> None:
    assert isinstance(policy_obj, Policy)
    approver = AIApprover(_llm()).approve if ai_approve else deny_all
    store_engine = open_writable_store() if store else None
    engine = Engine(
        policy_obj,
        approver=approver,
        approver_name="ai" if ai_approve else "human",
        alerter=make_alerter(settings),
        breaker_store=SQLBreakerStore(store_engine) if store_engine is not None else None,
        stop_store=SQLStopStore(store_engine) if store_engine is not None else None,
        delay_unready=False,
    )
    outcomes = await engine.run_cycle()
    _render_outcomes(outcomes)
    await engine.outbox.close()
    await engine.store_last(store_engine, timeout=None)
    engine.report_lost()


@app.command()
def watch(
    policy: str = typer.Option(settings.policy_path, help="Path to the policy file."),
    ai_approve: bool = typer.Option(
        False, "--ai-approve", help="Let the AI approve gated remediations (agentic mode)."
    ),
    store: bool = typer.Option(True, help="Persist events to the store."),
    reload_on_change: bool = typer.Option(
        False,
        "--reload-on-change",
        help="Reload the policy when the file changes. SIGHUP always reloads.",
    ),
) -> None:
    """Supervise continuously: each target on its own probe interval, until Ctrl-C.

    Send SIGHUP to reload the policy file without a restart. Targets that did not
    change keep their failure counters and open alerts.

    ``owned`` targets are started here and stopped on exit. No other command
    starts them.
    """
    p = load_policy(policy)
    with _refuse_unusable_store():
        asyncio.run(
            _run_watch(
                p,
                ai_approve=ai_approve,
                store=store,
                policy_path=policy,
                reload_on_change=reload_on_change,
            )
        )


async def _run_watch(
    policy_obj: object,
    *,
    ai_approve: bool,
    store: bool,
    policy_path: str | None = None,
    reload_on_change: bool = False,
) -> None:
    import signal

    from spero.core.policy import PolicyReloader
    from spero.core.watch import watch as watch_loop

    assert isinstance(policy_obj, Policy)
    approver = AIApprover(_llm()).approve if ai_approve else deny_all
    store_engine = open_writable_store() if store else None
    breakers: BreakerStore | None = None
    stops: StopStore | None = None
    if store_engine is not None:
        breakers, stops = SQLBreakerStore(store_engine), SQLStopStore(store_engine)
    elif any(t.provider == OWNED for t in policy_obj.targets):
        # An owned process is stopped, started and reset from other commands, which
        # only reach this one through the store: open it even without events.
        state = open_state_store()
        breakers, stops = state.breakers, state.stops
    engine = Engine(
        policy_obj,
        approver=approver,
        approver_name="ai" if ai_approve else "human",
        alerter=make_alerter(settings),
        breaker_store=breakers,
        stop_store=stops,
        owned=OwnedProvider(),
        investigations=_investigations(store_engine),
    )

    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, stop.set)
        except NotImplementedError:  # e.g. Windows: fall back to a classic handler
            signal.signal(sig, lambda *_: loop.call_soon_threadsafe(stop.set))

    reloader = None
    reload_now = asyncio.Event()
    if policy_path is not None:
        # Without a store at startup, stops and breaker restarts stay in memory,
        # out of reach of the commands an owned target is driven with. Opening one
        # now would mean carrying that state over, so such a reload is refused.
        def _refuse(new: Policy) -> str | None:
            if stops is None and any(t.provider == OWNED for t in new.targets):
                return (
                    "owned targets need the state store, which --no-store did not open "
                    "at startup: restart `spero watch` to supervise them"
                )
            return None

        reloader = PolicyReloader(policy_path, on_change=reload_on_change, refuse=_refuse)
        # No SIGHUP on Windows: the file watch is the only reload path there.
        with contextlib.suppress(NotImplementedError, AttributeError, ValueError):
            loop.add_signal_handler(signal.SIGHUP, reload_now.set)

    if policy_obj.sessions is not None:
        console.print("[yellow]`sessions` in the policy is only used by `spero serve`[/]")
    mode = "agentic" if ai_approve else "human-gated"
    console.print(
        f"[green]spero watching[/] {len(policy_obj.targets)} target(s) ({mode}) - Ctrl-C to stop"
    )
    # Pass the event the signal handlers set: without it the loop waits on a private
    # event nobody sets, and only SIGKILL stops the daemon.
    await watch_loop(
        engine,
        policy_obj,
        store_engine=store_engine,
        on_outcome=_log_outcome,
        stop=stop,
        reloader=reloader,
        reload_now=reload_now,
        on_reload=_log_reload,
    )
    console.print("[dim]stopped[/]")


def _now() -> str:
    from datetime import datetime

    return datetime.now().strftime("%H:%M:%S")


def _log_reload(result: object) -> None:
    from spero.core.engine import PolicyChange

    if isinstance(result, PolicyChange):
        console.print(f"[dim]{_now()}[/] [green]policy reloaded[/]: {result.summary()}")
    else:
        console.print(
            f"[dim]{_now()}[/] [yellow]policy reload skipped[/], kept the current: {result}"
        )


def _log_outcome(outcome: TargetOutcome) -> None:
    # Quiet on the happy path; a daemon should only speak when something matters.
    action = outcome.action
    noteworthy = {
        ActionStatus.applied,
        ActionStatus.failed,
        ActionStatus.awaiting_approval,
        ActionStatus.tripped,
        ActionStatus.withheld,
    }
    if outcome.healthy and not (action and action.status in noteworthy):
        return
    when = _now()
    if outcome.healthy and action and action.remediation == "start":
        console.print(f"[dim]{when}[/] [green]{outcome.target} ok[/]: {action.detail}")
        return
    if outcome.unread:
        if not outcome.repeated:
            console.print(
                f"[dim]{when}[/] [yellow]{outcome.target} could not be read[/]: "
                f"{escape(outcome.detail)}"
            )
        return
    if not outcome.healthy:
        suffix = ""
        if action:
            style = STATUS_STYLE.get(action.status, "white")
            suffix = f" [{style}]{action.remediation}:{action.status.value}[/]"
        console.print(f"[dim]{when}[/] [red]{outcome.target} down[/]: {outcome.detail}{suffix}")
    elif action:
        console.print(
            f"[dim]{when}[/] [green]{outcome.target} ok[/] ({action.remediation} cleared)"
        )


@app.command()
def top(
    policy: str = typer.Option(settings.policy_path, help="Path to the policy file."),
    interval: float = typer.Option(5.0, help="Seconds between refreshes."),
    store: bool = typer.Option(False, help="Persist events to the store while watching."),
    remote: str = typer.Option(
        "", help="Observe a remote spero (http://host:port) instead of supervising locally."
    ),
    token: str = typer.Option(
        "", help="Bearer token for a guarded --remote spero (default: SPERO_API_TOKEN)."
    ),
) -> None:
    """Live dashboard: supervise on a timer and render a k9s-style target grid (Ctrl-C to quit).

    With --remote, poll another spero's /status and /events (its `spero serve`) and
    render those instead of probing locally. Otherwise uses the Textual UI (mouse,
    selection, scrollback) when the ``tui`` extra is installed, else a rich.Live fallback.

    With the ``tui`` extra: ``i`` inspects a target's YAML, ``l`` tails its pod logs,
    and ``s`` opens a session into it with your own tools -- kubectl exec for a pod,
    ssh for a host, a local shell for a local target (local only, never --remote).
    """
    if remote:
        url = remote.rstrip("/")
        tok = token or settings.api_token
        try:
            from spero.tui import run_remote_app
        except ImportError:
            from spero.dashboard import run_top_remote  # rich.Live fallback

            asyncio.run(run_top_remote(url, interval=interval, token=tok))
            return
        run_remote_app(url, interval=interval, token=tok)
        return
    p = load_policy(policy)
    try:
        from spero.tui import run_top_app
    except ImportError:
        from spero.dashboard import run_top  # rich.Live fallback

        with _refuse_unusable_store():
            asyncio.run(run_top(p, interval=interval, store=store))
        return
    with _refuse_unusable_store():
        code = run_top_app(p, interval=interval, store=store)
    if code:
        raise typer.Exit(code)


@app.command()
def ask(
    question: str = typer.Argument(..., help="A question about what Spero has seen."),
) -> None:
    """Ask a natural-language question over the recorded event history."""
    docs = [_format_event(e) for e in _events()]
    console.print(_answer(nl_query(question, docs, _llm())), markup=False)


@app.command()
def diagnose(target: str = typer.Argument(..., help="Target to diagnose.")) -> None:
    """LLM-assisted root-cause sketch for a target, from its recent events."""
    events = _events(target=target)
    if not events:
        console.print(f"[dim]no recorded events for {target}[/]")
        return
    detail = _redact(
        next(
            (e.detail for e in events if e.kind in ("probe_fail", "conflict", "unread")),
            events[0].detail,
        )
    )
    recent = [_format_event(e) for e in reversed(events[:20])]  # oldest-last
    console.print(_answer(diagnose_failure(target, detail, recent, _llm())), markup=False)


@app.command()
def investigate(
    target: str = typer.Argument(..., help="Target to investigate."),
    policy: str = typer.Option(settings.policy_path, help="Path to the policy file."),
    json_output: bool = typer.Option(False, "--json", help="Print the report as JSON."),
) -> None:
    """Ask the target's investigator for a report now, healthy or not.

    Runs whatever the cooldown and the daily limit say, but counts towards them.
    The report is stored and printed; it is not sent to the alert channel.
    """
    _require_target(policy, target)
    p = load_policy(policy)
    tp = next(t for t in p.targets if t.name == target)
    if tp.investigate is None:
        typer.echo(f"spero: {target} has no `investigate` in the policy", err=True)
        raise typer.Exit(1)
    spec = p.investigators[tp.investigate.by]
    with _refuse_unusable_store():
        store_engine = open_writable_store()
    report = asyncio.run(_investigate_once(p, tp, spec, store_engine))
    if json_output:
        typer.echo(report.model_dump_json(indent=2))
    else:
        console.print(f"[bold]{escape(target)}[/] {report.status.value}")
        console.print(report.as_text(), markup=False, highlight=False)
    if report.status is ReportStatus.failed:
        raise typer.Exit(1)


async def _investigate_once(
    p: Policy, tp: TargetPolicy, spec: InvestigatorSpec, store_engine: SAEngine
) -> Report:
    store = SQLInvestigationStore(store_engine)
    rows = recent_events(store_engine, target=tp.name, limit=INCIDENT_EVENTS)
    if tp.provider == OWNED:  # only `spero watch` can tell how it is
        detail = rows[0].detail if rows else "no recorded event"
    else:
        try:
            result = await build_probe(tp.probe).check(make_provider(tp.provider))
            detail = result.detail
            if result.healthy:
                detail = f"healthy now: {detail}"
            elif result.is_unread:
                detail = f"could not be read: {detail}"
        except Exception as exc:
            detail = f"probe error: {exc}"
    incident = Engine(p).incident(tp, detail)
    incident.events = [
        IncidentEvent(at=iso(to_timestamp(e.created_at)), kind=e.kind, detail=e.detail)
        for e in reversed(rows)
    ]
    store.begin(Investigation(incident.id, tp.name, tp.investigate_by, time.time()))
    report = await run_investigation(
        build_investigator(spec),
        incident,
        tp,
        timeout=spec.timeout_s,
        redact=settings.redact_investigations,
    )
    store.finish(incident.id, report, time.time())
    return report


@app.command()
def investigations(
    target: str = typer.Argument("", help="Only this target."),
    limit: int = typer.Option(5, min=1, help="How many to show."),
) -> None:
    """Show the latest investigations and their reports, newest first."""
    rows = SQLInvestigationStore(_store_engine()).recent(target or None, limit)
    if not rows:
        console.print("[dim]no investigation recorded[/]")
    for i in rows:
        status = (
            i.report.status.value if i.report is not None else "no report (running or cut short)"
        )
        console.print(
            f"[bold]{escape(i.target)}[/] {iso(i.started_at)} {escape(i.investigator)}: {status}"
        )
        if i.report is not None:
            console.print(i.report.as_text() + "\n", markup=False, highlight=False)


@app.command()
def sessions() -> None:
    """Show the agent sessions the machines last reported."""
    rows = SQLSessionStore(_store_engine()).sessions()
    if not rows:
        console.print("[dim]no agent session reported[/]")
        return
    table = Table(title="Agent sessions")
    for column in ("Machine", "Tool", "Session", "State", "For", "Context", "Memory"):
        table.add_column(column)
    for s in rows:
        state = f"{s.state} ({s.waiting_for})" if s.waiting_for else s.state
        context = "-"
        if s.context_tokens is not None:
            share = f" ({100 * s.context_tokens / s.context_limit:.0f}%)" if s.context_limit else ""
            context = f"{s.context_tokens / 1000:.0f}k{share}"
        age = duration(max(0.0, time.time() - s.since))
        memory = "-" if s.rss_bytes is None else f"{s.rss_bytes / 1e9:.1f} GB"
        table.add_row(s.machine, s.tool, s.name or s.id, state, age, context, memory)
    console.print(table)


@app.command()
def report(
    url: str = typer.Option(settings.report_url, help="The `spero serve` to report to."),
    claude_dir: Annotated[
        list[Path] | None,
        typer.Option(
            help="Claude Code folder, repeatable (default: CLAUDE_CONFIG_DIR or ~/.claude)."
        ),
    ] = None,
    codex_dir: Annotated[
        list[Path] | None,
        typer.Option(help="Codex folder, repeatable (default: CODEX_HOME or ~/.codex)."),
    ] = None,
    skip_under: Annotated[
        list[Path] | None,
        typer.Option(help="Leave out the sessions working under this folder, repeatable."),
    ] = None,
    names: bool = typer.Option(True, help="Send the name of the folder a session works in."),
    once: bool = typer.Option(False, "--print", help="Print one report and exit, sending nothing."),
    codex_hook: bool = typer.Option(
        False, "--codex-hook", help="Print the hook to add to Codex's hooks.json and exit."
    ),
) -> None:
    """Report the Claude Code and Codex sessions of this machine, until Ctrl-C.

    Reads what the two tools write on this machine and sends states and counters, never
    text. The token comes from SPERO_REPORT_TOKEN (see `spero token add`).
    """
    import json
    import signal
    import threading

    from spero.reporters.claude_code import ClaudeCode
    from spero.reporters.codex import Codex, hook_config, hook_state
    from spero.reporters.loop import Reporter, is_local

    if codex_hook:
        typer.echo(json.dumps(hook_config(), indent=2))
        return
    if os.name != "posix":
        typer.echo("spero: `spero report` runs on macOS and Linux only", err=True)
        raise typer.Exit(1)
    if not once and not settings.report_token:
        typer.echo("spero: set SPERO_REPORT_TOKEN (see `spero token add`)", err=True)
        raise typer.Exit(1)
    home = Path.home()
    claude = claude_dir or [Path(os.environ.get("CLAUDE_CONFIG_DIR") or home / ".claude")]
    codex = codex_dir or [Path(os.environ.get("CODEX_HOME") or home / ".codex")]
    for folder in codex:
        state = hook_state(folder) if (folder / "sessions").is_dir() else "ready"
        if state != "ready":
            how = (
                "approve it in Codex with /hooks"
                if state == "unapproved"
                else "add what `spero report --codex-hook` prints to hooks.json there"
            )
            typer.echo(
                f"spero: Codex in {folder} cannot say when it waits for a permission: {how}",
                err=True,
            )
    skip = skip_under or []
    reporter = Reporter(
        [ClaudeCode(claude, skip), Codex(codex, skip)],
        url=url,
        token=settings.report_token,
        names=names,
        say=lambda text: typer.echo(f"{_now()} {text}"),
    )
    if once:
        try:
            typer.echo(json.dumps(reporter.report(), indent=2))
        except OSError as exc:
            typer.echo(f"spero: the sessions cannot be read: {exc}", err=True)
            raise typer.Exit(1) from None
        for reader in reporter.readers:
            if reader.remark:
                typer.echo(f"spero: {reader.remark}", err=True)
        return
    if url.startswith("http:") and not is_local(url):
        typer.echo("spero: the token travels unencrypted to this address", err=True)
    stop = threading.Event()
    for sig in (signal.SIGINT, signal.SIGTERM):
        signal.signal(sig, lambda *_: stop.set())
    reporter.run(stop)


@token_app.command("add")
def token_add(
    machine: str = typer.Argument(..., help="Name of the machine, as its alerts will show it."),
) -> None:
    """Create the token a machine reports its agent sessions with, and print it once."""
    if not re.fullmatch(LABEL_PATTERN.strip("^$"), machine):
        typer.echo("spero: a name takes letters, digits, dots and hyphens, 64 at most", err=True)
        raise typer.Exit(1)
    token = SQLSessionStore(_store_engine()).add_machine(machine)
    if token is None:
        typer.echo(f"spero: {machine} already has a token; revoke it first", err=True)
        raise typer.Exit(1)
    err_console.print("Only its hash is kept: this is the one time it is shown.", style="dim")
    typer.echo(token)


@token_app.command("list")
def token_list() -> None:
    """Show the machines that have a token, and when each last reported."""
    machines = SQLSessionStore(_store_engine()).machines()
    if not machines:
        console.print("[dim]no machine has a token[/]")
    for m in machines:
        last = "never" if m.last_report_at is None else iso(m.last_report_at)
        console.print(f"[bold]{m.name}[/] created {iso(m.created_at)}, last report {last}")


@token_app.command("revoke")
def token_revoke(machine: str = typer.Argument(..., help="Name of the machine.")) -> None:
    """Revoke a machine's token and forget its sessions."""
    if not SQLSessionStore(_store_engine()).remove_machine(machine):
        typer.echo(f"spero: {machine} has no token", err=True)
        raise typer.Exit(1)
    console.print(f"[yellow]revoked[/] {machine}")


@app.command()
def forecast(
    target: str = typer.Argument(..., help="A disk target to forecast."),
    threshold: int = typer.Option(90, help="Usage percent to forecast crossing."),
) -> None:
    """Forecast when a disk target will cross a usage threshold (linear trend)."""
    samples: list[tuple[float, float]] = []
    for e in _events(target=target):
        pct = parse_pct(e.detail)
        if pct is not None and e.created_at is not None:
            samples.append((e.created_at.timestamp(), float(pct)))
    samples.sort()
    eta = forecast_threshold_crossing(samples, threshold)
    if eta is None:
        console.print(f"[dim]{target}: not trending toward {threshold}% (or too few samples)[/]")
    elif eta == 0.0:
        console.print(f"[red]{target}: already at/over {threshold}%[/] ({len(samples)} samples)")
    else:
        console.print(f"{target}: ~{eta / 3600:.1f}h until {threshold}% ({len(samples)} samples)")


@app.command()
def heal(
    target: str = typer.Argument(..., help="Target name to heal."),
    policy: str = typer.Option(settings.policy_path, help="Path to the policy file."),
    yes: bool = typer.Option(False, "--yes", "-y", help="Approve all actions without prompting."),
) -> None:
    """Probe one target and, if unhealthy, walk its remediations with approval prompts."""
    p = load_policy(policy)
    tp = next((t for t in p.targets if t.name == target), None)
    if tp is None:
        console.print(f"[red]no such target:[/] {target}")
        raise typer.Exit(1)
    if p.frozen:
        console.print("[yellow]action freeze is ON - refusing to heal[/]")
        raise typer.Exit(1)
    if tp.provider == OWNED:
        console.print(f"[dim]{tp.name}: an owned process is only supervised by `spero watch`[/]")
        return
    asyncio.run(_heal_target(tp, assume_yes=yes))


async def _heal_target(tp: TargetPolicy, *, assume_yes: bool) -> None:
    provider = make_provider(tp.provider)
    result = await build_probe(tp.probe).check(provider)
    if result.healthy:
        console.print(f"[green]{tp.name} is healthy[/]: {result.detail}")
        return
    if result.is_unread:
        console.print(
            f"[yellow]{tp.name} could not be read[/], nothing is remediated: "
            f"{escape(result.detail)}"
        )
        raise typer.Exit(1)
    console.print(f"[red]{tp.name} is unhealthy[/]: {result.detail}")
    for spec in tp.remediations:
        if not await _approve(tp, spec, assume_yes=assume_yes):
            console.print(f"  [dim]skipped {spec.type}[/]")
            continue
        res = await build_remediation(spec).apply(provider)
        style = "green" if res.success else "red"
        console.print(f"  [{style}]{spec.type}: {res.detail}[/]")
        if res.success:
            return
    console.print("[yellow]no remediation succeeded[/]")


async def _approve(tp: TargetPolicy, spec: RemediationSpec, *, assume_yes: bool) -> bool:
    if spec.autonomy is Autonomy.suggest:
        # suggest still asks here: an explicit `heal` is a human deciding to act.
        pass
    if assume_yes:
        return True
    answer = await questionary.confirm(
        f"Apply {spec.type} to {tp.name} (autonomy={spec.autonomy.value})?", default=False
    ).ask_async()
    return bool(answer)


@app.command()
def serve(
    host: str = typer.Option(settings.host, help="Bind address."),
    port: int = typer.Option(settings.port, help="Bind port."),
    policy: str = typer.Option(settings.policy_path, help="Path to the policy file."),
    supervise: bool = typer.Option(
        True, help="Drive the supervision loop and serve live /status and /events."
    ),
) -> None:
    """Run the control-plane API (supervises and serves live status by default).

    Observe it from elsewhere with `spero top --remote http://host:port`.
    """
    import uvicorn

    from spero.api.app import create_app

    sup = None
    if supervise:
        from spero.api.supervisor import Supervisor

        # store-less: events stay in memory; alert channel from config (Null if unset)
        # Requested stops still go to the store, so `spero stop` and a restart of
        # the server agree with what the API set. The breaker stays in memory; if
        # the store is unusable it starts from the states that can be read.
        # Reported sessions need it: their tokens are kept there.
        p = load_policy(policy)
        with _refuse_unusable_store():
            state = open_state_store(required=p.sessions is not None)
        alerter = make_alerter(settings)
        sessions = None
        if p.sessions is not None and state.engine is not None:
            sessions = SessionWatch(p.sessions, SQLSessionStore(state.engine), alerter=alerter)
        sup = Supervisor(
            p,
            alerter=alerter,
            stop_store=state.stops,
            breaker_store=state.breakers if state.engine is None else None,
            investigations=_investigations(state.engine),
            sessions=sessions,
        )
    uvicorn.run(create_app(supervisor=sup), host=host, port=port)


@app.command()
def owner(
    host: str = typer.Option(settings.host, help="Bind address."),
    port: int = typer.Option(settings.port, help="Bind port."),
) -> None:
    """Run the fleet owner: agents dial home, report status, and pull orders.

    Set SPERO_OWNER_TOKEN to require `Authorization: Bearer <token>` on every route
    except /health (agents send it automatically). Approve a gated remediation with:
    `curl -H "Authorization: Bearer <token>" -X POST \
        http://host:port/agents/<id>/approve -d '{"target":"<name>"}'`
    """
    import uvicorn

    from spero.owner import create_owner_app

    uvicorn.run(create_owner_app(), host=host, port=port)


@app.command()
def agent(
    owner: str = typer.Option(..., help="Owner URL to dial home to (http://host:port)."),
    policy: str = typer.Option(settings.policy_path, help="Path to the policy file."),
    agent_id: str = typer.Option("agent-1", "--id", help="Agent identifier reported to the owner."),
    interval: float = typer.Option(10.0, help="Seconds between reports."),
) -> None:
    """Supervise locally and dial home to a remote owner.

    Gated remediations wait for the owner's approval (a RemoteApprover in the engine's
    approver slot); `auto` actions still run unattended even if the owner is offline.
    """
    from spero.agent import run_agent

    p = load_policy(policy)
    asyncio.run(
        run_agent(
            p,
            owner_url=owner.rstrip("/"),
            agent_id=agent_id,
            interval=interval,
            token=settings.owner_token,
        )
    )


def _investigations(store_engine: SAEngine | None) -> Investigations:
    store = SQLInvestigationStore(store_engine) if store_engine is not None else None
    return Investigations(store, redact=settings.redact_investigations)


def _answer(question: Coroutine[object, object, str]) -> str:
    """The model's answer, or one line on stderr and exit code 1 when it gave none."""
    try:
        return asyncio.run(question)
    except LLMError as exc:
        typer.echo(f"spero: the model did not answer: {exc}", err=True)
        raise typer.Exit(1) from None


def _llm() -> LLMClient:
    """Use Claude when it is configured and the optional dep is present, else the no-op model."""
    if os.environ.get("ANTHROPIC_API_KEY") or settings.ai_platform == "vertex":
        try:
            from spero.ai import AnthropicLLM

            return AnthropicLLM()
        except ImportError:
            extra = "vertex" if settings.ai_platform == "vertex" else "ai"
            err_console.print(f"no model used: pip install 'spero[{extra}]'", markup=False)
        except LLMError as exc:
            typer.echo(f"spero: {exc}", err=True)
            raise typer.Exit(1) from None
    return NullLLM()


@contextlib.contextmanager
def _refuse_unusable_store() -> Iterator[None]:
    """Turn an unusable state store into one line on stderr and exit code 1."""
    try:
        yield
    except StoreUnavailable as exc:
        typer.echo(f"spero: {exc}", err=True)
        raise typer.Exit(1) from None


def _store_engine() -> SAEngine:
    engine = make_engine(settings.database_url)
    init_db(engine)
    return engine


def _events(*, target: str | None = None, limit: int = 200) -> list[Event]:
    return recent_events(_store_engine(), target=target, limit=limit)


def _format_event(e: Event) -> str:
    when = e.created_at.strftime("%Y-%m-%d %H:%M") if e.created_at else "?"
    detail = _redact(e.detail)
    return f"{when} {e.kind} {e.target}: {detail}"


def _redact(text: str) -> str:
    """Scrub secrets before text leaves for the LLM, when SPERO_REDACT_EVENTS is on."""
    if not settings.redact_events:
        return text
    from spero.ai import redact

    return redact(text)


def _render_outcomes(outcomes: list[TargetOutcome]) -> None:
    table = Table(title="Spero cycle")
    table.add_column("Target", style="bold")
    table.add_column("Health")
    table.add_column("Fails", justify="right")
    table.add_column("Action")
    table.add_column("Detail")
    for o in sorted(outcomes, key=lambda x: x.target):
        if o.stopped:
            health = "[yellow]stopped[/]"
        elif o.unsupervised:
            health = "[dim]not supervised[/]"
        elif o.unread:
            health = "[yellow]not read[/]"
        else:
            health = "[green]ok[/]" if o.healthy else "[red]down[/]"
        if o.action is None:
            action = "-"
        else:
            style = STATUS_STYLE.get(o.action.status, "white")
            action = f"[{style}]{o.action.remediation}:{o.action.status.value}[/]"
        table.add_row(o.target, health, str(o.failures), action, o.detail)
    console.print(table)


def main() -> None:
    app()


if __name__ == "__main__":
    main()
