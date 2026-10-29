# Complete AP Room Audit Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking. The user has selected orchestrated parallel work where independent; do not ask them to choose that again.

**Goal:** Deliver the complete read-only AP audit with snapshot/history evidence, trustworthy sampling, hardware upgrade comparison and equivalent CLI/MCP output.

**Architecture:** One `APRoomAuditor` facade composes a bounded collector, injected controller/clock/catalogue adapters and cohesive pure evaluators. Frozen evidence and a single safe report contract allow independent implementation work while preserving source completeness, measurement validity and feature readiness separately.

**Tech Stack:** Existing Python 3.12+, Pydantic 2, asyncio/AnyIO, guarded requests client, PyYAML, Typer, FastMCP, pytest and the repository's synthetic-controller fixtures. No new runtime framework is required.

---

**Plan only.** This document does not claim production implementation or tests have passed. The design specification is [the implementation contract](../specs/2026-10-29-ap-room-audit-design.md). Planning datasets in [ap-room-audit/](ap-room-audit/) are a behaviour backlog, not a batch of failing tests to write upfront. Implementation is complete only when **sampling and comparison** pass the final gates.

Working directory for all commands:

```bash
cd "$REPO_ROOT"  # the repository checkout
```

Read `CONTRIBUTING.md` before editing. Do not commit real controller data from `reports/`. Reuse a suitable isolated worktree for implementation when other work is in progress; this planning turn only adds documents.

## A. Ownership and dependency map

The integrator freezes the contract in the specification, lands one working tracer, and remains the only editor of common models, composition, CLI/MCP registrations and existing shared helpers. A worker proposes a contract change to the integrator rather than editing another worker's file.

```mermaid
flowchart LR
  T1[T1 contract and guarded tracer] --> T2[T2 transport safety and parity]
  T2 --> A[T3 source collection and history]
  T2 --> B[T4 freshness and sampling]
  B --> B2[T5 client evidence joins]
  T2 --> C[T6 catalogue]
  C --> C2[T7 attachment and power]
  C2 --> C3[T8 WLAN and mesh prerequisites]
  A --> I[T9 complete upgrade integration]
  B2 --> I
  C3 --> I
  I --> R[T10 render and output limits]
  R --> E[T11 deadline and adversarial integration]
  E --> P[T12 packaging docs full gates]
  P --> L[T13 read-only live acceptance]
```

| Owner | Exclusive production files | Tests |
|---|---|---|
| Integrator | `request.py`, `evidence.py`, `report.py`, `ports.py`, `service.py`, `__init__.py`, `render.py`; existing shared-helper edits; CLI, manifests, docs/package metadata | shared harness, public contract, surfaces, integration and package tests |
| Worker A | `read_adapter.py`, `collector.py`, `history.py` | reader/collection/history tests |
| Worker B | `freshness.py`, `sampling.py`, `clients.py` | freshness/interval/client tests |
| Worker C | `catalogue.py`, catalogue YAML, `attachment.py`, `wlan.py`, `upgrade.py` | catalogue/requirements/upgrade tests |

All new feature paths are under `src/unifi_mapper/diagnostics/ap_room/`. Tests live under `tests/diagnostics/ap_room/`, with CLI/MCP contracts in `tests/test_cli_ap_room.py` and `tests/mcp/test_ap_room.py`.

Three workers can fan out after T2. A/C communicate via frozen normalized evidence: C uses an in-memory catalogue and typed fixture evidence before A's real collection is ready. B's same-address visitor logic uses the agreed `AssociationObservation` type before history collection lands. The integrator joins completed behaviour immediately; do not defer integration to the end. If a task depends on a contract addition, integrate the addition first, then resume fan-out.

Ownership is exclusive **during fan-out**. The integrator initially creates the read adapter in T2, hands it to A for T3, and can edit collection/service integration again in T11 only after A has completed and handed ownership back. B never edits A's scheduler. T5/T7/T8 consume T2's frozen input types; they do not wait for A's real collector to test their own public evaluators.

Per task: one public behaviour test → observe the intended RED → minimum implementation → GREEN → refactor with green tests → narrow commit. Do not write all tests first, and do not accept an import/setup failure as the only evidence for a nuanced regression. The first tracer can fail because the command is absent; later tests must fail on their intended assertion.

## B. Test vocabulary and fixture contracts

These helper names are used in task examples. Implement them in `tests/diagnostics/ap_room/conftest.py` and `scenarios.py` as each first required behaviour is added:

