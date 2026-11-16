# Audit and compare rooms' access points

`unifi-mapper diagnose room` (an alias for `unifi-mapper diagnose ap-room`) and the MCP tool
`audit_ap_room` produce the same structured report for one AP. They collect controller
evidence and, when requested, compare a replacement model against independent
prerequisites. `unifi-mapper diagnose compare-rooms` and `compare_ap_rooms` compare
observations of two actual APs. These reports do not measure room coverage, predict a
speed gain or make a purchase recommendation.

All controller access uses the shared read-only transport. The audit reads existing
telemetry, configuration and history; it never starts an RF scan, speedtest, ping, SSH
session, client reconnect, provisioning action or configuration change. The audit itself
does not save files. The MCP server's normal call log still applies.

## Start with a snapshot

```bash
unifi-mapper diagnose ap-room "Office AP"
unifi-mapper diagnose room "Office AP" --json
```

Use an exact adopted AP name, MAC or IP. Names match in full without regard to case; MACs
and IPs are normalized. There is no substring or model-name lookup. If several devices
share the name, use the exact MAC. Once resolved, the audit follows that site's AP MAC
rather than looking the name up again.

The default requested history window is 24 hours. Set `--history-hours` to an integer from
1 to 168. A requested window is not a promise that the controller retained that history.
The current implementation reports retention coverage as `"Unknown"`, including when all
available pages were read.

## Add one passive sample

```bash
unifi-mapper diagnose ap-room "Office AP" --sample-seconds 60 --history-hours 48 --markdown
```

`--sample-seconds 0` is the default snapshot mode. An integer from 30 to 180 requests one
follow-up device snapshot; all sampled metrics use the same baseline and follow-up pair.
The wait is relative to receipt of the initial snapshot and useful reads can happen during
it. The audit takes no continuous series and does not schedule future runs.

Each interval metric carries its own validity, reason, elapsed time and evidence
references. Missing counters, a reset, stale or inconsistent owner telemetry, or a changed
attachment can leave a metric `"Unknown"`. Missing values are not treated as zero. A short
interval does not establish peak demand, and channel utilization alone does not prove
congestion.

## Compare two actual APs

```bash
# Two observed APs with the default 24-hour requested history
unifi-mapper diagnose compare-rooms "Office AP" "Reference AP"

# Share one baseline and one follow-up snapshot across the pair
unifi-mapper diagnose compare-rooms "Office AP" "Reference AP" --sample-seconds 100 --json

# The same comparison through the room shortcut
unifi-mapper diagnose room "Office AP" --compare-ap "Reference AP" \
  --history-hours 48 --sample-seconds 100 --markdown
```

Both selectors use the exact adopted AP name, MAC or IP rules above, and must resolve to
different APs. A room label or a model name is not a substitute for an AP's identity.
The actual models can be absent from the capability catalogue: this comparison uses
observed evidence and makes no replacement assessment.

`--sample-seconds 0` gives snapshots; 30–180 seconds requests a shared baseline and
follow-up read, with one sampling wait for both APs. The compact report keeps each AP's
observed bands, radios, associated client count, uplink state, freshness and source
coverage. Partial client counts are lower bounds. Interval metrics retain their validity,
reasons, units and each owner's measurement window. A numeric difference is emitted only
for compatible valid observations with matching owner windows; it is the reference AP's
value minus the first AP's value.

Each side records any detail omitted by its underlying audit in `upstream_truncation`.
The comparison's own `truncation` records further omissions. Its structured and rendered
reports are bounded to 64 KiB; omitted optional detail is explicitly marked.

The shared controller reads do not imply identical device observation times. Different
clients, traffic, channels and locations prevent a controlled speed or coverage benchmark,
and a short sample does not identify the better AP or establish peak demand.

`--compare-ap` cannot be combined with `--compare-model` / `--compare`, caller client
inclusions, price, budget or installation options. Use `--compare-model` when assessing
a proposed replacement; use `--compare-ap` or `diagnose compare-rooms` when comparing
two APs that already exist in the controller.

## Compare a replacement model

```bash
unifi-mapper diagnose ap-room "Office AP" --sample-seconds 60 --compare-model U7-Pro \
  --include-client aa:bb:cc:dd:ee:ff \
  --price GBP:185.00 --quote-date 2026-10-29 \
  --price-includes-tax --price-includes-delivery --budget GBP:200.00 \
  --replacement-mac 02:00:00:00:00:07 --candidate-firmware 8.3.2 \
  --lan-destination 02:00:00:00:00:20 --mounting ceiling --environment indoor --json
```

