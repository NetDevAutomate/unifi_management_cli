---
title: "`get_device_events` gets HTTP 404 from `stat/event` and HTTP 400 from `list/alarm` on the current controller"
date: 2026-10-28
status: resolved
severity: low
components: [diagnostics/events, mcp/tools]
found_by: live use, two USW switches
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

## Resolution (2026-10-28)

Checked read-only on Network 11.0.97: `stat/event` answers 404 to GET and POST, `stat/alarm`
404, and `list/alarm` and `rest/alarm` 400 `api.err.InvalidObject`. The v2 system log
(`device-alert` and the other classes) carries device offline and other alarm records now.

`port_history` reads both legacy sources through `_fetch_legacy`. A 404, or a 400 whose body
says `api.err.InvalidObject`, is classified `unavailable` (the existing status for "not on
this version") and is no longer added to `errors`. The source still reports its
`http_status` and `error`, so the gap stays visible. Any other failure is still `error` and
recorded. Older controllers that serve the endpoints are unchanged, so no version check
was needed. `get_recent_events` shares the readers and gets the same behaviour.

Tests: `tests/test_port_history.py::test_legacy_sources_a_current_controller_retired_are_unavailable_not_errors`
and `::test_a_legacy_source_that_fails_another_way_is_still_an_error`.
Live check: `get_device_events` for `02:00:00:00:00:02` returns `errors: []`, both legacy
sources `unavailable`, all four system-log classes `ok`.
