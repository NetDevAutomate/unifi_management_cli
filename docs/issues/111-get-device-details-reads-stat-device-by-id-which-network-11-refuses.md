---
title: "`get_device_details` reads `stat/device/{_id}`, which Network 11 refuses for every device"
date: 2026-10-28
status: open, decision needed
severity: high
components: [api_client]
found_by: issue 102 investigation
---

# `get_device_details` reads `stat/device/{_id}`, which Network 11 refuses for every device

## Problem

On Network 11.0.97 device `_id`s are UUIDs (`00000000-0000-4000-8000-000000000001`).
`_validate_device_id` (api_client.py:667) strips every non-hex character, so the request
goes to `stat/device/00000000000040008000000000000001`. Checked read-only:

| Request | Status |
|---|---|
| `stat/device/{uuid with dashes}` | 400 |
| `stat/device/{uuid without dashes}` | 400 |
| `rest/device/{either}` | 404 |
| `stat/device/{mac}` | 200, full record with `port_table` |

So `get_device_details` returns a stub for every device on this controller.
Probed on three models (USWED36, USFXG, USL16LP).

## Impact

Every caller gets no device record. Read paths in `diagnostic_reads.load_device` fall back
to the device list, so the MCP diagnostics work. Other callers do not fall back:
`port_mapper.py:306`, `smart_port_mapper.py:177`, `verify_cli.py:299`,
`ground_truth_verification.py`, `enhanced_api_client.py`, and `api_client.py` at lines
1035, 1220, 1422, 1487, 1642, 2107, 2150 and 2178, several of them in port-naming paths that
write to the controller. Does not break clones or CI (tests use a fake route for
`stat/device/{SWITCH_ID}`).

## Why it is a decision, not a fix

Making `get_device_details` work again (read `stat/device/{mac}`, or filter the device
list by `_id`) re-enables write paths that have been bailing out silently on this
controller. That should be checked caller by caller, with a live dry run of port naming,
rather than switched on as a side effect.

## Recommended fix

Resolve the device MAC from the device list and read `stat/device/{mac}`. Accept UUID
`_id`s in `_validate_device_id` (hex and dashes). Then run port naming in dry-run against
the live controller before release.
