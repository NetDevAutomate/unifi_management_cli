# Changelog

All notable changes to this project. The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/).
The current release is 0.4.0; only the latest release is supported.

## [Unreleased]

### Added

- `inventory push-firmware --device NAME|MAC` upgrades one device from an image this host
  serves, for a device that enters upgrade mode and reboots on its old firmware because it
  cannot fetch its image from Ubiquiti's CDN (seen on a USW Flex Mini going from 2.1.0 to
  2.1.6). It reads the image URL and MD5 the controller publishes, downloads and MD5-checks
  the image, serves that one file over HTTP on the interface that routes to the device,
  sends the controller's `upgrade-external` command and waits for the device to report the
  new version. It previews by default; `--apply` pushes after a confirmation `--force`
  skips. Exit 1 says whether the device never fetched the image or fetched it and did not
  upgrade. CLI only: it writes, so it has no MCP tool.
- `diagnose ap-room AP` (alias `diagnose room`) and the MCP tool `audit_ap_room`: one exact
  AP's identity, clients, history, attachment, WLANs and dated WAN evidence, with an optional
  passive follow-up sample and a replacement-model comparison against caller-supplied quote and
  installation prerequisites. `diagnose compare-rooms` and `compare_ap_rooms` compare two
  actual APs through shared baseline and follow-up reads. Read-only; no scan, speedtest or
  probe is started. See `docs/guides/ap-room-audit.md`.
- `radio auto-channel` and the MCP tool `optimize_radio_channels` explain every
  recommendation: a **Why** column (CLI, `--no-explain` hides it; `rationale.summary` plus
  the candidate scores over MCP and in the markdown report) gives the winning channel's
  score and its parts (measured utilization or *unmeasured* when no AP sits on the channel,
  neighbour penalty, radios already placed), the candidates it beat, and which tie rule
  decided. A 2.4 GHz scoring-basis table and the scoring rules follow the plan.
- `radio auto-channel` reads `rest/wlanconf` before a 2.4 GHz apply. A WLAN whose IoT
  Optimization locks the channel (`iot_channel_lock`, the *Lock 2.4 GHz to Channel 6 (All
  APs)* option) makes a dry run warn and `--apply` refuse before the snapshot, naming the
  SSID; previously every PUT failed with the raw `api.err.RadioChannelLockedByIot`. The MCP
  report carries the same list as `iot_channel_locks`, and a write that still hits the lock
  now says what it is.
- `radio auto-channel --apply --unlock-iot` clears that lock itself: one minimal
  `iot_channel_lock: false` patch per locking SSID through the guarded WLAN writer (re-read
  and verified, no other WLAN field may move), then the channel writes in the same run; a
  lock that will not clear stops the run before any radio is written. A dry run with the
  flag only reports what it would clear. The WLAN change is outside the radio snapshot.
