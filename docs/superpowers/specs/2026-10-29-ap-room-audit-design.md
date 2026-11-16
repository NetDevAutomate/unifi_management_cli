# Complete AP room audit design

**Status:** planning specification, 29 October 2026. Production implementation has not started.

**Objective:** make the manual AP assessment repeatable through one read-only CLI command and one MCP tool, including valid interval sampling and evidence-based hardware upgrade comparison. “Complete” includes every capability below; delivery slices are an execution order, not a reduction to a snapshot-only product.

## 1. Scope and observable outcomes

The audit identifies one adopted access point, collects current observations and bounded recent history, optionally samples radio/port counters, and optionally compares one replacement model. It reports speed opportunities, coverage/reliability evidence, installation prerequisites and caller-provided cost context. Every conclusion distinguishes observations, derivations, assumptions and unknowns.

Required release paths:

1. Snapshot audit with target identity, clients/radios, freshness, history, attachment, WLAN and dated WAN information.
2. Sampled audit using exactly one additional device-list query shared by AP and switch calculations.
3. Full upgrade comparison, initially with dated U6-Pro/U7-Pro catalogue entries, explicit unknown-model handling, Ethernet/PoE/WLAN/mesh/feature requirements, client beneficiaries and goal-specific conclusions.
4. Equivalent structured CLI and MCP results, human and Markdown rendering, sanitisation provenance, limits, cancellation/error behavior and installed-package operation.

An AP association is not a room-location measurement. No floor plan, measured coverage map, active speedtest, RF scan, client steering, firmware/configuration change, persistent telemetry daemon, runtime LLM, web scraping or automatic purchase decision is part of the feature. Missing physical placement, firmware or regulatory information remains Unknown; the audit must not invent it. A NAS throughput claim requires a known destination path; without one, report AP/gateway facts and the missing destination information. Adding destination-specific benchmarking is a separate feature.

## 2. Public interface

Canonical command:

```bash
unifi-mapper diagnose ap-room "Office AP" \
  --sample-seconds 100 --compare-model U7-Pro --json
```

`diagnose room` and `analyze ap-room` appeared only in planning alternatives and were never shipped; add no compatibility aliases. One candidate per call keeps the result and budget predictable.

| CLI | MCP argument | Domain value and validation |
|---|---|---|
| positional AP | `ap` | nonempty string, maximum 128 characters; exact name, normalized MAC or IP |
| `--history-hours` | `history_hours` | integer 1–168, default 24 |
| `--sample-seconds` | `sample_seconds` | 0, or integer 30–180; default 0 |
| `--compare-model` | `compare_model` | optional exact vetted alias, maximum 64 characters |
| repeated `--include-client` | `include_clients` | at most 20 distinct normalized MACs, default empty |
| `--price GBP:185.00` | `price_quote.amount`, `.currency` | optional nonnegative finite decimal amount and three-letter currency |
| `--quote-date` | `price_quote.quoted_at` | optional ISO date; unknown is not silently “today” |
| `--price-includes-tax` / `--price-excludes-tax` | `price_quote.includes_tax` | optional boolean; default unknown |
| `--price-includes-delivery` / `--price-excludes-delivery` | `price_quote.includes_delivery` | optional boolean; default unknown |
| `--budget GBP:200.00` | `budget` | optional Money object; different currency yields non-comparable value evidence |
| `--replacement-mac`, `--candidate-firmware`, `--lan-destination`, `--mounting`, `--environment` | `installation` | optional InstallationIntent object: exact replacement/destination MACs, asserted firmware, ceiling/wall mounting and indoor/outdoor setting |
| `--json` / `--markdown` | none | mutually exclusive presentation choices; human text is the default |

Money serializes its decimal amount as a string; no binary-float calculations or implicit exchange rates. Quote metadata without a quote is invalid. Supplied-at time and quoted-at date are distinct. Quotes without a budget do not establish value for money. Included clients are caller assertions, kept separate from current associations and proven visitors.

The thin binding has these eight arguments; object arguments generate typed nested schemas. Installation assertions are labelled caller-supplied and never silently promoted to controller observations.