| Helper | Exact responsibility |
|---|---|
| `run_case(id, **request_overrides)` | Fresh fixture instance → typed request validation → real public auditor → report. Inject only reader/clock/catalogue seams; never patch evaluator methods. |
| `collect_case(id, **request_overrides)` | Invoke the real public AuditCollector against a scripted guarded reader/clock and return AuditEvidence. Used in A's tests before final service composition. |
| `evaluate_sampling_case(id)` | Normalize the case's two typed snapshots and invoke public SampleEvaluator; return SamplingAssessment. No service/collector composition dependency. |
| `analyze_client_case(id)` | Build typed observations/associations and invoke public ClientEvidenceAnalyzer; return ClientAssessment. No inferred joins in the fixture builder. |
| `evaluate_upgrade_case(id)` | Build typed input evidence plus an in-memory catalogue and invoke public UpgradeEvaluator; return UpgradeAssessment. C introduces its minimal composition/reduction in T7 and grows it through T8. |
| `metric(result, name, owner=None, bssid=None)` | Select one public metrics row from SamplingAssessment or `APRoomReport.sampling`; raise on zero/multiple matches. No arithmetic. |
| `requirement(result, key, feature=None)` | Select one public requirement from UpgradeAssessment or `APRoomReport.comparison`. Missing requirements fail, never default to Met. |
| `feature(result, id)` | Select one public feature result from UpgradeAssessment or `APRoomReport.comparison`. |
| `source(result, id)` | Select one public source summary from AuditEvidence or APRoomReport. |
| `codes(report)` | Return the set of emitted finding codes, without deriving new findings. |
| `load_sampling_case(id)` | Deep-copy one planning case into the active test-fixture format. |
| `load_upgrade_case(id)` | Deep-copy the named baseline, apply explicit dotted-path replacements from the planning dataset, then construct typed evidence. Never inspect `expected` during construction. |
| `run_surface(surface, id, **options)` | Fresh scenario for CLI JSON/human/Markdown, MCP direct or execute-tool. Return parsed report/stdout/stderr/exit status and recorded controller operations. |
| `assert_readonly(calls)` | Validate recorded data operations with the existing `request_allowed`; legitimate query POSTs are allowed. Authentication traffic is separately identified. |
| `guarded_reader` | Test fixture exposing the real read adapter over the shared-session fake. `read_fixture(name, remaining)` constructs the named ControllerQuery and invokes `read`; `calls` exposes recorded boundary arguments and `shared_timeout` reads the original client setting. It must not replace the guard or adapter. |

`SamplingAssessment.metrics` consists of Measurement rows (`name`, `subject`, `value`, `unit`, `validity`, `reason`, `elapsed_seconds`, `evidence_refs`). `Measurement.subject` carries `kind`, `owner_mac`, optional `bssid`, `band`, `port_index`. Comparison exposes `requirements`, `features`, `hardware_changes`, `opportunities`, `cost_context`; the selection helpers use these public collections. Fix these names in T1's serialized contract.

Production-shaped integration fixtures use `tests/fixtures_unifi.py` FakeSession and `fake_client`, plus the real read-only guard. Lift the client-construction-only replacement pattern from `tests/mcp/test_shared_sync_session.py:Controller`; preserve real `_SHARED` acquire/refresh/release and `run_blocking`. Reset shared clients between tests. Extend fake request recording with timeout and `allow_redirects`; do not replace the protection under test.

Use three small doubles:

- SequenceReply: lock-protected ordered replies for one route; exhaustion fails as an unexpected read, never silently repeats the last snapshot.
- ManualAuditClock: fixed UTC/monotonic values; `sleep_until` waits for explicit test advancement. Concurrent waits do not independently move the clock. The harness can advance the next registered wait; it never computes expected domain values.
- BlockedReply: entered/release `threading.Event` barriers; cancellation is triggered only after the read has entered. Release and drain the worker at test teardown so permits never leak across tests.

The semantic planning files intentionally distinguish synthetic TEST-AP/PSE rules from vendor device-consumption claims. Map fields into typed input without calculating the expected verdict. The completed test suite must activate every accepted case, without an `ACTIVE_CASE_IDS` allowlist or blanket skipped rows remaining.

Frozen input contract at the T2 gate:

| Type | Fields required by independent workers |
|---|---|
| DeviceSnapshot | ID, site, request/receipt UTC and monotonic times, tuple of DeviceObservation |
| DeviceObservation | MAC, name, model, state, last_seen, uptime, boot identity, firmware, typed radio/VAP/port observations and attachment references |
| AssociationObservation | site, client MAC, AP MAC, observation time, event kind/from-or-to role, explicit band/protocol, source/evidence IDs |
| ClientObservation | site/MAC, bounded name, wired state, AP MAC, explicit band/protocol, signal, PHY rates, observation time, source/evidence IDs |
| PortObservation | owner MAC/port, state, negotiated and hardware rates, effective settings with per-field sources, counters, observation time |
| PowerObservation | supply identity, enablement, standard/limit, budget, measured total and old-device draw, PSE/PD boundary, source/evidence IDs |
| AttachmentObservation | owner/peer MACs and ports, physical/mesh role, media/rate/state, observed time and evidence IDs |
| WlanObservation / ApGroupObservation | SSID ID/name/enabled/bands/selection/security/PMF/MLO/network; group ID/member MACs; source/evidence IDs |
| NetworkObservation / ControllerContext | network/VLAN identity and carriage facts; Network version and regulatory setting, each with evidence IDs |
| AuditEvidence | target, accepted snapshots, clients, associations, changes, ports/power/attachments, WLAN/groups/networks/profiles, controller/WAN facts, sources and sanitised paths |

