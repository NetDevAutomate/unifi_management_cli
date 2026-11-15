---
title: "A scheduled recovery executor for port plans, so an unattended apply can undo itself"
date: 2026-11-15
status: open, decision needed
severity: low
components: [ports/apply, typer_cli]
found_by: 2026-11-15 write-policy council (GPT seat, Q6), filed by the arbitration
---

# A scheduled recovery executor for port plans

## Problem

`apply_port_plan` changes one switch port's profile. When that port carries the management path
the agent's own MCP connection depends on (the laptop's dock port being turned into a trunk),
the change can cut the connection that would run the rollback (trunk-port invariant I5). Today
the rollback is a plan file that a human applies from a terminal on another path (Wi-Fi), which
is fine for an attended laptop test and wrong for anything unattended.

The council's GPT seat proposed a **durable recovery executor**: before `apply` writes, it arms a
local job (launchd on macOS, a systemd timer on Linux) that applies the rollback plan after a
deadline unless the operator confirms the change held; `apply` refuses with
`RECOVERY_UNAVAILABLE` when no such executor can be armed. The arbitration judged it the right
idea for unattended use and over-engineering for a laptop test tool, and mitigated I5 instead by
defaulting the trunk's native VLAN to the port's current access VLAN (so the untagged
management path survives apart from a provisioning blip) and by writing the rollback plan
before the apply.

## Impact

Nothing breaks today; the port-change path is attended by design (the server asks the human
through elicitation, the CLI asks at the terminal). The gap is a future unattended caller.

## Decision needed

Whether to build the executor, and if so:

- where it runs (launchd/systemd on the operator's machine, or the MCP server process, which
  the council rejected because the process may be the thing that lost its connection);
- the confirm-or-revert protocol (a file the operator touches, a second CLI command, a deadline);
- whether `apply` gains an `--arm-recovery` flag or refuses without one in unattended contexts
  (`stdin` not a TTY, no elicitation capability).

Until decided, `ports apply` and `apply_port_plan` keep the current behaviour: the rollback
plan is saved before the write and its CLI command is returned.
