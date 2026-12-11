# Moving the default network onto a tagged VLAN (`migrate home-vlan`)

`unifi-mapper migrate home-vlan` moves every client of the untagged built-in default network
(`attr_hidden_id: LAN`, VLAN 1) onto a new tagged network that keeps the same subnet and
gateway address. The built-in network cannot be deleted or given a VLAN id, so it is parked on
a spare subnet with DHCP off and renamed. It is a plan, review, apply tool in three phases,
with a read-only check before the first phase and after each one, and a rollback for each
phase. Every command is CLI-only: none is an MCP tool, and the MCP server never writes.

## The order, and why it is this order

Two networks cannot share a subnet, a name or a VLAN id; the controller refuses each one. The
target therefore starts on a temporary subnet, the source moves off the final subnet, and only
then does the target take it. Each step is applied in turn, so the plan never asks the
controller for a state it refuses.

```mermaid
flowchart LR
  P[preflight] --> A[prestage]
  A --> V1[verify post-prestage]
  V1 --> B[cutover]
  B --> V2[verify post-cutover]
  V2 --> C[cleanup]
  C --> V3[verify post-cleanup]
  B -. rollback cutover .-> A
  A -. rollback prestage .-> P
```

| Phase | Client impact | What it does |
| --- | --- | --- |
| prestage | none | Checklist items (backup, third-party switches, inform host). Creates the target network on the temporary subnet with every DHCP, DNS, NTP, domain, IGMP, mDNS, IPv6, netboot and DHCP-guarding field copied from the source (the DHCP range and every field holding the gateway address rebased). Adds the target wherever a profile or port override lists the source in a tagged or excluded VLAN list. Gives every port that follows the default network an explicit source-native profile with the same forward mode and link settings. Adds the target to the IGMP snooping network lists that hold the source. |
| cutover | the outage | Parks the source (parking subnet, DHCP off, renamed) and promotes the target to the final subnet, back to back, then repoints every profile, port override, SSID, setting, fixed-IP entry bound by network id and client network override from the source to the target. Firewall policies that name the source are checklist items. |
| cleanup | none | The zone membership checklist item. With `--include-deletes`, deletes the unused profiles that were source-native; with `--include-renames`, renames `VLAN 1` profiles to the new VLAN id. |

Because the subnet and the gateway address are kept, DHCP clients keep their leases and static
clients work as soon as their port carries the new VLAN. Fixed-IP entries that name no network
(current Network versions write most of them that way) follow the subnet and need no write.

## Before you start

- Run the cutover from a seat on another network (management). `preflight` warns when every
  address of the machine it runs on is on the source subnet.
- Download a controller backup (Settings > System > Backups) and pass it to `preflight` with
  `--backup`, which checks its age. The read-only API cannot read the backup list.
- The default temporary subnet is `10.<vid>.0.254/24`; the default parking subnet is the
  source's address with its third octet set to 254. Give `--temp-subnet` or
  `--parking-subnet` when either clashes; `preflight` and `plan` refuse an overlap.

## The commands

```bash
# 1. Read-only: capture the site, then check it
unifi-mapper migrate home-vlan snapshot --label pre
unifi-mapper migrate home-vlan preflight --backup ~/Downloads/site.unf

# 2. Offline: plan from the newest snapshot, then read every step
unifi-mapper migrate home-vlan plan
unifi-mapper migrate home-vlan show --phase cutover

# 3. Each phase: a dry run, the write, then its check
unifi-mapper migrate home-vlan apply --phase prestage
unifi-mapper migrate home-vlan apply --phase prestage --apply
unifi-mapper migrate home-vlan verify --phase post-prestage
unifi-mapper migrate home-vlan apply --phase cutover --apply
unifi-mapper migrate home-vlan verify --phase post-cutover
unifi-mapper migrate home-vlan apply --phase cleanup --apply
unifi-mapper migrate home-vlan verify --phase post-cleanup

# What changed between two snapshots
unifi-mapper migrate home-vlan diff pre verify-post-cutover-20261117T101500-1a2b
```

- `snapshot` and `preflight` read the controller through the read-only transport; a write is
  refused before it leaves the host. Snapshots have secrets stripped and are never overwritten.
- `plan`, `show` and `diff` contact nothing. `plan` builds from the newest snapshot (or
  `--snapshot LABEL`); `--target-name`, `--vid`, `--temp-subnet`, `--parking-subnet`,
  `--stub-name` and `--source` change the spec, `--assign-profile ID` forces the profile the
  ports with no profile get, `--include-deletes` and `--include-renames` add the optional
  cleanup steps.
- `apply` is a dry run unless `--apply`. With `--apply` it shows the whole phase and asks once;
  the cutover asks you to type `cutover`, and `--yes` is refused for it (exit 2). `--yes` skips
  the question for `prestage` and `cleanup`.
- `verify` takes a snapshot and runs one check set; it exits 1 on any FAIL and prints WARN rows
  without failing. The post-phase result is kept on the plan, and the next phase's `apply`
  refuses until it has passed.

## What apply checks for every step

Each step names the fields it expects (`before`), the fields it sets (`after`) and its inverse.
Apply re-reads the object first: if it already holds `after` the step is done without a write;
if it does not hold `before` the run stops with `STEP_STALE` and nothing is sent for it.
Otherwise it writes, re-reads and stops with `STEP_VERIFY_FAILED` unless the re-read shows the
change. The run stops at the first failure and a second run resumes at the failed step. The
target network's id is resolved by name and VLAN id (`TARGET_AMBIGUOUS` when two networks could
be it). The writes use a fresh client built on explicit credentials; the gates and the seconds
between park and promote (the inform gap) are recorded on the plan, and every write is one line
in the migration's `writes.jsonl`.

A plan is refused while a phase has a `blocked` step (`PLAN_BLOCKED`): a port with no profile
that no editable source-native profile matches on forward mode and link settings, or that
several unlike profiles match. Fix the cause, or plan with `--assign-profile ID`.

## Rollback

```bash
unifi-mapper migrate home-vlan rollback --phase cutover --apply
unifi-mapper migrate home-vlan rollback --phase prestage --apply
```

`rollback` runs the inverses of the phase's done steps, newest first, with the same re-read and
verify, and its own confirmation (typing `cutover` again for the cutover). A later phase must
be rolled back first. Rolling back the cutover has the same outage shape as applying it; the
inform gap is recorded again. A step that failed after its write was sent is undone too when
the write landed. Rolling back the prestage deletes the target network last. The last resort
is the backup downloaded before the prestage.

## What stays manual

- Zone membership (a v2 API object): the target is created with the source's
  `firewall_zone_id`; take the parked source out of its zone after the cutover.
- Firewall policies that name the source network object: repoint them in the UI right after
  the cutover. `preflight` lists them.
- An inform-host override, where the console offers one, closes the inform gap.
- Third-party switches (a MikroTik CRS, for example): read their VLAN tables before the
  prestage. A port that carries VLAN 1 untagged follows the native change; one with an explicit
  VLAN list needs the new VLAN added.
- `preflight` warns about in-use `customize` profiles that list no VLANs: whether such a
  trunk carries the new VLAN is the controller's decision, so confirm it in the UI.

## Files

Snapshots, plans and the write audit live under
`~/.local/state/unifi_management_cli/migrations/<migration id>/` (`--id`, default
`home-vlan-125`). `UNIFI_MIGRATION_DIR` moves the `migrations` directory.