Optional facts use explicit absence and source quality. Raw mutable dictionaries are confined to reader/normalizer ownership; workers receive frozen typed values. The integrator lands the typed constructors and fixture builders at T2, with a serialization/immutability contract test and one fixture consumer for each worker. This is the integration interface, not speculative implementations of every evaluator.

## T1. One guarded snapshot through the public contract

**Owner:** integrator. **Dependencies:** none.

**Create:** package exports; minimal `request.py`, `evidence.py`, `report.py`, `ports.py`, `service.py`; shared test harness; first `test_snapshot.py`; `tests/test_cli_ap_room.py`; `tests/mcp/test_ap_room.py`.

**Modify:** `src/unifi_mapper/typer_cli.py`, `src/unifi_mapper/mcp/manifests/diagnostics.yaml`. Add only the shared types/fields required by the tracer and stable empty section statuses; avoid speculative feature logic.

- [ ] Write the first CLI test, with one synthetic AP returned by the real guarded fake transport:

```python
def test_snapshot_command_selects_exact_ap(run_surface):
    out = run_surface('cli_json', 'one_ap', ap='AP A')
    assert out.exit_code == 0
    assert out.report['target']['mac'] == '02:00:00:00:01:01'
    assert out.report['sampling']['status'] == 'NotRequested'
    assert out.report['comparison'] is None
    assert_readonly(out.calls)
```

- [ ] Run `.venv/bin/pytest tests/test_cli_ap_room.py::test_snapshot_command_selects_exact_ap -q`; initially expect the missing command/import to fail.
- [ ] Implement the minimum facade path: validated request → one inventory query → exact target selection → typed report → final safe construction → JSON. Register the command and tool against the same binding.
- [ ] Use a frozen Pydantic value base (`ConfigDict(frozen=True, extra='forbid')`) and tuples of frozen children. The source accumulator remains private and mutable only in the event loop.
- [ ] Finalize the returned type using the same concrete operation for both surfaces:

```python
safe_report = APRoomReport.model_validate(report.to_json_dict())
assert safe_report.model_dump(mode='json') == safe_report.to_json_dict()
return safe_report
```

- [ ] Run the test to GREEN, then add MCP direct/execute equality against the same fresh fixture and frozen clock. Validate the advertised output schema.
- [ ] Add invalid interval/negative money tests one at a time; verify invalid request shape causes zero controller reads. Add ambiguous/absent/non-AP selection tests after inventory exists; ambiguity cannot be determined without that read.
- [ ] Commit the working tracer: `feat(ap-room): add guarded snapshot contract and surfaces`.

**Done:** real CLI and MCP registration work, input names match the design's eight arguments, and safe serialization is shared. Freeze section/measurement/requirement/source field names before fan-out.

## T2. The bounded read adapter and source metadata

**Owner:** integrator with A reviewing. **Dependencies:** T1.

**Create/extend:** `read_adapter.py`, `tests/diagnostics/ap_room/test_reader.py`.

**Modify:** `diagnostics/port_diagnostics_tools.py` (one public guarded read helper beside `_readonly_sync_client`); `diagnostic_reads.py` (optional per-call timeout and redirect choice); `tests/test_diagnostic_reads.py`; `tests/mcp/test_shared_sync_session.py`. Default behavior of existing callers remains unchanged.

- [ ] Write a boundary test proving the new helper does not alter the shared client and does disable redirects:

```python
async def test_audit_read_bounds_its_own_request(guarded_reader):
    original = guarded_reader.shared_timeout
    page = await guarded_reader.read_fixture('device_list', remaining=3.0)
    assert page.status == 'Complete'
    assert guarded_reader.calls[-1]['timeout'] <= 3.0
    assert guarded_reader.calls[-1]['allow_redirects'] is False
    assert guarded_reader.shared_timeout == original
    assert_readonly(guarded_reader.calls)
```

- [ ] Run `.venv/bin/pytest tests/diagnostics/ap_room/test_reader.py -q`; expect the missing timeout/redirect forwarding assertion to fail.
- [ ] Implement one guarded request per `run_blocking` call. Check the internal deadline before admission and after acquiring the shared client. Own a local Collection per worker, then merge sanitized outcomes once. Do not parse exception text for HTTP status.
- [ ] Forward the optional timeout directly to `session.get/post`; compute it from remaining admission allowance without changing `api.timeout`. Pass `allow_redirects=False` for the new audit helper. Classify 3xx explicitly rather than following it.
- [ ] Add tests for forbidden POST/PUT, a 401 refresh/replay, login failure, optional-source 403, malformed JSON/envelope, guard violation and source error redaction. A guard violation always propagates.
- [ ] Add an event-gated abandoned-worker test proving the global permit remains held until worker exit. Describe the replay as part of an already admitted logical operation, not a new source query.
- [ ] Land the frozen input types and direct constructor-based fixture builders in section B. Add a contract test proving A/B/C can consume the same immutable snapshot/association/attachment/WLAN values without imports from one another's implementations.
- [ ] Run reader/shared-session/read-only tests to GREEN and commit `feat(ap-room): add bounded guarded read adapter`.