- `unifi-mapper migrate home-vlan` (issue 111): moves the clients of the untagged built-in
  default network onto a new tagged network with the same subnet and gateway, in three
  reversible phases. `snapshot` and `preflight` read the site through the read-only transport
  (secrets stripped); `plan`, `show` and `diff` contact nothing; `apply --phase
  prestage|cutover|cleanup` and `rollback --phase ...` are dry runs unless `--apply`, ask once
  per phase (the cutover's answer is the word `cutover`; `--yes` is refused for it), re-read
  every object before and after its write (`STEP_STALE`, `STEP_VERIFY_FAILED`), stop at the
  first failure, resume on a re-run, and record the inform gap between parking the source and
  promoting the target; `verify --phase preflight|post-prestage|post-cutover|post-cleanup`
  exits 1 on any FAIL and gates the next phase. CLI only: every command is in
  `mcp.parity.CLI_ONLY`, and the writes use a fresh client built on explicit credentials.
  Files live under `~/.local/state/unifi_management_cli/migrations/`
  (`UNIFI_MIGRATION_DIR`). Guide: `docs/guides/home-vlan-migration.md`.
- `UniFiClient.delete` (refused by the read-only transport like every write).
- The contract stub serves and writes networks, profiles, SSIDs, settings and users, serves
  `stat/sysinfo` and the v2 firewall policies and zones, and enforces the controller's network
  rules (no overlapping subnet, duplicate name or duplicate VLAN id; DHCP range inside the
  subnet; no VLAN id on the default network; no delete of an object in use). The recordings
  gained SSIDs, settings, fixed-IP users, firewall policies and zones, and a second switch with
  two ports that have no profile and one inline native override.
- A contract suite for the ports tools over real MCP stdio (issue 109): `tests/contract/`
  starts `unifi-mcp` as a subprocess on the direct surface, points it with `UNIFI_CONFIG` at a
  localhost HTTPS stub serving scrubbed controller recordings (`fixtures/controller/`, pinned by
  `MANIFEST.sha256`; `scripts/contract_manifest.py --write` regenerates it) and drives
  `find_mac`, `inspect_switch_port`, `list_port_profiles`, `plan_port_change` and
  `apply_port_plan` with the real `mcp` client, including the elicitation accept, decline and
  absent cases, `PLAN_STALE`, `VERIFY_FAILED`, a PUT that fails after the profile POST, and the
  no-op plan. Every write assertion reads the stub's request log. The recordings keep the
  distribution that broke the first live run (five VPN networks and two WANs without a VLAN,
  sparse `port_overrides`); `test_fixtures_are_scrubbed.py` fails on any non-`02:` MAC, any
  address outside RFC 5737 or loopback, or an operator name. `scripts/
  capture_controller_fixtures.py` records and scrubs a live controller (GETs only, behind the
  read-only guard) and refuses to run without `--i-am-on-the-operator-machine`; only its scrub
  is unit-tested. Marker `contract`; offline; part of the default `pytest` run (~20 s).
- `UNIFI_PORT_PLAN_DIR` and `UNIFI_PORT_WRITE_AUDIT` move the port-plan store and the write
  audit file (`~` expanded; blank means the default). Both are read when a store or an apply is
  built, not at import, so a value from the MCP server's config file applies; the contract suite
  points a real server at a scratch directory with them.
- The claim release on a cancelled confirmation is now proven at every layer (pre-live review
  2026-11-16, B2, server side): `apply_port_plan` with a confirmer that waits on an event and
  a task cancel; the elicitation confirmer with a context whose answer never arrives; and the
  stdio contract suite with a client that disconnects while the elicitation is pending, where
  the `mcp` SDK cancels the in-flight handler as the transport closes. In each the plan is
  `planned` again, the lock is gone, nothing was written or audited, and the CLI command the
  operator falls back to still applies it. (The client-side half, a 120 s read deadline that
  spans the human's answer, is trunk-port's.)
- One controller write over MCP, behind an opt-in and a human confirmation, decided by the
  2026-11-15 write-policy council (issue 019, which records the decision; the brief, seats and
  arbitration are in the `trunk-port` repository at
  `docs/council/2026-11-15-mcp-write-policy/`). New `ports` category with three tools:
  `list_port_profiles` (every `rest/portconf` record summarised, with the name the naming
  standard would give it), `plan_port_change` (reads the switch, computes the whole
  `port_overrides` array after moving one port to a profile, saves a plan under
  `~/.local/state/unifi_management_cli/port-plans/` and returns the diff; `writes_local`), and
  `apply_port_plan(plan_id)`, the plan-bound write. `apply_port_plan` is `mutates: true` and
  `plan_bound: true` (a new manifest key that requires `mutates`); the catalog never builds it
  and `execute_tool` refuses it (`PORT_WRITES_DISABLED` off, `PLAN_BOUND_DIRECT_ONLY` on). With
  `UNIFI_MCP_ALLOW_PORT_WRITES=1` (exactly `1`; any other value stops the server, like
  `UNIFI_MCP_ALLOW_ACTIVE_PROBES`) it is registered as a real tool on both surfaces, and the
  server asks the human through MCP elicitation (switch, port, profile, held flag, the
  whole-array diff, the rollback command) before writing. Gates, in order, each with zero
  writes: `PLAN_NOT_FOUND`, `PLAN_ALREADY_USED`, `HELD_CONFIG_BLOCKED`, `ELICITATION_UNAVAILABLE`,
  `APPLY_DECLINED`, `PLAN_STALE`; then one `PUT` on a fresh client built from explicit
  credentials (never the shared read-only one), a re-read and `VERIFY_FAILED`, a line in
  `~/.local/state/unifi_management_cli/port-writes.jsonl`, and a saved rollback plan.
- `UNIFI_HELD_PORTS` (config file): `<switch>:<port>` pairs no plan may change unless made with
  `allow_held`; the hold is data the gate enforces, not prose.
- CLI twins sharing the plan store: `ports profiles`, `ports plan SWITCH PORT (--profile ID |
  --native NET --tagged NET,NET) [--allow-held]`, `ports apply --plan ID [--yes]` (prints the
  summary and asks; exit 3 when declined or when stdin is not a terminal and `--yes` was not
  given) and `ports plans [list|show ID]`. The CLI is the recovery path when a port change cuts
  the agent's own connection.
- `unifi-mcp --check` reports `port_writes`; the server logs at start whether `apply_port_plan`
  is registered; the server instructions name the exception.

### Fixed

- `radio auto-channel`: the 2.4 GHz plan could differ between two runs seconds apart. With
  every AP on one channel the "busiest first" order was decided by a 1-2 % utilization
  wobble and the greedy pass handed out channels in that order. APs within 8 utilization
  points are now a tie ordered by name, the balance term is a busiest-first rank weight
  instead of a sum of noisy readings, and candidate scores within 4 points are a tie that
  keeps the current channel. The same perturbed readings now give one plan.
- `radio auto-channel --band` and the MCP tool `optimize_radio_channels` compared the band
  case-sensitively, so `2.4GHz` silently produced "0 changes"; any casing is accepted and
  an unknown band is an error.
- MCP `get_device_events` and `get_recent_events`: on a controller that has retired
  `stat/event` (404) and `list/alarm` (400 `api.err.InvalidObject`), such as Network 11, both
  sources report `unavailable` and no longer fill `errors` on every call. Other failures of
  those endpoints are still `error`. (Issue 103.)
- A trunk profile `plan_port_change` creates keeps the link settings of the profile the port
  runs today (pre-live review 2026-11-16, S1). The port's current profile is read through its
  override's `portconf_id`, else the port table's; when it pins a speed (`autoneg: false`)
  the new payload carries the same `speed` and `autoneg`, and its `poe_mode` is copied too;
  otherwise the defaults (autoneg) stand. Previously a port pinned at 2.5 Gbps came back
  autoneg, which reconfigures the PHY, bounces the link, and loses a pin that may exist
  because autoneg with that partner misbehaved. Because the name is deterministic by VLAN
  content, a pinned trunk gets a distinct one: `trunk-<native>-n<vid>-t<vids>-<speed>`
  (`trunk-home-lan-n1-t10-20-255-2500`), so an autoneg and a 2500-pinned variant coexist and a
  rerun still reuses its own; the suffix-free form is unchanged, and `list_port_profiles`'s
  `standard_name` carries the suffix for a pinned profile. The plan's notes (and so the
  elicitation message and the CLI summary) say which networks the new profile carries and
  `keeps 2.5 Gbps pinned` or `autoneg`. The first creator's PoE mode wins for a reused name.
  `trunk-port`'s `naming.py` mirrors this algorithm and needs the same suffix rule.
- The confirmation a human reads before a port write names profiles, not ids (pre-live
  review 2026-11-16, S3). The plan now stores `profile_names` (every `portconf_id` in its
  diff resolved to a name at plan time) and `carries` (the target profile's native network,
  tagged networks by name and VLAN, and `keeps 2.5 Gbps pinned` or `autoneg`), so the
  elicitation message, the CLI's `ports plan`/`ports apply`/`ports plans show` tables and the
  `plan_port_change` result (`changes`, `carries`, `profile_names`) read `port 1: profile
  'Trunk VLAN 1 Home 2.5 Gbps' -> <new: trunk-home-lan-n1-t10-20-255-2500>` and `Carries:
  native Home LAN (1); tagged CCTV (10), IoT (20), Management (255); keeps 2.5 Gbps pinned`
  instead of two 24-hex ids and `__new_profile__`. An id the plan could not resolve is still
  shown, labelled `profile <id>`. A rollback plan inherits the names and is titled with the
  profile it restores. `NEW_PROFILE_PLACEHOLDER` now lives in `ports.plan` (re-exported from
  `ports.profiles`).
- No failure leaves a port plan locked in `applying` (pre-live review 2026-11-16, S7). A
  profile `POST rest/portconf` answered without an `_id` raised `VERIFY_FAILED`, which the
  apply treated as "already recorded" and re-raised without marking the plan or writing an
  audit line: the plan stayed `applying` with its lock, an orphan profile may have existed, and
  nothing said so. It is now `PROFILE_CREATE_UNVERIFIED` (the message names the profile; the
  port is never assigned a profile the apply cannot name), and every exception path out of the
  apply after the human says yes, a controller error, a failing write-client factory, a bug, a
  cancelled task or an interrupt (`BaseException`), marks the plan `failed` with an audit line
  and removes the lock; a gate that settled the plan itself (`PLAN_STALE`, `VERIFY_FAILED`) is
  not re-marked. An exception the confirmer raises still releases the plan (`planned`).
  `PortPlanStore.mark` removes the lock even when writing the final status fails. A
  parametrised test drives thirteen failure knobs of the test site (POST 500, no id, empty,
  timeout; PUT 400, no change, timeout, interrupt; a re-read that times out or fails after the
  PUT landed; a stale device; a confirmer that raises; a client factory that raises) and
  asserts no `.applying` file remains and the status is terminal or `planned` after each.
