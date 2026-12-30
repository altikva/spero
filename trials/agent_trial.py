# -#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#
# __creation__ = 2026-12-30
# __author__ = "jndjama (Joy Ndjama)"
# __copyright__ = "Copyright 2026 ALTIKVA."
# __licence__ = "Apache-2.0 (https://www.apache.org/licenses/LICENSE-2.0)"
# -#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#
# Description: Trial of `spero report` and `spero serve` with the real Claude Code and
#              Codex, on a fake model. Run daily by CI, never by the test suite.

"""Usage: python agent_trial.py <spero binary> <empty output dir> [claude|codex ...]

Needs ``tmux`` and the programs named (both by default) in the PATH. Neither gets an
account: a server of this script answers in place of the model. Claude Code's session
records and Codex's session files are not documented and can change at any release, and
this is what notices.

The output dir must not be under the system's temporary folder, which Codex refuses.
Lines marked PASS or FAIL are checks, and one FAIL makes the exit code 1.
"""

from __future__ import annotations

import json
import os
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

SECRET = "hunter2-not-for-sale"
COMMAND = f"TOKEN={SECRET} sleep 8 && touch done"
DELEGATE = "delegate"  # a prompt that starts a sub-agent in the background
SUB_AGENT = "count slowly"  # what the sub-agent is told
SLOW = "sleep 130"  # longer than the time after which an old state is doubted
OUT_OF_QUOTA = "outofquota"
KEY = "not-a-real-key-000000"
failed: list[str] = []
alerts: list[dict[str, str]] = []  # since the last one that was expected
sent: list[dict[str, str]] = []  # all of them


def check(ok: bool, what: str) -> bool:
    print(f"{'PASS' if ok else 'FAIL'}  {what}", flush=True)
    if not ok:
        failed.append(what)
    return ok


class Fake(BaseHTTPRequestHandler):
    """The model of both programs, and the alert channel.

    It asks to run a command, then says it is done. A prompt with DELEGATE starts a
    sub-agent, which answers while the session itself is idle. A prompt with OUT_OF_QUOTA gets
    the answer of an account that reached its limit.
    """

    def log_message(self, *_: object) -> None: ...

    def do_GET(self) -> None:
        self._reply(404, {})

    def do_HEAD(self) -> None:
        self._reply(200, {})

    def do_POST(self) -> None:
        raw = self.rfile.read(int(self.headers.get("content-length", 0)))
        body = json.loads(raw or b"{}")
        if self.path == "/alerts":
            alerts.append(body)
            sent.append(body)
            self._reply(200, {})
        elif "count_tokens" in self.path:
            self._reply(200, {"input_tokens": 10})
        elif self.path.startswith("/v1/messages"):
            self._messages(body)
        else:
            self._responses(body)

    def _reply(self, status: int, body: object, **headers: str) -> None:
        self.send_response(status)
        self.send_header("content-type", "application/json")
        for name, value in headers.items():
            self.send_header(name.replace("_", "-"), value)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(json.dumps(body).encode())

    def _stream(self, events: list[dict[str, Any]]) -> None:
        self.send_response(200)
        self.send_header("content-type", "text/event-stream")
        self.end_headers()
        for e in events:
            self.wfile.write(f"event: {e['type']}\ndata: {json.dumps(e)}\n\n".encode())

    def _messages(self, body: dict[str, Any]) -> None:
        prompts: set[str] = set()  # what was said since the model last answered
        for message in reversed(body["messages"]):
            if message["role"] == "assistant":
                break
            said = message["content"]
            blocks = said if isinstance(said, list) else [{"text": said}]
            prompts |= {str(b.get("text")).strip() for b in blocks}
        if OUT_OF_QUOTA in prompts:
            error = {"type": "rate_limit_error", "message": "limit"}
            self._reply(429, {"type": "error", "error": error}, x_should_retry="false")
            return
        name = "Bash"
        asked: dict[str, Any] = {"command": COMMAND, "description": "trial"}
        if SUB_AGENT in prompts:
            asked |= {"command": SLOW, "timeout": 200_000}
        elif DELEGATE in prompts:
            name = "Agent"
            asked = {"description": "trial", "prompt": SUB_AGENT, "run_in_background": True}
            asked["subagent_type"] = "general-purpose"
        use = bool(prompts & {"hello", SUB_AGENT, DELEGATE}) and bool(body.get("tools"))
        usage = {"input_tokens": 12, "cache_read_input_tokens": 170_000, "output_tokens": 5}
        message = {
            "id": f"msg_{time.time_ns()}",
            "type": "message",
            "role": "assistant",
            "model": body["model"],
            "content": [],
            "stop_reason": None,
            "stop_sequence": None,
            "usage": usage,
        }
        if use:
            block = {"type": "tool_use", "id": f"toolu_{time.time_ns()}", "name": name}
            text = json.dumps(asked)
            start = {**block, "input": {}}
            delta = {"type": "input_json_delta", "partial_json": text}
        else:
            start = {"type": "text", "text": ""}
            delta = {"type": "text_delta", "text": "done"}
        stop = {"stop_reason": "tool_use" if use else "end_turn", "stop_sequence": None}
        self._stream(
            [
                {"type": "message_start", "message": message},
                {"type": "content_block_start", "index": 0, "content_block": start},
                {"type": "content_block_delta", "index": 0, "delta": delta},
                {"type": "content_block_stop", "index": 0},
                {"type": "message_delta", "delta": stop, "usage": {"output_tokens": 20}},
                {"type": "message_stop"},
            ]
        )

    def _responses(self, body: dict[str, Any]) -> None:
        last = (body.get("input") or [])[-3:]  # Codex can add a message of its own at the end
        if OUT_OF_QUOTA in json.dumps(last):
            resets = int(time.time()) + 3600
            error = {"type": "usage_limit_reached", "message": "limit", "resets_at": resets}
            self._reply(429, {"error": error})
            return
        n = str(time.time_ns())
        tools = {t.get("name") for t in body.get("tools", [])}
        item: dict[str, Any]
        if "exec_command" in tools and "function_call_output" not in json.dumps(last):
            arguments = {"cmd": COMMAND, "sandbox_permissions": "require_escalated"}
            arguments["justification"] = "trial"
            item = {"type": "function_call", "id": f"f{n}", "call_id": f"c{n}"}
            item |= {"name": "exec_command", "arguments": json.dumps(arguments)}
        else:
            content = [{"type": "output_text", "text": "done"}]
            item = {"type": "message", "role": "assistant", "id": f"m{n}", "content": content}
        usage = {
            "input_tokens": 50_000,
            "input_tokens_details": {"cached_tokens": 0},
            "output_tokens": 100,
            "output_tokens_details": {"reasoning_tokens": 0},
            "total_tokens": 50_100,
        }
        self._stream(
            [
                {"type": "response.created", "response": {"id": f"r{n}"}},
                {"type": "response.output_item.done", "output_index": 0, "item": item},
                {"type": "response.completed", "response": {"id": f"r{n}", "usage": usage}},
            ]
        )


