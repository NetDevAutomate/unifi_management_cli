# Council arbitration and verification record

29 October 2026. This is a planning record; it does not claim implementation or live acceptance.

## Work performed

Three local agents independently inspected sampling/collection, upgrade evaluation and TDD/surface integration. They then produced 12 sampling cases, 16 upgrade cases and a contract/ownership audit. The orchestrator checked the source claims, selected a single architecture and resolved conflicting proposals.

Two gateway council rounds followed:

| Round | Independent reviewers | Judge | Material outcome |
|---|---|---|---|
| Architecture | GPT-6.1 Sol, Claude Opus 5.5, Mistral Large 3 | Claude Fable 5.1 | Changes requested: tighten time/identity/source/serialization contracts and settle the exploratory alternatives |
| Plan validation | GPT-6.1 Sol, Claude Opus 5.5 | Claude Fable 5.1 | Changes requested: remove circular worker-test dependencies, fix scheduler ownership, freeze consumed input types and strengthen late-result/provenance tests |

All seven gateway calls completed. Each round's reviewers received the same input independently; only the judge saw all answers, with anonymized member labels. The model ratings changed between rounds: they describe the usefulness of those answers, not general model rankings. The orchestrator did not accept a finding merely because reviewers agreed or a judge called it confirmed.

Raw inputs, individual reviews, judgements and run metadata remain under gitignored `reports/ap-room-plan-2026-10-29/`. The final documents include corrections made after the reviewed copies; the archived judgements therefore apply to their exact input revisions, not to the corrected plan verbatim.

## Resolved decisions

| Finding / alternative | Arbitration and final location |
|---|---|
| Three controller queries per audit vs global worker/resource constraints | One awaited logical query per audit. Parallel development remains three worker lanes. Design §5; plan T2/T11. |
| Instant cancellation vs synchronous auth/replay | Promise cancellation of caller wait, no subsequent logical query admission and ignored late results. Already-admitted auth/replay may finish under the existing worker bound. No invasive global pre-send redesign. Design §5. |
| Per-request timeout called a hard wall-clock cap | Explicit connect/read inactivity timeout, separate internal/outer caller deadlines, with remaining-time conversion between clock domains. Installed AnyIO effective-deadline behavior was checked locally. |
| Default MCP timeout minus a fixed allowance | Effective outer remaining deadline is used at facade admission; impossible sampling fails before reads; baseline delay triggers a second feasibility check. Design §5. |
| `to_json_dict` assumed to run automatically in MCP | Shared service reconstructs a typed report from its stripped JSON view; both serializers then emit identical data. Design §4/§9; T1/T10. |
| Fuzzy selectors | Exact name/MAC/IP, then pinned site/MAC identity. Request bounds precede reads; ambiguity resolution necessarily follows inventory. |
| Missing counters / resets / channel changes | Strict exact parsing, metric-specific validity, explicit reset/change reasons and owner-specific time. Unknown retry facts do not erase valid packet metrics. |
| History fetched before sampling could miss interval changes | One bounded history window ends at the final accepted snapshot. Query exhaustion, retention coverage, match clipping and output clipping stay separate. |
| Per-band percentage aggregation | Compatible intervals use summed numerator/denominator; no mean of percentages, clamping or packet-loss inference. |
| JSON vs YAML / diagnostics vs analysis / parameter variations | One authoritative contract: `diagnostics/ap_room`, sourced YAML catalogue, `ap`/`history_hours`, 0 or 30–180 s sampling and the eight documented binding arguments. |
| Upgrade intent unreachable from the request | Optional typed InstallationIntent added. Default remains a new replacement on the known attachment; caller assertions and unknown future facts are labelled. All four goals are always reported, so no objective selector is needed. |
| Live testing allegedly required during planning | Rejected. The plan schedules a future read-only acceptance check when implementation is authorized; no network operation is executed by writing the plan. Outstanding live validation must be disclosed. |
| Worker tests required T9 before T7/T8 could pass | Added evaluator-level public helpers. C introduces its pure UpgradeEvaluator/reduction at T7, grows it at T8; T9 integrates the real auditor. |
| T6 catalogue tests required the T7 evaluator | Final local review caught this second cycle. Raw catalogue facts stay in T6; tradeoff/readiness cases move to T7 and current-health preservation to T9. |
| B assigned A's scheduler | Scheduling now belongs exclusively to A/T3. B evaluates typed snapshot pairs only. Integrator ownership before/after fan-out is explicit. |
| Input DTOs existed only by implication | T2 explicitly freezes all consumed evidence types and constructor-based fixture builders before fan-out. A/B/C can test against those types independently. |
| Late-result invariance asserted where no report exists | T11 now tests an optional BlockedReply across an internal deadline, retaining a partial report and proving it unchanged after worker release. No external-cancel checkpoint API is introduced. |
| Unverifiable reference to temporary vendor snapshots | The verified factual record is included as `catalogue-evidence.json`; C owns the offline comparison fixture. CI never depends on a temporary source file or current website. |

The architecture round's Mistral answer contained several unsupported claims about identity handling, nonexistent fields and helper names. These were rejected rather than incorporated. Likewise, the final round's blanket approval missed the real T7/T9 and scheduler-ownership contradictions; the specific counterarguments were accepted and fixed.

## Verification

- 28 unique planning cases validated as strict JSON, with fixture/catalogue references and canonical feature IDs.
- Fourteen valid sampling metric rows independently checked using exact integer/Decimal arithmetic, including counters above 2^53, owner-specific intervals and a retry-attempt ratio above 100%.
- Replacement power, currency difference and eight-day WAN-age arithmetic checked.
- Primary vendor facts compared with the retained technical-page text; sources/dates/hashes recorded without copying credentials or live network telemetry.
- Python code examples syntax checked, Markdown fences paired and local artifact links resolved.
- Repository documentation checks: `tests/test_docs_consistency.py` and `tests/test_cli_documentation.py` — 57 passed.
- Final source-agent review found the remaining catalogue/evaluator dependency cycle; it was corrected as recorded above.

Feature implementation tests and live acceptance have not been run because production implementation has not started. The bearer used for the council remained in the temporary worker's memory; no credential was stored in planning artifacts or a disk cache.
