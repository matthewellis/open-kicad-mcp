# Placement tools: scoring, planners, pre-DRC checks, ratsnest

SPDX-License-Identifier: Apache-2.0

> **Inventory-derived additions:** 2 more tools from the KiCad feature inventory (`placement` +2), plus new parameters on existing tools, are specified in the section "Inventory-derived additions" at the end of this file. Counts in the tables below cover the core tools only.

Tools that judge or propose footprint placement. They read the board (live snapshot or saved file) and, for planners, apply moves through the same write gate as the footprint tools. All PCB domain conventions in `pcb.md` §P apply (board authority, identity check, `board_source`, write gate, locked items, revisions, units). None of these tools is a substitute for KiCad's DRC (`run_drc`, verification domain).

| Toolset | Active | Deferred |
|---|---|---|
| `placement` | 7 | 0 |

## Domain conventions

- **Geometry model.** Every tool here works on axis-aligned board-space boxes derived per footprint (A-PCB-14): courtyard box (front courtyard, else back), pads box, body box, and so on. Rotated or concave courtyards are over-approximated by their box, so a box test can report an overlap that KiCad's polygon DRC would not, but never the reverse. Where a tool must not over-report, it uses DRC evidence (`score_placement`).
- **Outline proof.** Containment ("is this part on the board?") is decided only against an outline proven to be an axis-aligned rectangle (A-PCB-08). Otherwise tools report `outline_shape: unproven` and skip or block containment checks; they never guess.
- **Planner contract** (A-PLC-02). Planners default to `dry_run: true` and return `plan_status` (`applicable` | `blocked`), `blocking_reasons[]`, `planned_moves[]`, `plan_revision`, `score_before` and `score_after_plan` (both from the one `score_placement` implementation run on the current and the planned content). Apply needs `dry_run: false` and `expected_plan_revision`; it recomputes the plan and refuses with `stale_target` on a revision difference and with `plan_blocked` when blocked. Apply goes through the `pcb.md` P5 gate (live commit when KiCad holds the board, else a guarded file write) and re-scores the result (`score_after`, `verdict_after`).
- **Locked footprints** never move; they act as fixed obstacles. A plan that would move one is impossible by construction; a caller listing a locked part in an explicit move set gets `plan_blocked` (`locked_item`).
- **Determinism.** Every planner is deterministic: same board content and inputs give the same plan and `plan_revision`. No randomness and no wall-clock dependence.
- **Rounding.** Lengths in outputs are rounded to 0.001 mm, areas to 0.0001 mm², angles to 0.1°.

---

### `score_placement`
- **Toolset:** `placement` · **Access:** read · **Board access class:** `n/a`
- **Annotations:** readOnlyHint true, destructiveHint false, idempotentHint true, openWorldHint false
- **Purpose:** An objective 0–100 placement score with named deductions and an evidence-gated verdict.
- **Input:** `board` (req); `board_source` (default `auto`); `drc_evidence` (enum `auto` \| `require` \| `off`, default `auto`: whether courtyard and edge findings are confirmed with `kicad-cli` DRC on the scored content).
- **Output:**
  - `verdict`: `hard_fail` | `needs_evidence` | `outline_missing` | `outline_unproven` | `pass`
  - `score` (0–100), `outline_shape` (`rectangular` | `unproven` | `missing`)
  - `hard_failures[]` each `{kind: courtyard_overlap | outside_outline, references[], detail, evidence: drc | geometry}`
  - `deductions[]` each `{kind: courtyard_overlap | outside_outline | connector_edge | decoupling, points, references[], detail}`
  - `courtyard_candidates[]`: box overlaps that DRC evidence cleared (`{references, overlap_area}`), no deduction
  - `needs_evidence[]`: findings that could not be settled (e.g. courtyard past a rectangular outline while every pad is inside and DRC is off or unavailable)
  - `connector_edges[]` each `{reference, edge_distance}`
  - `decoupling_associations[]` each `{reference, value, ic, qualifying_net, net_reference_count, distance, limit, status: within_limit | interface_filter | too_far}`
  - `uncoupled_caps[]`, `unproven_decoupling_caps[]` each `{reference, value, reason: no_nets | ground_only | fanout_exceeded | no_ic_on_net}`
  - `interface_filter_caps[]` each `{reference, value, connector, connector_distance, limit}`
  - `footprints_scored`, `footprints_skipped`
  - `drc {ran: bool, kicad_cli_version, rules_source: saved_project}`
  - P6 fields.