**Done:** source metadata preserves HTTP outcomes and the operation's times; CLI/MCP retain the same guard and no token/secret reaches a domain evaluator. All consumed input types, report names, constructors and synthetic fixture builders are frozen. This is the integration gate before parallel workers.

## T3. Complete source collection and bounded history

**Owner:** A. **Dependencies:** T2.

**Files:** `collector.py`, `history.py`, `tests/diagnostics/ap_room/test_history.py`, `test_collection.py`. Any extraction from `port_history.py` is proposed to/landed by the integrator with existing characterization tests.

- [ ] Write the first partial-history test:

```python
async def test_source_cap_survives_unclipped_matches(collect_case):
    evidence = await collect_case('history_page_limit')
    assert source(evidence, 'client_alert').status == 'Partial'
    assert source(evidence, 'client_alert').stop_reason == 'page_limit'
    assert evidence.history.match_rows_omitted == 0
    assert evidence.history.retention_coverage == 'Unknown'
```

- [ ] Run `.venv/bin/pytest tests/diagnostics/ap_room/test_history.py::test_source_cap_survives_unclipped_matches -q`; expect the aggregate-only completeness behavior to fail.
- [ ] Implement the specification's explicit source inventory. Request `portconf` and `networkconf` for effective settings; get Network version from `stat/sysinfo` or documented Integration info, never gateway firmware.
- [ ] A alone implements the baseline/follow-up scheduler in `collector.py`. Test via `collect_case` that snapshot mode does not wait and sampled mode starts at most one follow-up query, producing one pair for all consumers. Integration with B's arithmetic is a later checkpoint, not concurrent editing of this file.
- [ ] Validate envelope shape before `rows()`. Page modern logs asynchronously, one guarded query at a time; preserve per-source status and stop reason. Reuse characterized query constants/decoders, not an abandoned synchronous whole-history loop.
- [ ] Add repeated-page, later-page error, malformed empty response, valid empty response, time filtering for alarms, record/query limits and output clipping as separate RED→GREEN cases.
- [ ] Decode structured association facts. Add an event that mentions a client on another AP; it must not become a target visit. Preserve from/to identities and explicit bands.
- [ ] Add the post-sample event window case: history ends at final accepted capture time and includes a change during the interval. No pre-baseline-only history can certify interval continuity.
- [ ] Run `.venv/bin/pytest tests/diagnostics/ap_room/test_collection.py tests/diagnostics/ap_room/test_history.py tests/test_port_history.py -q` to GREEN.
- [ ] Commit `feat(ap-room): collect bounded history with source provenance`.

**Done:** unavailable optional sources retain useful current facts; malformed/capped history cannot support a universal absence claim. A supplies normalized attachment/WLAN/event values early for B/C integration.

## T4. Freshness and one shared sampled interval

**Owner:** B. **Dependencies:** T2; collector integration with A as soon as the first interval is green.

**Files:** `freshness.py`, `sampling.py`, `tests/diagnostics/ap_room/test_freshness.py`, `test_sampling.py`, sampling fixture rows under `tests/diagnostics/ap_room/data/`.

- [ ] Activate planning case S01 only and write its owner-time assertions:

```python
def test_S01_rates_use_each_owners_clock(evaluate_sampling_case):
    result = evaluate_sampling_case('S01')
    assert metric(result, 'tx_packets_per_second').value == 6.0
    assert metric(result, 'retry_attempt_ratio_percent').value == 2.0
    assert metric(result, 'rx_bytes_per_second').value == 5000.0
    assert metric(result, 'rx_bytes_per_second').elapsed_seconds == 120
    assert result.snapshot_ids == ('baseline', 'followup')
```

- [ ] Run `.venv/bin/pytest tests/diagnostics/ap_room/test_sampling.py::test_S01_rates_use_each_owners_clock -q`; expect request-wait-based or missing calculations to fail.
- [ ] Implement pure target freshness independent of port-table presence. Reject missing/future/old owner times according to explicit policy; normal uptime increase is not reboot.
- [ ] Consume A's typed snapshot-pair contract without fetching or scheduling anything in B's modules. Metrics use each owner's observation delta. At the A/B integration checkpoint, the integrator verifies A's single pair feeds every evaluator; B does not edit `collector.py`.
- [ ] For exact counter strings, use integer parsing directly:

```python
def parse_counter(value):
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if value >= 0 else None
    if isinstance(value, str) and value.isascii() and value.isdecimal():
        return int(value)
    return None
```

- [ ] Add S02 (large integer precision), then S03–S10 individually. Preserve independent packet/byte metrics when only retry counters are absent. Reboot precedence, VAP identity, config change, stale inform, no traffic and ratio >100 all have distinct expected reasons.
- [ ] Add positive retries/zero packets, duplicate VAP identity, numeric booleans/fractions/nonfinite values, missing identity, partial-band aggregation and a known change event with unchanged endpoint configuration. Use weighted valid numerator/denominator aggregation only over compatible intervals.
- [ ] Run `.venv/bin/pytest tests/diagnostics/ap_room/test_freshness.py tests/diagnostics/ap_room/test_sampling.py -q` to GREEN and commit `feat(ap-room): evaluate fresh continuous sampling evidence`.

