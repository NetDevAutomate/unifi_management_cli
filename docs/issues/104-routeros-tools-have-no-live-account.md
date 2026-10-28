---
title: "The RouterOS tools have not been run against a live switch"
date: 2026-10-28
status: open
severity: low
components: [routeros, mcp/tools/routeros, typer_cli]
found_by: 0.4.0 live check before merging the RouterOS reader
---

# The RouterOS tools have not been run against a live switch

## Problem

`routeros overview`, `routeros verify` and the MCP tools `get_routeros_overview` and
`check_routeros_links` are tested only against the in-process fake device in
`tests/routeros/fake_routeros.py`. No env file on the maintainer's machines holds
`ROUTEROS_URL`, `ROUTEROS_USERNAME` or `ROUTEROS_PASSWORD`, so the 0.4.0 live check
(`scripts/live_check.py`, 2026-10-28) could not reach the switch. It passed for everything
else, including `analyze third-party-switch` and `audit_third_party_switch`, which read only
the UniFi controller and found the switch, its two facing ports and three down ports that
remember it.

## Impact

The fake follows the RouterOS 7 REST documentation and the field names a CRS304 returns, but
nothing has checked them against a real device: a table missing on another build, a field
named differently, or a `monitor` answer shaped differently would only show up live. Each
table is read on its own and a failure is reported in `errors`, so a mismatch shows as a
missing section rather than a crash. No effect on clones or CI.

## Recommended fix

1. On the switch, create a user in the `read` group and enable the `www-ssl` service (the
   default self-signed certificate is enough; keep `ROUTEROS_VERIFY_SSL=false` until a
   trusted one is installed).
2. Add `ROUTEROS_URL=https://<switch>`, `ROUTEROS_USERNAME` and `ROUTEROS_PASSWORD` to the
   env file.
3. Run `unifi-mapper routeros overview --json` and `routeros verify` with an expectations
   file for the switch's ports, then add both to the live check's `cli_commands` and the two
   MCP tools to its `mcp_tools`, and compare every section with WinBox.
4. Record the result here and close the issue, or file what differed.
