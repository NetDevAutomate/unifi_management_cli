---
title: "`inspect_switch_port` reports no ports on a live switch when `get_device_details` returns a stub"
date: 2026-10-28
status: resolved
resolved_by: 6f8a1eb
severity: medium
components: [port_inspect, mcp/tools]
found_by: live use, a USW Flex 2.5G switch, port 7
---

# `inspect_switch_port` reports no ports on a live switch when `get_device_details` returns a stub

## Problem

`inspect_switch_port(switch="Switch A", port=7)` returned
`INVALID_PORT: Port 7 not found ... (valid ports: [])`. In the same minute,
`get_switch_ports` on that switch returned all 10 ports, port 7 included, and
`summarise_freshness` showed the switch informing (data age 7 s).

## Cause

`port_inspect.inspect_port` (src/unifi_mapper/port_inspect.py:1272) reads
`client.get_device_details(site, device_id).get('port_table', [])` and has no fallback.
`get_device_details` returns a stub without `port_table` on failure. The diagnostic
tools go through `diagnostic_reads.load_device`, which falls back to the device-list
record when the per-device read has no `port_table` list, so they keep working.

## Impact

The MCP's deep port inspection fails on a healthy switch with an error that
blames the port number. It does not affect fresh clones, CI or other tools.

## Recommended fix

Call `diagnostic_reads.load_device(client, site, switch)` in `inspect_port`
instead of `get_device_details` directly. Add a test where `get_device_details`
returns `{}` and the device-list record carries the port table. Also find out
why the per-device read returned a stub for this switch (USWED36, firmware 2.1.8.971).

## Resolution (2026-10-28)

Fixed in 6f8a1eb. `load_device` moved from `diagnostic_reads` into `port_inspect` (which
`diagnostic_reads` re-exports), and `inspect_port` now calls it instead of
`get_device_details`, so the deep inspection uses the same fallback as the diagnostic
tools. The stub has a simpler cause than a failed read: `get_device_details` asks
`stat/device/<_id>` first, which the current controller answers with an empty list, then
`rest/device/<_id>`, which answers with the device's configuration record (no
`port_table`, LLDP table or counters). `load_device` keeps the device-list record from
`stat/device`, which always carries the live port table, whenever the per-device read
lacks one. `tests/test_port_inspect.py` covers a client whose per-device read returns
only the configuration record.

Why the per-device read returned a stub: on Network 11.0.97 `stat/device/{_id}` answers
HTTP 400 for every device, because `_id` is now a UUID and `_validate_device_id` strips its
dashes. `stat/device/{mac}` answers 200 with the full record. That affects every
`get_device_details` caller, so it is filed separately as issue 106.

Regression test: `tests/test_port_inspect.py::test_inspect_port_falls_back_to_the_device_list_record`.
Live check: `inspect_switch_port("<switch>", 7)` now returns the port
(up, 1000 Mbps, Home LAN, client `02:00:00:00:00:01`).
