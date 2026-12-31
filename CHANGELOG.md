<!--
# -#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#
# __creation__ = 2026-06-03
# __author__ = "jndjama (Joy Ndjama)"
# __copyright__ = "Copyright 2026 ALTIKVA."
# __licence__ = "Apache-2.0 (https://www.apache.org/licenses/LICENSE-2.0)"
# -#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#
# Description: Changelog: notable changes to Spero per release (Keep a Changelog format).
-->

# Changelog

All notable changes to Spero are documented here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and the project aims to
follow [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

### Before you upgrade

- **`healthy` can be null in `GET /status` for a target that could not be read.** It was
  already null for a target not checked yet or not supervised. If you read this route, take
  null for neither up nor down, and look at `unread`: true means that the check could not be
  made. A test such as `if not healthy` takes null for an outage. In the metrics such a
  target has no `spero_target_healthy`: watch `spero_target_unread` too.
- **The `ai` extra needs `anthropic` 2.25 or later**, instead of 0.69. If your project pins
  an older one, raise it before you install.

### Added

- **Investigations**: a target can name an investigator with `investigate`. When an
  alert opens, `spero watch` and `spero serve` hand it the failure and send the summary
  of its report to the alert channel. The first type, `command`, runs a program of yours that reads
  JSON and writes JSON. Limits: one per open alert, a cooldown per target, a number at
  a time and per day. A report never triggers a remediation. New commands
  `spero investigate` and `spero investigations`, new route `GET /investigations`, new
  `investigation` table in the store. See the README and ADR-0002.
- **Agent sessions**: `spero serve` receives the list of coding agent sessions of each
  machine on `POST /sessions/report` and alerts when one waits for an answer, uses too much
  memory, fills its context or disappears, with limits set in a `sessions` block of the
  policy. Each machine has a token that can only send (`spero token add`, `list`, `revoke`).
  `spero sessions` and `GET /sessions` show the list. New tables `session_machine`,
  `agent_session` and `session_alert` in the store. Without the block nothing changes. See
  the README and ADR-0003.
- **`spero report`**: reports the Claude Code and Codex sessions of a machine to
  `spero serve`, on macOS and Linux: states, context, memory, account limits, never text.
  Codex needs one hook, printed by `spero report --codex-hook`. `machine_silent_s` in the
  `sessions` block gives one alert when a machine stops reporting. An alert about a
  session that the channel did not take is sent again, five times at most.
- **Built-in investigator** (experimental, not tried with the real model yet): the `claude`
  type. Claude chooses among read-only readings
  of the supervised Kubernetes object, its pods and their events, and writes the report,
  which says how many tokens it took. Pod logs are read only when the target names them in
  `investigate.reads`.
- **Cloud Run readings** for the built-in investigator: `investigate.cloud_run` names a
  service and which of its logs, metrics and revisions may be read. `log_view` reads the
  logs through one log view, so that IAM can open one service's logs only. New `gcp` extra.
  Experimental too: the reading of logs, the log view and the custom role of the README are
  not tried on a real project yet.
- Claude can be reached through Google Cloud: `SPERO_AI_PLATFORM=vertex`,
  `SPERO_AI_PROJECT` and the `vertex` extra. This applies to every AI command.
- `SPERO_AI_MODEL` sets the model of every AI command and of the investigator. Without it,
  `ask`, `diagnose` and `--ai-approve` keep the model they had.
- **One alert when the machine running Spero loses its network**, instead of one per target.
  The policy names at least two reference points under `network`, and `needs_network` says
  which targets are reached over the network. While no reference point answers, the failures
  of these targets are held: not counted, not remediated. One that answers is enough for
  every failure to be reported as usual, and so is a target that answers, or any doubt about
  the reference points.
  Without `network` nothing changes.

### Changed

- Redaction recognizes more secrets: quoted keys as in JSON, keys with a prefix such as
  `DB_PASSWORD`, passwords in a URL, command line options, Basic credentials and whole
  private keys.
- **A check that could not be made is no longer a failure of the target**: a missing
  tool, a refused access or a cluster that does not answer is told once, as "could not be
  read", in the alert, `spero watch`, `spero top` and the events. It is not counted, does
  not start an investigation and never leads to a remediation, `spero heal` included.
  Until now it was called down at every check, and most probes let a remediation run.
  `GET /status` gains `unread`, with `healthy` then null, the metrics gain
  `spero_target_unread`, and the webhook adds `"unread": true` to its `fire`.
- The `command` probe takes `unread_exit_code`, the code with which your command says that
  it could not read. Without it, nothing changes for that probe.

### Fixed

- `spero diagnose` and `spero ask` no longer say that no model is configured when the
  model refused the key or could not be reached. They print the reason and exit with 1.
- Text in square brackets in an event no longer disappears from the event panel of
  `spero top`.
- **An alert that the channel did not take is no longer lost.** It is tried again until it
  goes through, and says when the failure began. When it may have arrived (no answer in
  time, a redirection, a 502 or a 504), it is sent 4 times at most, over 17 minutes. The log
  gives the HTTP code. A failure that ended meanwhile is told with its recovery, in one
  message. Until now the alert was held as sent, and only the
  recovery was ever received. A channel that raises an error, such as e-mail, no longer
  keeps a remediation from running at that check, and an e-mail server that says nothing is
  no longer waited for without end (`timeout`, 10 seconds).
- **Slack alerts**: the detail of a failure or of a recovery can no longer mention people
  or hide a link. `&`, `<` and `>` are escaped, in the target name too.
- **Events said to be lost although they were stored**: when a stop gave up while the
  store was committing, those events were counted as lost. The log now says that they may
  be stored or lost, and `dropped` leaves them out.
- `spero top` logs the events it lost when its screen crashes or is interrupted too, and
  exits with an error after a crash.

## [0.7.0] - 2026-12-29

### Added

- **Delay before acting on a not-ready target**: an optional per-target
  `unready_grace_s`. No alert and no remediation until the target has read as not
  ready for that long without interruption. Accepted on the probes that read a
  Kubernetes status; a value above 0 is refused on the others. A failed reading is
  never delayed, and `spero run` ignores the delay.
- **Owned processes**: `provider: owned` with an `owned-process` probe makes
  `spero watch` start a foreground process and supervise it as its parent. A crash
  is restarted at once under the target's `breaker`, a clean exit waits for
  `spero start`, and `spero stop`, shutdown and reload end the whole process group.
  Other commands report such a target as not supervised. `/status` gains a
  `supervised` field. The store gains a `clean_exit` table. POSIX only; see the
  README for the limits.

### Changed

- At most 10,000 events are kept in memory; the list had no limit. The oldest are
  dropped first, the log says how many were lost, and `GET /events` gains a
  `dropped` field. The event panel of `spero top` keeps at most 10,000 lines.
- `elpio-service` targets now wait 20 s by default. At the default 30 s interval, a
  real outage alerts at the second reading, 30 s later than before. Set
  `unready_grace_s: 0` to alert at once.

### Fixed

- **Policy load errors** no longer quote the input, which could put `env` values or a
  command line in the log or in the owner's HTTP answer.
- **Events lost without a trace**: cancelling a flush of events to the store, as a
  refresh of `spero top --store` does during a slow write, lost the batch if the
  write then failed. The write now goes on, and the batch is stored or kept.
- **Empty event panel in `spero top --store`**: the events were stored before the
  panel read them, so a store that could be written showed none.
- **Events lost at a stop without a number**: `watch`, `run` and `top --store` now try
  once more to store the events still waiting, for at most 2 seconds in `watch` and
  `top`, and log how many are lost if the store does not take them.

## [0.6.1] - 2026-12-28

### Fixed

- **Crash-loop breaker with a store that cannot be written**: affects 0.6.0, when
  a target declares a `breaker` and the store exists but cannot be written (a
  read-only file or directory). The store opened without error, each restart ran,
  and counting it failed, so the breaker never tripped. `POST
  /targets/{name}/stop` on `spero serve` failed the same way. Until you upgrade,
  make the store writable or point `SPERO_DATABASE_URL` to a writable location.

  `run`, `watch`, `top` and `serve` now check that the store can be written when
  they open it. `run`, `watch`, `top --store` and any configured
  `SPERO_DATABASE_URL` refuse to start; `serve` and `top` on the default location
  keep the state in memory, starting from the recorded stops and breaker states.
  While running, a target with a breaker is not remediated as long as its state
  cannot be read and saved: the action shows as `withheld` and one alert says why.
  A restart is now counted just before it runs and taken back if it fails. A
  failed write of events is logged and retried instead of ending the cycle.

## [0.6.0] - 2026-12-28

### Added

- **Contributor License Agreement**: `CLA.md` and `CONTRIBUTING.md`. A `cla`
  check on every pull request asks contributors to sign once, by posting a
  comment, before their first contribution is merged.
- **Crash-loop breaker**: an optional per-target `breaker: {max_restarts, window_s}`.
  Once `max_restarts` successful remediations fall within `window_s` seconds,
  the next failure trips it: no more remediation, a `breaker` event, an alert,
  and a `tripped` status. The state lives in the store (`breaker_state` table),
  so it survives a restart of `spero watch`. `spero reset <target>` clears it,
  and `spero status` shows a Breaker column.
- **Breaker backoff**: an optional `breaker.backoff: {initial_s, factor, max_s}`
  spaces the restarts inside the window (`initial_s`, then times `factor`, up to
  `max_s`). A target waiting on it reports a `backoff` status with the time left.
  The delay is derived from the restarts kept in the breaker store, so it
  survives a daemon restart and ends when the window empties or on `spero reset`.
  Without `backoff`, nothing changes.
- **Requested stop per target**: `spero stop <target> [--reason ...]` and
  `spero start <target>`, plus `POST /targets/{name}/stop` and
  `POST /targets/{name}/start` on `spero serve`. A stopped target is not
  probed, remediated or alerted on, so stopping a process on purpose is no
  longer taken for a crash; stopping it resolves an open alert. The stop lives
  in the store (`target_stop` table) and survives a restart of the daemon.
  `spero status` shows a Supervision column, `/status` a `stopped` field, and
  `/metrics` a `spero_target_stopped` gauge.
- **`respawn` environment**: optional `env` (variables for the started
  process) and `env_replace` (start from exactly those variables instead of
  merging them). Only the `local` provider supports it; a policy that sets it on
  `ssh` or `k8s` fails at load. Results and the AI approver prompt show the
  variable names, never their values. Providers take a new `env_replace`
  keyword in `Provider.run`.
- **`port` probe `expect`**: an optional check of who holds the port, as a
  pattern searched in the holder's command line or as a PID. The holder comes
  from `ss -ltnpH`, or `lsof` where `ss` is missing, and its command line from
  `ps`. Results name the holder by PID and short name only: the command line
  may carry another user's secrets, so it serves the match and is never shown,
  stored or alerted. The probe then tells three states apart: `free` (handled as before),
  `held_expected` (healthy) and `held_other`. A port held by another process
  (or by one Spero cannot see) raises an alert and a `conflict` event, and no
  remediation runs on it: the action shows as `withheld`. `ProbeResult` gains
  `state` and `remediable` for this.

### Fixed

- **`spero serve` and `spero top` in a read-only directory**: both now keep
  requested stops in the store, and exited at startup when the default
  `spero.db` could not be created. They now warn and keep that state in memory.
  A `SPERO_DATABASE_URL` that does not work is still an error, and so is
  `spero top --store`. The Kubernetes manifests set it to the pod's `/tmp`.
- **`process` probe when `pgrep` fails**: a missing `pgrep`, a refused process
  list, a timeout or a lost connection was reported as "no process matching",
  so an `auto` respawn could start a second copy of a live process. The target
  now alerts as `unknown` and no remediation runs until the processes can be
  listed again.
- **`spero top` shares the crash-loop breaker state**: both local dashboards use
  the breaker store of the other commands, with or without `--store`. A tripped
  breaker shows as `tripped` and nothing is remediated, `spero reset` applies at
  the target's next check, and restarts made from `top` count after it exits.
- **`spero top` honours a requested stop**: both local dashboards read the stop
  store, with or without `--store`, so a target stopped with `spero stop` shows
  as `stopped` and is not probed or remediated. A pending approval for it is
  dropped. `top --remote` shows `stopped` too.
- **`port` probe without `ss`**: the probe now falls back to `netstat -an`
  where `ss` is missing (macOS, BSD, minimal Linux images) instead of always
  failing. When neither tool exists, it reports that the sockets could not be
  queried, a different message from "nothing listening".

### Security

- Minimum versions move past releases with published advisories: PyYAML 6.0.5
  (CVE-2026-142207), cryptography 50.0.0 and asyncssh 2.24.0.
- The `mcp` extra now requires fastmcp 4.2.10 or later (below 5), which carries
  the latest security fixes; fastmcp 3 is no longer accepted. fastmcp 2.x also
  pulled in diskcache, which has an advisory with no fixed release. Spero has no
  MCP server yet, so no code changes.

### Changed

- The `mcp` extra moves to fastmcp 4 (`fastmcp>=4.2.10,<5`).
- The Docker image is built on `python:3.15-slim`, and CI now builds and
  smoke-tests it on every pull request. The image is not published.
- The lockfile moves to anthropic 2.21, cryptography 51, fastmcp 4.2.10, httpx
  0.29, pydantic 2.14, PyYAML 6.0.5 and watchdog 7.1, and on the development side
  to ruff 0.17.7 and a newer types-PyYAML, along with routine minor updates. The
  minimum versions declared in `pyproject.toml` are unchanged apart from the four
  listed under Security.
- `Provider.run` takes a new `env_replace` keyword (see the `respawn` entry). A
  provider written outside Spero must accept it.
- Every action in the release workflow, including the PyPI publish action, is
  pinned to a commit.

## [0.5.0] - 2026-10-20

### Changed

- **License**: Spero is now released under the Apache License 2.0 (SPDX
  `Apache-2.0`), replacing the ALTIKVA Dual License v1.0 (`MIT AND
  CC-BY-NC-SA-4.0`). The non-commercial restriction is gone.
- Releases 0.1.0 to 0.4.0 are no longer available on PyPI; 0.5.0 is the first
  release under Apache-2.0.

### Added

- **Policy reload in `spero watch`**: `SIGHUP` reloads the policy file without a
  restart, and `--reload-on-change` picks up edits to the file. Unchanged targets
  keep their failure counters and open alerts; a file that fails to load leaves the
  current policy in force.

### Fixed

- `spero watch` now stops on SIGINT and SIGTERM. The stop event set by the signal
  handlers was never passed to the scheduler loop, so only SIGKILL ended it.

## [0.4.0] - 2026-06-07

A security-hardening and observability release from a full code audit.

### Added

- **Control-plane authentication**: an optional bearer token guards every `serve`
  and `owner` route except `/health` (set `SPERO_API_TOKEN` / `SPERO_OWNER_TOKEN`;
  empty means auth is off, the localhost default). The agent sends the owner token
  when it dials home; `spero top --remote --token` reaches a guarded worker. A
  default-deny-ingress NetworkPolicy and an optional token Secret ship in the base
  manifests.
- **`/metrics`**: a Prometheus endpoint on `serve` (per-target health and failure
  counts, the freeze flag).
- **Live log follow**: `GET /logs/{target}/stream` streams `kubectl logs -f` over
  SSE, and `spero top` gains a `L` follow view (local and over `--remote`).
- **Rightsizing remediation** `patch-requests`: raises/lowers a deployment's
  resource requests; destructive, so it is always gated, closing the loop the
  `resource-usage` probe opens.
- **More probes**: `restart-count` (CrashLoopBackOff / OOMKilled / restart
  threshold), `pvc` (bind health), and `cert-expiry` (TLS secret expiry, via the
  optional `certs` extra).
- **More alert channels**: `WebhookAlerter` and `SlackAlerter`, selected from
  config by `make_alerter` and wired into `run` / `watch` / `serve`. EmailAlerter
  gained STARTTLS and SMTP login.
- **Policy push**: the owner can ship a new policy to a running agent over the
  dial-home order channel; the agent validates and hot-swaps its supervisor.
- **Logs / exec / inspect on elpio targets** via probe `pod_ref()`.
- **Secret redaction**: `SPERO_REDACT_EVENTS` scrubs likely secrets from event
  text before `ask` / `diagnose` send it to the LLM.

### Changed

- Applied actions are attributed in the audit trail (`auto (policy)` or
  `approved by <human|ai|owner>`).
- The rich dashboard moved out of `cli.py` into `spero/dashboard.py`, and shared
  banner / status / column constants into `spero/ui.py`.
- The owner endpoints are now async so concurrent agent reports serialize without
  a lock; `/logs?tail=N` is clamped to a safe maximum.

## [0.3.0] - 2026-06-07

### Added

- **In-cluster deployment**: a multi-stage `Dockerfile` (the spero package plus a
  pinned kubectl, non-root uid 65532, read-only root filesystem) and Kustomize
  manifests under `deploy/k8s/` — a supervise-only `base` (read RBAC) and an `acting`
  overlay that adds exactly the mutating verbs spero needs plus leader-election leases.
  RBAC is scoped to the resources the probes read.
- **Remote observe**: `spero serve` now exposes its live state over HTTP
  (`/status`, `/events`), and `spero top --remote <url>` renders that same dashboard
  from your laptop without running any probes locally.
- **Inspect and logs in `spero top`** (with the `tui` extra): `i` shows a target's
  object as YAML and `l` tails its pod logs, both served over `/objects/{target}` and
  `/logs/{target}` so they work locally and over `--remote`.
- **Local shell convenience**: `s` in `spero top` shells into a target's pod with
  your own kubectl (`kubectl exec -it`). Local only by design — it uses your
  kubeconfig, not the agent's RBAC, and is never offered over `--remote` or dial-home.
- **Dial-home**: `spero owner` runs a fleet service that in-cluster `spero agent`
  workers dial out to; the agent supervises locally, reports status + events on a
  timer, and a `RemoteApprover` lets the owner answer gated remediations. `auto`
  actions still run unattended if the owner is unreachable.
- **`knative-service` probe** (experimental): supervises a `serving.knative.dev`
  Service by its rolled-up `Ready` condition.
- **`--version` flag** on the root command (alongside the existing `spero version`).

### Changed

- The Textual `spero top` footer shows `ctrl+p` for the command palette instead of
  the cryptic `^p`, and table cells render as literal text so paths/URLs are no longer
  mis-underlined as links.

### Fixed

- Aligned the elpio probes and the in-cluster RBAC to elpio v0.1.0's real CRD group
  (`elpio.io`), verified against the live operator.

## [0.2.0] - 2026-06-05

### Added

- **`spero top`**: a live supervision dashboard. A target grid (health, failure
  count, last action and status) plus a rolling event feed, refreshed on a timer.
  Interactive: approve a gated remediation inline, pause, refresh, toggle the action
  freeze, quit. With the optional `tui` extra it runs a Textual UI (mouse, row
  selection, scrollback); without it, a rich.Live dashboard, so the command always works.
- **Elpio supervision probes** (experimental): `elpio-service`, `elpio-function`,
  and `elpio-task` supervise elpio's serverless custom resources by their
  Knative/KEDA-style Ready condition. Healing stays elpio's operator's job.
- **KEDA probe and remediation** (experimental): `keda-scaledobject` (unhealthy when
  a ScaledObject is paused or not Ready) and `keda-unpause` (clears KEDA's pause
  annotations). Validated against live KEDA on minikube.
- **`resource-usage` probe**: flags pods whose live CPU or memory usage exceeds a
  configurable percent of their declared requests. A metrics-server-backed
  rightsizing signal; read-only, acting on it stays a future gated remediation.
- **Branded CLI**: a figlet banner and a landing screen on bare `spero` (commands and
  examples), plus the banner as a header before every command.

### Changed

- Bare `spero` prints help and exits 0 instead of raising a "Missing command" error.
  The per-command banner goes to stderr, so stdout stays clean for piping.
- CI runs the full Python 3.11 to 3.14 matrix from a committed `uv.lock` for
  reproducible installs, alongside a non-gating job against the newest dependencies.
  Added gitleaks and ruff to a pre-commit config.
- Renamed the internal `a4c` references to `elpio` (the product's new name).

### Fixed

- The KEDA probe now treats a paused ScaledObject as unhealthy. Pausing leaves
  `Ready=True`, so a Ready-only check missed it and the heal never fired. Caught
  during live validation.
- The release workflow passes `--repo` to `gh release create` (the publish job has no
  checkout), so the GitHub Release step no longer fails after a successful PyPI upload.

## [0.1.0] - 2026-06-03

### Added

- **Supervision engine** — declarative YAML policy (target → probe → remediations)
  with per-remediation autonomy (`suggest` / `gated` / `auto`), failure counting,
  an escalation ladder, a global action freeze, and an event/audit store.
- **Providers** — `local` and `ssh:[user@]host[:port]` (asyncssh), and
  `k8s:[context][/namespace]` (kubectl). All async, behind one interface.
- **Probes** — host: `process`, `systemd`, `port`, `disk`; kubernetes: `pod`,
  `deployment`; data-infra: `http`, `command`, `postgres`, `kafka`, `trino`,
  `clickhouse`.
- **Remediations** — `restart`, `respawn`, `kill`, `rotate` (host); `rollout-restart`,
  `scale`, `delete-pod` (kubernetes). Destructive actions cannot run unattended.
- **Continuous watch daemon** — `spero watch`, one scheduled job per target at its
  own interval, graceful shutdown, event persistence.
- **AI layer** — predictive disk-fill forecast and flapping detection; LLM
  root-cause and incident summaries; natural-language queries over the event
  history (`spero ask`); agentic remediation (`spero run/watch --ai-approve`).
  Claude-backed, fully functional offline via a no-model fallback.
- **CLI** — `status`, `run`, `watch`, `heal`, `ask`, `diagnose`, `forecast`, `serve`.
- **Control plane** — FastAPI app with `/health` and `/targets`.

[Unreleased]: https://github.com/altikva/spero/compare/v0.7.0...HEAD
[0.7.0]: https://github.com/altikva/spero/compare/v0.6.1...v0.7.0
[0.6.1]: https://github.com/altikva/spero/compare/v0.6.0...v0.6.1
[0.6.0]: https://github.com/altikva/spero/compare/v0.5.0...v0.6.0
[0.5.0]: https://github.com/altikva/spero/releases/tag/v0.5.0
[0.4.0]: https://github.com/altikva/spero/releases/tag/v0.4.0
[0.3.0]: https://github.com/altikva/spero/releases/tag/v0.3.0
[0.2.0]: https://github.com/altikva/spero/releases/tag/v0.2.0
[0.1.0]: https://github.com/altikva/spero/releases/tag/v0.1.0
