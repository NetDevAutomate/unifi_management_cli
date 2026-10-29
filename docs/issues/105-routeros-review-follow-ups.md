---
title: "Review follow-ups for the RouterOS reader and the third-party-switch audit"
date: 2026-10-29
status: open, decision needed
severity: medium
components: [analysis/third_party_switch, analysis/foreign_bridges, routeros, tests/routeros]
found_by: cross-lineage review council before merging the RouterOS reader into main
---

# Review follow-ups for the RouterOS reader and the third-party-switch audit

A five-member review council (judge claude-fable-5-1) reviewed the merge on 2026-10-28.
Each item below was checked against the code; none is a write path or a secret leak.

## Decision needed

1. **MAC proximity alone makes a client a member of the switch** (MAJOR).
   `third_party_switch._same_device` accepts any same-OUI MAC within `MAC_NEIGHBOURHOOD`
   (16) of the chassis MAC. A second device of the same vendor with a nearby MAC is grouped
   into the switch, and the UniFi port it sits on can then count as a facing port, which can
   raise a false `MULTI_HOMED`. Options: require the LLDP signal as well as proximity, or
   keep proximity but use it only for naming, not for facing-port detection.

## To fix

2. A port whose `up` field is missing counts as live in `foreign_bridges._locate_bridge`
   and the third-party audit; only `up is False` counts as down. Decide whether a missing
   field is live or unknown.
3. `_clients_behind` takes a network's `vlan` even when `vlan_enabled` is false, unlike
   `_network_ref`; use `_network_ref(...).vlan` for the fallback.

## Test gaps (the code is correct, the tests would not catch a regression)

4. The read-only guard is tested with `once` absent but not with `once='false'`, `'0'`
   or `False`. The guard itself compares `str(once).lower() == 'true'`, which is correct.
5. Client error mapping is untested for timeout, TLS errors, 403/5xx and a non-JSON body;
   two `ToolError` tests don't assert a suggestion.
6. `audit_third_party_switch` has no MCP-level test, and `routeros verify` has no
   `CliRunner` test for its exit 1.
7. `test_from_env_rejects_a_bad_timeout_without_echoing_values` doesn't assert the value
   is absent; the read-only assertions in collect tests accept any POST; the
   `MAC_NEIGHBOURHOOD` test pins the constant, not a 16/17 boundary.

The council on the RouterOS package itself (`routeros/`, the MCP wrapper) did not finish;
run it again before closing this issue.
