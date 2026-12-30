<!--
# -#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#
# __creation__ = 2026-12-30
# __author__ = "jndjama (Joy Ndjama)"
# __copyright__ = "Copyright 2026 ALTIKVA."
# __licence__ = "Apache-2.0 (https://www.apache.org/licenses/LICENSE-2.0)"
# -#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#
# Description: ADR-0003: agent sessions are reported by their machine and are not targets.
-->

# ADR-0003: Agent sessions are reported, and are not targets

- **Status:** Accepted
- **Date:** 2026-12-30
- **Deciders:** maintainer (jndjama)
- **Supersedes / superseded by:** none

## Context

People run several coding agents at once, on several machines. A session that waits for a
permission does nothing until somebody notices. Spero already has thresholds and alert
channels, but it reads its measurements itself and only knows targets written in the
policy. Sessions come and go without notice, and their state is only visible on the
machine that runs them.

## Decision

1. Each machine sends the complete list of its sessions to `spero serve`, in one versioned
   JSON document that is the same for every tool.
2. Sessions have their own table and their own loop. They never reach the engine that
   probes and remediates targets.
3. Each machine has a token that can only send. The machine's name comes from the token.
4. No field of the document takes free text.

## Why

- **A complete list repairs itself.** With one message per event, a lost message leaves a
  session waiting for ever. With the list, the next report corrects it, and a session that
  is no longer there is known to be gone.
- **Not targets.** A target is declared, probed and repaired. None of the three holds here,
  and a report must not be able to start a remediation.
- **A token per machine.** The reporting program runs next to the agents, with the same
  rights, so its token can leak. It must not open the control plane, nor let one machine
  declare the sessions of another one ended.
- **No free text.** A prompt, a command or a path would end up in the store and in the
  alert channel. Refusing them is easier to check than cleaning them.
- **One alert for what hits many sessions.** An account limit stops every session of the
  account, and a changed file format makes all of them unreadable. The first gives one alert
  per account and per machine, so that a second account at its limit is not hidden by the
  first. Accounts are numbers that mean nothing outside the machine.
- **Not knowing is not good news.** `unknown` neither opens nor closes the alert of a waiting
  session, and a session that left the list is `lost`, which is not `ended`.

- **Files before hooks.** No documented hook of Claude Code or Codex says that a permission
  was given, so a session would look blocked during a long command. The files both tools
  write show it, or let it be deduced from the running command. The cost is that these
  files are not documented and can change: a state that cannot be trusted is reported as
  `unknown`, and CI tries the latest versions every day.

## Consequences

- A report can lie: whoever reads the token can open or close an alert about that machine.
  Nothing acts on it beyond that.
- `serve` needs a store it can write as soon as the policy has a `sessions` block.
- Fields can be added without a new version, since unknown ones are ignored. Removing one
  or changing its meaning needs `version: 2`.