- Both controller clients build their base URL from one `Credentials.scheme` (issue 110):
  `from_env` keeps the `UNIFI_URL` scheme (`https` for a bare `UNIFI_HOST`), and the default
  port follows it (`http://x` is `http://x:80`). The sync port-diagnostics client's own rule
  (http when the port is 80) is gone, so `UNIFI_URL=http://...` reaches a plain-HTTP controller
  from every tool, and a bare host on port 80 is HTTPS for all of them. Keychain and 1Password
  credentials exported to the environment now include `UNIFI_URL`, so the scheme survives.
- `apply_port_plan` treats a lost PUT response as "may have landed", not as a failure: when
  the request left and no answer came back (`CONTROLLER_UNREACHABLE` from the client, or any
  exception that is not a `ToolError`) the device is re-read once; if its overrides match the
  plan the write landed, the plan is `applied` and the result and audit line carry
  `put_response_lost: true`; otherwise the plan is `failed` and recorded as before. An HTTP
  error is a definite answer and is not re-read. The write audit's `requests` now records the
  PUT when it is sent rather than when it is answered, so a refused or lost PUT shows there
  too. Council 2026-11-15, Q1.7.
- `apply_port_plan` claims the plan atomically before asking the human (`PlanStatus.APPLYING`
  and an `<id>.applying` lock created with `O_CREAT | O_EXCL`), so two concurrent applies of
  one plan, from two agent sessions or an agent and the CLI, ask once and write once; the
  second is refused with `PLAN_ALREADY_USED` and the lock path in the suggestion. A refusal at
  the held or confirmation gate releases the claim (`planned` again, lock removed) so the CLI
  command the refusal names still works; from the stale check on the final status stands and
  the lock is removed with it. Council 2026-11-15, Q1.4.
- `apply_port_plan` saves the rollback plan after the gates pass and before the PUT, with a
  created profile's real id pinned in place of the placeholder, so a write that lands but
  fails to verify (or whose response is lost) still has an undo, and the rollback of a
  profile-creating plan applies. Previously the rollback was written only after a verified
  success and would have carried `__new_profile__`. An error after requests were sent now
  records `created_profile_id` (an orphan if the PUT failed) and `rollback_plan_id` in the
  write audit. A plan whose diff is empty is consumed without asking or writing (`applied:
  false, noop: true`): a whole-array PUT provisions the switch even when nothing changes.
  `resolve_network` matches a VLAN id only among switched networks
  (`corporate`, `vlan-only`, `guest`): live, five VPN-server networks read as VLAN 1 and
  made `'1'` ambiguous. Found by the 2026-11-15 test-and-docs review council
  (`trunk-port` repo, `docs/council/2026-11-15-test-and-docs-review/`).

### Changed

- For maintainers: a privacy gate at commit and at push (`scripts/privacy_gate.py`, hooks
  `privacy-gate` and `privacy-gate-push`). It refuses an added line that holds a device or
  client name, or under `tests/` and `scripts/` a MAC address, serial, ID or address, found in
  the local captures (`reports/*.json`). The tree tests check only the tree as it is now and
  skip in a git worktree, which has no `reports/`; the push hook reads every commit in the
  pushed range and each commit message, so a name that a later commit replaced is still
  found. A worktree reads the main checkout's captures. Without captures the gate warns and
  passes unless `git config unifi.requireCaptures true` is set.
- The pre-commit hook revisions are pinned to commit hashes, ruff moves from 0.14.8 to
  0.17.7 (two lambdas reformatted), and `mixed-line-ending` and `ruff-check` are added. A
  `.gitleaks.toml` exempts only the `hashed_secret` lines of `.secrets.baseline` from
  gitleaks' `generic-api-key` rule. `.gitignore` covers more agent and editor directories
  and key-file patterns.
- The MCP control boundary now reads "no write over MCP, with one plan-bound exception";
  `search_tools`, `get_tool_info` and the guide's index show `apply_port_plan` as mutating.
  Registered tools: 104 in 9 categories (89 on the direct surface, 90 with port writes on).

## [0.4.0] - 2026-10-15

### Breaking

- `analyze foreign-bridges --json`, the MCP tool `detect_foreign_bridges` and the
  foreign-bridges check in `diagnose all`: a bridge's `attached_to` now lists only live
  ports, an up port that names the bridge over LLDP or as its last connection. A down port
  that still remembers the bridge as its last connection moves to the new `remembered_on`
  list and no longer counts as an attachment. A consumer mesh unit that moved rooms and left
  its MAC on down ports used to look attached to several ports (the loop finding); it now
  reports the one live port and names the others as history, so `diagnose all` can pass where
  it failed before. An up port whose LLDP neighbour is the bridge now counts even when its
  last connection names another MAC.

- `diagnose firewall --json` and the MCP tool `firewall_check`: `vlan_matrix.connectivity_matrix`
  was a map of source network name to `{destination name: verdict}`; it is now a list of
  `{source, destination, verdict}` records, one per ordered pair of networks. A network whose
  name looks like a secret (for example `IoT-PSK`) no longer loses its row and cells from the
  CLI JSON or reads `***redacted***` over MCP. (Issue 091.)
- The MCP tool `get_firmware_drift` and `inventory firmware-skew --json`: `upgradable` was a map
  of device name to offered firmware; it is now a list of `{device, offered}` records. A device
  named like a secret (for example `Guest-Token-AP`) no longer reads `***redacted***` over MCP;
  the CLI path lost nothing before but prints the same model, so its shape changes too.
  (Issue 091.)
- Python callers of `unifi_mapper.network` only (no `--json` or MCP output serialises these
  models): `DeviceStatistics.last_seen` is now `last_heartbeat_at`; `cpu_memory` is replaced by
  `cpu_utilization_pct` and `memory_utilization_pct`; the input aliases follow the endpoint
  (`uptimeSec`, `loadAverage1Min`/`5Min`/`15Min`). `DeviceFeature` members are now `SWITCHING`,
  `ACCESS_POINT` and `GATEWAY` with the Integration API's values (`switching`, `accessPoint`,
  `gateway`); `SWITCH` and `ROUTER` remain as aliases; `PROTECT` and `TALK` are removed (the
  reference has no such features). (Issues 081, 082.)
- MCP: the per-call deadline (`UNIFI_MCP_TOOL_TIMEOUT`, 270 s by default) is now measured from
  the call, before a concurrency slot is taken, so a call queued behind busy slots can return
  `[TIMEOUT]` with its handler never run. Synchronous tools run in a worker thread from the
  runner's own pool (sized to `UNIFI_MCP_MAX_CONCURRENCY`), so they no longer block other
  calls, and one that overruns the deadline returns `[TIMEOUT]` at the deadline instead of a
  late success. The abandoned handler is not interrupted: it runs on in its thread, through
  any further controller requests it makes, until it returns, and its result is dropped; it
  keeps its worker-budget permit until then, so repeated timeouts can hold slots. At shutdown
  the server waits up to 3 s for such workers and otherwise leaves the controller session open
  rather than closing it under them. The MCP call log gains `slot_wait_ms`. (Issue 090.)
