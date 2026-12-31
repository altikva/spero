<!--
# -#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#
# __creation__ = 2026-06-03
# __author__ = "jndjama (Joy Ndjama)"
# __copyright__ = "Copyright 2026 ALTIKVA."
# __licence__ = "Apache-2.0 (https://www.apache.org/licenses/LICENSE-2.0)"
# -#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#
# Description: Project README: what Spero is, its concepts, quickstart, and roadmap.
-->

```
 ___ _ __   ___ _ __ ___
/ __| '_ \ / _ \ '__/ _ \
\__ \ |_) |  __/ | | (_) |
|___/ .__/ \___|_|  \___/
    |_|
```

**Self-healing supervision agent for Linux hosts and Kubernetes.**

Spero watches the things you run, processes, services, disks, workloads, notices
when they break, and heals them under policy-governed autonomy. It sits between a
single-host tool like Monit and a full Prometheus + Alertmanager + Ansible stack:
lightweight, agent-based, cluster-aware, with an AI layer for prediction,
root-cause, and policy-gated remediation.

![spero top, the live supervision dashboard](assets/spero-top.svg)

Shipped under [Altikva](https://altikva.com).

> Status: pre-alpha but functional, published on PyPI as `spero`. It
> supervises and heals Linux hosts (local + asyncssh) and Kubernetes (kubectl)
> through one engine, with an AI layer (prediction, root-cause, natural-language
> queries, agentic policy-gated remediation), a control plane with live
> status / metrics / logs, dial-home fleet operation, and pluggable alerting.
> Tested on Linux and macOS, ruff + mypy clean.

## Concepts

Spero is built on four seams so it spans hosts and Kubernetes through one engine:

| Seam | Question | Examples |
|------|----------|----------|
| **Provider** | where things run | `local`, `ssh:[user@]host[:port]`, `k8s:[context][/namespace]`, `owned` ([Spero is the parent](#owned-processes)) |
| **Probe** | how you know it is healthy | host: process, systemd, port, disk; k8s: pod, deployment, restart-count, resource-usage, pvc, cert-expiry; serverless: keda-scaledobject, knative-service, elpio-\*; data: http, command, postgres, kafka, trino, clickhouse |
| **Remediation** | what to do about it | host: restart, respawn, kill, rotate; k8s: rollout-restart, scale, delete-pod, patch-requests, keda-unpause |
| **Policy** | the declared intent | YAML: target → probe → remediations + autonomy |

Each seam is a registry: add a capability by writing the class and registering it.
Remediations carry an **autonomy** level, `suggest`, `gated`, or `auto`, so low-risk
healing happens on its own while high-risk actions wait for a human (or the AI
approver). Destructive actions (kill, delete-pod, patch-requests) can never be `auto`.

## Install

```bash
pip install spero            # or: uv pip install spero
pip install "spero[ai]"      # Claude-backed AI layer (investigation, root-cause, NL queries)
pip install "spero[vertex]"  # the same, through Google Cloud
pip install "spero[gcp]"     # readings of Cloud Run services for the investigator
pip install "spero[k8s]"     # Kubernetes provider deps
pip install "spero[tui]"     # Textual dashboard for `spero top`
pip install "spero[certs]"   # the cert-expiry probe (cryptography)
```

Configuration is env-driven (`SPERO_*` prefix or a `.env` file): `SPERO_POLICY_PATH`,
`SPERO_DATABASE_URL`, `SPERO_HOST`, `SPERO_PORT`, plus the auth / alerting / privacy
knobs below.

## Quickstart

Bare `spero` greets with a branded landing screen and the command list:

![the spero command-line landing screen](assets/spero-cli.svg)

```bash
spero status                       # show targets from the active policy
spero run                          # run one supervision cycle (gated actions wait for a human)
spero run --ai-approve             # agentic: the model decides gated remediations
spero watch                        # supervise continuously, each target on its interval
spero top                          # live k9s-style dashboard (needs the tui extra)
spero heal nginx                   # probe one target, walk its remediations interactively
spero stop nginx --reason upgrade  # stop supervising on purpose (no probe, fix or alert)
spero start nginx                  # supervise it again
spero ask "what flapped today?"    # natural-language query over the event history
spero diagnose nginx               # LLM root-cause sketch for a target
spero investigate nginx            # ask the target's investigator for a report now
spero investigations               # the latest investigations and their reports
spero forecast disk-root           # predictive: when a disk crosses a threshold
spero serve                        # run the control-plane API on :8800
spero report                       # report the agent sessions of this machine
spero sessions                     # agent sessions reported by your machines
spero --version
```

A single `spero run` cycle reports each target's health and the action taken:

![spero run cycle output](assets/spero-run.svg)

## Control plane and dashboards

`spero serve` runs a FastAPI control plane that supervises in the background and
exposes its live state over HTTP:

| Endpoint | What |
|----------|------|
| `/health` | liveness (always open) |
| `/status`, `/events` | per-target health + the last action, recent events |
| `/objects/{target}` | the target's underlying object as YAML |
| `/logs/{target}` | last N log lines; `/logs/{target}/stream` follows over SSE |
| `/sessions` | [agent sessions](#agent-sessions) reported by your machines |
| `/metrics` | Prometheus text (per-target health and failure counts) |

`spero top` renders a k9s-style live grid of targets and a rolling event feed. With
the `tui` extra it is a full Textual UI (mouse, scrollback, command palette); without
it, a rich.Live fallback. Keys: `a` approve a gated action, `f` toggle the freeze,
`i` inspect YAML, `l` tail logs, `L` follow logs, `s` shell into a pod (local, your
kubectl). `spero top --remote http://host:port` observes a running worker over the
endpoints above instead of probing locally:

![spero top --remote observing a worker](assets/spero-top-remote.svg)

Every route except `/health` and the generated API pages (`/docs`, `/redoc`,
`/openapi.json`) is guarded by a bearer token when `SPERO_API_TOKEN`
is set (empty means auth off, the localhost default). `/sessions/report` has
[tokens of its own](#agent-sessions). Pass the API token to an observer with
`spero top --remote <url> --token <token>`.

## Fleet operation (dial-home)

For clusters you cannot reach inbound, run the worker as `spero agent --owner <url>`:
it supervises locally and dials OUT to a `spero owner` service, reporting status and
events on a timer and pulling orders. The owner answers gated remediations as a
remote approver and can push a new policy to a running agent (hot-swapped, no
redeploy). `auto` actions still run if the owner is offline. `SPERO_OWNER_TOKEN`
guards the owner.

## Reloading the policy

A running `spero watch` reloads its policy file on `SIGHUP`, without a restart:

```bash
kill -HUP "$(pgrep -f 'spero watch')"
spero watch --reload-on-change     # or let it pick up edits to the file by itself
```

Added targets start being supervised and removed ones are dropped. A target that
did not change keeps its failure counter and its open alert, so a reload never
delays an escalation. A target whose spec changed restarts its counter. A file that
fails to load is reported and the current policy stays in force.

`--reload-on-change` waits until the file has stopped changing before reading it,
and rejects an empty file. If a script regenerates the policy, write to a temporary
file and rename it over the real one: the rename is atomic, a shell redirection is
not.

## Owned processes

With `provider: owned`, `spero watch` starts the process itself and is told when it
exits, instead of polling for it and running a start command that has to return.
Use it for a server that stays in the foreground.

```yaml
- name: api
  provider: owned
  probe:
    type: owned-process
    params:
      start: "/usr/local/bin/api --port 9000"
      log: /var/log/api.log
      env: {MODE: production}   # optional, same meaning as on `respawn`
      env_replace: false        # optional
      cwd: /srv/api             # optional
      stop_timeout_s: 10        # optional
  breaker: {max_restarts: 3, window_s: 60}
```

`start` is split into arguments, without a shell. The process's output is appended to
`log`, which is created readable by its owner only and is never rotated. The process
inherits Spero's whole environment, secrets included (`SPERO_DATABASE_URL`, alert
channels, API keys); set `env_replace: true` to give it only what `env` lists. A policy is
refused if `owned` and `owned-process` do not go together, if such a target has
`remediations` (restarting is what the target means), or if it has no `breaker`.

- A **crash** (non-zero code or signal) is restarted at once, counted by the breaker,
  and spaced by its `backoff`. It alerts, and resolves once the new process has stayed
  up for the probe `interval`. A command that cannot be started counts as a crash.
- A **clean exit** (code 0) is not restarted. One alert says so and gives the command
  that starts it again, `spero start <target>`. This holds across a restart of
  `spero watch`.
- **`spero stop <target>`** ends the process within about two seconds, from any shell,
  with no alert; `spero start` starts it again.
- Once the **breaker** trips, nothing is started until `spero reset <target>`.
- **`frozen: true`** starts and restarts nothing and leaves a running process alone.
  A target changed meanwhile takes its new settings when the freeze lifts. A target
  removed from the policy is stopped, frozen or not.
- On a **reload**, an unchanged target keeps its process, a removed one is stopped and
  a changed one is stopped then started with the new settings.

Each process runs in its own session, so Ctrl-C in the terminal does not reach it
directly. To stop it, Spero sends SIGTERM to its process group, waits up to
`stop_timeout_s` for the group to be gone, then kills what is left. It does so on
`spero stop`, on the way out of `spero watch` (all processes at once), and as soon as
the process ends by itself, so that nothing it started outlives it. A restart waits
for that cleanup. Spero signals only groups it created.

Events, alerts and logs name the program, the PID, the exit code or signal and the
environment variable names, never the values or the command line.

Only `spero watch` supervises these targets. `run`, `top`, `serve` and `agent` start
nothing for them, raise no alert and report them as not supervised. `watch --no-store`
still opens the [state store](#the-state-store) when the policy has such a target, so
that `stop`, `start` and `reset` reach it; events are not written. If it had none at
startup, a reload that adds one is refused and the current policy stays in force:
restart `spero watch`.

Limits:

- If `spero watch` is killed with SIGKILL, its processes survive, and the next one
  starts a second copy. It does not look for or kill the old one.
- A descendant that moves to its own session leaves the group and is not stopped.
- A program that forks into the background and exits is taken to have ended, and what
  it left in its group is stopped. Run it in the foreground.
- POSIX only.
- Under systemd, nothing is left behind and every process comes back with the unit, with
  either `KillMode`. The default sends SIGTERM to the whole unit, so a process can get it
  twice, from systemd and from Spero. If yours takes a second SIGTERM as an order to quit
  at once, set `KillMode=mixed`; a program started by `respawn` is then killed without a
  SIGTERM. In both cases keep `TimeoutStopSec` above `stop_timeout_s` and make the log
  directory writable (`ReadWritePaths`).

## Alerting

Spero fires on first failure, unless a delay applies (below), and resolves on
recovery. `NullAlerter` is the default. Configure a generic JSON webhook
(`SPERO_ALERT_WEBHOOK_URL`) or Slack (`SPERO_SLACK_WEBHOOK_URL`, which wins when both
are set). The channel is used by `run`, `watch`, `serve`, and the dial-home `agent`.
Email is available from Python only (`spero.alerting.EmailAlerter`, SMTP with optional
STARTTLS and login): no setting turns it on for the commands.

A channel also receives the summary of an [investigation](#investigations)'s report, cut
at 1,000 characters and without web addresses (`"event": "report"` on the webhook). The
excerpts, the probable cause and the next step stay in Spero.

When the channel does not take an alert, Spero tries again after 5 seconds, then less and
less often, down to once a minute:

- **It surely did not arrive** (no connection, or any other answer in 4xx or 5xx): Spero tries
  until it goes through. The alert then says when the failure began. If the target
  recovered meanwhile, one message tells both.
- **It may have arrived** (no answer in time, a connection cut after the message left, a
  redirection, which Spero does not follow, or a 502 or 504 from a relay): it is sent
  again after 5 seconds, 2 minutes and 15 minutes, then no more. You can thus receive it up
  to 4 times. Give the final address of your receiver, and make it answer within 5 seconds.

A target that waits delays no other, and what happens next to it is told at once. The
events and the log say once that an alert was not sent or may not have arrived, with the
HTTP code, and once what became of it. What waits is held in memory: `run`, `watch` and
`serve` try one last time for 2 seconds when they stop, except what may have arrived, then
log what is not confirmed. Nobody is told anything while the channel cannot be reached, for
instance because the machine running Spero has no network: only something outside that
machine can notice.

### When a target cannot be read

A check can fail to be made: a missing tool, an expired token, a host or a cluster that
does not answer. Spero then knows nothing about the target, and says that instead of
calling it down:

- one alert says that it "could not be read". Another follows when it reads healthy
  again, or when it reads as failing. On the webhook it is a `fire` with `"unread": true`;
- `spero watch` prints it once and `top` shows `not read`. The events tell when it began,
  each new reason, and when it ended;
- nothing is remediated, not even by `spero heal`, and no investigation is started. The
  failure count stays as it was, and so does an alert already open;
- `GET /status` gives `"healthy": null, "unread": true`, and the metrics give
  `spero_target_unread` instead of `spero_target_healthy`.

A Kubernetes object that does not exist is a failure of the target, not a refused read.

A `command` probe has to say it itself, with an exit code of your choice. Without this
setting every code but 0 is a failure:

```yaml
targets:
  - name: billing
    probe:
      type: command
      params:
        command: [/usr/local/bin/check-billing]
        unread_exit_code: 3
```

### When the machine running Spero loses its network

Every target reached over the network then fails at once, and by default you get one alert
per target. Name at least two reference points to get a single one:

```yaml
network:
  references:            # checked from this machine
    - type: command
      params: {command: [curl, -sS, --max-time, "5", -o, /dev/null, https://one.example.com]}
    - type: command
      params: {command: [curl, -sS, --max-time, "5", -o, /dev/null, https://two.example.net]}
targets:
  - name: billing
    needs_network: true  # the default for the ssh: and k8s: providers only
    probe: {type: command, params: {command: [/usr/local/bin/check-billing]}}
```

When such a target fails or cannot be read, the reference points are asked:

- **One of them answers**: the failure is real and each target gets its alert, even if
  they all fail together. The target is checked a second time just before its alert, in case
  the network has only just come back;
- **None answers**: one alert says that this machine has lost its network and names the
  targets that are not watched. Nothing is counted, remediated or investigated. When a
  reference point answers again, `watch` and `serve` check these targets at once, and one
  that still fails gets its alert.

Choose reference points that depend neither on each other nor on what you watch: if they
are hosted with your targets, an outage there is taken for a cut. Spero refuses a single
reference point, the same one twice, and the probe of a target.

A target that answers during a cut proves that there is none: the alert is closed with that
reason, and failures are reported as usual until two reference points answer again. So set
`needs_network: false` on a target of your local network, including an `ssh:` one: it still
answers when only the internet is cut, and you would be back to one alert per target.

A mistake here does not hide an outage. Reference points only count as silent if at least
two of them answered in the last 15 minutes. Otherwise, for example with a wrong command or
when Spero starts during a cut, failures are reported as usual, and the events say why. They
are asked when a target reached over the network is checked, at most every 5 minutes while
all is well: if all these targets are checked every 15 minutes or less often, a cut is not
recognised. `spero run`, which checks once, and `spero heal` do not use them.

The alert leaves when the network is back, with the time of the cut: see [Alerting](#alerting).
To be told during the cut, have something outside this machine notice its silence.

### Waiting before acting on a target that is not ready

```yaml
targets:
  - name: orders
    provider: k8s:/shop
    probe: {type: elpio-service, params: {name: orders}}
    unready_grace_s: 20
```

`unready_grace_s` is the time a target must read as not ready, without interruption,
before Spero alerts or remediates. It defaults to 20 for `elpio-service` and 0 for
every other probe; a value you set wins, 0 included. While elpio is being upgraded,
an `ElpioService` can report not ready for a few seconds although it still answers,
and the default rides that out.

The cost: at the default 30 s interval, a real `ElpioService` outage alerts at the
second reading, 30 s later than with `unready_grace_s: 0`.

- During the delay the target shows as unhealthy and each reading is recorded as an
  event. One healthy reading resets the delay. Remediation attempts are counted only
  once it has elapsed.
- A target that [cannot be read](#when-a-target-cannot-be-read) is told at once.
- A value above 0 is accepted on the `elpio-*`, `knative-service`, `keda-scaledobject`,
  `pod`, `deployment`, `pvc`, `restart-count` and `cert-expiry` probes, and refused
  when the policy is loaded on any other, `resource-usage` included.
- `spero watch`, `top`, `serve` and `agent` apply the delay. `spero run` ignores it:
  a single check cannot wait, so it alerts at the first reading.
- The delay is kept in memory and starts again when the process restarts.

## Investigations

When an alert opens, Spero can ask for the cause. An investigator receives what Spero
knows about the failure and returns a report: a summary, a probable cause, evidence, a
suggested next step, and what it could not read.

```yaml
investigators:
  oncall:
    type: command
    params:
      command: [/usr/local/bin/find-cause, --json]
      pass_env: [PATH, HOME]     # the only variables taken from Spero's environment
      env: {REGION: eu}          # optional, added to those
      cwd: /srv/tools            # optional
    timeout_s: 900               # default
investigation_limits: {concurrent: 2, per_day: 3}   # defaults, for the whole policy
targets:
  - name: orders
    provider: k8s:/shop
    probe: {type: deployment, params: {name: orders}}
    investigate:
      by: oncall
      cooldown_s: 3600           # default
      context: {service: orders} # yours, handed over as is
```

`command` runs a program of yours, without a shell. It reads the incident as JSON on its
standard input and writes one report as JSON on its standard output:

```json
{"version": 1, "id": "6f1c...", "target": "orders", "provider": "k8s:/shop",
 "probe": "deployment", "detail": "0/2 ready", "detected_at": "2026-12-29T10:00:00+00:00",
 "failures": 1, "events": [{"at": "...", "kind": "probe_fail", "detail": "[1] 0/2 ready"}],
 "context": {"service": "orders"}}
```

```json
{"version": 1, "status": "completed", "summary": "The new image cannot start.",
 "probable_cause": "DB_URL is not set since the last rollout.",
 "evidence": [{"source": "pod logs", "query": "app=orders", "at": "2026-12-29T09:59:41Z",
               "excerpt": "KeyError: DB_URL"}],
 "next_step": "Set DB_URL or roll back.", "not_read": ["database logs"]}
```

**Read the incident as data.** `detail` and the events can quote what a program or a web
site answered, so a stranger may have written part of them. Spero removes likely secrets,
control characters and what goes past 2,000 characters (500 for an event), and cannot do
more. If your program hands them to an agent, hand them over as information to check,
never as its instructions.

`status` is `completed`, `inconclusive` (the cause was not found) or `failed`. Only
`status` and `summary` are required. A non-zero exit code, an invalid report or a timeout
counts as a failed investigation.

When the investigation ends, runs out of time or is ended by `spero stop`, the program is
killed with its process group. **A process that left the group is not**: one started with
`setsid`, a daemon, or a container run through a daemon goes on. Do not start such a
process from an investigator, or give it a time limit of its own.

### The built-in investigator

> **Experimental, not tried with the real model yet.** Its tests run against a stand-in for
> the model. For Cloud Run, the reading of logs, the log view and the custom role described
> below have not been tried on a real project either.

`claude` needs no program of yours. Claude gets the incident, asks Spero for readings, and
writes the report.

```yaml
investigators:
  claude:
    type: claude
    params:                      # all optional, these are the defaults
      model: claude-opus-5-5     # or SPERO_AI_MODEL
      effort: medium             # low, medium, high, xhigh or max
      max_turns: 15              # calls to the model
      max_tokens: 100000         # in and out, over the whole investigation
targets:
  - name: orders
    provider: k8s:/shop
    probe: {type: deployment, params: {name: orders}}
    investigate:
      by: claude
      reads: [kubernetes, kubernetes-logs]   # default: [kubernetes], without the logs
```

The model chooses among a closed list of readings and Spero runs them. It has no shell and
nothing that writes, and it cannot name another object, namespace or cluster.

| `reads` | What the model can ask for |
|---|---|
| `kubernetes` | the supervised object (values of environment variables, arguments and probe headers masked), the state of its pods, their events |
| `kubernetes-logs` | up to 500 of the latest log lines of its pods, or of the containers before a crash: 6 containers at once, the pods in the worst state first |

Spero reads with its own `kubectl` access, which needs `get` and `list` on the object, `pods`
and `events`, and on `pods/log` for the logs. What it is refused is reported as not read.
The role in [`deploy/k8s/base`](./deploy/k8s/README.md) grants neither `events` nor
`pods/log`: add them if you want those readings in the cluster.

Logs are off unless `reads` names them: they can hold personal data, and what is read goes
to the model's provider. Without them, the message an ended container left is hidden too,
since Kubernetes can put the end of the log there. On a host target the model has only the
incident and its last events.
Events stay, and one about a failed probe can quote what the probe's command printed.

A target can also name the Cloud Run service behind it, whatever its probe is:

```yaml
    investigate:
      by: claude
      cloud_run:
        project: my-project
        region: europe-west1
        service: orders
        reads: [metrics, revisions]   # required: logs, metrics, revisions
```

| `cloud_run.reads` | What the model can ask for | Permissions Spero needs |
|---|---|---|
| `logs` | up to 200 log entries, by time, severity and text, without public IP addresses or query strings | `roles/logging.viewAccessor` on one log view, see below |
| `metrics` | requests by response class, 95th percentile latency, instances, memory and processor, over 7 days at most | `monitoring.timeSeries.list` |
| `revisions` | the service and its last 10 revisions: conditions, image, limits, traffic, without environment variables | `run.services.get`, `run.revisions.list` |

This needs the `gcp` extra and [application default
credentials](https://cloud.google.com/docs/authentication/application-default-credentials).
`reads` limits the model, and only IAM limits Spero, so give it an identity of its own that
holds nothing else:

- Put the permissions above in a custom role. The predefined viewer roles
  (`roles/logging.viewer`, `roles/monitoring.viewer`, `roles/run.viewer`) also work and
  open far more than one service.
  The readings of metrics and revisions were tried on a real service with wider rights than
  this custom role, which is not tried yet.
- For logs, create a log view whose filter keeps the one service, grant
  `roles/logging.viewAccessor` with an IAM condition on that view, and name it in
  `cloud_run`: `log_view: projects/my-project/locations/europe-west1/buckets/my-bucket/views/orders`.
  Without `log_view`, Spero reads the project's logs and filters them itself, which takes
  `roles/logging.viewer`: every service's logs are then open to that identity.
  Public IP addresses and query strings are also taken out of text and JSON entries, by
  their shape: like the masking of secrets, this is best-effort. The path of a request is
  kept, so a token that is part of it, as in `/reset/<token>`, reaches the model: leave
  `logs` out for a service with such links.
- `run.revisions.list` returns the values of environment variables. Spero drops them, but
  the identity can read them: keep secrets in Secret Manager, or leave `revisions` out.
- For production, use a separate identity with no permission on logs, and `metrics` alone
  or with `revisions`. A mistake in the policy then opens nothing.

One reading is cut at 20,000 characters, after likely secrets are masked. A turn of the
model gets 5 readings and 45,000 characters at most.

The report ends with the tokens used, which is what the investigation costs. `max_tokens` is checked after each call to the model, which then
gets one last call to give its report, so an investigation can go past it.

Access to the model is a setting of the machine, shared with `ask`, `diagnose` and
`--ai-approve`:

| Variable | Meaning |
|---|---|
| `ANTHROPIC_API_KEY` | key for Anthropic's API |
| `SPERO_AI_PLATFORM=vertex` | go through Google Cloud, with its application default credentials and no key |
| `SPERO_AI_PROJECT`, `SPERO_AI_REGION` | the Google Cloud project, and the region (default `global`) |
| `SPERO_AI_MODEL` | one model for every use. Default: `claude-opus-5-5` for an investigation, `claude-sonnet-4-6` elsewhere |

What was read, logs included, goes to that region. `global` does not say where it is
processed: name a region, or `eu` or `us`, if your data has to stay somewhere, and check
that the model is offered there.

### What an investigation sends and keeps

Investigations are off by default. What turns them on is an `investigate` block on a target,
naming one of the `investigators` of the policy. Without it none starts and nothing is sent,
even with a key for the model. Logs need one more setting: `kubernetes-logs` in
`investigate.reads`, or `logs` in `cloud_run.reads`.

- **What leaves, and to whom.** The investigator you name gets the incident: the target's
  name, its provider and probe type, the failure, the last 20 events and your `context`.
  `command` hands it to your program on this machine. `claude` sends it to Anthropic, or to
  Google Cloud with `SPERO_AI_PLATFORM=vertex`, with every reading the model asks for. The
  summary of the report, 1,000 characters at most, then goes to the alert channel.
- **What is masked before it is sent.** Secrets of a known shape, in the failure, the events,
  the readings and the report: private keys, JSON web tokens, `Authorization` credentials,
  passwords in a URL, what follows a name such as `password`, `token` or `api_key`, AWS key
  identifiers, e-mail addresses, and long hexadecimal or base64 strings.
- **What can get through.** A secret of an unknown shape, such as a password alone in a
  sentence. The target's name, its provider and `context` are never masked, and nothing
  looks for people's names, phone numbers, customer numbers or, except for public ones in
  Cloud Run logs, IP addresses. `SPERO_REDACT_INVESTIGATIONS=0` turns the masking off. The
  alert itself, sent before the investigation starts, is not masked: see
  [Data egress and privacy](#data-egress-and-privacy).
- **What the store keeps.** The `investigation` table has the target, the investigator, the
  dates and the whole report, with the lines it quotes as evidence. The readings themselves
  are not stored. With `watch`, the `events` table says when each one started and the
  beginning of its summary. It also has the details of the failures, as every target does,
  and those are not masked there. What the provider of the model keeps depends on your
  contract with it.
- **How to erase it.** Spero never deletes these rows. On the default SQLite store:

  ```bash
  sqlite3 spero.db "DELETE FROM investigation WHERE started_at < '2027-01-01';
                    DELETE FROM events WHERE created_at < '2027-01-01'; VACUUM;"
  ```

  The second line erases every event before that date, not only those of investigations.
  Keep the last day, or the longest cooldown if it is longer: the limits are counted from
  the rows of `investigation`.

Logs can hold data about your own customers. Before you turn them on, check that you may
send that data, your contract with the provider of the model, and the country it goes to.

### Limits and safety

- **Nothing acts on a report.** It is text for a human: it never triggers a remediation
  and is not given to `--ai-approve`. A report quotes logs, which others can write to: if
  you hand it to an agent that can act, hand it over as data, never as instructions.
- There is one investigation per open alert. The cooldown and the daily limit are counted
  in the [state store](#the-state-store), so a restart does not reset them. An investigation
  that cannot be recorded does not run.
- The alert goes out first and does not depend on the investigator, whether it is slow,
  broken or missing. Supervision goes on meanwhile. If the target recovers, an
  investigation that is waiting for a slot is dropped and one that is running ends
  normally. `spero stop` ends it.
- `spero watch` and `spero serve` start investigations. `run`, `top` and `agent` do not.
  When `serve` cannot write the default store, the limits are kept in memory only.
- `spero investigate <target>` asks for one now, past the limits, and prints it.
  `spero investigations [target]` and `GET /investigations` show the latest ones.

## Agent sessions

Spero can tell you that a coding agent (Claude Code, Codex, ...) has been waiting for your
answer for five minutes, on any of your machines. [`spero report`](#reporting-a-machine)
runs on each machine and sends the list of its sessions to `spero serve`, which applies
your limits:

```yaml
sessions:
  machine_silent_s: 300      # a machine that reported and then stopped; 120 at least
  keep_ended_h: 24           # how long a finished session stays in the list (default)
  show_names: false          # default: the name of a session is not put in its alerts
  rules:                     # the first rule that matches a session applies
    - match: {tool: claude-code}   # tool and machine, both optional
      waiting_s: 300         # has been waiting for an answer for 5 minutes
      rss_gb: 4              # memory, in GB of 10^9 bytes
      context_percent: 95    # how full its context is
      lost: true             # left the list without saying it ended; for Codex, at each exit
```

A limit you leave out never alerts. Each one opens its own alert on the usual
[channel](#alerting) and closes it when things are back to normal. Memory and context
have to fall 10% below their limit first, so that a value moving around it does not
flood the channel. When the channel does not answer, the alert is sent again, at most
five times over about 15 minutes. Those tries do not survive a restart of `serve`: the
alert then counts as sent.

Every machine needs a token. `spero token add` prints it once and the store keeps only its
hash:

```bash
spero token add laptop       # also: spero token list, spero token revoke laptop
spero serve --policy policy.yaml
```

`spero report` then sends the **complete** list of the machine, at each change and at least
once a minute. For another tool, a program of yours can send the same document:

```bash
curl -X POST http://127.0.0.1:8800/sessions/report \
  -H "Authorization: Bearer $SPERO_REPORT_TOKEN" -d '
{"version": 1, "sessions": [
  {"id": "9967b014-574d", "tool": "claude-code",
   "state": "waiting", "waiting_for": "permission", "since": "2026-12-30T21:09:15Z",
   "metrics": {"context_tokens": 173012, "context_limit": 400000, "rss_bytes": 640000000}}]}'
```

| Field | Values |
|-------|--------|
| `id`, `tool`, `name` | letters, digits, dots and hyphens, 64 at most; `name` is optional |
| `account` | a number that tells the accounts of a machine apart, optional; never an address or a name |
| `state` | `working`, `idle`, `waiting`, `ended`, `stopped` (ended on purpose), `unknown` (could not be read) |
| `waiting_for` | `permission`, `question`, `limit` (an account limit), `other` |
| `since` | when the state began, with its time zone; without it, when Spero first saw it |
| `metrics` | `context_tokens`, `context_limit`, `rss_bytes`, all optional |

Add `"sent_at"`, the time on the machine, next to `version`: a clock that runs ahead or
behind is then corrected. No field takes free text, and unknown fields are ignored and not kept. A session that does
not fit is refused alone, and the answer says which one and why.

- **Nothing acts on a report.** It can open or close an alert. It never triggers a
  remediation and approves nothing. A program running under your account could read the
  machine's token and send a false report.
- **A token only sends, and only for its machine.** It opens no other route and cannot
  touch the sessions of another machine. The routes that read are guarded by
  `SPERO_API_TOKEN`: set it when `serve` can be reached from elsewhere.
- Without a `sessions` block, or while no token exists, `/sessions/report` answers 404.
- Waiting time is measured at the machine's last report, so a laptop that sleeps does not
  raise an alert for each of its sessions. With `machine_silent_s` it raises one, for the
  machine. Time during which Spero itself was stopped or asleep does not count.
- An account limit stops many sessions at once: it gives one alert per account and per
  machine, once `waiting_s` has passed. States that cannot be read give one per machine.
- `unknown` closes no alert: nobody knows whether the session still waits.
- A report holds at most 500 sessions and 256 KB, and a machine sends at most 60 a minute.
- The list and the open alerts are in the [state store](#the-state-store) and survive a
  restart. With a `sessions` block, `serve` refuses to start on a store it cannot write.
  Only `serve` uses the block. It reads the policy when it starts.

`spero sessions` and `GET /sessions` show the list.

### Reporting a machine

`spero report` does it for Claude Code and Codex, on macOS and Linux. It runs on the
machine where the agents run, next to them, and they never wait for it:

```bash
export SPERO_REPORT_TOKEN=...          # what `spero token add` printed
spero report --print                   # see what would be sent, and send nothing
spero report --url http://127.0.0.1:8800
```

Keep it running with launchd, systemd or `spero watch` itself. `--skip-under <folder>`
leaves out the sessions that work under a folder, for instance when another program
already reports them. That program then needs a token of its own, under a second machine
name (`spero token add laptop-ci`): a report is the complete list of a machine, so two
programs with one token would each mark the sessions of the other as lost. Both tools
are read in their usual place; `--claude-dir` and `--codex-dir` name others, and can be
repeated, for instance with one folder per account. It says so when Claude Code runs
without a record in the folders it reads.

It sends states, dates and counters, and the name of the folder a session works in
(`--no-names` leaves it out). Prompts, answers, commands and paths are never sent.

- **Claude Code**: read from the records it keeps of its running sessions, and from the
  end of the conversation for the context and a reached account limit. No setting is
  changed. These files are not documented: a state that cannot be read, or that no longer
  follows the session, is sent as `unknown`. The memory counts what the session started.
- **Codex**: read from its session files. They do not say that Codex waits for a
  permission, so it needs one hook: merge what `spero report --codex-hook` prints into
  `~/.codex/hooks.json`, then approve it when Codex asks. The hook writes the time and a
  hash of the command, keyed with a secret of the machine, under `~/.local/state/spero`. Without it, a session with a call under
  way is `unknown`. To see that the permission was given, the command lines of what Codex
  started since the request are compared with that hash, in memory. Those of other programs
  are not read. Several sessions can share one Codex process, so no memory is sent.
- **Codex does not say when a session is closed**, but it keeps the file of an open one
  open. A session whose file was let go becomes `lost`, whether it was closed or killed:
  leave `lost` out of the rule for Codex if you do not want an alert at each exit. Where
  open files cannot be read, a session that did nothing for an hour is `lost` too, and one
  that waits stays in the list.
- **Accounts** are numbered in the order they are seen on the machine, and only the number
  is sent. For Claude Code an account is the one signed in: its identifier is read from
  `.claude.json`, which holds more than that, and nothing else in it is kept. For Codex it
  is the folder.

CI runs both tools every day in their latest version, on a fake model, to notice when these
files change (`trials/agent_trial.py`).

### What the sessions send and keep

Sessions are off by default. What turns them on is a `sessions` block in the policy of
`spero serve`, a token made with `spero token add`, and `spero report` running on the
machine. Without the first two `serve` takes no report, and without the third the machine
sends nothing.

- **What leaves, and to whom.** `spero report` sends to the `spero serve` you name, and to
  nobody else, for each session: its identifier, its tool, its state, since when and
  what it waits for, the number of its account, the context and memory it uses, and the name
  of its folder. An alert then sends to the alert channel the machine, the tool, the
  identifier or the account's number, and the limit passed, with the folder's name only if
  `show_names` is on.
- **What is masked.** Nothing: there is no free text to mask. A folder's name goes as it is,
  apart from the characters a name does not accept, and it can tell a customer or a project:
  `--no-names` leaves it out. Over plain `http` to another machine, the token and the report
  travel unencrypted.
- **What the store keeps.** One row per session with its last known state, not its history,
  the name of each machine with the hash of its token and its last report, and the open
  alerts. The `events` table gets nothing.
- **How to erase it.** `serve` deletes a session `keep_ended_h` hours after its end, 24 by
  default. A machine that no longer reports keeps its last list until
  `spero token revoke <machine>`, which deletes the machine and its sessions at once.
- **On the reporting machine**, `~/.local/state/spero` holds hashes of its accounts and, with
  the Codex hook, a key and one file per session, named after the session's identifier. It
  has, for each permission asked, the time, the hashed command and the process number of
  Codex. Delete the folder to erase them: the accounts are then numbered afresh.

It follows programs and is not made to evaluate people, but it can show when a person works.
If a machine is used by someone else, such as an employee, tell them before you turn it on,
as your local law requires.

## The state store

Requested stops and crash-loop breaker states live in the store
(`SPERO_DATABASE_URL`, `sqlite:///spero.db` by default). `run`, `watch`, `top` and
`serve` check that it can be written when they open it, and leave nothing in it.

- `run` and `watch` (unless `--no-store`), `top --store`, and `serve` or `top` given a
  `SPERO_DATABASE_URL` of their own, refuse to start on a store they cannot write.
- `--no-store` keeps the restart count of a `breaker` in memory only. `spero run`
  starts from zero each time, so a scheduled `spero run --no-store` never reaches the
  limit. Do not combine it with a `breaker`. The exception is `watch` with an
  [`owned`](#owned-processes) target in the policy at startup: it still opens the store.
- `serve` and `top` on the default location warn and keep the state in memory,
  starting from the stops and breaker states they can still read. Changes made
  there are lost on exit, and other commands do not see them.
- `status`, `ask`, `diagnose` and `forecast` only read.

A store can also fail while spero runs (full disk, permissions, a remount, a locked
database). A target with a `breaker` is then not remediated, because a restart that
cannot be counted would let the breaker never trip. It is still probed, the action
shows as `withheld`, one alert says why, and remediation resumes once the store can
be written. Targets without a breaker are remediated as usual.

Events that no store has taken stay in memory: those of `serve` and `agent`, which
store none, those of `top` and `watch` run without a store, and those waiting for a
store that cannot be written. At most 10,000 are kept and the oldest are dropped
first. The log warns at the first one dropped and again for every further 10,000,
with the total lost since the start. `GET /events` gives that total as `dropped`,
and when a store that failed can be written again, one line says how many events
were lost meanwhile.

When `watch` or `top --store` stops, events still waiting for the store get one last
try of at most 2 seconds, after the owned processes have ended. If the store does not
take them, one line in the log says how many are lost. Events that the store was
committing at that moment are counted in a line of their own, because it may still have
taken them. A process killed with SIGKILL cannot say anything, and loses them too.

## Kubernetes deployment

Run spero in-cluster with the Kustomize manifests in `deploy/k8s/`: a supervise-only
`base` (read RBAC, always-on Deployment, default-deny NetworkPolicy) and an `acting`
overlay that opts into remediation with exactly the mutating verbs it needs. Keep one
replica: there is no leader election yet. The image runs non-root with a read-only root
filesystem.
See [deploy/k8s/README.md](./deploy/k8s/README.md).

## Data egress and privacy

Spero sends no usage data to its authors. What leaves the host depends on what you
turn on:

- **AI**: with the `ai` extra and `ANTHROPIC_API_KEY` set, `spero ask`, `spero diagnose`
  and `--ai-approve` send text to Anthropic's API (to Google Cloud with
  `SPERO_AI_PLATFORM=vertex`): the question, target names,
  remediation params (`env` values are masked), and recorded event details, which can
  include command output. With no key, spero uses the `NullLLM` fallback and sends
  nothing to a model.
- **Alerts**: the alert channel (webhook, Slack or email) receives the target name and the
  failure detail. Nothing is masked in that detail, which can include command output: a
  secret printed by a failing command goes to the channel as it is.
- **Investigations**: a target with `investigate` hands the failure, its last 20 events
  and your `context` to the program you name, or to the model with the `claude`
  investigator, which also receives what it reads: object, pod state, events, logs if
  `reads` names them, and the Cloud Run readings you allow. The summary of the report goes
  to the alert channel. Turning on the reading of logs can send personal data to the
  provider of the model: check that you may before you do.
  [In detail](#what-an-investigation-sends-and-keeps).
- **Agent sessions**: an alert about a session names its machine, its tool, its id and the
  limit it passed, and its name if `show_names` is on.
- **Session reports**: `spero report` sends the state and the counters of your agent
  sessions, and the names of their folders, to the address you give it.
  They can show when a person works: tell the people concerned before you turn them on.
  [In detail](#what-the-sessions-send-and-keep).
- **Fleet**: `spero agent` sends its status and its events to the owner you name.
- **API pages**: `/docs` and `/redoc`, served by `spero serve` and `spero owner`, make
  the browser that opens them load files from third parties (jsDelivr, the FastAPI
  site, and Google Fonts for `/redoc`).

Your probes, remediations and providers also reach whatever your policy names.

`SPERO_REDACT_EVENTS=1` scrubs likely secrets and personal data from event text before
`spero ask` and `spero diagnose` send it to the model. It is off by default and
best-effort (see `src/spero/ai/redact.py`). It does not touch the question, target
names, remediation params, alerts, or what an agent sends to its owner.

`run`, `watch` and `top --store` also record event details in the database set by
`SPERO_DATABASE_URL`, a local sqlite file by default. Spero never deletes them: remove
old events yourself if you need a retention limit.

The control-plane endpoints that expose object YAML and pod logs ask for a token only
when `SPERO_API_TOKEN` is set. Without it they are open to anyone who can reach the
port. `serve` listens on `127.0.0.1` unless you change it; the Kubernetes manifests
listen on every address, see [deploy/k8s/README.md](./deploy/k8s/README.md).

## From source

```bash
git clone https://github.com/altikva/spero && cd spero
uv sync --locked --all-extras
uv run pytest                      # run the suite
```

## Contributing

Contributions are welcome. See [CONTRIBUTING.md](./CONTRIBUTING.md); a pull request
is merged once its author has signed the [Contributor License Agreement](./CLA.md).

## License

Spero is released under the [Apache License 2.0](./LICENSE), SPDX `Apache-2.0`.
See [LICENSE](./LICENSE) and [NOTICE](./NOTICE).
