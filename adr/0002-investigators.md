<!--
# -#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#
# __creation__ = 2026-12-29
# __author__ = "jndjama (Joy Ndjama)"
# __copyright__ = "Copyright 2026 ALTIKVA."
# __licence__ = "Apache-2.0 (https://www.apache.org/licenses/LICENSE-2.0)"
# -#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#
# Description: ADR: one contract for every investigator, external or built in.
-->

# ADR-0002: Investigators behind one contract

- **Status:** Accepted
- **Date:** 2026-12-29
- **Deciders:** maintainer (jndjama)
- **Supersedes / superseded by:** none

## Context

Spero knows that a target is down and does not look for the cause. `spero diagnose`
makes one model call over recent events: it reads no log, and somebody has to run it.

Two needs came up together. Some teams already have something that investigates (a
script, an on-call agent) and want Spero to call it. Others want Spero to investigate
by itself, with read access to Kubernetes and to a cloud's logs and metrics.

## Decision

An investigator takes an incident and returns a report. Both are versioned JSON
documents, the same for every investigator, declared once in the policy and named by
the targets that want one.

1. `command` runs an external program: incident on stdin, report on stdout.
2. `claude` is built in: a model chooses among a closed list of reads that Spero runs,
   and submits the same report.

A report is text for a human. No remediation depends on it, and it is not given to the
AI approver.

## Why

- **Logs are hostile input.** Whoever can reach the service can write a line addressed
  to a model. If a report could approve a restart, so could that line. The protection
  is in what an investigator can do, not in its instructions.
- **stdin and stdout before HTTP.** A program needs no open port, no callback address
  and no authentication of the answer. An HTTP investigator can be added later with
  the same documents.
- **Limits in the store.** An investigation can cost money. A Spero that restarts in a
  loop must not start counting again from zero, so each one is recorded before it runs.
- **Spero runs the reads.** The model sends a read's name and a few bounded arguments.
  The policy fixes the target, so a hostile log line cannot make it read another service.
- **Google Cloud's REST APIs rather than `gcloud`.** They need no program in the image,
  and the response fields that reach the model are named one by one.
- **The Messages API rather than a hosted agent.** The reads have to run where Spero's
  credentials are, and the same code has to work through Google Cloud.
- **Beside supervision.** Alerts go out first, and a slow investigator delays no probe.

## Consequences

- `investigate.reads` and `investigate.cloud_run` are refused on an external program, since
  Spero could not enforce them.
- An external program has the rights of the account that runs it. Spero controls its
  environment and its duration, nothing else. It kills the program's process group; a
  process that left the group goes on, and only a container of its own would prevent it.
- An alert channel gets the summary of a report, without web addresses. The excerpts stay
  in Spero, since a channel is read by more people than the logs they come from.
- Logs are read only when the target asks for them: they go to the model's provider.
- Fields can be added to both documents without a new version, since unknown ones are
  ignored. Removing one or changing its meaning needs `version: 2`.
- `spero agent` does not investigate for now: its policy can come from the owner, and
  who pays for and reads the reports is not settled.