```python
async def audit_ap_room(
    ap: str,
    history_hours: int = 24,
    sample_seconds: int = 0,
    compare_model: str | None = None,
    include_clients: list[str] | None = None,
    price_quote: PriceQuote | None = None,
    budget: Money | None = None,
    installation: InstallationIntent | None = None,
) -> APRoomReport:
    request = AuditRequest(
        ap=ap, history_hours=history_hours, sample_seconds=sample_seconds,
        compare_model=compare_model, include_clients=tuple(include_clients or ()),
        price_quote=price_quote, budget=budget,
        installation=installation,
    )
    return await default_auditor().run(request)
```

This is a contract sketch, not production code. `default_auditor` is the sole composition factory. It injects production adapters into the same facade used by tests. Request shape/bounds fail before I/O; ambiguous or absent AP selection is determined only after the first inventory read. Exact MAC/IP selectors do not fall through to name substring matching. Freeze target identity as `(site, normalized MAC)`; a rename is continuity, a replacement with the same name is not. A found but offline AP returns identity plus explicit stale/offline evidence, not “device not found.” Conflicting duplicate records for the same MAC make target resolution an error; identical duplicates may be deduplicated with provenance.

## 3. OOP design and dependency direction

Use composition, constructor injection and immutable domain values. Classes own real policy/state: the auditor, collector, controller adapter, clock and catalogue. Evaluators are cohesive modules; they may use small policy-bearing classes but do not need a class per calculation. No inheritance tree of checks, AP-model subclasses, generic event bus, registry/plugin framework or service locator.

```mermaid
flowchart TD
  CLI[CLI diagnose ap-room] --> Binding[Typed audit_ap_room binding]
  MCP[MCP tool] --> Binding
  Binding --> Auditor[APRoomAuditor]
  Auditor --> Collector[AuditCollector]
  Collector --> Reader[ControllerReadPort]
  Reader --> Guard[GuardedControllerReader]
  Guard --> Shared[Existing guarded shared sync session]
  Collector --> Clock[AuditClock]
  Collector --> History[HistoryReader and event decoder]
  Auditor --> Sample[SampleEvaluator]
  Auditor --> Clients[ClientEvidenceAnalyzer]
  Auditor --> Upgrade[UpgradeEvaluator]
  Upgrade --> Catalogue[CapabilityCatalogue]
  Upgrade --> Attach[AttachmentEvaluator]
  Upgrade --> WLAN[WlanEvaluator]
  Auditor --> Report[Sanitised APRoomReport]
  Report --> Render[JSON, human and Markdown views]
```

The facade is `APRoomAuditor(reader, clock, catalogue, policy).run(request)`. The collector owns all scheduling and I/O. Evaluators accept evidence and explicit policy/time values, never credentials or clients. The service only coordinates collection, evaluation and safe report construction.

| New file under `src/unifi_mapper/diagnostics/ap_room/` | Owner and responsibility |
|---|---|
| `request.py` | validated AuditRequest, Money, PriceQuote, AuditPolicy |
| `evidence.py` | SourcePage, Snapshot, normalized observations and provenance values |
| `report.py` | typed report, status/measurement/requirement/goal values and invariant checks |
| `ports.py` | ControllerReadPort, AuditClock, CapabilityCatalogue protocols |
| `read_adapter.py` | one logical guarded controller query per bounded worker hop |
| `collector.py` | exact selection, baseline/static/follow-up orchestration and budgets |
| `history.py` | async-owned page loops and pure association/change decoding |
| `sampling.py` | strict scalar parsing, identity/freshness/continuity and interval metrics |
| `freshness.py` | pure target freshness used by snapshot and interval evaluation |
| `clients.py` | explicit band/protocol normalization and exact-evidence joins |
| `attachment.py` | one bounded graph for Ethernet path, PoE supply and mesh dependencies |
| `catalogue.py` | validated bundled/in-memory catalogue adapters, exact aliases |
| `data/ap-capabilities.v1.yaml` | dated vendor claims and separately verified prerequisite rules |
| `wlan.py` | SSID/group/VLAN/security/version/regulatory/feature requirements |
| `upgrade.py` | independent feature readiness and goal-oriented conclusions |
| `service.py` | facade, composition factory and binding |
| `render.py` | escaped human/Markdown views over the canonical safe report |
| `__init__.py` | small explicit public exports |