- `diagnose firewall` and the MCP tool `firewall_check` no longer report an `allow` or `deny`
  verdict. The verdict and every `connectivity_matrix` cell are `not assessed`, and a new
  `basis` field says what was checked: the enabled rules whose protocol and destination port
  match, in evaluation order. The previous verdicts were placeholder heuristics (every rule
  matched any pair after a protocol/port check; one rule named "block" made every cell `deny`;
  the default policy was never read), so a `deny` or `allow` from an earlier release was not
  evidence of anything. The Mermaid firewall matrix draws the networks and no verdict edge.
  On a controller running the zone-based firewall (Network 9 and later) the classic rule
  endpoint this reads is empty, so `basis` lists nothing there until the tool reads the
  zone-based policies (issue 099, 0.5.0).
  Evaluating each rule's networks against the pair is planned for 0.5.0. (Issue 093.)
- `analyze vlan-coverage`, `diagnose vlans` and `analyze foreign-bridges` can report different
  counts and findings for an unchanged site: a port with no profile and no override now runs
  the VLAN settings its own port-table row reports (a `forward: all` row is a trunk carrying
  every VLAN), where it was treated as carrying nothing; a port under a profile is unchanged.
  On the maintainer's site `diagnose vlans` names 64 trunks where it named 43, and
  `vlan-coverage` audits 47 ports where it audited 39 and clears three findings on
  profile-less uplinks. The `vlan-traffic coverage` raw-tier gap cutoff also moved from a
  fixed 360 s to the measured bound `report` uses (600 s at a 60 s cadence), so an existing
  store can report fewer raw gaps. (Issues 089, 097.)
- Python callers of `unifi_mapper.network`: `DeviceStatistics.interfaces` is now a
  `DeviceStatisticsInterfaces` object (`radios`), not a `list[InterfaceStatistics]`; the
  endpoint sends an object. (Issue 081.)
- Python callers of `unifi_mapper.network.acl`: `create_block_rule` refuses `source_macs` with a
  `ValueError` (MAC addresses belong to a `MAC` rule, which these helpers do not build), and both
  create helpers now send each side's filter in the API's shape, a `type` of
  `IP_ADDRESSES_OR_SUBNETS` or `PORTS` with only the lists that were given; the untyped,
  empty-list filters they sent before were refused by the API. (Issue 094.)

### Added

- `routeros overview`, `routeros verify FILE` and the MCP tools `get_routeros_overview` and
  `check_routeros_links`: a read-only view of a MikroTik RouterOS 7.1+ switch inside the
  UniFi L2 domain, over its REST API with `GET` and one-shot `monitor` only. Per port: link,
  negotiated rate, configured auto-negotiation and speed, link-downs, bridge, pvid, tagged
  and untagged VLANs, RSTP role, learned hosts and LLDP neighbour. `routeros verify` checks
  the ports against a JSON or YAML list of expectations and exits 1 on any failure. A new
  `routeros` credential family: `ROUTEROS_URL`, `ROUTEROS_USERNAME` and `ROUTEROS_PASSWORD`
  (use a RouterOS `read`-group user), optional `ROUTEROS_VERIFY_SSL` (default false, since
  RouterOS ships a self-signed certificate) and `ROUTEROS_TIMEOUT` (10 s). An `http://` URL
  sends the password in clear text on every request, so it is refused (`CONFIG_INVALID` over
  MCP, before any request) unless `ROUTEROS_ALLOW_HTTP=true`; the overview reports
  `transport_security` (`verified`, `unverified` or `none`), and the CLI prints a warning for
  the last two. The `ROUTEROS_*` values are masked in output like the other families.
- `analyze third-party-switch QUERY` and the MCP tool `audit_third_party_switch`: every UniFi
  port that faces one third-party switch, found by MAC, controller alias, hostname, vendor or
  LLDP system name. Per live port: speed against the media's capability, profile, native and
  tagged networks and the switch's port names from LLDP, with dual-homing, a native-VLAN
  mismatch and a link below its media's speed flagged. The tool catalog is now 99 tools in 8
  categories.