`--compare U7-Pro` is an alias for `--compare-model U7-Pro`. Both expect an exact
catalogue model or alias, rather than the name of an adopted AP.

The price, date, firmware and identities above are examples of caller inputs. Supply your
own values; the audit does not discover a current market price or assume that an intended
installation was observed.

The comparison keeps the existing WLAN, multigig LAN path, 6 GHz, MLO, mesh, power and
physical-installation prerequisites separate. Each requirement is `"Met"`, `"NotMet"`,
`"Unknown"` or `"NotApplicable"`; the feature result can be `"Ready"`, `"NotReady"`, `"Unconfirmed"`
or `"NotApplicable"`. Read the requirements behind each result. A known link rate or PoE
label cannot establish every part of a replacement's readiness.

`--include-client` is repeatable for up to 20 distinct MACs. The report separates clients
currently associated with this AP, clients with structured evidence of a recent visit, and
clients included by the caller. A caller inclusion is not evidence of association, room
location, Wi-Fi 7 support or 6 GHz capability. Recent visitor counts do not represent peak
concurrent clients.

`--replacement-mac` supplies the candidate AP's identity for checks such as explicit AP
group membership. `--candidate-firmware` supplies the intended version.
`--lan-destination` supplies an exact destination client MAC for the LAN path assessment.
`--mounting` accepts `ceiling` or `wall`; `--environment` accepts `indoor` or `outdoor`.
These assertions do not fill missing catalogue rules.

Money uses `CURRENCY:AMOUNT`, such as `GBP:185.00`, with a three-letter currency and an
exact nonnegative decimal amount. `--quote-date`, the tax flags and the delivery flags
require `--price`. Omitted tax or delivery flags mean unknown, not included. The value
assessment compares only caller-supplied quote and budget amounts in matching currencies;
there is no currency conversion. A quote above the budget is `"ExceedsBudget"`. A quote at or
below it is `"WithinBudget"` only when tax and delivery are explicitly included; otherwise
the evidence remains insufficient. A missing quote is `"NotAssessed"`.

### Bundled capability catalogue

The catalogue is package data loaded offline through `importlib.resources`, so it works
from an installed wheel as well as a checkout. Its current exact identifiers are:

| Model | Additional exact alias | Recorded verification date |
| --- | --- | --- |
| `U6-Pro` | `UAP6MP` | 2026-10-29 |
| `U7-Pro` | None | 2026-10-29 |

The entries record basic hardware claims such as bands, per-band stream counts, Ethernet
maximum, power label and maximum device consumption, minimum Network version and
advertised coverage. Their provenance records the source URL, verification date and,
where available, a digest of the retrieved source text. The report retains the catalogue
digest and age information; these are recorded facts, not a live refresh.

The current entries do not provide the detailed firmware/security/region rules needed to
confirm 6 GHz or MLO, compatible mesh peers, supported physical installations, or all
power-supply and reservation requirements. Those missing dimensions remain `"Unknown"`;
being present in the catalogue does not mean every feature is ready. An unknown model or
alias returns `MODEL_NOT_IN_CATALOGUE`, without a guessed fallback. Advertised coverage
does not measure coverage through your room's walls.

## Read the single-AP report

Plain text and `--markdown` are summaries; `--json` carries all report fields.
`--json` and `--markdown` are mutually exclusive.

| Field | What to inspect |
| --- | --- |
| `target`, `capture` | Pinned AP identity and the device snapshots actually accepted |
| `sources` | Status, time window, pages, examined/matching/retained counts and why collection stopped |
| `clients` | Current associations, demonstrated recent visitors and caller inclusions, kept separate |
| `history` | Retained relevant rows, omissions and unknown controller-retention coverage |
| `sampling` | Current radio observations and per-metric interval validity |
| `attachment`, `wlans` | Observed path, power and WLAN context with scoped requirements |
| `wan` | Existing WAN observations with a timestamp and age when supplied; not a new speedtest |
| `comparison` | Optional candidate capabilities, prerequisites, and speed/coverage/reliability/value assessments |
| `findings`, `evidence` | Explanations and the evidence IDs supporting them |
| `truncation`, `sanitised_paths` | Omitted detail and paths where unsafe or secret content was removed |