This is a responsibility map, not a minimum class quota. Request/evidence/report/ports may not import collectors, evaluators, CLI or MCP. Evaluators may import the lower-level values and existing pure domain helpers. The service imports implementations; surfaces import the binding. Keep dependencies acyclic.

Only three substitution protocols are needed:

```python
class ControllerReadPort(Protocol):
    async def read(self, query: ControllerQuery, deadline: float) -> SourcePage: ...

class AuditClock(Protocol):
    def utc_now(self) -> datetime: ...
    def monotonic(self) -> float: ...
    async def sleep_until(self, deadline: float) -> None: ...

class CapabilityCatalogue(Protocol):
    def lookup(self, model: str) -> CatalogueMatch: ...
```

`ControllerQuery` is an internal typed selector of namespace, permitted method, relative endpoint, parameters and source ID; it never accepts an arbitrary caller URL. `SourcePage` includes response status, observation times, sanitized payload and removed paths. Workers own their temporary dictionaries; after returning, the event-loop collector copies/normalizes them to immutable values before publishing. Frozen containers containing mutable dictionaries are not sufficient: public/domain collections use tuples and typed frozen children. No worker mutates accepted evidence or a returned report.

## 4. Frozen result semantics

Top-level keys: `schema_version`, `request`, `execution`, `target`, `capture`, `sources`, `clients`, `history`, `sampling`, `attachment`, `wlans`, `wan`, `comparison`, `findings`, `evidence`, `truncation`, `errors`, `sanitised_paths`.

`comparison` is one nullable object, not a list. `execution` is `finished` or `deadline`; external cancellation is an exception. There is no global `healthy`, purchase boolean or numeric score.

| Value | Required fields / meaning |
|---|---|
| SourceSummary | ID/kind/path, status, HTTP status, start/end timestamps, requested window, observed span, retention knowledge, page/record counts, stop reason and limits |
| Section | status, reasons and typed section-specific facts |
| Measurement | subject, metric name, value or null, unit, validity, reason, owner elapsed time, evidence IDs |
| EvidenceRef | stable ID, source ID, subject/site, field path, observed-at time, source quality and `retained`/clipped marker |
| Finding | stable code, subject, severity, explanation, evidence IDs, limitations and optional action |
| Requirement | feature, key, subject, applicability, status, reason, evidence IDs, optional required action |
| FeatureReadiness | feature ID, aggregate status and complete list of applicable requirement results |
| GoalAssessment | speed/coverage/reliability/value, evidence-led result, limitations, cost context where supplied |
| Capture | baseline/follow-up IDs and due/start/receipt times; started/accepted counts and scheduling delay |
| Truncation | separate limits and omitted counts for rows, text, evidence and encoded output |

Source/section status is **Complete / Partial / Unknown / NotRequested**. Complete means valid exhaustion of a bounded query, not proof of historical retention or good network health. Partial means useful evidence plus a known gap. Unknown means no reliable evidence for the requested fact. Sampling disabled and comparison absent are NotRequested.

Measurement validity is **Valid / Unknown** with stable reasons. `no_traffic` can accompany valid zero activity, while its ratio value is null. Reasons include `required_counter_missing`, `invalid_counter`, `owner_offline`, `owner_observation_missing`, `owner_observation_stale`, `owner_observation_not_advancing`, `owner_reboot`, `counter_regression`, `duplicate_identity`, `vap_disappeared`, `vap_baseline_missing`, `radio_configuration_changed`, `inconsistent_counters`, `source_timeout`, `deadline`.

Atomic requirement status is **Met / NotMet / Unknown / NotApplicable**. For each independently scoped feature: applicable NotMet wins → NotReady; otherwise Unknown → Unconfirmed; otherwise at least one Met → Ready; no applicable atoms → NotApplicable. Required atoms may not disappear simply because data is absent. Preserve unknowns alongside known blockers. MLO is not required for 6 GHz; multi-gig is not required for basic adoption. Readiness is not a purchase recommendation.

Report invariants: every emitted evidence ID resolves to a retained reference or explicit clipped marker; absent facts never become zero/False; all dates are UTC with timezone; all numeric output is finite; ordering is deterministic; `report.model_dump(mode='json') == report.to_json_dict()` after final safe construction. `to_json_dict()` remains a defense, not a different CLI-only view.

## 5. Read adapter, budgets and cancellation

