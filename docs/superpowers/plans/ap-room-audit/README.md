# AP room audit planning data

These files specify behaviours for the complete implementation plan. They are not production telemetry or a claim that the feature has been implemented.

- `sampling-cases.json`: 12 synthetic sampling/collection scenarios (S01–S12).
- `upgrade-cases.json`: 16 synthetic/client/hardware comparison scenarios; vendor claims and synthetic feature rules use separate namespaces.
- `catalogue-evidence.json`: public U6-Pro/U7-Pro facts checked against retained primary-source text, with source URLs, verification date and hashes.

Each case supplies input and a literal expected semantic result. The implementation tests translate the input into public reader/evidence/request types and inspect public output. Fixture loading and output projection must not compute domain answers, fill missing requirements from expected values or inspect private evaluator methods.

Implement one case at a time: add the test, observe the intended failure, write the minimum implementation, get green, then refactor. The JSON is a backlog of behaviours, not an instruction to create every failing test first. Final acceptance activates all 28 cases plus the interface/adapter/edge cases listed in the plan.

## Arbitrated corrections to the source-agent drafts

- S03 preserves the valid packet interval (600 packets / 100 s = 6 packets/s); only retry-dependent facts are unavailable. Subject interval and individual measurement validity are separate.
- S11 collects history after the second snapshot, ending at epoch 1793275304. Its optional source timeout has exited the worker before subsequent queries. Requested history starts exactly 24 hours before the final capture.
- S12 tests external cancellation and reader/worker boundaries without introducing a public checkpoint API. It forbids new logical queries, while an already admitted authentication/replay may complete. “Responses accepted” means delivered through the reader seam to the auditor, not an assertion on a hidden report builder.
- Upgrade feature IDs are canonical snake case: `adoption`, `existing_wlan`, `multigig`, `six_ghz`, `mlo`, `mesh`. Requirement reasons retain their explicit semantic codes.
- Replacement identity/firmware/destination/physical context in semantic upgrade inputs maps to the optional InstallationIntent or to explicit typed fixture evidence. Caller assertions remain distinguishable from observed controller facts.

The sampling fixture's `band` and `channel_width_mhz` are explicit test facts, not a claim about universal controller payload keys. Production normalization must use supported actual aliases and retain Unknown for absent fields. Never infer 6 GHz from channel number alone.

## Data conventions

MACs use the synthetic `02:00:00:…` range; addresses use documentation networks. Counter strings above 2^53 deliberately test exact integer parsing. All timestamps are UTC. The noon baseline is a synthetic test time, not a live observation.

An upgrade case either supplies `input`, or a `fixture` name with optional `set` replacements. Expand a fresh deep copy for each test. Dotted-path replacement changes only the specified value; it does not merge clients or derive readiness. The `TEST-AP` rules and its 21 W PSE reservation are synthetic, distinct from the real U7-Pro's 21 W device-consumption specification.

The power oracle is explicit: 100 W budget, 80 W observed total, 10 W proven removed-device draw, and 21 W comparable reservation yield 70 W other load, 91 W projected total and 9 W remaining. Change the demand boundary to PD without a verified conversion rule and the total/remaining projection becomes Unknown. The WAN-age case is exactly 691200 seconds. Currency mismatch prevents subtraction or exchange-rate inference.