**Done:** a valid zero is distinguishable from no traffic, stale data and absent fields. All valid rows retain their snapshot pair/evidence references and policy limits.

## T5. Client capabilities and recent visitors

**Owner:** B. **Dependencies:** T2's frozen event input contract and T4's normalization. A's T3 implementation is needed only for later integration, not these independent evaluator tests.

**Files:** `clients.py`, `tests/diagnostics/ap_room/test_clients.py`.

- [ ] Activate upgrade case 01, then its closest counterexample 02:

```python
def test_exact_band_evidence_joins_only_same_address(analyze_client_case):
    yes = analyze_client_case('upgrade-01-exact-address-demonstrated-visitor')
    no = analyze_client_case('upgrade-02-shared-hostname-is-not-identity')
    assert yes.demonstrated_recent_visitor_count == 1
    assert no.demonstrated_recent_visitor_count == 0
    assert no.unknown_recent_visitor_count == 1
```

- [ ] Observe RED with `.venv/bin/pytest tests/diagnostics/ap_room/test_clients.py -q`.
- [ ] Implement explicit band/protocol aliases and site/MAC joins. Current-on-target, proven recent visitor and caller-included clients remain separate sets. Do not join by hostname/fingerprint, infer band by channel, or infer MLO from `be`.
- [ ] Add case 03, partial-history lower-bound counts, differing randomized MACs, inactive/unknown wired state and an alternate-AP text mention. Keep source timestamps; the cross-endpoint view is not claimed atomic.
- [ ] Run to GREEN and commit `feat(ap-room): identify demonstrated client upgrade opportunities`.

**Done:** a short post-change one-client snapshot never becomes a normal occupancy estimate; visitor identities and demonstrated capability retain direct evidence.

## T6. Dated capability catalogue in the installed package

**Owner:** C. **Dependencies:** T2 shared contracts.

**Files:** `catalogue.py`, `data/ap-capabilities.v1.yaml`, `tests/diagnostics/ap_room/test_catalogue.py`; integrator owns package tests.

- [ ] Write the exact-vs-unknown model test:

```python
def test_catalogue_exact_models_and_missing_alias(bundled_catalogue):
    old = bundled_catalogue.lookup('U6-Pro')
    new = bundled_catalogue.lookup('U7-Pro')
    absent = bundled_catalogue.lookup('U7-Pro-Imaginary')
    assert old.entry.ethernet_max_mbps == 1000
    assert new.entry.ethernet_max_mbps == 2500
    assert absent.status == 'Unknown'
    assert absent.entry is None
```

- [ ] Run `.venv/bin/pytest tests/diagnostics/ap_room/test_catalogue.py -q` to see the missing/invalid catalogue fail.
- [ ] Implement resource loading with `importlib.resources.files`, safe YAML parsing and typed schema validation. Include version, verified date, exact aliases and per-used-field sources.
- [ ] Pin the verified U6/U7 band/stream/Ethernet/power-wording/controller-minimum claims from the design. Treat the vendor's device-consumption watts separately from PSE reservations. Do not invent supply, MLO, region or firmware rules; missing dimensions remain Unknown and are explicitly listed.
- [ ] C owns the offline provenance fixture: copy the verified fact records in [catalogue-evidence.json](ap-room-audit/catalogue-evidence.json) into the test data and compare every used bundled claim against those records. The integrator verified the original vendor text when preparing this plan; the record contains source URL, verification date and original-text hash. CI validates the recorded facts, not a live web page or an unavailable temporary file. A later claim change requires renewed documented vendor verification.
- [ ] Add duplicate/conflicting alias, malformed entry, absent field, unsupported lookup, stale provenance and missing-file catalogue cases only. This task does not require UpgradeEvaluator or the complete auditor.
- [ ] Run to GREEN; commit `feat(ap-room): add versioned sourced AP capability catalogue`.

**Done:** comparison can show exact documented hardware differences without marketing-throughput arithmetic. YAML is chosen to match existing source cache keys; wheel loading remains a mandatory test.

## T7. Attachment, Ethernet, replacement power and mesh evidence

**Owner:** C. **Dependencies:** T2's frozen attachment/evidence types and T6 catalogue. A's T3 implementation is needed only for later integration.

**Files:** `attachment.py`, initial pure `upgrade.py` composition/reduction, `tests/diagnostics/ap_room/test_attachment.py`, `test_power.py`.

- [ ] Write the forced-rate-vs-basic-adoption test from cases 06/07:

```python
def test_forced_rate_blocks_multigig_not_adoption(evaluate_upgrade_case):
    result = evaluate_upgrade_case('upgrade-07-forced-gigabit-blocks-multigig-only')
    assert feature(result, 'adoption').status == 'Ready'
    assert feature(result, 'multigig').status == 'NotReady'
    assert requirement(result, 'multigig_physical_link').status == 'Unknown'
```