Select one guarded synchronous HTTP operation per `run_blocking` call, with async-owned loops. Expose a narrow public helper beside `_readonly_sync_client()` so the AP package does not repeatedly depend on that private context manager. Reuse `diagnostic_reads.fetch` result/error handling with optional per-call timeout and redirect-control arguments; never mutate shared `api.timeout`.

The new helper disables implicit redirects (`allow_redirects=False`). A 3xx is an explicit unusable source; do not follow it with credentials. Build paths through existing site-aware helpers. Requests still cross the real read-only guard, including allowlisted history POST reads. Each worker owns local Collection/error/path state; merge it once in the event loop. Request audit entries contain method/path only.

**Deliberate first-release choice: one awaited logical query at a time per audit.** Parallel agents implement independent modules, but an individual audit does not need speculative HTTP fan-out. A normally completed/failed socket request releases its worker before the next query; if the audit abandons a worker because of its overall deadline or external cancellation, collection ends and admits no subsequent logical query. The process-wide WorkerBudget retains the permit until that worker actually exits.

A logical query may perform existing guarded reauthentication/replay. Do not call a 10-second connect/read inactivity timeout a 10-second worker lifetime. An already admitted request, login or replay can outlive cancellation. This plan does not retrofit a global pre-send cancellation policy into every existing client. It guarantees prompt cancellation of the caller's wait, no new AP-audit query/page admission, ignored late results, and the existing physical-worker bound. Tests must distinguish those guarantees from impossible instantaneous network cancellation.

| Initial policy | Value |
|---|---:|
| logical data-query cap | 64, with baseline/follow-up allocation accounted separately |
| pages per history source | 20 |
| examined event rows | 6,000 |
| retained matching events | 200 |
| retained client records | 128 |
| topology traversal | 16 hops plus visited-node cycle detection |
| per-attempt connect/read timeout | at most 10 seconds and remaining admission allowance |
| snapshot-only internal caller budget | 90 seconds |
| sampled internal caller budget | requested interval + 70 seconds, at most 250 seconds |
| target freshness threshold | 180 seconds, reported as policy |
| tolerated future timestamp skew | 5 seconds, reported as policy |
| controller text field / event message | 512 / 2,048 characters |
| encoded structured report ceiling | 512 KiB |

These are centralized immutable policy defaults with deterministic test overrides. Logical and wire counts are labelled separately. Authentication/replay and worker waiting can consume time; recheck feasibility after baseline receipt. The MCP outer timeout includes earlier queue waiting and always wins. No server timeout changes are performed automatically.

One sampling slot is a local scheduling priority, not a reserved global worker. Do not start optional work whose nominal allowance crosses the due sample time. A busy/abandoned global worker pool can delay or prevent the sample; record due, dispatch and receipt, then report missing/late evidence accurately. No automatic extra sample is taken to turn a stale result green.

At facade entry, derive the internal absolute deadline from the earlier of the policy allowance and AnyIO's current effective outer deadline, subtracting five seconds for finalization. Convert the remaining backend-clock duration into the injected clock's monotonic domain; do not subtract two unrelated clocks directly. The installed AnyIO implementation was checked: the outer deadline remains visible after an await, and an unbounded context reports infinity. Before I/O, a sample that cannot fit its requested wait plus twenty seconds of minimum collection/finalization allowance fails with a TIMEOUT explanation. Recheck after baseline receipt; if baseline latency has consumed the reservation, retain the baseline and report the sampled section unavailable instead of taking an early sample.

Internal overall expiry after a usable baseline can return an immutable partial report with `execution=deadline`. Before a baseline, it is an error. External cancellation propagates; MCP may not deliver any report. CLI prints a concise interruption message and exits 130; this release does not promise a partial report after Ctrl-C. Already accepted evidence is not mutated by a late worker, but no public checkpoint/snapshot-sink interface is added solely for tests.

## 6. Collection timeline and history

