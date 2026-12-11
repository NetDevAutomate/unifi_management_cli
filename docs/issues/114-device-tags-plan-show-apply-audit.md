---
title: "Device tags: a planned taxonomy, saved as a file, shown in colour, applied idempotently and audited"
date: 2026-10-30
status: open, decision needed
severity: medium
components: [tags (new), core/utils/client, typer_cli, mcp/manifests, mcp/parity, docs]
found_by: feature request, planned by a three-model council (architecture/safety, API/concurrency, operator UX/TDD)
---

# Device tags: plan, show, apply, audit

Nothing in this record is built. It is the design the work implements, so the work has a
finish line before it starts. It merges three independent plans; where they disagreed, the
choice and the reason are recorded under "Council decisions".

## Problem

The controller has device tags, but nothing here reads or writes them, and there is no agreed
taxonomy. An operator cannot answer "which devices are in the loft", "which switches can feed
PoE++" or "is what I planned actually on the controller" without clicking through the UI.

## What the controller offers (partly unverified)

| API | Call | Notes |
|---|---|---|
| v2 | `GET v2/api/site/{site}/device-tags` | `[{_id, name, member_device_macs}]` |
| v2 | `POST v2/api/site/{site}/device-tags/device-tag-assignment/{mac}` | `{device_tag_additions, device_tag_removals}`: a per-device delta, no read-modify-write |
| classic | `GET/POST rest/tag`, `GET/PUT/DELETE rest/tag/{_id}` | `{name, member_table}`; PUT replaces the whole member list (lost-update race) |

Facts that shape the design:

- A tag is a flat name on a whole device. There is no colour, no category and no per-port tag.
  The namespace has to live in the name, and colour is local presentation only.
- Port type, PoE class and STP role are port facts. As tags they can only be device-level
  summaries, derived from `stat/device`, never hand-assigned (or audit means nothing).
- Unverified until a live read: v2 create/rename/delete, name length and character set,
  uniqueness and case rules, the X-CSRF requirement on writes, whether `rest/tag` still answers
  (ubntwiki saw `api.err.Invalid` on 7.1.66), Integration API support.
- Tags with `attr_no_edit` or `attr_no_delete` are the system's; they are never touched.

## Taxonomy

Grammar: `<ns>:<value>`. `ns` is `[a-z]{2,8}`, `value` is `[a-z0-9][a-z0-9.-]{0,31}`, one `:`,
lower case, no spaces, at most 48 characters until the live limit is known. A display label
per value carries the human form (`PoE++`). A controller tag with no known namespace is
unmanaged and never changed.

| ns | Meaning | Source | Per device | Pushed by default | Colour |
|---|---|---|---|---|---|
| `loc` | Room (`loc:kitchen`, `loc:rack`) | user | one | yes | cyan |
| `zone` | Floor or building (`zone:ground`) | user | one | yes | bright_cyan |
| `fn` | Function (`fn:core`, `fn:access`, `fn:poe-feeder`, `fn:wifi`, `fn:camera`) | user | many | yes | green |
| `type` | Device type (`switch`, `ap`, `gateway`, `camera`, `third-party`) | derived (`type`, model) | one | yes | blue |
| `model` | Model short code | derived | one | no | bright_blue |
| `poe` | Best PoE capability: `none`, `af`, `at`, `bt` (PoE, PoE+, PoE++) | derived (`port_table[].poe_caps`) | one | yes | yellow |
| `media` | Port media present (`rj45-1g`, `rj45-2g5`, `rj45-10g`, `sfp`, `sfp-plus`, `sfp28`) | derived | many | no | bright_magenta |
| `uplink` | Uplink media (`sfp-plus`, `rj45-1g`, `lag`, `wireless`) | derived | one | no | bright_magenta |
| `stp` | STP role (`root`, `backup-root`, `transit`, `edge-only`) | derived (`stp_role`, priority) | one | no (volatile) | magenta |
| `crit` | Criticality (`high`, `med`, `low`) | user | one | yes | graded red/yellow/green |
| `life` | Lifecycle (`prod`, `staging`, `spare`, `retiring`, `rma`) | user | one | yes | white |
| `own` | Owner (open values) | user | one | yes | green |
| `maint` | Maintenance flags (`pending-fw`, `manual-update`, `window-a`) | user | many | yes | bold red |
| `audit` | Last physical check (`verified-202610`) | user | one | yes | dim |
| `user` | Free text, never validated against a list | user | many | yes | white |

