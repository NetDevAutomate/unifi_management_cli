---
title: "`get_device_events` gets HTTP 404 from `stat/event` and HTTP 400 from `list/alarm` on the current controller"
date: 2026-10-28
status: open
severity: low
components: [diagnostics/events, mcp/tools]
found_by: live use, USW Flex XG and Office USW Flex 2.5G 8
---

# `get_device_events` gets HTTP 404 from `stat/event` and HTTP 400 from `list/alarm`

## Problem

Every `get_device_events` call on 2026-10-28 reported two failed sources:

- `POST /proxy/network/api/s/default/stat/event` returned HTTP 404 `api.err.NotFound`
- `GET /proxy/network/api/s/default/list/alarm` returned HTTP 400 `api.err.InvalidObject`

The v2 system-log classes worked and supplied all matched records, so the tool
still returned useful output. It reports the failures per source honestly.

## Impact

Classic events and alarms are missing from the result. No effect on clones or CI.
The tool's `sources` status already shows the gap, so nothing is hidden.

## Recommended fix

Check, read-only, whether the controller's Network application version has
retired `stat/event` and `list/alarm` in favour of the v2 system log. If so,
skip them on that version (reported as `retired`, not `error`) instead of
calling them on every request. `get_recent_events` uses the same sources and
needs the same change.