- **Side effects:** none to the board. With DRC evidence, runs `kicad-cli pcb drc` on the saved file or on a private temporary copy of the live snapshot, using the saved project rules.
- **Errors:** `not_found`; `external_tool_failed` (kicad-cli failed and `drc_evidence: require`); P6 refusals. With `auto` and no kicad-cli, the geometry result stands and `drc.ran` is false.
- **KiCad versions:** none beyond kicad-cli DRC availability (9+).
- **Aliases:** none
- **Notes:** Boxes find courtyard-overlap candidates, and DRC confirms them when available. With `drc_evidence: off` (or no kicad-cli under `auto`), box overlaps are hard failures. This is sound because boxes never under-report, though it may fail a good board. A pass is never produced by a check that did not run (02-behaviours evidence rule). Scoring rules are A-PLC-01.
- **Scenarios:** SC-PLC-001 … SC-PLC-008, SC-PLC-023

### `place_decoupling_caps`
- **Toolset:** `placement` · **Access:** write-live · **Board access class:** `live_preferred` (apply only; dry run is read-only)
- **Annotations:** readOnlyHint false, destructiveHint false, idempotentHint true, openWorldHint false
- **Purpose:** Plan, and optionally apply, a tidy row of caller-named capacitors beside an IC.
- **Input:**

  | Field | Type | Req | Default | Notes |
  |---|---|---|---|---|
  | `board` | string | yes | | |
  | `ic_reference` | string | yes | | |
  | `capacitor_references` | string[] | yes | | ≥ 1, no duplicates; never auto-discovered |
  | `side` | enum `auto` \| `left` \| `right` \| `top` \| `bottom` | no | `auto` | `auto` resolves to `bottom` |
  | `spacing` | number ≥ 0 | no | 0.5 | mm, gap between caps and from the IC courtyard |
  | `board_source` | enum | no | `auto` | for planning |
  | `dry_run` | bool | no | true | |
  | `expected_plan_revision` | string | apply | | |

- **Output:** `ic_reference`, `side` (resolved), `plan_status`, `blocking_reasons[]` (each `{code: outline_unproven | target_outside_outline | no_score_improvement | introduces_hard_fail | locked_item, references, detail}`), `planned_moves[]` each `{reference, from {x,y}, to {x,y}, rotation}`, `plan_revision`, `score_before`, `score_after_plan`, `verdict_after_plan`; on apply also `applied[]` (read back), `score_after`, `verdict_after`, P14 fields.
- **Side effects:** Apply moves the caps in one commit or one file write (A-PLC-03). Rotations are unchanged.
- **Errors:** `invalid_argument` (unknown IC, capacitor not on the board, capacitor without courtyard or pads, duplicates); `plan_blocked`; `stale_target`; write-gate errors.
- **Aliases:** none
- **Notes:** The plan is applied through the write gate (live when the board is open), and needs the plan revision like every planner.
- **Scenarios:** SC-PLC-009 … SC-PLC-012

### `plan_bga_fanout`
- **Toolset:** `placement` · **Access:** write-live · **Board access class:** `live_preferred` (apply only)
- **Annotations:** readOnlyHint false, destructiveHint false, idempotentHint false, openWorldHint false
- **Purpose:** Plan, and optionally apply, an escape pattern for a ball-grid footprint: a via and a short stub for each inner pad.
- **Input:**

  | Field | Type | Req | Default | Notes |
  |---|---|---|---|---|
  | `board` | string | yes | | |
  | `reference` | string | yes | | |
  | `strategy` | enum `dogbone` \| `inline` | no | `dogbone` | |
  | `via_diameter` | number | no | 0.45 | mm |
  | `via_drill` | number | no | 0.2 | mm; < `via_diameter` |
  | `track_width` | number | no | 0.1 if pitch ≤ 0.65 mm, else 0.15 | mm |
  | `board_source` | enum | no | `auto` | |
  | `dry_run` | bool | no | true | |
  | `expected_plan_revision` | string | apply | | |