- `unifi-mcp` can run the gateway probes `gateway_ping`, `gateway_traceroute`,
  `gateway_dns_check` and `run_latency_matrix` when started with
  `UNIFI_MCP_ALLOW_ACTIVE_PROBES=1` (exactly that value). Off by default: the four tools are
  hidden from every listing, and `execute_tool` refuses them with `ACTIVE_PROBES_DISABLED`
  without touching SSH or the controller. When on, they are annotated not read-only, open-world
  and not idempotent, run as the SSH user only after the gateway's host key is verified, and are
  bounded by the ordinary per-call deadline. Any other value of the variable (`true`, `yes`,
  `0`, a padded `1`) stops the server with exit 2 rather than falling back, because it gates
  agent-triggered SSH to the gateway. The opt-in is a switch, not an allow-list: once on, the
  agent chooses the probe targets at call time (any host or name the gateway can reach), so turn
  it on only for an agent you would let run `ping` and `traceroute` from the gateway yourself.
  The tools are pinned against a fake gateway; the comparison against the CLI's SSH path on a
  live gateway has not been run yet (no SSH password in the maintainer's environment), so the
  issue stays open until it has. `gateway http`, `gateway flows`, `diagnose bandwidth` and
  `diagnose client-connectivity` stay CLI-only. (Issue 092; tier 2 is a pending decision.)
- For maintainers: `scripts/live_check.py`, a read-only live check of both surfaces before a
  release: the CLI in process behind the read-only guard, the MCP server as a fresh
  `uvx --no-cache --from <checkout>` child with its call log and request audit on and the probes
  forced off, one mutating tool called only to confirm it is refused with no controller request,
  targets from a TOML file under XDG config, results under the XDG state root, every file
  scanned for secret values. (Issue 039.)

### Deprecated

- Python callers of `unifi_mapper.network`: `DeviceStatistics.ports`, `DeviceStatistics.temperature_celsius`,
  the `PortStatistics` model, and on the metrics collector `PortMetrics` and the snapshots'
  `port_metrics`, `temperature_celsius`, `total_throughput_bps`, `active_port_count`,
  `get_top_ports_by_throughput` and `get_error_ports`. The Integration API's `statistics/latest` sends neither per-port counters
  nor a temperature, so for a live device these have always been empty or `None`; they are
  removed in 0.5.0. Per-port counters come from the classic `stat/device` path, which the
  port-diagnostics tools already use. (Issue 095.)

### Changed

- `DeviceFeature` uses the Integration API's feature names, so its members match what live
  devices report. (Issue 082.)
- MCP: the sync port-diagnostics tools (`diagnose_switch_port`, `get_switch_ports`,
  `diff_port_profiles`, `get_client_history`, `get_device_events`, `get_recent_events`,
  `get_port_counter_rates`, `audit_link_speeds`, `audit_port_profile_usage`,
  `inspect_switch_port`) share one read-only-guarded controller session for the server
  process: one login on the first call, one logout at shutdown after a bounded wait for running
  calls, one re-login and one replay on a 401, instead of a login and logout per call. Each
  call's `request_audit` still lists only its own requests. (Issue 021.)

### Fixed

- `ports inspect` and the MCP tool `inspect_switch_port` reported `valid ports: []` on a
  healthy switch. The per-device read asks `stat/device/<_id>`, which the current controller
  answers with an empty list, and then `rest/device/<_id>`, which returns the device's
  configuration record with no port table. The inspection now keeps the device-list record
  whenever the per-device read lacks a port table, as the other port-diagnostics tools
  already did. (Issue 102.)

- MCP: a controller session that expires mid-run is renewed by exactly one login, and no tool
  request can slip past the read-only guard while that login is in flight. The client used to
  swap in its new, still-unauthenticated session before logging in on it, with the guard put
  back only afterwards, so a concurrent tool call in that window ran on an unguarded, unaudited
  session; and a call that started during the renewal logged in again on its own. The new
  session is now handed over only once authenticated, already behind the guard, and a tool's
  own login waits for the renewal instead of adding another.
- Diagrams and the smart port mapper get their LLDP links back on a current controller.
  `get_lldp_info` read each switch's neighbours through a per-device request keyed by a device
  id the client had stripped of its hyphens (a current controller's ids are UUIDs), so the
  controller answered 400 and every switch reported no neighbours; the neighbours now come from
  the site-wide device records that are already fetched. On the maintainer's site that is 40
  LLDP ports found across 12 switches where none were. (Issue 096.)
- A 401 or 403 part-way through a session now logs in again for real before the retry.
  `get_devices`, `get_clients` and `get_device_details` called a login that returned without a
  request while the client believed itself authenticated, so they reported "re-authentication
  successful" and replayed the request on the same expired session. The device-name cache
  `get_lldp_info` uses is rebuilt once it is older than 60 s, so a client that lives for a
  server process sees devices adopted or renamed after its first call. (Found with issue 021.)

- Topology diagrams draw a UXG gateway as the gateway in every format (it was drawn as an
  access point), `discover` and the smart port mapper no longer drop `uxg` devices, and
  `analyze mac-table` reads a UXG's ports; a USW Flex XG is drawn as a switch. (Issue 085.)
- `analyze mac-table` reads the switch and port each wired client is learned on when a switch
  sends no `mac_table`, as current controllers do, and says which source it used; it reported
  nothing on those controllers. (Issue 088.)
- `diagnose vlans`, `analyze vlan-coverage` and `analyze foreign-bridges` use one trunk-port
  rule, so they no longer disagree about a port; `vlan-coverage` audits every trunk
  `diagnose vlans` names and treats a forward-all trunk as carrying every VLAN. `vlan-traffic
  coverage` counts a raw gap by the same measured bound `vlan-traffic report` rates by, so at a
  60 s cadence the raw cutoff moves from 360 s to 600 s and a missed sample or two is no longer
  a gap. (Issue 089.)
- `diagram` prints a yellow `No diagram drawn` warning instead of `Diagram generated` when
  Graphviz is missing and the PNG or SVG file is a placeholder; the exit code stays 0, as issue
  075 decided. (Issue 086.)

- `DeviceStatistics` parses the Integration API `statistics/latest` answer. It raised a
  validation error on every live device (the endpoint sends `interfaces` as an object, the model
  declared a list), so `get_device_statistics` and the metrics collector failed instead of
  reporting uptime, CPU and memory. A figure the device did not send is `None`, not 0.
  (Issue 081.)
- `inventory` commands and the MCP port-diagnostics tools honour `UNIFI_TIMEOUT`,
  `UNIFI_MAX_RETRIES` and `UNIFI_RETRY_DELAY`, like every other command; a value that is not a
  number is reported as `CONFIG_INVALID` over MCP. (Issue 087.)
- `get_dns_policies` records carry `metadata.origin`, so user-defined and derived DNS policies
  can be told apart (new key, additive). (Issue 084.)
- ACL `create_block_rule` and `create_allow_rule` default to rule type `IPV4`; the old default
  `USER` is a `metadata.origin` value the API refuses as a rule type. (Issue 083.)

- `backup verify` (and the `verify_config_backup` tool) now reads a Network 10.x backup
  correctly. Those backups open each collection with a marker document and their documents
  carry no `_type`, so every document was counted under `other` and all four key sections
  (`device`, `networkconf`, `wlanconf`, `setting`) were reported missing, a false warning on
  a good backup. Collections are now named by those markers (older backups still by `_type`),
  the version comes from the backup's `version` member, and the 64 collection names a Network
  10.6.88 backup uses that the verifier did not know are now reported by name (98 of its 102). Four names the output redactor treats as secrets
  (`api_key`, `api_key_privilege`, `ssooauthtoken`, `teleport_token`) are counted under `other`,
  so `--json` totals match the backup. Checked on a real 10.6.88 backup: 2,540 documents in 52
  collections, version `10.6.88`. (Issue 066.)

## [0.3.0] - 2026-10-13

### History rewrite (2026-10-12): clones made before this date must be re-cloned

The whole history from 2025-04-25 on was rewritten to remove three credentials, the
maintainer's own network identifiers (device names, MAC addresses, addresses of four subnets)
and three internal document paths that should never have been committed. Every commit hash
changed; the tree at the tip did not (the code is identical). `main` was force-pushed on
2026-10-12. If you cloned or forked before then:

- do not merge, rebase or pull the old history into the new one; delete the clone and clone
  again (or `git fetch origin && git reset --hard origin/main` in a clone with no local work);
- a fork keeps the old history until it is deleted and re-forked;
- commit hashes cited in older issues, notes or links no longer resolve; the hashes cited in
  this repository's own documents were remapped.

The removed credentials were rotated or belong to decommissioned services. The maintainer has
asked GitHub Support to purge the superseded commits from the server's object store and caches.

### Breaking

- `discover --format` defaults to `UNIFI_DEFAULT_FORMAT` (then `png`) instead of always `png`,
  and `discover` output paths honour `UNIFI_OUTPUT_DIR` and `UNIFI_DIAGRAM_DIR`;
  `UNIFI_MAX_RETRIES` and `UNIFI_RETRY_DELAY` reach every API client the CLIs build. A config
  file that already set these values will see them applied for the first time (issue 042).
- `configure_logging` was removed from `unifi_mapper.core` and `unifi_mapper.core.utils`, and
  `UNIFI_MAPPER_DEBUG` is no longer read; nothing in the project called it. Code outside the
  project that imported it must configure logging itself (loguru or the standard library)
  (issue 045).
- `diagnose vlans` / `diagnose_vlans` audits every switch port (not only the overridden ones),
  reports profile names instead of raw `portconf_id`s, judges a trunk from the resolved profile's
  `forward` and `tagged_vlan_mgmt`, and lists a trunk's tagged VLANs; `analyze mac-table` tells a
  trunk from an access port the same way. Expect more port rows, names in the consistency check
  and real trunk-coverage verdicts; both read `rest/portconf` now (issue 030).
- `vlan-traffic report`: two samples further apart than the gap threshold plus the sampling grace
  are a gap, not a rate, in every pairing, so one fresh sample after a sampler outage no longer
  reports days of traffic as the current rate; `valid_sample_pct` drops for such a sample and the
  raw-tier caveat says so (issue 072).
- Network and Protect MCP tools raise on failure (`CONTROLLER_UNREACHABLE`,
  `AUTHENTICATION_FAILED`, `API_ERROR`, `NO_DATA`, or `TOOL_FAILED`) instead of returning
  `{"error": ...}` inside an `ok: true` result; a client that read the error dict must read
  `isError` and the error code instead (issue 011).
- Every MCP tool call has a 270 s deadline by default (`UNIFI_MCP_TOOL_TIMEOUT`, 5-3600 s,
  `[TIMEOUT]`), chosen so the server's code reaches a client whose own limit is 300 s, as the
  guide's snippets are; set the variable higher for a slower controller. The deadline starts
  once a call has its concurrency slot (waiting for one is not counted), it cannot interrupt a
  synchronous handler (the STP pipeline tools), and a worker thread a call started can keep
  running after `[TIMEOUT]` until it finishes (issue 012).
- `diagnose ap-health --essid <name>` exits 2 after the discovery read when the target's 2.4 GHz
  radio does not carry that SSID (it used to measure the busiest VAP under that name); an AP
  without the tracked SSID shows `no rate (SSID not present)`, the JSON rows gain `retry_note`,
  and the ping note appears only with `--ping-clients` (issue 076).
- `diagnose latency-matrix`: a `ping` the gateway could not run is reported as that target's
  error instead of 100% loss; `LatencyResult.packet_loss` may be `null`, and `LatencyResult.error`
  and `LatencyMatrixReport.targets_failed` are new fields (issue 076).
- `diagnose wan --record` and `analyze link-errors --record` wait at most 5 s for the history
  lock, then exit 1 (`diagnose wan --record` exited 0 with a warning before) naming the lock file
  and who may hold it; histories and locks are `0o600` and the default state directory `0o700` on
  every run, a file owned by another user is refused, and a `--history` path's existing directory
  is left alone. A schedule that relied on exit 0 after a failed record should read the exit
  status: a cron or systemd unit that treated exit 0 as success now sees the failure (issue 076).
- MCP call log: after a lock timeout the log skips the lock for 30 s and the next successful
  write starts with a `{"kind": "lock_timeout", "dropped": N}` line; writes use a dedicated
  4-thread pool so a failing log can never slow every call (issue 076).
- `unifi-mapper` (and every CLI sharing its search) resolves the config file in the MCP server's
  order: `UNIFI_CONFIG`; `$XDG_CONFIG_HOME/unifi_management_cli/{prod,default}.env` (absolute
  values only); `~/.config/unifi_management_cli/{prod,default}.env`; the legacy
  `~/.config/unifi_network_mapper/prod.env`. `./.env` is consulted last and only when nothing
  else exists, with a deprecation warning on stderr; it is removed in 0.4.0, so name it with
  `--config ./.env` or `UNIFI_CONFIG=./.env` (issue 048).
- Radio snapshots, the config-drift baseline, the roaming history and the neighbour baseline
  default to `$XDG_STATE_HOME/unifi_mapper/` (`~/.local/state/unifi_mapper/`) instead of
  `./reports/`. Files already under `./reports/` are not moved or read: pass the old path once
  with `--snapshot`, `--baseline` or `--history`, or move the file (issue 010).
- The gateway SSH commands verify the gateway's host key against `~/.ssh/known_hosts` and
  refuse, before the password is sent, a key that is missing or has changed; the error names
  `user@host` and the one `ssh` command that records the key. Anyone, and any scheduled job,
  that never ran `ssh <user>@<gateway>` from the same account fails with
  `CONTROLLER_UNREACHABLE` until the key is recorded. `UNIFI_SSH_KNOWN_HOSTS` unset, empty or
  `default` verifies; `off` disables the check with a warning on every run; any other value is
  rejected with `CONFIG_INVALID` (issue 038).
- `security_audit` / `diagnose security` reports only what the controller can show: pending
  adoption, guest-network overstay and the issue-079 rogue classes. The vendor blacklist, the
  `unknown_devices` count and the randomised-MAC risk are gone (a randomised MAC is noted as
  information), MAC-similarity anomalies are computed among clients only, and the report
  carries a `limitations` block saying its findings are controller-derived signals, not proof of
  authorisation or of absence of compromise; a check that could not run says "not assessed"
  (issue 080).
- `unifi-network-toolkit discover` and `python -m unifi_mapper.cli` preview by default and write
  port names only with `--apply`, like `unifi-mapper discover`; `--dry-run` is still accepted and
  means the default; both flags together exit 2. A script that relied on the old write-by-default
  must add `--apply` (issue 015).
- `inventory update-firmware` previews by default and triggers the upgrades only with `--apply`,
  after the confirmation that `--force` skips, like every other writer. `--dry-run` is still
  accepted and means the default; both flags together exit 2; `--force` on its own previews and
  says so. A script that upgraded with `--force` must now pass `--apply --force` (issue 077).
- `get_acl_rules` output carries `metadata.origin` and `portFilter`; the always-empty top-level
  `origin` and `portsFilter` are gone (`ACLRule.origin` is a read-only property,
  `ACLTrafficFilter.ports_filter` is `port_filter`). `DNSRecordType` members are `A_RECORD` to
  `SRV_RECORD` plus `FORWARD_DOMAIN`, the values the API sends (issue 036).
- `DeviceInfo.is_switch` / `is_router` / `is_access_point` test the reference's `switching`,
  `gateway` and `accessPoint` feature names instead of `SWITCH`/`ROUTER`/`ACCESS_POINT`; code that
  compared `features` to the upper-case names should use `feature_names` (issue 036).
- Without Graphviz's `dot`, `discover` and `diagram` write a placeholder PNG/SVG with a warning
  naming the install command and still write the report, exiting 0; the leftover DOT source is
  removed. A script that relied on exit 1 to detect a missing Graphviz should check the warning or
  install Graphviz (issue 075).
- The `analyze`, `stp`, `radio`, `ports` and `diagnose` read commands that moved onto the shared
  read-only runner print a controller failure as `❌ Error: ...` on stderr (was stdout, same
  text) and exit 1; a script that grepped stdout for it should read stderr (issue 064).
- Library callers of the Network Integration API models: `DeviceInfo.features` may be a list or
  an object, so test `is_switch` / `is_router` / `is_access_point` (or `feature_names`) rather
  than comparing with `SWITCH`/`ROUTER`/`ACCESS_POINT`; `DNSRecordType` members are `A_RECORD`
  to `SRV_RECORD` and `FORWARD_DOMAIN` (issue 036).

### Changed (behaviour)

- `scripts/unifi-cron.sh` installs six read-only tasks; the port-naming job, which writes port
  names every 30 minutes, is scheduled or run only with `--with-port-naming`. Its launchd plists
  are now valid XML, so macOS schedules load (issue 025). A host that wants the scheduled write
  re-runs `install --with-port-naming`.
- Config files follow the dotenv comment grammar: a ` #` after an unquoted value starts a
  comment; a quoted value keeps everything inside the quotes and drops what follows them. A
  value that held a bare `#` without a preceding space is unchanged.
- `unifi-mapper inventory …` honours the root `--config` and `UNIFI_CONFIG` (issue 043).
- `unifi-mapper capabilities` and `python -m unifi_mapper.analyze_network_capabilities` read the
  config the CLI would (`--config`, `UNIFI_CONFIG`, then the search) and run behind the read-only
  guard; both used to read a fixed `~/.config/unifi_management_cli/prod.env` whatever was given.
- `diagnose all` names the MCP tool behind each check and exits 2 on a failed check as before;
  its fifteen checks are the shared `diagnostics/run_all.py` table.
- `unifi-network-toolkit` and `python -m unifi_mapper.cli` honour `UNIFI_CONFIG` and the same XDG
  search as `unifi-mapper`; the toolkit's `--config` default was a hard-coded `prod.env` path.
- `radio optimize` no longer moves one hard-coded AP name off channel 36. Channel moves are a
  site setting: `UNIFI_RADIO_CHANNEL_MOVES=NAME=FROM>TO,…`; unset means no moves (issue 046).
- The Protect monitor follows every camera unless `PROTECT_CAMERA_HOSTS` (or `--camera-host`)
  names the host prefixes to keep; it used to follow one hard-coded subnet. Third-party cameras
  are followed either way (issue 046).
- The topology report and HTML diagram group devices by generic room words only; a site adds its
  own words with `UNIFI_LOCATION_KEYWORDS`. Example addresses and names in help text, descriptions
  and docstrings are documentation values (issue 046).
- The read-only guard refuses a raw request path that starts with `//` (issue 029).
- The coverage floor is 60 (measured 64%), so the pre-push hook can pass (issue 065).
- `UniFiNetworkClient` tries the documented Integration API base
  `/proxy/network/integration` first and falls back to the plural on a 404, as the port
  diagnostics do; this costs one `GET /v1/info` per connection, and
  `NetworkConfig.api_base_url` is the documented base (issue 003).
- The MQTT bridge's `ImportError` hint reads `uv sync --extra mqtt` (was `uv add aiomqtt`)
  (issue 074).
- `inspect_switch_port` uses the same guarded `_readonly_sync_client()` path as the other sync
  port-diagnostics tools; a login that raises is `CONTROLLER_UNREACHABLE` rather than
  `TOOL_FAILED` (issue 021, first step).
- `search_tools` summary results carry `mutates: true` for the three mutating tools, and the
  redacted-failure helper and the 2,000-character error cap live once in `mcp/failure_text.py`
  (issues 022, 067).
- The MCP `snapshot_radio_config` tool returns the absolute path it wrote (`file`) and the exact
  `unifi-mapper radio restore --snapshot <path>` command (`restore_command`, shell-quoted);
  restore still previews by default. The radio, roaming, config-drift and neighbour path options
  default to `None` and name the XDG default in `--help` (issue 010).
- `unifi-mcp --check` and the readiness report carry a `derived` list per family
  (`host: derived from UNIFI_URL`, `site id: resolved at first call`,
  `key: console token (same origin)`) and stay offline; the Network API client refuses
  redirects (issue 037).

### Added

- `--version` on every entry point; `unifi-mapper version` prints the installed version.
- A missing default config lists every path that was searched and the keys a minimal file needs.
- GitHub Actions CI running the pre-push gates; `CONTRIBUTING.md`; `SECURITY.md`.
- A parity gate between the CLI and the MCP server (`tests/test_surface_parity.py`): every
  manifest entry names its `unifi-mapper` command (`cli:`) or says why there is none
  (`cli_gap:`), and every command has a tool or a categorised reason in
  `src/unifi_mapper/mcp/parity.py`; the gate pins how many gaps are "not yet built" (issue 078).
- Nine MCP tools for read-only commands that had none: `get_device_inventory` (`inventory
  list`), `get_firmware_drift` (`inventory firmware-skew`, issue 017), `get_port_naming_capabilities`
  (`capabilities`), `run_all_diagnostics` (`diagnose all`), `detect_config_drift`,
  `compare_link_errors`, `analyze_client_roaming`, `scan_neighbour_aps` and
  `compare_neighbour_baseline` (the compare halves of `analyze config-drift`, `link-errors`,
  `roaming` and `neighbours`; the snapshot writers stay on the CLI, and a baseline path must be
  absolute and end in `.json`). 96 tools, 82 on the direct surface.
- `inventory firmware-skew --json` (the `get_firmware_drift` shape), `capabilities --json` and
  `diagnose all --json`.
- Eighteen `unifi-mapper` commands for the twenty MCP tools that had none, each with `--json`
  equal to the tool's result: `analyze ip-conflicts`, `storms`, `mac-table`, `qos`,
  `capacity`, `lags` and `foreign-bridges`; `diagnose security`, `vlans`, `freshness`
  (`--sample` for the two-read check), `performance`, `connectivity`, `firewall SRC DST`,
  `path SRC DST` (`--analyze` for the path analysis; from controller data, no packet sent) and
  `client-path CLIENT`; `stp path-costs`; `find ip` and `find mac`. Both sides of the parity
  gate now report no gap that is not a recorded decision. 98 commands in all.
- `INTEGRATION_BASES` in `network/config.py` and `UniFiNetworkClient.base_path_used` (issue 003);
  `DeviceInterfaces`, `DevicePortInterface`, `DeviceInfo.feature_names`, `ACLRuleMetadata` and
  `ACLRuleOrigin`, exported from `unifi_mapper.network` (issue 036).
- `discover --format dot` writes the Graphviz source and `--format mermaid` writes a Mermaid
  `graph TB` of the topology; both were one-line placeholders (issue 044).
- Optional extra `mqtt` (`aiomqtt>=2,<3`) for the Home Assistant MQTT bridge:
  `uv sync --extra mqtt` (issue 074).
- `vlan_traffic_store.dirty_buckets` (created on the next writable open of an existing store)
  and `max_measured_interval`; `monitor_lags_from_data`, `diagnose_vlans_from_data`,
  `is_trunk_profile` and `gateway_probe.ping_over` as pure, shared seams
  (issues 061, 071, 072, 030, 073).
- `tests/mcp/test_docstring_tool_names.py`: a new phantom tool name in any docstring or string
  constant fails the suite (issue 028).
- Docs guards: backticked CamelCase names and Mermaid classDiagram classes must exist under
  `src/` or in `KNOWN_EXTERNAL_TYPES` (issue 052); a free-text tool count must be the registry
  total unless its sentence names a category, surface or kind (issue 053); an environment
  variable counts as read only at a real read, never in a message (issue 055); the MCP-name
  check knows only bindings a doc may describe, not locals or keyword arguments (issue 056).
  Privacy guard: public IPv4 addresses from address fields and link-local IPv6 addresses in the
  local captures are identifiers tests and scripts must not hold (issue 054).

### Fixed

- `security_audit` (and the new `diagnose security`) read the rogue-AP list from
  `rest/rogueap`, which UniFi Network answers with `400 api.err.InvalidObject`, so every call
  failed with `API_ERROR`. It reads the passive `stat/rogueap` list now, and tells a rogue
  from a neighbour: a rogue broadcasts one of this site's SSIDs from hardware that is not ours
  (critical), is flagged by the controller as seen on the wired network (high), or is UniFi
  hardware not adopted here heard at -60 dBm or louder (medium); every other neighbour is
  counted in `neighbour_aps`, the three loudest listed for context, none a risk or an action
  (issue 079). On a home site this took the report from 619 critical "rogues" and 195 MAC
  anomalies to none and 11.
- `UniFiNetworkClient.get_device_statistics` reads `/statistics/latest` and `execute_port_action`
  posts under `/interfaces/ports/{portIdx}/actions`, the reference's paths; the old statistics
  path answered 404 on Network 10.6 (issue 035).
- `DeviceInfo` validates what Network 10.6 sends: `state` accepts `ONLINE`, `OFFLINE`,
  `PENDING_ADOPTION` and `UPDATING` and keeps an unknown state as sent; `features` and
  `interfaces` take the list and the object shape, so `list_devices` and `get_device` no longer
  fail. `ACLTrafficFilter` reads `portFilter` and `ACLRule` reads `metadata.origin`, so ACL port
  filters and the user/system split are no longer silently empty; `DNSPolicyManager` counts the
  `*_RECORD` types instead of filing every policy under `other_records` (issue 036).
- `unifi-mapper install-completions` installs what its help offers: `all` installs bash and zsh,
  `fish` is refused with a pointer to `--install-completion`, and a failed installation exits 1
  instead of 0 (issue 047).
- `monitor_lags` / `analyze lags` find LAGs on current switch firmware (`link_aggregation_groups`,
  the master port's `op_mode: 'aggregate'` override and `lacp_state`), still read legacy
  `port_aggregates`, surface `partner_system_id`, and never read a masked subordinate's cosmetic
  `up: false` as a failed member; `find_lag_candidates` no longer proposes a LAG over one that
  exists (issue 061).
- `vlan-traffic sample`: a second network without a VLAN ID is listed under unresolved instead
  of overwriting the first one's row (issue 070).
- `vlan-traffic rollup` recomputes every hour a sample was written into since the last run, so a
  sample written late still reaches the monthly and yearly reports; raw samples and hourly rows
  are pruned on hour and day boundaries only (issue 071).
- `search_tools` matches every word of a multi-word query against name, description and tags,
  matches `category` case-insensitively, and ranks results by where the words hit (issue 022).
- `python -m unifi_mapper.mcp.server` no longer prints runpy's "found in sys.modules"
  RuntimeWarning (issue 020, first item).
- Tool docstrings and `path_analysis` recommendations name registered tools
  (`analyze_link_quality`, `performance_analysis`, `get_switch_ports`, `discover_stp_topology`,
  `inspect_switch_port`, `security_audit`, `audit_uplink_transparency`, `audit_vlan_coverage`);
  three `CONTROLLER_UNREACHABLE` hints naming controller tools were dropped (issue 028).
- Every CLI read command runs behind the read-only transport: the 39 direct `asyncio.run` reads
  go through `_run_analysis`, and only the seven write paths keep their own client; a
  write-refusal test pins 32 command invocations on the shared mock transport (issue 064).
- `stp optimize` exits 0 when the apply confirmation is declined instead of printing "Error:"
  and exiting 1 (issue 064).
- Docs: Diagnostics has 12 MCP tools, not 11; the direct catalog is 82 tools, not 73; the
  registry holds 96 tools, not 87 (issue 053).
- `stp audit-priorities` / `audit_stp_priorities` warn on a lowest-priority tie that includes a
  core-class switch, naming the switches that are not core-class; a core switch tied with an
  access switch went unwarned (issue 076).
- `vlan-traffic report --help`, `get_vlan_traffic_report`'s description and the daily caveat no
  longer say peaks are smoothed: each tier's peak is the largest sample rate in its window
  (issue 076).
- Keys and free text spelt `pre-shared`, `pre_shared` or `pre shared` are stripped and masked
  like `preshared` (issue 076).
- `vlan-traffic sample` on a gateway without `br*` interfaces ends as "Nothing was stored"
  instead of a message about a bridge line without two integer counters (issue 076).
- Two concurrent call-log write failures warn once, not twice, and a failure on a file other than
  the log names that file; `get_wan_speedtest_history`'s description names
  `unifi-mapper diagnose wan-history` (issue 076).
- A relative `XDG_CONFIG_HOME` is ignored by the CLI, the MCP server, `scripts/site_targets.py`
  and `scripts/unifi-mcp-launch.sh`, as the XDG specification requires, so no search reads a
  file under the working directory (issue 068).
- The six `network_api` tools work with only the controller's config: the host is derived from
  `UNIFI_URL`, the site id from `UNIFI_SITE` at the first call (one `GET /v1/sites`, cached,
  exactly one match required), and `UNIFI_CONSOLE_API_TOKEN` stands in for the key when the
  network host is the same origin as `UNIFI_URL`; explicit `UNIFI_NETWORK_*` keys always win,
  and a derived host inherits `UNIFI_VERIFY_SSL` so the borrowed token never travels over a
  session the controller family would verify (issue 037).
- `scripts/onvif_stream.py test-rtsp` probes each stream with one RTSP `DESCRIBE` from this
  process instead of running ffprobe with the authenticated URI on its command line, so the
  ONVIF password no longer appears in the process list. It answers Digest (MD5, SHA-256 and
  their `-sess` forms); Basic is sent only when the camera offers nothing else, and a Digest
  challenge it cannot answer is refused rather than downgraded. Each line says what was proved:
  authentication accepted, or not assessed when the camera answered without asking; SDP
  metadata returned, or none. It does not prove the stream plays (issue 057).
### Removed

- Internal process documents (`.github/agents/`, `.github/prompts/`, `docs/solutions/`) from the
  public tree. The README's reference material moved to `docs/reference/cli.md`,
  `docs/guides/protect-and-axis.md` and `docs/architecture/README.md`.

## [0.2.0] - 2026-10-07

This release carries the diagnostics prototype of June and July 2026 onto the main line:
read-only MCP tools and CLI diagnostics (gateway probes, client connectivity,
AP health, the per-VLAN traffic collector, WAN history), the default-on MCP call log, and the
docs hygiene pass. See `docs/issues/059` and `060` for what was and was not ported.