class Terminal:
    """A program in a terminal nobody looks at."""

    def __init__(self, name: str, cwd: Path, env: dict[str, str], *argv: str) -> None:
        self.name = name
        settings = [f"{k}={v}" for k, v in env.items()]
        size = ["-x", "150", "-y", "45", "-c", str(cwd)]
        self.tmux("new-session", "-d", "-s", name, *size, "env", "-i", *settings, *argv)

    def tmux(self, *args: str) -> str:
        done = subprocess.run(["tmux", "-L", "agent-trial", *args], capture_output=True, text=True)
        return done.stdout

    def screen(self) -> str:
        text = self.tmux("capture-pane", "-p", "-t", self.name)
        return "\n".join(line for line in text.splitlines() if line.strip())

    def shows(self, text: str, timeout: float = 30) -> bool:
        end = time.time() + timeout
        while time.time() < end:
            if text in self.screen():
                time.sleep(1)  # drawn, and soon listening to the keyboard
                return True
            time.sleep(0.2)
        return False

    def keys(self, *keys: str) -> None:
        for key in keys:
            self.tmux("send-keys", "-t", self.name, key)
            time.sleep(0.7)


class Trial:
    def __init__(self, spero: str, out: Path) -> None:
        self.spero = spero
        self.out = out
        self.fake = ThreadingHTTPServer(("127.0.0.1", 0), Fake)
        self.model = f"http://127.0.0.1:{self.fake.server_address[1]}"
        threading.Thread(target=self.fake.serve_forever, daemon=True).start()
        with socket.create_server(("127.0.0.1", 0)) as free:
            self.port = free.getsockname()[1]
        self.home = out / "home"
        self.work = out / "work"
        self.home.mkdir()
        self.work.mkdir()
        self.env = {"PATH": os.environ["PATH"], "HOME": str(self.home), "TERM": "xterm-256color"}
        self.env |= {"NO_PROXY": "127.0.0.1", "SPERO_DATABASE_URL": f"sqlite:///{out}/spero.db"}
        self.running: list[subprocess.Popen[bytes]] = []

    def start(self, name: str, *argv: str, **env: str) -> None:
        with (self.out / f"{name}.log").open("wb") as log:
            self.running.append(
                subprocess.Popen(
                    [self.spero, *argv], env=self.env | env, cwd=self.out, stdout=log, stderr=log
                )
            )

    def begin(self) -> None:
        (self.out / "policy.yaml").write_text("sessions: {rules: [{waiting_s: 3}]}\n")
        added = subprocess.run(
            [self.spero, "token", "add", "trial"], env=self.env, capture_output=True, text=True
        )
        self.start(
            "serve",
            *("serve", "--port", str(self.port), "--policy", "policy.yaml"),
            SPERO_ALERT_WEBHOOK_URL=f"{self.model}/alerts",
        )
        url = f"http://127.0.0.1:{self.port}"
        self.start("report", "report", "--url", url, SPERO_REPORT_TOKEN=added.stdout.strip())

    def end(self) -> None:
        for p in self.running:
            p.send_signal(signal.SIGTERM)
        for p in self.running:
            p.wait(20)
        self.fake.shutdown()

    def session(self, tool: str) -> dict[str, Any]:
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{self.port}/sessions", timeout=5) as r:
                found = [s for s in json.load(r)["sessions"] if s["tool"] == tool]
        except OSError:
            return {}
        return found[-1] if found else {}

    def reaches(
        self, tool: str, state: str, waiting_for: str | None = None, timeout: float = 20
    ) -> None:
        what = f"{tool}: {state}" + (f" ({waiting_for})" if waiting_for else "")
        end = time.time() + timeout
        seen: dict[str, Any] = {}
        while time.time() < end:
            seen = self.session(tool)
            if (seen.get("state"), seen.get("waiting_for")) == (state, waiting_for):
                check(True, what)
                return
            time.sleep(0.2)
        check(False, f"{what}, still {seen.get('state')} ({seen.get('waiting_for')})")

    def alerted(self, event: str, ending: str) -> None:
        end = time.time() + 75  # waiting time only moves with a report, one a minute
        while time.time() < end:
            if any(a["event"] == event and a["target"].endswith(ending) for a in alerts):
                break
            time.sleep(0.2)
        else:
            check(False, f"alert: {event} {ending}")
            return
        check(True, f"alert: {event} {ending}")
        alerts.clear()

    # -- the two programs ----------------------------------------------------------

    def claude(self) -> None:
        project = {"hasTrustDialogAccepted": True, "hasCompletedProjectOnboarding": True}
        config = {
            "hasCompletedOnboarding": True,
            "hasSeenAutoDefaultNotice": True,
            "customApiKeyResponses": {"approved": [KEY[-20:]], "rejected": []},
            "projects": {str(self.work): project},
        }
        (self.home / ".claude.json").write_text(json.dumps(config))
        env = self.env | {"ANTHROPIC_BASE_URL": self.model, "ANTHROPIC_API_KEY": KEY}
        env["CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC"] = "1"
        argv = [shutil.which("claude") or "claude", "--permission-mode", "default"]
        argv += ["--allowedTools", f"Bash({SLOW})"]
        t = Terminal("claude", self.work, env, *argv)
        tool = "claude-code"
        try:
            self.reaches(tool, "idle", timeout=40)
            t.keys("hello", "Enter")
            self.reaches(tool, "waiting", "permission")
            metrics = self.session(tool).get("metrics", {})
            check(metrics.get("context_tokens") == 170_012, f"{tool}: context read")
            check(metrics.get("rss_bytes", 0) > 50e6, f"{tool}: memory read")
            self.alerted("fire", "/waiting")
            t.keys("Enter")
            self.reaches(tool, "working")
            self.alerted("resolve", "/waiting")
            self.reaches(tool, "idle", timeout=30)
            t.keys(DELEGATE, "Enter")
            self.sub_agent(tool)
            t.keys(OUT_OF_QUOTA, "Enter")
            self.reaches(tool, "waiting", "limit")
            t.keys("/exit", "Enter")
            self.reaches(tool, "ended")
        finally:
            (self.out / "claude.screen").write_text(t.screen())
            t.tmux("kill-session", "-t", "claude")

    def sub_agent(self, tool: str) -> None:
        """The state stays known while a sub-agent answers in the background."""
        seen, answers = set(), 0
        end = time.time() + 200
        while time.time() < end and answers < 2:
            seen.add(self.session(tool).get("state"))
            files = self.home.glob(".claude/projects/*/*/subagents/*.jsonl")
            answers = sum(f.read_text().count('"type":"assistant"') for f in files)
            time.sleep(0.5)
        for _ in range(10):
            seen.add(self.session(tool).get("state"))
            time.sleep(0.5)
        print(f"SEEN  {tool}: {sorted(map(str, seen))} with a sub-agent")
        check(answers >= 2, f"{tool}: a sub-agent answered")
        check("unknown" not in seen, f"{tool}: its answers do not make the state unknown")
        self.reaches(tool, "idle")

    def codex(self) -> None:
        folder = self.home / ".codex"
        folder.mkdir()
        (folder / "config.toml").write_text(
            'model = "gpt-5.4"\nmodel_provider = "fake"\napproval_policy = "on-request"\n'
            'sandbox_mode = "read-only"\ncheck_for_update_on_startup = false\n'
            f'[model_providers.fake]\nname = "fake"\nbase_url = "{self.model}/v1"\n'
            'wire_api = "responses"\nenv_key = "FAKE_KEY"\n'
            f'[projects."{self.work}"]\ntrust_level = "trusted"\n'
        )
        hook = subprocess.run(
            [self.spero, "report", "--codex-hook"], env=self.env, capture_output=True, text=True
        )
        (folder / "hooks.json").write_text(hook.stdout)
        argv = [shutil.which("codex") or "codex", "--no-daemon"]
        env = self.env | {"FAKE_KEY": "x"}
        tool = "codex"
        # Another Codex, that must not hide the end of the first one.
        other = Terminal("other", self.work, env, *argv)
        time.sleep(2)
        t = Terminal("codex", self.work, env, *argv)
        try:
            check(t.shows("Hooks need review"), f"{tool}: asks to approve the hook")
            t.keys("Down", "Down", "Enter")  # continue without it
            check(t.shows("Ask Codex"), f"{tool}: starts without the hook")
            t.keys("hello", "Enter")
            self.reaches(tool, "unknown")
            t.tmux("kill-session", "-t", "codex")
            self.reaches(tool, "lost")
            time.sleep(1)
            t = Terminal("codex", self.work, env, *argv)
            t.shows("Hooks need review")
            t.keys("Down", "Enter")  # trust it
            check(t.shows("Ask Codex"), f"{tool}: starts with the hook")
            t.keys("hello", "Enter")
            self.reaches(tool, "waiting", "permission")
            check(self.session(tool).get("metrics") is not None, f"{tool}: listed")
            alerts.clear()
            self.alerted("fire", "/waiting")
            t.keys("y")
            self.reaches(tool, "working")
            self.reaches(tool, "idle", timeout=30)
            tokens = self.session(tool).get("metrics", {}).get("context_tokens")
            check(tokens == 50_100, f"{tool}: context read")
            t.keys(OUT_OF_QUOTA, "Enter")
            self.reaches(tool, "waiting", "limit")
        finally:
            (self.out / "codex.screen").write_text(t.screen())
            t.tmux("kill-session", "-t", "codex")
            other.tmux("kill-session", "-t", "other")


def main() -> int:
    spero, out = sys.argv[1], Path(sys.argv[2]).resolve()
    out.mkdir(parents=True, exist_ok=True)
    if any(out.iterdir()):
        print(f"{out} is not empty")
        return 2
    parts = sys.argv[3:] or ["claude", "codex"]
    for part in parts:
        version = subprocess.run([part, "--version"], capture_output=True, text=True)
        print(f"SEEN  {part} {version.stdout.strip()}")
    trial = Trial(os.path.abspath(spero), out)
    trial.begin()
    try:
        for part in parts:
            getattr(trial, part)()
    finally:
        trial.end()
    # Everything Spero wrote: its store, its logs, the notes of the hook.
    ours = [*out.glob("spero.db*"), *out.glob("*.log"), *out.glob("home/.local/state/spero/**/*")]
    text = b"".join(p.read_bytes() for p in ours if p.is_file())
    check(len(text) > 0 and SECRET.encode() not in text, "the secret is in no file of Spero")
    check(SECRET not in json.dumps(sent), "nor in an alert")
    print(f"{len(failed)} failed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