`"Complete"` describes the available source or assessment, not proof that every event in the
requested period exists. `"Partial"`, `"Unknown"` and `"NotRequested"` are meaningful outcomes.
A historical WAN result does not establish current internet capacity. A recent change
can limit how representative the sample is; timing alone does not prove it caused a
disconnect.

## Limits and interruption

The default policy permits at most 64 logical queries, 20 pages per history source, 100
rows per history page and 6,000 examined history rows across the audit. It retains at most
200 history detail rows and 128 client detail rows, and bounds topology traversal at 16
hops. It also bounds text and the single-AP canonical structured report at 512 KiB. Optional detail
can be omitted while evidence references and conclusions remain; if the required report
cannot fit, the audit returns `RESULT_TOO_LARGE`. Inspect the omission and stop-reason
fields rather than interpreting a short report as an empty history.

A snapshot has a default allowance of 90 seconds. A sampled audit has the requested
interval plus 70 seconds, capped at 250 seconds. Five seconds are reserved for
finalization, and the caller's earlier deadline can shorten the allowance. Each admitted
read has a nominal 10-second attempt timeout bounded by the remaining allowance.

These limits end the caller's wait, not every underlying network activity. A read already
admitted to a worker, including an authentication refresh or replay, can complete later;
its late result is discarded, and it keeps its worker permit until it finishes. No new
audit query is admitted after its deadline.

If the collection deadline expires after the initial inventory was accepted, the report
contains the accepted evidence and `execution: deadline`; the CLI prints it and exits 1.
Before an inventory is accepted, a timeout returns an error. A finished report exits 0
even if it contains warnings or unknown prerequisites, so the exit code is not an
all-clear verdict. Invalid inputs exit 2. Ctrl-C exits 130 with an interruption message;
this command does not promise to print a partial report after cancellation.

The default MCP server deadline is 270 seconds. Keep the client's timeout above the
server's so the server can deliver its result or error. A sampled call whose available
deadline cannot fit the requested interval and collection allowance is rejected before
collection. The earlier server deadline can also return the normal MCP `TIMEOUT` error.

## MCP arguments

### Actual AP comparison

Call `compare_ap_rooms` directly on the direct surface, or use `execute_tool` with
`tool_name: "compare_ap_rooms"` and these arguments in `params`:

```json
{
  "ap": "Office AP",
  "reference_ap": "Reference AP",
  "history_hours": 24,
  "sample_seconds": 100
}
```

`ap` and `reference_ap` are required. `history_hours` defaults to 24 and accepts 1–168;
`sample_seconds` defaults to 0 and also accepts 30–180. There are no price, catalogue-model,
client-inclusion or installation arguments. The result contains compact `left` and `right`
observations, a shared `capture`, paired `metrics`, per-AP `sources`, `evidence` and explicit
`limitations`. Inspect `execution` and metric reasons before interpreting differences.

### Single AP and replacement model

Call `audit_ap_room` directly on the direct surface, or call `execute_tool` with
`tool_name: "audit_ap_room"` and these arguments in `params`:

```json
{
  "ap": "Office AP",
  "history_hours": 48,
  "sample_seconds": 60,
  "compare_model": "U7-Pro",
  "include_clients": ["aa:bb:cc:dd:ee:ff"],
  "price_quote": {
    "amount": "185.00",
    "currency": "GBP",
    "quoted_at": "2026-10-29",
    "includes_tax": true,
    "includes_delivery": true
  },
  "budget": {"amount": "200.00", "currency": "GBP"},
  "installation": {
    "replacement_mac": "02:00:00:00:00:07",
    "candidate_firmware": "8.3.2",
    "lan_destination": "02:00:00:00:00:20",
    "mounting": "ceiling",
    "environment": "indoor"
  }
}
```

Only `ap` is required. The other seven arguments use the CLI defaults described above;
`include_clients` defaults to no caller inclusions, and comparison, price, budget and
installation default to absent. Monetary amounts must be decimal strings or integers,
not floating-point JSON numbers. `price_quote` also accepts an optional `supplied_at`
timestamp with an explicit time zone; it does not replace `quoted_at`.

Both tools use controller credentials, are read-only and are marked non-idempotent because
they can sample changing counters. A deadline partial report is still a returned report:
inspect `result.execution` inside the normal `{"ok": true, "result": ...}` envelope.
For general transport errors and timeouts, see the [MCP server guide](../mcp-server/MCP_SERVER_GUIDE.md#errors).
