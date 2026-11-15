---
title: "Write-capable CLI ideas (plan, review, apply; never over MCP)"
date: 2026-10-02
status: open, decision needed (one write shape decided 2026-11-15)
severity: low
components: [typer_cli, inventory_cli]
found_by: MCP uvx standards work
---

# Write-capable CLI ideas (plan, review, apply; never over MCP)

## Problem

Several fixes that the read-only tools now diagnose still need a hand-made change in the UniFi
UI. The design's backlog lists write-capable commands that would close those loops (W1–W5).
They change production, so each needs a decision before it is built.

| ID | Command | Closes the loop on |
| --- | --- | --- |
| W1 | `ports set-profile SWITCH PORT PROFILE --dry-run`: shows the override diff, then applies | `audit_link_speeds` / `ports profile-diff` findings (for example moving a port between a forced-speed and an auto profile) |
| W2 | `ports power-cycle SWITCH PORT`: a PoE bounce, with confirmation | A wedged PoE device found by `inspect_switch_port` |
| W3 | `inventory upgrade --drifted --dry-run`: schedules firmware upgrades for the devices T4 reports as behind (alongside the existing `inventory update-firmware`) | Issue 017's `devices_behind` |
| W4 | `profiles merge`: merge duplicate port profiles and repoint their ports | `audit_port_profile_usage`'s `DUPLICATE_PROFILES` |
| W5 | `devices provision NAME`: force-provision one device | Stuck configuration after a change |

The prototype's write ideas (W6 to W10: `wlan set-option`, `wlan ap-group`, `radio
spectrum-scan`, the AP-health PoE power cycle and an unattended `radio auto-channel --apply`)
are in issue [060](060-decisions-from-the-0.2.0-port.md); the rules below apply to them too.

## Impact

Operators switch to the UI for each fix, so there's no reviewable plan, no audit trail and no
rollback file. Nothing breaks today.

## Decision needed

Which of W1–W5, if any, to build. Whatever is built must follow the rules the design set:

- **CLI only.** Never registered over MCP: if a manifest entry is ever added it must carry
  `mutates: true`, so the catalog never builds it and `execute_tool` refuses it with
  `MUTATION_REFUSED`.
- **Plan → review → apply**, as `stp optimize --plan` / `stp apply --plan` and
  `ports refresh --apply` do: a dry run by default that writes a reversible plan, an explicit
  `--apply`, and a re-read afterwards to verify.
- Respect held configuration: for example, port 5 on 'USW Flex XG' is held on its forced
  10 Gbps profile for an open vendor case, and W1 must never be pointed at it without the
  operator saying so.

## Decision (2026-10-13)

None of W1 to W5 is built in 0.3.0. The issue stays open as the backlog for write-capable CLI
commands; whatever is built later must follow the rules above (CLI only, preview by default,
`--apply`, never registered over MCP). Decided by the 0.3.0 release council (D-019).

## Decision (2026-10-15)

None of W1 to W5 is built in 0.4.0 either; the rules above are unchanged. Decided by the 0.4.0
planning council (pass A, D-019, adopted unanimously). The issue stays open as the backlog.

## Decision (2026-11-15)

**D-019 is superseded for exactly one write shape: a change to one switch port's profile.**
Decided by the write-policy council convened from the `trunk-port` host tool, whose brief,
four seat answers and arbitration are in that repository at
`trunk/docs/council/2026-11-15-mcp-write-policy/` (`ARBITRATION.md` is the record). The
council's reasoning, adopted here:

- "CLI-only equals reviewed" was true when a human typed the command. It is false once an agent
  drives the CLI through an auto-approved shell tool: the agent runs `--apply` and no human sees
  the diff. A write the **server itself gates per call** is the safer shape, not the riskier one.
- Issue 092's opt-in is a *classification* pattern (it decides what is listed), not an
  *authorisation* pattern. A write needs something enforced per call: here, an MCP elicitation
  the human answers inside the tool's own request.
- **Authority attaches to a stored plan, not to tool arguments.** The plan carries the whole
  `port_overrides` array before and after, a baseline fingerprint, the held flag and the
  rollback. `apply` takes a plan id and nothing else that shapes the write.
- Held configuration is only enforceable as data: `UNIFI_HELD_PORTS` in the config file replaces
  the prose above about port 5 on the Flex XG.

What was built (0.4.x, `src/unifi_mapper/ports/`, manifest `ports.yaml`):

| Surface | Read | Write |
| --- | --- | --- |
| MCP | `list_port_profiles` (closes D3); `plan_port_change` (`writes_local`, on the normal catalog) | `apply_port_plan(plan_id)`: `mutates: true`, `plan_bound: true`; a real tool on both surfaces only when the server starts with `UNIFI_MCP_ALLOW_PORT_WRITES=1`; never through `execute_tool` (`PORT_WRITES_DISABLED` off, `PLAN_BOUND_DIRECT_ONLY` on) |
| CLI | `ports profiles`, `ports plan`, `ports plans` | `ports apply --plan ID` (asks; `--yes`; exit 3 with no terminal) |

The gates, in order, each with zero controller writes: `PLAN_NOT_FOUND`, `PLAN_ALREADY_USED`,
`HELD_CONFIG_BLOCKED`, `ELICITATION_UNAVAILABLE`, `APPLY_DECLINED`, `PLAN_STALE`; then one `PUT`
on a fresh client built from explicit credentials (never the shared read-only one), a re-read
and `VERIFY_FAILED`, a line in `~/.local/state/unifi_management_cli/port-writes.jsonl`, and a
saved rollback plan. Profile creation is create-only with the naming standard's deterministic
name (`trunk-<native>-n<vid>[-t<vids>]`), so a rerun reuses the profile; a profile is never
deleted on revert. The plan file is also the CLI artefact, so a plan made over MCP applies from
a terminal on another path if the port change cuts the agent's own connection.

Still CLI-only, unchanged: W2 to W5 and the prototype's W6 to W10, and renames for the naming
standard (D4). Follow-ups filed, not built: a scheduled recovery executor
([106](106-scheduled-recovery-executor-for-port-plans.md)) and the fleet rename command
([107](107-fleet-rename-command-for-the-naming-standard.md)).
