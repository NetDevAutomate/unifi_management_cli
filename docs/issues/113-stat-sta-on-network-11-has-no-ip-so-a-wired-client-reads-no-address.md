---
title: "On Network 11 `stat/sta` has no `ip` for a connected wired client, so `inspect_switch_port` reports no address"
date: 2026-10-28
status: open
severity: medium
components: [port_inspect, diagnostics]
found_by: issue 102 live check
---

# On Network 11 `stat/sta` has no `ip` for a connected wired client

## Problem

After the 102 fix, `inspect_switch_port("<switch>", 7)` reported
`addressing.verdict: no_address`, "client present but has NO IP address". The client
(`02:00:00:00:00:01`) holds 192.0.2.10. `get_switch_ports` also shows `ip: null` for
every client.

Read-only check of that client on Network 11.0.97: `stat/sta`, `rest/user` and
`list/user` all carry `last_ip: 192.0.2.10`, `fixed_ip` and `use_fixedip: true`,
and none carries `ip`.

## Impact

The addressing verdict is wrong for wired clients on this controller, and port views show
no client IPs. No effect on clones or CI.

## Recommended fix

Read the client IP as `ip`, then `last_ip`, then `fixed_ip` when `use_fixedip` is true,
and report which field supplied it. Check the v2 `clients/active` record too, which may
still carry `ip`. Add a fixture of a Network 11 `stat/sta` row.