- [ ] Observe RED using `.venv/bin/pytest tests/diagnostics/ap_room/test_attachment.py -q`.
- [ ] Call existing `effective_port_settings` as the sole precedence rule. Keep negotiated/configured/physical capability fields and their sources separate. Never decode opaque speed bitfields or use the old AP's negotiated rate as the replacement's capability.
- [ ] C introduces the pure UpgradeEvaluator and readiness reduction here, so its adoption/multigig tests can become GREEN without T9 or the real collector. T8 extends that evaluator with WLAN groups; T9 integrates it into the public auditor.
- [ ] Add upgrade case 04's hardware tradeoff/opportunity assertions and case 05's unknown-candidate/readiness assertions now that UpgradeEvaluator exists. Case 05's full-auditor current-health preservation assertion belongs to T9.

```python
def readiness(statuses):
    active = [s for s in statuses if s != 'NotApplicable']
    if not active:
        return 'NotApplicable'
    if 'NotMet' in active:
        return 'NotReady'
    if 'Unknown' in active:
        return 'Unconfirmed'
    return 'Ready'
```

- [ ] Build one directed graph from explicit attachment records. Limit traversal to policy hops, detect cycles and conflicts, and never include the target as its own descendant. Optional LAN destination uses this graph and retains missing-path limitations.
- [ ] Add cases 08–10 one at a time. Compute comparable replacement projection as `other_load = measured_total - exact_old_draw`, then `projected = other_load + verified_reservation`. Reject negative/inconsistent totals and PSE/PD mismatch. Do not reclaim nameplate power or default absent port draws to zero.
- [ ] Add case 13 and tests for current vs former mesh dependencies, unknown injector/supply, power disabled, zero headroom, missing target port, stale port state and hop-limit termination.
- [ ] Run attachment/power tests plus `tests/analysis/test_link_settings.py` to GREEN; commit `feat(ap-room): assess attachment power and mesh prerequisites`.

**Done:** installation, multi-gig constraints, per-port power and total power remain distinct. Every path and power claim has a complete basis or explicit unknowns.

## T8. WLAN, physical setting and independent feature prerequisites

**Owner:** C. **Dependencies:** T7's pure UpgradeEvaluator and T2's frozen WLAN/AP-group/network types. Use typed fixture evidence until A's real collector is integrated.

**Files:** `wlan.py`, `tests/diagnostics/ap_room/test_wlan.py`.

- [ ] Write the independent MLO/6 GHz test:

```python
def test_mlo_disabled_does_not_disable_six_ghz(evaluate_upgrade_case):
    result = evaluate_upgrade_case('upgrade-11-disabled-mlo-does-not-block-six-ghz')
    assert feature(result, 'six_ghz').status == 'Ready'
    assert feature(result, 'mlo').status == 'NotReady'
    assert feature(result, 'adoption').status == 'Ready'
```

- [ ] Observe RED with `.venv/bin/pytest tests/diagnostics/ap_room/test_wlan.py -q`.
- [ ] Implement requirements as data-driven applicability plus pure evaluation, not a subclass per check. Resolve every required atom to Met/NotMet/Unknown/NotApplicable; absence cannot remove a requirement.
- [ ] Default to a new replacement on the known attachment. Selected AP groups emit an add-replacement action; explicit InstallationIntent may identify an already adopted replacement for membership checks. Asserted firmware/mounting/environment remain caller evidence.
- [ ] Evaluate enabled bands, VLAN continuity, security/PMF and only verified version/regulatory rules. Keep application and firmware versions distinct. Missing rule/configuration is Unknown.
- [ ] Add case 12, all-vs-selected groups, missing group inventory, unsupported band, missing region/rule, conflicting sources and physical-setting compatibility when catalogue data exists.
- [ ] Run to GREEN and commit `feat(ap-room): assess WLAN and feature prerequisites independently`.

**Done:** a required configuration action does not become a blanket hardware failure; MLO cannot block ordinary 6 GHz or basic AP operation.

## T9. Complete comparison, goals and cost context

**Owner:** integrator with C. **Dependencies:** T3–T8.

**Files:** `upgrade.py`, `service.py`, `tests/diagnostics/ap_room/test_upgrade.py`, `test_audit_integration.py`.

- [ ] Write a full-flow assertion with sampled evidence plus a comparison:

```python
async def test_complete_sampled_comparison_keeps_unknowns(run_case):
    report = await run_case('full_sampled_upgrade', sample_seconds=100,
                            compare_model='U7-Pro')
    assert report.capture.accepted_device_snapshots == 2
    assert report.comparison.candidate_model == 'U7-Pro'
    assert requirement(report, 'multigig_physical_link').status == 'Unknown'
    assert 'predicted_throughput_gain' not in report.comparison.model_dump(mode='json')
```

The forbidden prediction field is absent from the schema; do not add a nullable field solely for this test.