Derived namespaces that are volatile (`stp`) or noisy (`media`, `model`) stay local by default:
they show in `tags plan show` and in the audit, but are not written to the controller unless
the plan sets `push: true`. Pushing them would churn tags whenever the root bridge moves.

## Plan file

Path: `~/.config/unifi_management_cli/tags/plan.yaml` (resolved at call time). YAML is
canonical; JSON is a mirror of the same Pydantic model and round-trips without change.

```yaml
schema_version: 1
site: default
namespaces:
  loc:   {cardinality: one, source: user, push: true, colour: cyan,
          values: {kitchen: Kitchen, office: Office, loft: Loft, rack: Rack}}
  fn:    {cardinality: many, source: user, push: true, colour: green,
          values: {core: Core, access: Access, poe-feeder: PoE feeder}}
  poe:   {cardinality: one, source: derived, push: true, colour: yellow, deriver: poe_class,
          values: {none: No PoE, af: PoE, at: PoE+, bt: PoE++}}
  stp:   {cardinality: one, source: derived, push: false, colour: magenta, deriver: stp_role}
  own:   {cardinality: one, source: user, push: true, colour: green, values: open}
assignments:          # keyed by MAC, never by name: names change
  "02:00:00:00:00:01": {name_hint: core-switch, tags: [loc:rack, fn:core, crit:high]}
policy: {prune: false, max_changes: 50, require_v2: true}
```

Validation (Pydantic v2, `extra="forbid"`, frozen): names match the grammar; a `one` namespace
holds at most one value per device; user values come from `values` unless `values: open`;
derived namespaces may not appear in `assignments`; MACs are normalised to lower-case colon form
and unique; final tag names are unique; colours are valid Rich styles. A `schema_version` newer
than the loader knows is refused; migrations are explicit `vN_to_vN+1` functions.

## Modules

All new code is in `src/unifi_mapper/tags/`. Dependencies point down; layers 1 to 7 do no
controller I/O.

| # | Module | Job |
|---|---|---|
| 1 | `taxonomy.py` | Grammar, parse and format `ns:value`. Pure. |
| 2 | `models.py` | Plan, namespace, assignment, policy models; migrations. |
| 3 | `store.py` | Load and save YAML/JSON; atomic write (temp then rename); path check for `.yaml`/`.json`. The only file I/O. |
| 4 | `derive.py` | Deriver registry (`device_type`, `poe_class`, `media`, `uplink`, `stp_role`): device dict to tags. Pure. |
| 5 | `diff.py` | Plan + observed + derived to a `TagChangePlan` (the `stp_change_plan` shape: changes, rollback, apply_order, preflight, postflight). Pure. |
| 6 | `audit.py` | Same inputs to an `AuditReport`. Pure. |
| 7 | `render.py` | Rich tree and table, colour legend, `--plain`, `--json`. No logic. |
| 8 | `observe.py` | Read tags and `stat/device` into `ControllerTagState`; normalises v2 and classic shapes. Read-only. |
| 9 | `capability.py` | Read-only probe of which tag API answers. |
| 10 | `apply.py` | The only writer. CLI-only; the MCP package never imports it. |

`UniFiClient` gains `delete()` (with its own tests) and the v2 POST path, outside the read-only
transport, used only by `apply.py`.

## Surfaces