1. Validate request locally, set monotonic internal deadline, read `stat/device` once, select/pin the AP and record baseline receipt.
2. Read client/static/attachment facts sequentially within budget. Reuse the device list for topology and AP/switch owners. Do not call per-device helpers that fall back to the original record as a “fresh” sample.
3. If sampling was requested, prioritize one follow-up `stat/device` query at or after baseline receipt + interval. It is the only second device query for all evaluators. If insufficient time/capacity remains, record the reason; do not silently shorten the requested interval.
4. **Fetch history after the final accepted snapshot**, using one bounded window ending at that receipt time and beginning `history_hours` earlier. This deliberately includes events during the sampling interval; a pre-baseline-only history fetch would miss them. Static reads can fill the wait; history is not redundantly fetched twice.
5. Normalize/evaluate the accepted evidence and finalize a safe, bounded report. Source timestamps remain independent; the report does not imply an atomic cross-endpoint snapshot.

History supports the existing modern system-log query families and bounded legacy reads. Extract reusable query/page-decoding constants and pure matching helpers where appropriate; do not run the whole synchronous `collect_events()` loop inside one abandoned worker. Characterize any extracted existing helper before moving it; preserve other tools' behavior.

Source inventory is explicit: mandatory legacy `GET stat/device` (baseline and optional follow-up); best-effort `GET stat/sta`, `rest/wlanconf`, `rest/portconf`, `rest/networkconf`, `stat/health`, `stat/sysinfo`; v2 `GET apgroups`; documented Integration API info/sites/device listings and details only for requested attachment/destination capabilities; legacy `POST stat/event`, `GET list/alarm`, and v2 system-log POST queries for `device-alert`, `admin-activity`, `update-alert`, `client-alert`. Every source consumes the shared logical-query budget. Authentication calls are not mislabelled as data reads. A response envelope is validated before its rows are extracted; malformed data is Unknown, never an empty Complete source. Alarm timestamps are filtered locally because that endpoint is not time-filtered.

Stop conditions are endpoint exhaustion, page/query/row budget, deadline, malformed envelope, repeated page or source failure. Track examined, unique, matching and retained counts separately. Prefer explicit event IDs; otherwise fingerprint normalized source/time/event/subject fields for repeat detection. Preserve source identities when deduplicating cross-source observations. A later-page error is Partial if prior usable rows exist; a failure before any usable rows is Unknown. Optional 403/unsupported endpoints do not erase other sources; authentication failure of the shared controller remains fatal.

Decode target visits from structured event fields: explicit AP for connected/disconnected events, explicit from/to AP for roam events, with site and normalized client address. A raw text mention or client-matched event alone is not a visit. Configuration changes are invalidating evidence only for affected subjects/metrics. Incomplete retention cannot prove no intervening reconfiguration; expose that limit without making every mathematically continuous interval unusable.

## 7. Sampling and normalization rules

Parse integral counters without a float round trip. Accept nonnegative integers and decimal digit strings; accept finite integral numeric values only when their exactness is known. Reject booleans, negative/fractional/nonfinite values. Decimal strings above 2^53 remain exact integers. Do not reuse helpers that zero-fill missing values.

For every metric:

- Pin site/owner MAC; verify online state and sane observation timestamps relative to each response.
- Require advancing owner `last_seen`, not merely another HTTP response. AP metrics use AP time; switch metrics use switch time.
- Uptime regression or changed boot identity takes precedence over counter regression. Normal increasing uptime is expected. A counter regression is unavailable, not an assumed wrap or count-from-zero interval.
- Radio/VAP keys use owner + explicit radio/band + BSSID + WLAN identity. Duplicate keys are unknown. ESSID alone and table position are never identity. Missing BSSID/necessary identity yields unknown for that metric.
- Changed BSSID, radio, channel, width or known relevant reconfiguration invalidates the affected interval. Keep stable unrelated bands/ports.
- Validate each metric's required counters independently. Missing retry counters need not erase independently valid byte counters. A row may be Partial with some valid measurements.
- Positive packet delta and zero retry delta → measured ratio 0%. Both deltas zero → known zero activity, ratio null. Zero packets with positive retry attempts → `inconsistent_counters` for that ratio.
- Retry-attempt ratio is `100 * delta_retries / delta_packets`; it may exceed 100 and is not packet-loss probability. Aggregate only compatible valid intervals by summed numerator/denominator, never mean percentages. Mark partial coverage and avoid aggregate rates across mismatched owner time intervals.

