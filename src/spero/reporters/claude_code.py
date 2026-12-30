# -#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#
# __creation__ = 2026-12-30
# __author__ = "jndjama (Joy Ndjama)"
# __copyright__ = "Copyright 2026 ALTIKVA."
# __licence__ = "Apache-2.0 (https://www.apache.org/licenses/LICENSE-2.0)"
# -#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#
# Description: Reads the Claude Code sessions of this machine.

"""Reads the Claude Code sessions of this machine.

Claude Code keeps one file per running session in ``<config>/sessions``, with its state.
It changes as soon as a permission is asked or given, which no documented hook reports.
The format is not documented: a state this module does not know is sent as ``unknown``.

From the conversation, only the model, the time, the token counters and a reached account
limit are kept. Sub-agents write to files of their own, which are not read: they can still
answer while the session itself is idle. From the configuration, only the identifier of the
account is read, to give it a number. Nothing here changes a setting of Claude Code.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from spero.reporters.base import (
    Accounts,
    JsonLines,
    Observed,
    Process,
    descendants,
    folder_name,
    is_under,
    moment,
    number,
    read_json,
)

TOOL = "claude-code"
_STATES = {"busy": "working", "shell": "working", "idle": "idle", "waiting": "waiting"}
# How long after its recorded state a session can still have answered. Past it, the
# record no longer follows the session.
_FROZEN_S = 120
# How long an ended session is repeated, in case one report is lost.
_REPEAT_ENDED_S = 600
_SESSION_ID = re.compile(r"[0-9A-Za-z-]{8,64}")
# Models compacted at 200k tokens; the others are at 400k.
# https://code.claude.com/docs/en/model-config
_SMALL_WINDOW = re.compile(r"-(opus|sonnet)-4-[56]\b|haiku-4")
_INPUT = ("input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens")


class Conversation:
    """What the reader keeps of a conversation file."""

    def __init__(self, path: Path) -> None:
        self.lines = JsonLines(path)
        self.answered_at: float | None = None
        self.model: str | None = None
        self.tokens: float | None = None
        self.limited = False
        self.limit_until: float | None = None
        self.limit_account: tuple[float | None, str] | None = None  # when it was reached, whose

    def update(self) -> None:
        for d in self.lines.new(b'"assistant"', b'"compact_boundary"'):
            if d.get("subtype") == "compact_boundary":
                self.tokens = None  # unknown until the next answer
            elif d.get("type") == "assistant" and not d.get("isSidechain"):
                self._answer(d)

    def held_back(self, now: float) -> bool:
        """An account limit still applies. With no hour given, until the next answer."""
        return self.limited and (self.limit_until is None or self.limit_until > now)

    def _answer(self, d: dict[str, Any]) -> None:
        self.answered_at = moment(d.get("timestamp")) or self.answered_at
        self.limited = d.get("isApiErrorMessage") is True and d.get("error") == "rate_limit"
        quota = d.get("quotaLimits")
        self.limit_until = number(quota.get("resetsAt")) if isinstance(quota, dict) else None
        message = d.get("message")
        usage = message.get("usage") if isinstance(message, dict) else None
        if not isinstance(message, dict) or not isinstance(usage, dict):
            return
        tokens = sum(number(usage.get(k)) or 0 for k in _INPUT)
        model = message.get("model")
        if tokens > 0 and isinstance(model, str) and model.startswith("claude"):
            self.tokens, self.model = tokens, model


@dataclass(slots=True)
class _Seen:
    record: Path
    name: str | None
    ended_at: float | None = None


class ClaudeCode:
    def __init__(self, folders: Sequence[Path], skip: Sequence[Path] = ()) -> None:
        self.folders = folders
        self.skip = skip
        self.remark: str | None = None
        self._conversations: dict[str, Conversation] = {}
        self._seen: dict[str, _Seen] = {}
        self._accounts = Accounts()
        self._owners: dict[Path, tuple[int, str]] = {}

    def read(self, processes: dict[int, Process], now: float) -> list[Observed]:
        found: dict[str, tuple[float, Observed]] = {}
        recorded = []
        for folder in self.folders:
            for record in sorted((folder / "sessions").glob("[0-9]*.json")):
                process = processes.get(int(record.stem)) if record.stem.isdigit() else None
                d = read_json(record)
                started = number(d.get("startedAt"))
                if process is None or (started and process.started > started / 1000 + 60):
                    continue  # ended without cleaning up, and its number may be in use again
                recorded.append(process.pid)
                id = d.get("sessionId")
                if not isinstance(id, str) or not _SESSION_ID.fullmatch(id):
                    id = f"pid-{record.stem}"
                if is_under(d.get("cwd"), self.skip):
                    continue
                changed = number(d.get("statusUpdatedAt")) or 0
                if id in found and found[id][0] >= changed:
                    continue
                found[id] = (changed, self._session(id, d, folder, process, processes, now))
                self._seen[id] = _Seen(record, found[id][1].name)
        sessions = [s for _, s in found.values()] + self._ended(set(found), now)
        known = {p.pid for p in descendants(recorded, processes, include_roots=True)}
        others = [
            p
            for p in processes.values()
            if p.program == "claude" and p.terminal and now - p.started > 60 and p.pid not in known
        ]
        self.remark = None
        if others:
            read = ", ".join(map(str, self.folders))
            self.remark = (
                f"{len(others)} running Claude Code not found in {read}: "
                "name their folders with --claude-dir"
            )
            if not recorded:  # the format may have moved
                since = min(p.started for p in others)
                sessions.append(Observed("unlisted", TOOL, "unknown", since=since))
        for id in self._conversations.keys() - found.keys():
            del self._conversations[id]
        return sessions

    def _session(
        self,
        id: str,
        d: dict[str, Any],
        folder: Path,
        process: Process,
        processes: dict[int, Process],
        now: float,
    ) -> Observed:
        talk = self._conversation(folder, id)
        changed = number(d.get("statusUpdatedAt"))
        s = Observed(id, TOOL, "unknown", name=folder_name(d.get("cwd")))
        s.account = self._accounts.number(self._owner(folder))
        state = _STATES.get(str(d.get("status")))
        if state is not None and changed is not None:
            s.state, s.since = state, changed / 1000
            answered = talk.answered_at if talk is not None else None
            if state != "working" and answered and answered > s.since + _FROZEN_S:
                s.state, s.since = "unknown", answered
            elif state == "waiting":
                s.waiting_for = _waiting_for(d.get("waitingFor"))
            elif state == "idle" and talk is not None and talk.held_back(now):
                s.state, s.waiting_for = "waiting", "limit"
                # Signing in with another account does not move a limit reached before.
                if talk.limit_account is None or talk.limit_account[0] != talk.answered_at:
                    talk.limit_account = (talk.answered_at, s.account)
                s.account = talk.limit_account[1]
        family = descendants([process.pid], processes, include_roots=True)
        s.metrics["rss_bytes"] = sum(p.rss for p in family)
        if talk is not None and talk.tokens is not None and talk.model is not None:
            s.metrics["context_tokens"] = talk.tokens
            s.metrics["context_limit"] = _window(talk.model, folder)
        return s

    def _owner(self, folder: Path) -> str:
        """What tells an account of Claude Code from another, or the folder without one."""
        default = folder == Path.home() / ".claude"
        config = (folder.parent if default else folder) / ".claude.json"
        try:
            changed = config.stat().st_mtime_ns
        except OSError:
            return f"{TOOL}:{folder}"
        if self._owners.get(folder, (None, ""))[0] != changed:
            account = read_json(config).get("oauthAccount")
            id = account.get("accountUuid") if isinstance(account, dict) else None
            self._owners[folder] = (changed, f"{TOOL}:{id or folder}")
        return self._owners[folder][1]

    def _conversation(self, folder: Path, id: str) -> Conversation | None:
        talk = self._conversations.get(id)
        if talk is None:
            path = next((folder / "projects").glob(f"*/{id}.jsonl"), None)
            if path is None:
                return None
            talk = self._conversations[id] = Conversation(path)
        try:
            talk.update()
        except OSError:
            del self._conversations[id]
            return None
        return talk

    def _ended(self, running: set[str], now: float) -> list[Observed]:
        """Sessions that left properly: Claude Code removes the record when it exits.

        A record without its process means a closed window or a crash. That session is
        simply no longer listed, and Spero notes it as lost.
        """
        out = []
        for id, seen in list(self._seen.items()):
            if id in running:
                continue
            if seen.ended_at is None:
                if seen.record.exists():
                    del self._seen[id]
                    continue
                seen.ended_at = now
            if now - seen.ended_at > _REPEAT_ENDED_S:
                del self._seen[id]
                continue
            out.append(Observed(id, TOOL, "ended", since=seen.ended_at, name=seen.name))
        return out


def _waiting_for(value: object) -> str:
    text = str(value).lower()
    if "permission" in text or "approv" in text:
        return "permission"
    return "question" if "input" in text or "question" in text else "other"


def _window(model: str, folder: Path) -> float:
    """Where Claude Code compacts the conversation. Settings of a repository are not read."""
    settings = read_json(folder / "settings.json")
    models = settings.get("modelSettings")
    own = models.get(model) if isinstance(models, dict) else None
    for source in (own, settings):
        chosen = number(source.get("autoCompactWindow")) if isinstance(source, dict) else None
        if chosen:
            return chosen
    return 200_000 if _SMALL_WINDOW.search(model) else 400_000
