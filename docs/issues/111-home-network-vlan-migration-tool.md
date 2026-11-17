---
title: "A plan, verify, apply tool for moving the default network onto a tagged VLAN (CLI only)"
date: 2026-11-17
status: open
severity: medium
components: [migrate, typer_cli, mcp/parity, core/utils/client, tests/contract]
found_by: the maintainer's home-network runbook (move the untagged default network to VLAN 125)
---

# A plan, verify, apply tool for moving the default network onto a tagged VLAN

## Problem

Moving every client of the untagged built-in default network onto a tagged VLAN touches 60
to 70 controller objects on a typical site: the network itself (which cannot be deleted or
given a VLAN id), every port profile and inline port override that names it as native, every
port that has no profile of its own and follows it, the SSIDs, three settings that list it by
id (IGMP snooping, IPS and DNS filtering, Etherlighting), fixed-IP and client network-override
entries, firewall policies, and its zone. Done by hand in the UI it is one long outage with no
record of what changed and no undo but a backup restore. The order matters: the controller
refuses two networks with an overlapping subnet, the same name or the same VLAN id, so the
naive orders (create the target on the final subnet, promote it before parking the source,
re-tag the default in place) fail half-way.

## Design (built in this change)

`unifi-mapper migrate home-vlan` (`src/unifi_mapper/migrate/`) is a plan, review, apply tool
with these parts, one module each:

- `spec`: what to move and where; refuses a VLAN id, name or subnet in use, and a final subnet
  that is not the source's. Default subnets are derived (`10.<vid>.0.254/24`; the source's
  address with its third octet set to 254), never site literals.
- `snapshot`: GETs only, through the read-only transport, of networks, profiles, SSIDs,
  settings, fixed-IP and network-override users, devices, clients and (where served) the v2
  firewall policies and zones; secrets stripped; labels never overwritten.
- `inventory`: pure; every object naming the source, with a stable key.
- `planner`: pure; three phases of steps, each with the fields it expects, the fields it sets,
  its inverse and a fingerprint, the target named symbolically (`$target_id`) until it exists.
  A port with no profile gets the editable source-native profile matching its forward mode and
  link settings, or the step is `blocked`; it is never guessed.
- `apply`: claim, gates (blocked steps, earlier phases done and verified, `--yes` refused for
  the cutover), one confirmation per phase, then per step: re-read, compare (`STEP_STALE`),
  send, re-read, verify (`STEP_VERIFY_FAILED`), stop at the first failure, resume on a re-run;
  the inform gap between park and promote recorded; rollback runs the inverses newest first.
- `validate`: read-only checks for preflight and after each phase, PASS / WARN / FAIL.

**Writes are CLI-only** (issue 019's rule): every command is in `mcp.parity.CLI_ONLY`, the
writes use a fresh client built on explicit credentials (`migrate/apply.py`
`default_write_client`, pinned by `tests/test_cli_guard.py`), `apply` and `rollback` are dry
runs unless `--apply`, and the MCP server registers none of it. `UniFiClient` gained `delete`
(the read-only transport refuses it like every write).

The contract stub (`tests/contract/controller_stub.py`) now serves and writes the migration's
objects and enforces the subnet-overlap, duplicate-name and duplicate-VLAN rules, a DHCP range
outside its subnet, a VLAN id on the default network and deleting an object in use;
`tests/migrate/test_end_to_end_on_the_stub.py` runs the whole migration forward and back and
asserts the final snapshot is field-identical to the first, and shows the naive orders fail.

## What the first read-only run on a Network 11 controller changed in the design

- No built-in `All` profile is served: a port with no profile has no `portconf_id` anywhere and
  runs its port-table row (issue 097's rule), which leaves `tagged_vlan_mgmt` out. Matching
  reads the row and implies `tagged_vlan_mgmt` from the forward mode.
- Ports configured inline (an override with `native_networkconf_id` and no profile) are
  override items repointed at the cutover, not ports to give a profile.
- Most fixed-IP entries carry no `network_id`; they follow the subnet and need no write. The
  snapshot keeps every user key that names a network, and client network overrides
  (`virtual_network_override_id`) are repointed.
- `legacy_id` is an identity field and is not copied to the target; every field holding the
  source's gateway address (not only `dhcpd_gateway`) moves with the subnet.

## Open

- Live apply is unexercised: the stub's merge-on-PUT and network rules are modelled on the
  controller's documented behaviour, not recorded from a write. The first live prestage is
  the test; its `verify --phase post-prestage` and `rollback --phase prestage` are the guard.
- Zone membership and firewall policies naming the network object stay manual checklist
  items until the v2 write shapes are verified.
- Breaks fresh clones, CI or prod: no.