MCP never writes to the controller (issue 019; `mutates: true` is refused). The request to
"implement through MCP" is met by a verified hand-off: `preview_tag_changes` returns the
change plan and a `plan_digest` (SHA-256 of the plan file and the observed state). The agent
shows it and gives the command `unifi-mapper tags apply --apply --expect-digest <d>`. The CLI
recomputes the digest and refuses if the plan or the controller changed since the review.

| CLI | MCP tool | Writes |
|---|---|---|
| `tags types list` | `list_tag_types` | - |
| `tags types add / change / remove` | `add_tag_type`, `update_tag_type`, `remove_tag_type` | local file |
| `tags assign / unassign <mac> <tag>` (`--where type=ap` for bulk) | `set_device_tags` | local file |
| `tags plan init` (seed from controller tags + derivers) | `init_tag_plan` | local file |
| `tags plan save --format yaml\|json` | `save_tag_plan` | local file |
| `tags plan show [--pretty\|--plain\|--json]` | `show_tag_plan` (JSON + legend, no ANSI) | - |
| `tags plan validate` | `validate_tag_plan` | - |
| `tags explain <mac>` | `explain_device_tags` | - |
| `tags capabilities` | `get_tag_capabilities` | - |
| `tags diff` | `preview_tag_changes` | - |
| `tags audit [--json] [--fail-on <cat>]` | `audit_tags` | - |
| `tags apply [--apply] [--force] [--prune] [--expect-digest]` | `apply_tags` (`mutates: true`, CLI_ONLY "writer") | controller |
| `tags rollback <snapshot>` | `restore_tags` (`mutates: true`, CLI_ONLY "writer") | controller |

`apply` follows the `ports refresh` / issue 077 convention: preview by default, `--apply`
writes after a confirm, `--force` skips the confirm, `--dry-run --apply` exits 2. Per-item
status is `DRY_RUN`, `APPLIED`, `FAILED` or `SKIPPED`.

Rich is used for the colour output. Textual is not used in the project; an interactive TUI is
left as a later optional extra rather than a new hard dependency.

## Apply algorithm

1. Preflight: validate the plan; probe the API; refuse without v2 assignment unless
   `--allow-classic`; check the CSRF token and held config; check `--expect-digest`; refuse more
   than `max_changes` changes without `--force`.
2. Snapshot every tag with members to `$XDG_STATE_HOME/unifi_mapper/tags/snap-<ts>.json`.
3. Diff live state against the plan, in a fixed order: create missing tag definitions;
   per-device deltas; renames (only with `renamed_from`, as create, migrate, verify, then delete
   the old tag); delete empty managed tags only with `--prune`. Skip unmanaged and protected tags.
4. Atomic unit: on v2, one assignment call per device carrying its additions and removals, so
   changing a `one` namespace never leaves the device with zero or two values. On classic, one
   tag PUT, preceded by a re-read; if the member list changed since the snapshot the item is
   `FAILED` (conflict) and is not retried blindly. There is no whole-plan transaction.
5. Continue past a failure; exit 1 if any item failed.
6. Postflight: re-read and audit the changed items; anything still different is reported.
7. Idempotence is a tested invariant: a second run makes zero HTTP writes.
8. Rollback is a diff from the snapshot through the same engine, with the same conflict checks.

## Audit categories

| Category | Meaning |
|---|---|
| `missing` | The plan assigns a tag the device lacks. |
| `extra` | The device has a managed-namespace tag the plan does not assign. |
| `drift` | A `one` namespace holds a different value than planned. |
| `undefined` | A planned tag does not exist on the controller. |
| `derived-mismatch` | A pushed derived tag no longer matches the device (e.g. a PoE hardware swap). |
| `orphan` | A managed tag has no members, or a plan MAC is not adopted (two subcodes). |
| `invalid-name` | A managed-looking tag breaks the grammar. |
| `protected` | A change is needed but the tag has `attr_no_edit`. |
| `unmanaged` | A tag outside every namespace. Information only. |