- **Output:** `reference`, `strategy`, `pitch_detected`, `track_width`, `via_diameter`, `via_drill`, `layer` (the footprint's outer copper side), `pads_total`, `pads_outer_ring`, `pads_no_net` (inner pads skipped because they have no net), `vias[]` each `{pad, x, y, net}`, `stubs[]` each `{pad, from {x,y}, to {x,y}, net}`, `plan_status`, `blocking_reasons[]` (`via_hits_other_net_pad`, `via_hits_other_net_via`, `locked_item`), `plan_revision`; on apply `items_created`, P14 fields.
- **Side effects:** Apply creates all stubs and vias in one commit or one file write (A-PLC-04). Nets are taken from the pads.
- **Errors:** `invalid_argument` (footprint has no pads; pads do not form a regular grid; drill ≥ diameter); `not_found`; `plan_blocked`; `stale_target`; write-gate errors.
- **Aliases:** none
- **Notes:** The tool plans per `board_source`, applies through the write gate, allows size overrides, uses the footprint's own side, skips net-less pads, and blocks vias that land on another net's copper.
- **Scenarios:** SC-PLC-013, SC-PLC-014

### `plan_placement`
- **Toolset:** `placement` · **Access:** write-live · **Board access class:** `live_preferred` (apply only)
- **Annotations:** readOnlyHint false, destructiveHint false, idempotentHint true, openWorldHint false
- **Purpose:** Propose, and optionally apply, a placement for many footprints: either an initial grouped layout (parts stacked after a schematic sync) or a connectivity-driven refinement of an existing layout.
- **Input:**

  | Field | Type | Req | Default | Notes |
  |---|---|---|---|---|
  | `board` | string | yes | | |
  | `strategy` | enum `grouped` \| `connectivity` | yes | | see side effects |
  | `group_by` | enum `sheet` \| `nets` | no | `sheet` | `grouped` only |
  | `references` | string[] | no | all | parts allowed to move; others are fixed |
  | `fixed` | string[] | no | [] | extra fixed parts (KiCad-locked parts are always fixed) |
  | `bounds` | `{x1, y1, x2, y2}` | no | proven rectangular outline | region movable parts must stay inside, mm |
  | `margin` | number ≥ 0 | no | `grouped`: 0.35; `connectivity`: 0.3 | courtyard gap, mm |
  | `grid` | number > 0 | no | `grouped`: 1.27; `connectivity`: 0.5 | snap grid, mm |
  | `iterations` | int 1–10000 | no | 200 | `connectivity` only |
  | `rotate` | bool | no | true | `connectivity`: try candidate rotations |
  | `rotation_steps` | number[] | no | [0, 90, 180, 270] | relative to each part's starting rotation |
  | `spread` | bool | no | true | `connectivity`: density spreading |
  | `align` | bool | no | true | `connectivity`: snap near-collinear centres into rows/columns |
  | `align_tolerance` | number | no | 1.5 | mm |
  | `power_nets` | string[] | no | common rail name fragments | case-insensitive substrings marking high-current nets; `[]` disables |
  | `power_weight` | number | no | 3.0 | |
  | `decoupling_boost` | number | no | 2.0 | |
  | `max_displacement` | number > 0 | no | | if given, any larger move blocks the plan |
  | `board_source` | enum | no | `auto` | |
  | `dry_run` | bool | no | true | |
  | `expected_plan_revision` | string | apply | | |

- **Output:** `strategy`, `plan_status`, `blocking_reasons[]` (each `{code: outline_unproven | target_outside_bounds | overlaps_remain | no_improvement | introduces_hard_fail | displacement_exceeded | not_converged, references, detail}`), `planned_moves[]` each `{reference, from {x,y,rotation}, to {x,y,rotation}, displacement}`, `groups[]` (`grouped`: `{key (sheet path or cluster id), references[]}`), `fixed[]` each `{reference, reason: locked | caller_fixed | not_selected}`, `metrics {hpwl_before, hpwl_after, improvement_pct, overlaps_before, overlaps_after, iterations_run, converged}`, `plan_revision`, `score_before`, `score_after_plan`, `verdict_after_plan`; on apply `applied_count`, `score_after`, `verdict_after`, P14 fields.
- **Side effects:** Dry run: none. Apply: all moves (position and rotation; never side changes) in one commit or one file write.
  - `grouped` (A-PLC-06): groups movable parts by schematic sheet (footprint symbol path minus its own id) or by net clusters (union over shared nets, excluding ground-like and high-fanout nets), packs each group compactly, then packs groups hierarchically (sub-sheet groups inside their parent's), and places the result at the region's top-left plus margin.
  - `connectivity` (A-PLC-05): deterministic force relaxation minimising half-perimeter wire length with courtyard separation, optional rotation search, density spreading, row/column alignment, grid snap and legalisation.
- **Errors:** `invalid_argument` (fewer than two movable parts: `reason: nothing_to_optimise`; unknown strategy options; bad bounds); `not_found` (references); `plan_blocked`; `stale_target`; write-gate errors.
- **Aliases:** `auto_place_from_schematic`, `refine_placement_force_directed`, `suggest_placement`, `hierarchical_place`
- **Notes:** There are two strategies. `connectivity` is a force-directed optimiser with blocking rules: the score must improve, displacement can be capped, and the outline must be proven. `grouped` packs parts by sheet, or by net cluster with `group_by: nets`, using the same packer. The tool needs a proven rectangular outline or explicit `bounds`; it never clamps to the bounding box of a non-rectangular outline. Tuning constants are fixed in the algorithm and not exposed.
- **Scenarios:** SC-PLC-015 … SC-PLC-019

### `check_placement_clearance`
- **Toolset:** `placement` · **Access:** read · **Board access class:** `n/a`
- **Annotations:** readOnlyHint true, destructiveHint false, idempotentHint true, openWorldHint false
- **Purpose:** Fast pairwise classification of placement conflicts by geometry domain (not copper DRC).
- **Input:** `board` (req); `references` (string[], opt; default all); `margin` (number ≥ 0, default 0: inflation for body, courtyard, silk, text and keepout checks, mm); `pad_clearance` (number ≥ 0, default 0, mm); `checks` (array of `body_overlap|courtyard_overlap|silk_overlap|text_overlap|keepout_violation|pad_clearance`, default all); `same_side_only` (bool, default true: ignore pairs on opposite sides except for through-hole bodies and keepouts); `board_source` (default `auto`).
- **Output:** `clear` (bool), `violation_count`, `summary {type: count}`, `violations[]` each `{type, a, b, intersection {x_min, y_min, x_max, y_max}}` (pairs ordered a < b by natural reference order), P6 fields.
- **Side effects:** none.
- **Errors:** `not_found`; `invalid_argument`; P6 refusals.
- **Aliases:** none
- **Notes:** Opposite-side pairs are ignored by default, as KiCad's courtyard rule does. `same_side_only: false` compares them too. Pad checks use each footprint's whole pad envelope, so interleaved parts may be over-reported; this is stated in the output's `notes`.
- **Scenarios:** SC-PLC-021

### `check_courtyard_overlaps`
- **Toolset:** `placement` · **Access:** read · **Board access class:** `n/a`
- **Annotations:** readOnlyHint true, destructiveHint false, idempotentHint true, openWorldHint false
- **Purpose:** Pre-DRC courtyard collision and outline-containment check, optionally for hypothetical positions, without changing the board.
- **Input:** `board` (req); `positions` (object: reference → `{x, y, rotation?}` mm/deg, opt; virtual placements; other parts use their real positions; unknown references are `not_found`); `references` (opt; limit the check set); `margin` (number ≥ 0, default 0, mm); `include_boundary` (bool, default true); `outline` (`{x1, y1, x2, y2}` mm, opt; default: the proven rectangular outline); `board_source` (default `auto`).
- **Output:** `overlaps[]` each `{a, b, overlap_x, overlap_y, overlap_area, intersection {x_min, y_min, x_max, y_max}}`, `boundary_violations[]` each `{reference, bbox, exceeds {left?, right?, top?, bottom?}}`, `summary {checked, overlap_count, boundary_violation_count, margin, virtual_placements, outline (box or null), outline_shape, boundary_checked (bool)}`, P6 fields.
- **Side effects:** none.
- **Errors:** `invalid_argument` (malformed `positions` entry); `not_found`; P6 refusals.
- **Aliases:** none
- **Notes:** Only a proven rectangle (or an explicit `outline`) is used as the boundary. Without one, the tool reports `boundary_checked: false` with the reason rather than skipping silently. Opposite-side pairs are ignored (KiCad's rule).
- **Scenarios:** SC-PLC-020

### `get_ratsnest`
- **Toolset:** `placement` · **Access:** read · **Board access class:** `n/a`
- **Annotations:** readOnlyHint true, destructiveHint false, idempotentHint true, openWorldHint false
- **Purpose:** Estimate unrouted connections (airwires) and their lengths per net from pad positions.
- **Input:** `board` (req); `nets` (string[], opt, exact names); `max_pads_per_net` (int ≥ 2, default 128); `consider_copper` (bool, default false: when true, pads already joined by tracks and vias of the same net are merged before the estimate; zones are not considered); `board_source` (default `auto`).
- **Output:** `net_count`, `segment_count`, `estimated_length`, `nets[]` sorted by name, each either `{net, pad_count, segment_count, estimated_length, segments[] each {from {reference, pad}, to {reference, pad}, start {x,y}, end {x,y}, dx, dy, length, angle}}` or `{net, pad_count, skipped: true, reason: too_many_pads}`; `copper_considered` (bool), P6 fields.
- **Side effects:** none.
- **Errors:** `invalid_argument`; P6 refusals. Unknown names in `nets` are reported in `warnings` (`net_not_found`).
- **Aliases:** `estimate_airwire_lengths`
- **Notes:** By default routed copper is ignored. `consider_copper` takes it into account. This is an estimate (A-PLC-09), not KiCad's live ratsnest.
- **Scenarios:** SC-PLC-022


---

## Inventory-derived additions

Two tools from the KiCad feature inventory (multichannel layout support). `generate_placement_rule_areas` is phase **M12**; `replicate_layout` is phase **M13**. The domain conventions above (planner contract, locked footprints, determinism, rounding) apply, and so does the owner ruling on open files: no write to a board file KiCad holds; changes go through IPC when KiCad holds this exact board, otherwise `not_permitted` (`reason: file_open_in_kicad`, hint to close the board in KiCad).

| Toolset | New tools | Phase |
|---|---|---|
| `placement` | 2 | M12 (1), M13 (1) |

### `generate_placement_rule_areas`
- **Toolset:** `placement` · **Mode class:** write · **Access:** write-live · **Board access class:** `live_preferred`
- **Annotations:** readOnlyHint false, destructiveHint false, idempotentHint true, openWorldHint false
- **Purpose:** KiCad's "Generate Placement Rule Areas": one placement rule area per schematic sheet instance, component class or group, drawn around that source's footprints, so that each channel of a multichannel design has its own area.
- **Input:**

  | Field | Type | Req | Default | Notes |
  |---|---|---|---|---|
  | `board` | string | yes | | |
  | `source` | enum `sheet` \| `component_class` \| `group` | yes | | |
  | `sources` | string[] | no | all | sheet instance paths (e.g. `/ch1/`), component class names, or group names/UUIDs |
  | `shape` | enum `bbox` \| `convex_hull` | no | `bbox` | |
  | `margin` | number ≥ 0 | no | 1.0 | grown around footprint courtyards, mm |
  | `layer` | enum `front` \| `back` \| `both` | no | `both` | rule areas on `F.Cu`/`B.Cu` |
  | `name_pattern` | string | no | `{source}` | `{source}` and `{index}` placeholders |
  | `replace_existing` | bool | no | true | regenerate areas this tool created earlier for the same source (matched by name and placement source) |
  | `min_footprints` | int | no | 1 | skip sources with fewer placed footprints |
  | `dry_run` | bool | no | true | |
  | `expected_plan_revision` | string | apply | | |
  | `expected_revision` | string | no | | |

- **Output:** `plan {areas[] {name, source_type, source, footprint_count, outline[{x, y}], area, overlaps_with[]}, skipped[] {source, reason: no_footprints | below_min | unplaced}, replaced[]}`, `plan_revision`; on apply `uuids[]` and P14 fields.
- **Side effects:** (A-INV-PLC-02) Creates rule areas whose placement source is set (KiCad's "placement" rule area mode) and which keep out nothing else. One commit or atomic write. Overlapping areas are allowed and reported.
- **Errors:** `invalid_argument` (unknown source names listed; `component_class` source on a board with no component classes); `plan_blocked` (`footprints_unlinked`: sheet source but footprints lack symbol paths — run `update_pcb_from_schematic`); `unsupported_capability` (`source: component_class` on a KiCad 9 board: `fmt_component_classes_pcb`, `required_version: "10"`; live placement rule areas need `ipc_rule_area_placement`); `stale_target`; write-gate errors.
- **KiCad versions:** placement rule areas by sheet and group exist in 9 and 10 files; component-class sources need KiCad 10. Live via `RuleAreaSettings` with `PlacementRuleSourceType` (probed).
- **Phase:** M12 · **Covers:** F-PCB-MC-001, F-PCB-KEEP-003
- **Scenarios:** SC-INV-PLC-001, SC-INV-PLC-002

### `replicate_layout`
- **Toolset:** `placement` · **Mode class:** write · **Access:** write-live · **Board access class:** `live_preferred`
- **Annotations:** readOnlyHint false, destructiveHint true, idempotentHint true, openWorldHint false
- **Purpose:** KiCad's multichannel "Repeat Layout": copy the placement, and optionally routing, zones, graphics and text, of one channel (a reused sheet instance, a rule area, or a set of footprints) onto other channels, matching footprints between channels by schematic sheet path and then by topology.
- **Input:**

  | Field | Type | Req | Default | Notes |
  |---|---|---|---|---|
  | `board` | string | yes | | |
  | `source` | object | yes | | one of `{sheet: <instance path>}`, `{rule_area: <name or uuid>}`, `{references: [...]}` |
  | `targets` | object[] | no | every other instance of the same sheet file | each like `source`; for `references` sources, targets must be given |
  | `copy` | enum[] | no | `placement`, `routing` | also `zones`, `graphics`, `text`, `rule_areas` |
  | `anchor` | object | no | | `{source_reference, target_reference}` alignment per target; default: each target's matching footprint of the source's lowest reference keeps its position and the rest follow (KiCad's anchor-footprint method) |
  | `match` | enum `sheet_path_then_topology` \| `sheet_path` \| `topology` | no | `sheet_path_then_topology` | A-INV-PLC-01 |
  | `other_items` | enum `keep` \| `remove` | no | `keep` | copper/graphics already inside the target area that do not belong to the target channel |
  | `include_locked_targets` | bool | no | false | locked target footprints are otherwise left and reported |
  | `net_check` | bool | no | true | refuse a copied track whose mapped net differs in connectivity |
  | `dry_run` | bool | no | true | |
  | `expected_plan_revision` | string | apply | | |
  | `expected_revision` | string | no | | |

- **Output:** `plan {targets[] {target, matched[] {source_ref, target_ref, method: sheet_path | topology}, unmatched_source[], unmatched_target[], moves[] {reference, x, y, rotation, side}, copper {tracks, arcs, vias, zones} added, removed, net_map {source net: target net}, conflicts[]}}`, `score_before`, `score_after_plan` (placement score per A-PLC), `plan_revision`; on apply P14 fields and `score_after`.
- **Side effects:** One commit or atomic write for all targets. Copied copper gets the target channel's net names through the net map; a source net with no unique counterpart is not copied (`conflicts: unmapped_net`). New UUIDs for every copy. Routing in the target area that belongs to the target channel is replaced when `routing` is copied (pre-image in the plan).
- **Errors:** `invalid_argument` (source sheet not reused; target equals source; `references` source without targets); `plan_blocked` (`unmatched_footprints` when any source footprint has no counterpart and `copy` includes `routing`; `net_mismatch` with `net_check`; `locked_item`); `stale_target`; `outcome_uncertain`; write-gate errors.
- **KiCad versions:** 9 and 10 (pure OKM planning on the board snapshot, then item create/update/delete). Sheet paths come from footprint symbol paths, present in 9 and 10 files. 11: KiCad's own repeat-layout API, if exposed, is not required.
- **Phase:** M13 · **Covers:** F-PCB-MC-002
- **Notes:** `copy_routing_pattern` (routing domain) stays as the routing-only, region-offset tool; both share the net-mapping rule of A-RTE-11.
- **Scenarios:** SC-INV-PLC-003, SC-INV-PLC-004, SC-INV-PLC-005