Use explicit band aliases (`ng`/`2g`, `na`/`5g`, `6e`/`6g` and documented equivalent labels); never infer band from a channel number. `ax` alone does not prove 6 GHz. `be` proves observed Wi-Fi 7 operation, not active MLO. Same MAC/site plus explicit 6 GHz evidence establishes observed capability. Randomized addresses or identical hostnames are not merged. Counts from partial visitor history are lower bounds, not peak/concurrent demand.

## 8. Complete upgrade evaluation

### Catalogue

Use YAML loaded with `importlib.resources` and validated typed models. YAML matches existing package/cache conventions; JSON remains appropriate for planning/test data. Verify the resource in a built wheel and ensure a catalogue-only edit is covered by cache keys. Exact aliases are versioned and duplicate/conflicting aliases invalidate the catalogue. Unknown current/candidate models affect only their relative comparison facts; observed audit data remains usable.

Initial vendor facts, from the Ubiquiti technical pages retrieved 2026-10-29:

| Field | U6-Pro | U7-Pro |
|---|---|---|
| bands / streams | 2.4 GHz: 2; 5 GHz: 4 | 2.4 / 5 / 6 GHz: 2 each |
| Ethernet maximum | 1,000 Mb/s | 2,500 Mb/s |
| vendor power wording / device maximum | PoE / 13 W | PoE+ / 21 W |
| advertised coverage | 140 m² | 140 m² |
| minimum Network version | 6.0.45 | 8.0.28 |

Sources: `https://techspecs.ui.com/unifi/wifi/u6-pro` and `https://techspecs.ui.com/unifi/wifi/u7-pro`. Store URL, verified date and provenance per used claim. The coordinating agent verified the retained primary-source text when preparing this plan; [catalogue-evidence.json](../plans/ap-room-audit/catalogue-evidence.json) records those facts, dates, URLs and text hashes. Worker C owns an offline acceptance fixture comparing the bundled catalogue with that verified record; CI does not require a temporary source file or a live website. Later claim changes require renewed recorded vendor verification. Do not infer IEEE supply standards or PSE reservation watts from these labels/device-consumption numbers. Populate separately sourced rules, otherwise Unknown. Do not use marketing PHY maxima in speed arithmetic. Catalogue/firmware/application age and rule gaps are visible; there is no runtime refresh.

### Feature groups

| Group | Required evidence | Does not depend on |
|---|---|---|
| adoption / power | exact candidate, Network minimum, applicable supply family, enabled power, per-port delivery limit, comparable total budget | multi-gig, 6 GHz or MLO being enabled |
| existing WLAN continuity | enabled SSID, candidate-supported current band(s), selection/group action, network/VLAN path and compatible security | new 6 GHz service |
| multi-gig opportunity | candidate and switch capability, effective port settings, known path limitations; cable/post-install negotiation stays a caveat | WAN exceeding gigabit |
| 6 GHz | candidate support, known version/radio/security/PMF/regulatory requirements and WLAN selection | MLO |
| MLO | verified feature rule, relevant firmware/client/configuration prerequisites | being necessary for ordinary Wi-Fi |
| mesh continuity | current dependency graph and verified radio/peer compatibility, with historical dependencies labelled separately | historical former children still being current |

Default comparison intent is **a new replacement device on the same known attachment**. Its future MAC and installed firmware are unknown. Selected AP groups produce an explicit “add replacement after adoption” action; never mark a hypothetical device as already a member. Optional InstallationIntent can identify an already adopted replacement or an intended destination, firmware and physical setting. Exact replacement identity permits a real membership check; an unobserved identity remains a caller assertion. A destination enables a bounded path-to-that-destination analysis, not an application-throughput prediction. Mounting/environment requirements are evaluated only against verified catalogue facts; absent facts remain Unknown. No interactive questionnaire is required. All four goals are always reported, so no objective-selection parameter is necessary.

Reuse `effective_port_settings` for override→profile→table precedence. Keep negotiated, configured and hardware rates distinct. Do not decode opaque `speed_caps` bits or infer cable capability from a currently gigabit AP. Use documented Integration API capability where present. Limit traversal, detect cycles, and retain incomplete-path reasons.

Power requirements distinguish port standard, configured enablement, per-port maximum and total available budget. Reclaim only the removed AP's proven measured draw at its exact supplying port. Never subtract the old model's nameplate watts from measured total consumption. PSE/PD boundaries must match or have a verified conversion/reservation rule; otherwise projection is provisional/Unknown. A measured-load projection is not a worst-case future guarantee. Keep current mesh descendants and historical former associations separate.

