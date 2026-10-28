---
title: "`inspect_switch_port` reports no ports on a live switch when `get_device_details` returns a stub"
date: 2026-10-28
status: open
severity: medium
components: [port_inspect, mcp/tools]
found_by: live use, Office USW Flex 2.5G 8 port 7
---

# `inspect_switch_port` reports no ports on a live switch when `get_device_details` returns a stub

## Problem

`inspect_switch_port(switch="Office USW Flex 2.5G 8", port=7)` returned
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
