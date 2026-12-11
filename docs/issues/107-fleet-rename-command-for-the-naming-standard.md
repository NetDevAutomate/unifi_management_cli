---
title: "A fleet rename command for the VLAN naming standard (CLI only, plan first)"
date: 2026-11-15
status: open, decision needed
severity: low
components: [ports/naming, typer_cli]
found_by: 2026-11-15 write-policy council (unanimous on D4), filed by the arbitration
---

# A fleet rename command for the VLAN naming standard

## Problem

`ports/naming.py` defines the network-wide VLAN naming standard the `trunk-port` host tool
shares: canonical lower-kebab names (`management`, `cctv`, `home-lan`) and the deterministic
trunk profile name `trunk-<native>-n<vid>[-t<vids>]`. `list_port_profiles` reports, per
profile, the `standard_name` the standard would give it, and `plan_port_change` creates new
profiles with that name. Nothing renames the existing networks or profiles to match, so the
site stays mixed (`"VLAN 20 - IoT"`, `"Trunk VLAN 1 Home 2.5 Gbps"`, `trunk-home-n1-t10-255`)
until an operator renames them in the UI.

The council was unanimous that renames stay **CLI only, plan first**: a rename is a site-wide
identity change with referential fallout (every override, SSID, firewall rule and report that
names the object), it is not needed for trunk testing, and it must never be reachable over MCP.
`rest/portconf` is site-global, so a rename touches every port using the profile.

## Impact

Cosmetic today. The cost is that the standard is only enforced for objects this tool creates.

## Decision needed

Whether to build `unifi-mapper profiles rename --plan` / `--apply` (and the matching network
rename), with:

- a plan that lists every object the rename touches and the references it will rewrite;
- a dry run by default, `--apply` to write, a rollback plan with the old names;
- a refusal when two objects would collapse onto one standard name;
- no MCP entry at all (not even `mutates: true`), so `tests/test_surface_parity.py` needs a
  `CLI_ONLY` reason (`writer: ...`).

Until decided, `standard_name` in `list_port_profiles` / `ports profiles` is a report only.