Per-SSID security/version/regulatory rules are data with provenance. Missing fields/rules yield Unknown; do not derive readiness from SSID names or enablement alone. MLO-disabled changes only the MLO group. A 1 Gb/s forced profile is a multi-gig prerequisite action, not proof basic adoption fails.

Goal outcomes are **ObservedOpportunity / NoObservedOpportunity / Unknown**, with factual qualifiers. No observed opportunity never means no capability. Hardware coverage claims are not measured room coverage; stream reductions are tradeoffs, not predicted slowdowns. Historical WAN tests carry date/age/status. Value is NotAssessed without price, InsufficientEvidence with price alone, and WithinBudget/ExceedsBudget only for comparable currency; unknown delivery/tax means the quote is not a delivered total. A quote already above budget can be ExceedsBudget despite unknown positive additions. No ROI, predicted gain, purchase recommendation or universal reliability claim is emitted.

## 9. Serialization, output limits and failure contract

Strip raw source evidence before normalization and accumulate all removed paths, including examined-but-not-displayed rows. Project named facts only. Redact error/free text with the existing utilities and known secret-value protections. Final safe construction reconstructs the typed report from its stripped JSON view so both CLI and normal MCP serialization emit the same safe fields. Render controller labels as escaped text, including markup/newlines/control characters.

There is no existing global MCP result cap to rely on. This audit owns its field/row/512-KiB budget. Determine findings and requirements before display clipping. Retain compact proof-index entries for each emitted finding. Omit least-relevant history detail first, then optional client detail; never silently drop target identity, section status, known requirement failure or omitted counts. A reference to omitted detail points to an explicit clipped marker. If mandatory summary cannot fit an injected tiny budget, return a safe `RESULT_TOO_LARGE` tool error, not malformed/truncated JSON or a falsely complete report.

| Event | CLI | MCP |
|---|---|---|
| completed report, including optional gaps/findings | 0, report | successful structured report |
| internal deadline with baseline | 1, partial report (`execution=deadline`) | successful structured partial report |
| no baseline / not found / non-AP / auth / read-only violation | 1, safe error | specific existing ToolError category |
| invalid arguments / ambiguous exact selector | 2 | INVALID_PARAMETERS with bounded candidates where useful |
| Ctrl-C / external cancellation | 130, interruption message | cancellation propagates; no guaranteed report |
| MCP outer timeout | not applicable | existing TIMEOUT envelope |
| mandatory output cannot fit | 1 | RESULT_TOO_LARGE; add category only if no suitable existing one |

CLI progress uses stderr; JSON stdout contains exactly one valid document on report outcomes. Help performs no credential lookup or controller read. The tool is read-only and `idempotent: false` because repeated sampling is a different observation. It does not enter the no-argument `diagnose all` registry.

## 10. TDD, parallel ownership and completion

The implementation plan specifies vertical RED→GREEN→refactor steps, beginning with one real guarded snapshot through both surfaces. Freeze the documented contract and implement only the minimal shared typed shell needed by that tracer; do not write all tests or all future implementations at once.

After the tracer and adapter safety tests pass:

- **Worker A:** read adapter, collector and history, plus their tests.
- **Worker B:** sampling and client evidence, plus their tests.
- **Worker C:** catalogue, attachment, WLAN and upgrade evaluators, plus their tests.
- **Orchestrator/integrator:** common request/evidence/report/protocol types, composition, renders, CLI/MCP, shared existing helpers, packaging/docs and integration.

Workers use synthetic immutable inputs and the public protocols; they can proceed before other workers' production adapters are finished. Changes to a shared contract go through the integrator. No two workers edit the same production file concurrently. Integrate each working behavior promptly, then run cross-module contracts. Parallelize independent review/testing after integration, not dependent red/green steps.

Completion requires all sampling and upgrade scenarios, input/source/transport/output failure cases, CLI/MCP schema/parity, safe rendering, installed-wheel catalogue loading, docs, lint, types and the full offline coverage gate. A future read-only live sampled comparison is an acceptance check when implementation is authorized and the controller is available. This planning task does not run that future check. If it is blocked at implementation completion, record it as outstanding rather than silently claiming live validation.