Each finding has a severity, the device, expected and actual values, and the change that would
fix it. `--fail-on` picks which categories set a non-zero exit, so the audit runs from cron.

## Iterations (TDD, each ships alone)

Failing tests first in every step; fixtures use locally administered MACs and RFC 5737 addresses.

| # | Slice | Proves |
|---|---|---|
| 0 | Live read-only probe: `GET` v2 `device-tags` and classic `rest/tag` | The real shapes and limits; fixtures recorded from it (scrubbed) |
| 1 | `taxonomy` | Grammar accept/reject, parse/format round-trip |
| 2 | `models` + `store` + `tags types` CLI | Validation rules, YAML/JSON round-trip, migration refusal |
| 3 | `derive` | Fixture devices give the expected tags (mixed PoE, LAG uplink, STP disabled) |
| 4 | `render` + `plan show` | `Console(record=True)` snapshots; legend colours match the plan |
| 5 | `observe` + `capability` + `tags capabilities` | v2 and classic FakeController routes; both probe outcomes |
| 6 | `diff` + `audit` + CLI + MCP read tools | One table test per category; matching state gives an empty diff; manifest, parity, guide, counts |
| 7 | MCP local-write tools + `plan_digest` | Writes stay in the config directory; digest changes when plan or state changes |
| 8 | `UniFiClient.delete` + v2 POST + unguarded FakeController | Request recording outside the read-only guard |
| 9 | `apply` | Preview default; `--dry-run --apply` exits 2; second run makes no writes; conflict path; postflight; CLI_ONLY and surface-parity counts |
| 10 | `rollback`, `explain`, `--where`, docs | Snapshot round-trip; guide `docs/guides/device-tags.md` |

Slices 1 to 4 are a useful local-only feature. Slices 5 to 7 add the read surfaces. 8 to 10 are
the writer.

## Files the work touches outside `tags/`

`src/unifi_mapper/typer_cli.py` (a `tags` sub-app), `src/unifi_mapper/mcp/manifests/tags.yaml`,
`src/unifi_mapper/mcp/parity.py` (CLI_ONLY writers), `src/unifi_mapper/mcp/server.py`
(`CATEGORY_SUMMARY`), `tests/test_surface_parity.py` (writer counts), `docs/reference/cli.md`,
`docs/mcp-server/MCP_SERVER_GUIDE.md` (Tool Index), every doc that states the tool count,
`docs/architecture/codemap.md` (command count), `CHANGELOG.md`, and a new
`docs/guides/device-tags.md`.

## Council decisions

| Question | Options raised | Chosen | Why |
|---|---|---|---|
| Tag prefix | `umc:loc:x` vs `loc:x` | `loc:x` | Readable in the UI; "managed" means "known namespace" |
| Device type vs function | merge into `role` vs keep both | keep `type` (derived) and `fn` (user) | Both were asked for; one is a fact, one is intent |
| PoE values | `poe+` vs `poe-plus` vs `af/at/bt` | `af/at/bt` with labels | Safe charset until `+` is verified; labels show PoE/PoE+/PoE++ |
| Classic API fallback | allow with retry vs refuse | refuse unless `--allow-classic`, then conflict-check | Whole-list PUT breaks the "only atomic changes" requirement |
| Volatile derived tags | push all vs local-only | push `type` and `poe` only | STP and media churn |
| MCP "implement" | - | preview + digest hand-off | Issue 019: MCP never writes |
| Delete | - | plan type delete is local; controller delete only with `--prune`, managed namespaces only | Avoids "wipe what is not in the plan" |

## Decisions needed

1. Which derived namespaces are pushed to the controller (proposed: `type`, `poe`).
2. Whether `--prune` may ever delete empty managed tags (proposed: yes, managed namespaces only).
3. Permission to run slice 0, a read-only `GET` against the live controller.
