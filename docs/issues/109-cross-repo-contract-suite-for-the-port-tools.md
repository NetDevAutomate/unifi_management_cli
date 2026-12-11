---
title: "A contract suite for the ports tools over real MCP stdio with a recorded controller"
date: 2026-11-15
status: resolved
resolved_by: 86c4bf8 (the suite); b069d7e (Q1.4, atomic claim) and e90ade2 (Q1.7, lost PUT response) landed on the same path
severity: medium
components: [ports, mcp/tools/ports, tests]
found_by: 2026-11-15 test-and-docs review council (trunk-port repo, docs/council/2026-11-15-test-and-docs-review/), filed by the arbitration
---

# A contract suite for the ports tools over real MCP stdio with a recorded controller

## Problem

Two bugs reached a live controller with every unit test green and the ports package at 96%
coverage:

1. `plan_port_change(native_network='1')` returned `NETWORK_NOT_FOUND`: five
   `remote-user-vpn` networks have no VLAN and read as VLAN 1 beside the untagged default, so
   the single-match rule failed. The fixtures had three networks, all `corporate`. Fixed in
   `7033ccc`.
2. In the consumer (`trunk-port`), the `UnifiToolError` the server raised arrived wrapped in an
   anyio `ExceptionGroup`, because the real `mcp` stdio client was never under test. Fixed in
   trunk `c07db97`.

The first is fake fidelity: the fixtures modelled what the author believed, not the controller's
data distribution. The second is a seam with no coverage: nothing drove the production MCP
transport. A coverage floor cannot see either.

## Decision (council, 2026-11-15)

Build one mechanism, in this repo's test tree, that the consumer can run as a subprocess:

| File | Holds or asserts |
|---|---|
| `scripts/capture_controller_fixtures.py` | Live, read-only, run by the operator. GETs `rest/networkconf`, `rest/portconf`, `stat/device`, `stat/sta`; scrubs MACs to `02:…`, names to generic, addresses to RFC 5737; writes `tests/contract/fixtures/controller/*.json`. |
| `tests/contract/fixtures/controller/*.json` | The scrubbed recordings. They keep the real distribution: the VPN and WAN networks without a VLAN, sparse `port_overrides`, `cfgversion`. |
| `tests/contract/test_fixtures_are_scrubbed.py` | Fails on any MAC outside `02:`, any non-allowlisted name, any non-documentation address (closes the class of issue 108 for good). |
| `tests/contract/controller_stub.py` | A localhost HTTPS stub serving the recordings; records POST/PUT bodies, applies PUTs, can mutate another port (staleness) or fail after a POST (orphan profile). Built on `tests/fake_controller.py`. |
| `tests/contract/test_port_tools_over_stdio.py` | Starts `unifi-mcp` as a real subprocess pointed at the stub (needs a controller URL override and `UNIFI_VERIFY_SSL=false`), speaks MCP with the real `mcp` client: `find_mac`, `inspect_switch_port`, `list_port_profiles`, `plan_port_change(native_network='1')`, and `apply_port_plan` with an elicitation callback that accepts, declines, or declares no capability. Asserts exactly one PUT on accept, zero writes otherwise, `PLAN_STALE` after a mutation, and that errors arrive as tool-result envelopes. |
| `tests/contract/MANIFEST.sha256` | Pins the fixtures; the consumer pins this repo's git ref. |

The consumer side (trunk `docs/issues/001`) runs the same subprocess from `server_command` with
`--from <pinned ref>` and asserts its `UnifiToolError` codes and exit-code mapping.

What this would not catch: real PUT acceptance and provisioning lag (a slow re-read is a false
`VERIFY_FAILED`), link flaps, `networksetup`/`nmcli` behaviour, controller drift after the
capture date, and how real agent hosts render or auto-answer elicitation. Those stay on the
human-run release checklist.

## Also decided here, so it is not re-litigated

`plan.held` is read at plan time and shown in the elicitation; apply does not re-read
`UNIFI_HELD_PORTS`. Re-reading would make a plan's authority depend on a config file edit
between the two steps. A port held after planning is protected by the operator reading the
elicitation, not by the gate.

## Cost

About a day: the stub, the capture script, the subprocess test, and a controller URL override
if the server does not already accept one. 10-30 s per run for the `uvx` build. A manual,
reviewed re-capture after a controller upgrade; never a CI job.

## Resolution (2026-11-16)

Built as decided, in `tests/contract/` (commit `86c4bf8`), with two departures from the table:

- The stub speaks **HTTPS on localhost** with a self-signed certificate generated per stub
  (`cryptography` is already a dependency through `asyncssh`), because both controller clients
  hard-code `https://` and the sync one chooses the scheme by port (filed as issue 110). No
  production code changed for the URL.
- The server did need one production change to run against a scratch directory:
  `UNIFI_PORT_PLAN_DIR` and `UNIFI_PORT_WRITE_AUDIT`, read when a `PortPlanStore` or an apply is
  built so a value from the config file applies. Both are plain settings the MCP loader passes
  through.

What runs: 23 stdio tests (each a fresh `unifi-mcp` subprocess, direct surface, real `mcp`
`ClientSession`), 5 scrub tests, 4 manifest tests, 5 tests of the capture script's scrub; about
18 s in total, offline, in the default `pytest` run, marker `contract`. The consumer side
(trunk `docs/issues/001`) can run the same subprocess from `server_command` pinned to a ref at or
after `86c4bf8`.

The recordings are synthetic, built to the live distribution described above (the five
`remote-user-vpn` networks and two WANs without a VLAN, sparse overrides, the uplink on port 5),
not a capture: the capture script was written and its scrub unit-tested, but it is a human-run
step and was not run.

Two more council items landed on the same path and are covered by the suite's shape:
`b069d7e` (Q1.4) claims a plan atomically before asking, so two applies ask once and write once;
and `e90ade2` (Q1.7) re-reads the device once when the PUT's response is lost and counts the write
as applied only if the device matches the plan.