- [ ] Run `.venv/bin/pytest tests/diagnostics/ap_room/test_audit_integration.py -q` and observe the intended missing-composition failure.
- [ ] Wire C's already tested UpgradeEvaluator into the auditor with B's client/sample results. Preserve all unknown atoms even when a known NotMet controls the group. Reuse T7's tested reduction rather than creating a second aggregate interpretation.

- [ ] Add cases 14–16: eight-day WAN age, budget exceeded and currency mismatch. Price absent is NotAssessed; price alone is InsufficientEvidence. All four goals appear with evidence limits; no physical-room, throughput, latency, ROI or purchase claims are manufactured.
- [ ] Re-run case 05 through the real auditor and assert unsupported comparison preserves current health/evidence. Re-assert the evaluator-level cases through the combined sampled/comparison path where relevant.
- [ ] Add optional InstallationIntent tests for caller vs controller provenance, exact replacement/destination resolution, default same-attachment action, unknown mounting/environment and malformed intent validation before I/O.
- [ ] Activate all accepted upgrade cases, remove development allowlists, and run all feature tests to GREEN.
- [ ] Commit `feat(ap-room): integrate complete sampling and upgrade assessment`.

**Done:** full feature works through the facade, not just isolated evaluators; snapshot-only and unsupported-candidate calls still retain their useful observations.

## T10. Canonical safe output, human/Markdown and byte limits

**Owner:** integrator. **Dependencies:** T9.

**Files:** `render.py`, `report.py`, CLI adapter, `tests/diagnostics/ap_room/test_render.py`, `tests/test_cli_ap_room.py`, `tests/mcp/test_ap_room.py`.

- [ ] Write the three-surface equality test:

```python
@pytest.mark.parametrize('surface', ['cli_json', 'mcp_direct', 'mcp_execute'])
def test_surface_preserves_safe_contract(run_surface, surface):
    out = run_surface(surface, 'nested_secrets')
    assert out.report['sanitised_paths']
    assert out.report == out.expected_safe_report
    assert out.report['schema_version'] == 1
```

`expected_safe_report` is fixture data or an independently checked golden, not generated by the same serializer under test.

- [ ] Observe RED using `.venv/bin/pytest tests/test_cli_ap_room.py tests/mcp/test_ap_room.py tests/diagnostics/ap_room/test_render.py -q`.
- [ ] Normalize and strip before evaluation, retain paths from examined rows, reconstruct the safe typed report, and emit it unchanged on both JSON surfaces. MCP `execute_tool` retains its ordinary `result` envelope.
- [ ] Render human and Markdown text from the same report, escaping controller-controlled labels and preserving section statuses, times, prerequisite actions and limitations. Progress goes to stderr.
- [ ] Add long-string, control-character, row cap and 512-KiB cap tests. Preserve proof-index stubs for clipped details and explicit omitted counts. If mandatory summary cannot fit, raise a safe typed output-size error; never slice JSON bytes.
- [ ] Assert every evidence reference resolves and no known prerequisite failure silently disappears after clipping. Verify no files are written by the tool or CLI beyond explicit shell redirection.
- [ ] Run to GREEN; commit `feat(ap-room): render bounded reports consistently across surfaces`.

## T11. Deadline, cancellation and adversarial integration

**Owner:** integrator; A/B review independently. **Dependencies:** T9/T10.

**Files:** `collector.py`, `service.py`, `tests/diagnostics/ap_room/test_deadlines.py`, `test_audit_integration.py`, `tests/mcp/test_ap_room.py`.

- [ ] Write the internal-deadline case:

```python
async def test_internal_deadline_keeps_a_baseline_report(run_case):
    report = await run_case('baseline_then_deadline')
    assert report.execution == 'deadline'
    assert report.target.mac == '02:00:00:00:01:01'
    assert report.capture.accepted_device_snapshots == 1
    assert report.sampling.status in ('Partial', 'Unknown')
```

- [ ] Observe RED with `.venv/bin/pytest tests/diagnostics/ap_room/test_deadlines.py -q`.
- [ ] Set the absolute deadline at facade admission from policy and effective outer remaining time, including finalization allowance. Verify impossible sampling fails before I/O; recheck after baseline delay. Do not mix injected-clock epochs with the backend's absolute clock.
- [ ] Add S11 and arbitrated S12. On external cancellation, propagate; CLI 130, MCP no guaranteed report. No checkpoint/sink API is needed. Assert no subsequent **logical queries**, ignored late results and held worker permit until release. An admitted auth/replay is explicitly allowed to finish.
- [ ] Add the observable late-result regression: place an optional read inside BlockedReply, let the internal deadline return a partial report, save its canonical JSON, release/drain that worker, and assert the same report JSON is unchanged. Its source retains a deadline gap and no further logical query is admitted. Do not try to inspect a nonexistent report after external cancellation.
- [ ] Add cancellation during sleep with no active worker (no permit should be held), during blocked read, waiting for global capacity, and after 401. Use entered/release barriers and always drain workers in teardown.
- [ ] Add starvation/late sample, repeated-page, malformed envelope, duplicate identity, known interval change with unchanged endpoint fields, oversized mandatory summary, selected-AP ambiguity and reauth cases against the actual guard/shared-session adapter.
- [ ] Run feature tests plus `tests/mcp/test_shared_sync_session.py`, the existing worker/deadline tests discovered under `tests/mcp/`, and `tests/utility/test_readonly_guard.py` to GREEN.
- [ ] Commit `test(ap-room): pin deadline and evidence failure semantics`.

**Done:** tests prove the stated guarantees, rather than impossible instantaneous worker termination or exact wall-clock sampling.

## T12. Packaging, docs and full repository gates

**Owner:** integrator; an independent worker reviews the completed diff. **Dependencies:** all previous tasks.

**Modify:** `tests/mcp/test_packaging.py`, `tests/mcp/test_manifest_parity.py`, affected count assertions in `tests/mcp/test_port_diagnostic_tools.py`, `README.md`, `docs/reference/cli.md`, `docs/mcp-server/MCP_SERVER_GUIDE.md`; create `docs/guides/ap-room-audit.md`.

- [ ] Write a wheel-resource test before adjusting package inclusion. Load the catalogue from the installed package outside the checkout; an absent resource must fail.
- [ ] Confirm the YAML resource matches existing `src/**/*.yaml` cache keys and is present in the wheel. If the implementation chooses JSON contrary to the specification, explicitly amend the contract, add `src/**/*.json` and update cache-key tests; do not silently ship stale cached data.
- [ ] Add `sample_seconds` to the manifest parity test's recognized sampling parameters where required. Register `idempotent: false`, `credentials: controller`, no controller/local writes and no active-probe flag. Add no parity exception and no `diagnose all` registration.
- [ ] Update exact tool counts only after inspecting the loaded registry. Document all eight binding arguments, bounds, exit codes, source coverage, sampling limits, upgrade unknowns and safe read-only examples.
- [ ] Run focused parity/docs/package tests:

```bash
.venv/bin/pytest tests/test_surface_parity.py tests/test_docs_consistency.py tests/test_cli_documentation.py tests/mcp/test_manifest_parity.py tests/mcp/test_packaging.py -q
```

- [ ] Run the required full gates once the focused cases pass:

```bash
.venv/bin/ruff check .
.venv/bin/ruff format --check .
.venv/bin/pyright src/
.venv/bin/pytest -m 'not live' --cov
uv build
```

- [ ] Preserve the existing coverage floor; do not lower it or add exemptions to make the change pass. Verify the wheel's catalogue and entry points from an isolated temporary environment outside the checkout, with synthetic controller data/no live credentials.
- [ ] Get independent source/requirements review of the finished implementation. Verify findings before applying them; repeat only checks justified by new changes or failures.
- [ ] Commit documentation/package changes with `docs(ap-room): document complete audit and validation`.

**Done:** every documented public behavior has a test; all 28 core planning cases plus the additional interface/transport/edge cases are active and passing. No development-only case allowlist remains.

## T13. Read-only live acceptance when implementation is authorized

**Owner:** integrator. **Dependencies:** T12.

This is a future implementation acceptance step, not an action taken by this planning turn. Existing user authorization covers read-only network investigation; do not add network mutations, active probes or a purchase. If access is unavailable, retain this as an explicit unverified item.

- [ ] Run a snapshot and a sampled comparison using the real CLI and then the MCP tool, saving outputs only under gitignored `reports/`. Select an AP the user intends to audit; the known Lounge AP is an available acceptance candidate, not a production test fixture.
- [ ] Confirm exactly two accepted device snapshots on the successful sampled path; compare owner timestamps, raw counter deltas, per-source history coverage and effective port settings against direct read-only evidence.
- [ ] Verify candidate facts/prerequisite actions and unknowns; ensure an old WAN test is dated, hypothetical replacement membership is not presumed, and no quantified performance/coverage gain appears.
- [ ] Verify request audit methods/paths with the existing read-only policy. Do not run speedtests, channel scans, reconnect clients, change profiles, provision an AP or update firmware.
- [ ] Report offline gate results and live limitations separately. Never call implementation fully live-validated if the controller check was blocked.

## C. Orchestrator integration checklist

- [ ] Shared request/report/evidence contract is consistent across all files and documented examples.
- [ ] Worker ownership is disjoint; common-file edits are integrated by one owner.
- [ ] Each completed behavior has recorded RED and GREEN commands; tests target public reports and real adapter seams.
- [ ] Full feature scope includes sampling, client opportunity, hardware catalogue, Ethernet/PoE/WLAN/mesh, cost context and both surfaces.
- [ ] Semantic fixtures have explicit expected values; their projection does not calculate domain answers or hide missing requirements.
- [ ] Source completeness, interval validity, feature readiness and finding severity remain separate.
- [ ] Count limits and byte limits preserve a valid report and intact provenance.
- [ ] Caller cancellation is not swallowed; an in-flight late worker cannot change the partial report already published by an internal-deadline path.
- [ ] Final council/reviewer suggestions were arbitrated against source and user intent, not accepted by vote.
- [ ] All outstanding validation is disclosed; no production implementation was performed merely to prepare this plan.
