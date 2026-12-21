# Verification: ERC, DRC, design rules, readiness gate, file validation

SPDX-License-Identifier: Apache-2.0

> **Inventory-derived additions:** 7 more tools from the KiCad feature inventory (`verification` +7), plus new parameters on existing tools, are specified in the section "Inventory-derived additions" at the end of this file. Counts in the tables below cover the core tools only.

This file specifies the checking tools of open-kicad-mcp: KiCad's electrical and design rule checks run through `kicad-cli`, the project-level rule settings those checks use, quick geometric measurements, a via-net regression audit, the PCB readiness gate, and structural validators for schematic and symbol-library files.

| Toolset | Tools | Notes |
|---|---|---|
| `verification` | 14 | `run_erc`, `run_drc`, `get_drc_violations`, rule setters/getters, `check_clearance`, `audit_via_nets`, `check_pcb_readiness`, file validators |

## Domain conventions

These add to `README.md`, `../02-behaviours.md` and, for board reads, "see pcb.md, PCB conventions".

1. **kicad-cli is the oracle.** ERC and DRC are always run by `kicad-cli` on files: the saved files, or for board checks a live copy of the board KiCad holds (convention 8). The executable is resolved by the shared adapter (02-behaviours): `OKM_KICAD_CLI`, then config, then the KiCad install next to a detected KiCad, then `PATH`, then per-OS install locations. Missing kicad-cli is `external_tool_failed` with `tool: kicad-cli` and an install hint. The version of the kicad-cli actually used is reported as `kicad_cli_version`.
2. **Never "zero" by accident.** A report that cannot be parsed, lacks KiCad's report structure, or was not produced is an error (`external_tool_failed`, `reason: unrecognised_report`), never an empty result. A category KiCad did not report is `null`, never `0`, and is listed in `categories_not_reported`.
3. **Evidence-gated verdicts (A-VER-16).** Every result that carries a verdict or status uses the lattice *blocked > fail > pass*: if any required check could not run or could not be evaluated, the overall status is blocked (`incomplete` / `INCOMPLETE`), even when other checks failed; otherwise any failure gives fail; only when every required check ran and passed is the status pass. Blocked results still list every failure found.
4. **Project-file rules.** `set_design_rules`, `set_predefined_sizes` write `.kicad_pro`; `set_layer_constraints`, `set_voltage_clearance_rules` write `.kicad_dru`. Board access class `project_file` (pcb.md). The board file is never touched. When KiCad has the project open (lock file or IPC), these tools refuse with `not_permitted` (`reason: file_open_in_kicad`, hint to close the project in KiCad); no override (owner ruling, DECISIONS.md "Owner rulings", 2026-12-16). KiCad 9/10 IPC cannot set these rules; on KiCad 11 they go through IPC when the capability probe finds board design-rule commands.
5. **Severity filter.** `severity` is a minimum level: `error` > `warning` > `info`. Any other value is `invalid_argument`. Counts named `errors`/`warnings` are after filtering; `total` counts before filtering are always reported too.
6. **Positions** are mm in KiCad coordinates (+Y down). Violation `pos` is the first item's position, because KiCad reports positions per item.
7. **Timeouts.** kicad-cli ERC and DRC get `timeout_seconds` (default 600, range 10–1800); on expiry the child is killed and the call fails with `external_tool_failed` (`reason: timeout`).
8. **Live copies (board checks).** When KiCad's PCB editor holds the board, `run_drc`, `get_drc_violations`, `audit_via_nets`, `check_pcb_readiness` (DRC checks) and `validate_for_manufacturing` (export-manufacturing.md) check a copy of the open board, unsaved changes included, and report `checked_source: live_copy`; the `unsaved_editor_changes_not_checked` warning is then not given. The copy is KiCad's board as text (`SaveDocumentToString`, capability `ipc_board_snapshot`), written into a new private temporary folder outside the project with the project's saved `.kicad_pro` and `.kicad_dru` copied beside it, so board changes not yet saved are checked against the project's saved rules; the project's other inputs (sheets and subfolders, library tables, project libraries, 3D model folders) are linked beside it, never its `.kicad_pro`, `.kicad_dru`, `.kicad_prl`, lock files, backups, `.history` or autosaves; tool outputs go to a separate folder; the folder is removed when the check ends. Paths in results and errors name the user's board, never the copy. The saved file is checked instead, with the warning when the file may differ from the editor, when: no IPC is configured or reachable, KiCad does not hold the board, the command is unhandled, refused or not answered within 5 s (KiCad is never restarted), the board text is empty, or a library table names `${KIPRJMOD}/..` (a copy would point elsewhere). After a failure that was not a timeout the server compares KiCad's board with the file, so a board without unsaved changes gives no warning. Board exports, board reports and the board jobs of `run_jobset` use the same copy (export-manufacturing.md E1). Nothing in the user's folder is written and the editor's state does not change. `SaveCopyOfDocument` is not used: whenever KiCad holds unsaved project settings it also writes them into the user's own `.kicad_pro`, with or without `include_project` (measured on 10.0.9).

---

### `run_erc`
- **Toolset:** verification · **Access:** read · **Board access class:** n/a
- **Annotations:** readOnlyHint true, destructiveHint false, idempotentHint true, openWorldHint false
- **Purpose:** Run KiCad's electrical rules check on a project's root schematic and return structured, coordinate-corrected violations, optionally with exclusion analysis (A-VER-01..03).
- **Input:**
  | Field | Type | Req | Default | Notes |
  |---|---|---|---|---|
  | `project` or `schematic` | string | yes (one) | | `schematic` must be the project's root sheet, or a loose sheet without hierarchical labels |
  | `severity` | enum `error|warning|info` | no | `warning` | Minimum level |
  | `include_exclusions` | bool | no | false | Also report violations hidden by project exclusions and classify each exclusion |
  | `limit` | int | no | 200 | 1–100000; violations returned |
  | `output` | string | no | | Write this tool's full result (no limit) as JSON; new file or overwrite of a non-design `.json` |
  | `timeout_seconds` | int | no | 600 | |
- **Output:** `schematic` (root checked), `kicad_cli_version`, `report_kicad_version`, `total` (unfiltered, excluding excluded), `errors`, `warnings`, `filtered_count`, `shown`, `truncated`, `violations[]` `{rule, severity, description, sheet (path and page), pos {x,y} | null, kicad_reported_pos {x,y}, items[] {description, uuid, pos|null}}`, `coordinates {status: corrected|verbatim|withheld, scale_applied, reason}`, `exclusions` (with `include_exclusions`): `{count, entries[] {status: accepted|missing_reason|stale|unrecognized, rule, comment, matched_violation_index|null}, hidden_violations[] (each with `exclusion_status`; `unverified` when exclusions could not be checked)}`, `status` (`clean` | `violations` | `incomplete`), `output|null`.
- **Side effects:** kicad-cli writes its JSON to a private temp file, deleted afterwards. Optional `output` written atomically.
- **Errors:** `not_found` (file); `invalid_argument` (`not_root_sheet`, naming the root; `loose_sheet_with_hierarchical_labels`; unknown severity; `output` path equals a design file); `external_tool_failed` (kicad-cli missing, timeout, no report, `unrecognised_report`).
- **KiCad versions:** 9 and 10. kicad-cli releases before 10.0.7 write ERC positions scaled down by 100; these are corrected (A-VER-02). KiCad 11: positions passed through when the stamp is ≥ 10.0.7; development stamps are withheld.
- **Aliases:** none.
- **Notes:** Unknown severities are rejected. The per-sheet report layout of KiCad 9+ is required; a report without it is treated as unrecognised.
- **Scenarios:** SC-VER-001, SC-VER-002, SC-VER-003, SC-VER-004, SC-VER-005.

### `run_drc`
- **Toolset:** verification · **Access:** read (write-live with `sync_live_board`) · **Board access class:** live_preferred
- **Annotations:** readOnlyHint false, destructiveHint false, idempotentHint true, openWorldHint false
- **Purpose:** Run KiCad's full configured DRC (violations, unconnected items, schematic parity) on the board (a live copy when KiCad has it open, convention 8; the saved file otherwise or after `sync_live_board`) and return a structured summary with a limited violation list (A-VER-04..07).
- **Input:**
  | Field | Type | Req | Default | Notes |
  |---|---|---|---|---|
  | `board` | string | yes | | |
  | `severity` | enum | no | `warning` | |
  | `limit` | int | no | 50 | 0–100000 |
  | `refill_zones` | bool | no | true | kicad-cli refills for the check only; nothing is saved |
  | `schematic_parity` | bool | no | true | |
  | `sync_live_board` | bool | no | false | Save the open board through KiCad first, with verification |
  | `output` | string | no | | Write the full parsed result (all violations) as JSON |
  | `timeout_seconds` | int | no | 600 | |
- **Output:** `status` (`clean` | `violations` | `incomplete`), `total_violations` (all categories, unfiltered), `design_rule_violations`, `unconnected_items` (int or null), `schematic_parity` (int or null), `categories_not_reported[]`, `schematic_parity_diagnostic|null` (`{expected_schematic, exists}`), `by_rule {rule: n}`, `errors`, `warnings`, `filtered_count`, `shown`, `truncated`, `violations[]` `{category, rule, severity, description, pos, items[] {description, uuid, pos, ownership_status: resolved|uuid_missing|not_found|ambiguous|unavailable, item_kind, layer, owner: null|{kind: board}|{kind: footprint, reference, uuid}}}`, `zones_refilled` (bool), `zone_refill_note`, `checked_source` (`saved_file` | `live_copy`, convention 8), `live_board_synced`, `source_evidence` (with sync), `board_revision` (of the file checked: the copy's with `live_copy`), `kicad_cli_version`, `output|null`, `warnings` (e.g. `unsaved_editor_changes_not_checked` when KiCad may hold unsaved work that was not checked).
- **Side effects:** Temp report deleted. With KiCad holding the board and no sync: a live copy (convention 8); nothing in the project folder is written. With `sync_live_board`: KiCad saves the open board (a live mutation of the on-disk file; the editor state is unchanged). Optional `output` written atomically.
- **Errors:** `not_found` (board file); `external_tool_failed` (as run_erc); sync: `kicad_unavailable`, `wrong_document`, `stale_target` (board changed during DRC), `outcome_uncertain` (save could not be proven; DRC not run); `invalid_argument` (`output` aliases the board or is a directory, checked before any mutation). If writing `output` fails after a completed run, the error carries `source_evidence` and says not to repeat the save.
- **KiCad versions:** `--refill-zones` and parity behaviour are probed from `kicad-cli pcb drc --help`; when refill is unsupported, saved fills are checked and `zone_refill_note` says so.
- **Aliases:** none.
- **Notes:** A report file is written only to `output`, never beside the board. Parity defaults on; a category that did not run is null. Zone refill defaults on because stale fills give misleading results; it is analysis-only. The live sync only saves; live refills belong to `refill_zones`.
- **Scenarios:** SC-VER-006, SC-VER-007, SC-VER-008, SC-VER-009, SC-VER-010, SC-VER-011, SC-VER-012.

### `get_drc_violations`
- **Toolset:** verification · **Access:** read · **Board access class:** live_preferred
- **Annotations:** readOnlyHint true, destructiveHint false, idempotentHint true, openWorldHint false
- **Purpose:** Return the full, filterable DRC violation list, either from a fresh run or from a previous `run_drc` `output` file that still matches the board.
- **Input:** `board` (req); `from_report` (path to a `run_drc` JSON output; optional); `allow_stale_report` (bool, default false); `severity` (enum `error|warning|info|all`, default `all`); `rules` (string[], optional filter on rule keys); `categories` (array of `violations|unconnected_items|schematic_parity`, default all); `offset` (default 0); `limit` (default none); plus `refill_zones`, `schematic_parity`, `sync_live_board`, `timeout_seconds` as `run_drc` when a fresh run is made.
- **Output:** as `run_drc`, with every matching violation (subject only to `offset`/`limit`), plus `report_source` (`fresh_run` | `report_file`), `report_board_revision`.
- **Side effects:** as `run_drc` for a fresh run; none with `from_report`.
- **Errors:** as `run_drc`; `stale_target` (report's `board_revision` differs from the board's current revision, unless `allow_stale_report`; a report with `checked_source: live_copy` is compared with a new live copy, falling back to the saved files when none can be made); `invalid_argument` (report file not a `run_drc` output).
- **KiCad versions:** as `run_drc`.
- **Aliases:** none.
- **Notes:** A revision-checked report may be reused. Fresh runs get the long DRC timeout.
- **Scenarios:** SC-VER-013.

### `set_design_rules`
- **Toolset:** verification · **Access:** write-project-file · **Board access class:** project_file
- **Annotations:** readOnlyHint false, destructiveHint false, idempotentHint true, openWorldHint false
- **Purpose:** Set board-wide minimum constraints in `.kicad_pro` `board.design_settings.rules` (A-VER-08).
- **Input:**
  | Field | Type | Req | Notes (all mm, finite, ≥ 0) |
  |---|---|---|---|
  | `project` or `board` | string | yes (one) | |
  | `min_clearance` | number | no | |
  | `min_track_width` | number | no | |
  | `min_via_diameter` | number | no | |
  | `min_via_annular_width` | number | no | |
  | `min_through_hole_diameter` | number | no | Minimum drill for all plated through holes (vias and pads) |
  | `min_hole_to_hole` | number | no | |
  | `min_hole_clearance` | number | no | |
  | `min_copper_edge_clearance` | number | no | |
  | `min_microvia_diameter` | number | no | |
  | `min_microvia_drill` | number | no | |
  | `min_silk_clearance` | number | no | |
  | `min_text_height` | number | no | Added 2026-12-17 |
  | `min_text_thickness` | number | no | Added 2026-12-17 |
  | `min_connection` | number | no | Narrowest copper connection. Added 2026-12-17 |
  | `min_groove_width` | number | no | Narrowest slot. Added 2026-12-17 |
  | `solder_mask_to_copper_clearance` | number | no | Added 2026-12-17 |
  | `min_resolved_spokes` | integer | no | Fewest thermal relief spokes, 0–4; a count, not mm. Added 2026-12-17 |
  | `expected_revision` | string | no | |
  At least one value. Field names equal KiCad's keys.
- **Output:** `file`, `changed[]` `{key, old, new}`, `rules` (all keys above, null where absent), `revision`, `changed` (bool), `warnings`.
- **Side effects:** Atomic `.kicad_pro` write; missing intermediate objects created; all other keys preserved. Nothing written when every value already matches.
- **Errors:** `not_found` (project file); `invalid_argument` (no value, negative or non-finite value, non-object JSON root/section); `conflict`.
- **KiCad versions:** 9 and 10 use the same keys.
- **Aliases:** none.
- **Notes:** The tool sets minimums only. Editor defaults belong to the Default net class. Each key is written once.
- **Scenarios:** SC-VER-014.

### `get_design_rules`
- **Toolset:** verification · **Access:** read · **Board access class:** project_file
- **Annotations:** readOnlyHint true, destructiveHint false, idempotentHint true, openWorldHint false
- **Purpose:** Read the board-wide minimum rules.
- **Input:** `project` or `board` (one req).
- **Output:** `file`, `rules` (every key listed under `set_design_rules`, null if absent), `custom_rules_file` (path of `.kicad_dru` or null).
- **Side effects:** none.
- **Errors:** `not_found`; `invalid_argument` (malformed JSON).
- **KiCad versions:** 9, 10.
- **Aliases:** none.
- **Scenarios:** SC-VER-014.

### `set_predefined_sizes`
- **Toolset:** verification · **Access:** write-project-file · **Board access class:** project_file
- **Annotations:** readOnlyHint false, destructiveHint false, idempotentHint true, openWorldHint false
- **Purpose:** Write the PCB editor's predefined track-width, via-size and differential-pair lists (A-VER-09).
- **Input:** `project` or `board` (one req); `track_widths` (number[], optional); `via_dimensions` (array of `{diameter, drill}`, optional); `diff_pair_dimensions` (array of `{width, gap, via_gap}`, optional); `expected_revision`. At least one list.
- **Output:** `file`, `track_widths`, `via_dimensions`, `diff_pair_dimensions` (as stored, sentinels included), `changed[]` (list names replaced), `revision`, `changed`, `note` (KiCad picks the lists up when the project is next opened).
- **Side effects:** Each list passed replaces the stored list in `board.design_settings`. KiCad's "use net class" sentinel (0, or all-zero entry) is always stored first and may not be supplied by the caller. Duplicates are removed keeping first-seen order. An empty array leaves only the sentinel.
- **Errors:** `invalid_argument` naming the index (`via_dimensions[2].drill`): non-finite or non-positive values, drill ≥ diameter, a caller-supplied zero entry.
- **KiCad versions:** 9, 10.
- **Aliases:** none.
- **Scenarios:** SC-VER-015.

### `get_predefined_sizes`
- **Toolset:** verification · **Access:** read · **Board access class:** project_file
- **Annotations:** readOnlyHint true, destructiveHint false, idempotentHint true, openWorldHint false
- **Purpose:** Read the predefined size lists.
- **Input:** `project` or `board` (one req).
- **Output:** `file`, `track_widths`, `via_dimensions`, `diff_pair_dimensions` (sentinels included; empty arrays when absent).
- **Side effects:** none.
- **Errors:** `not_found`; `invalid_argument`.
- **KiCad versions:** 9, 10.
- **Aliases:** none.
- **Scenarios:** SC-VER-015.

### `set_layer_constraints`
- **Toolset:** verification · **Access:** write-project-file · **Board access class:** project_file
- **Annotations:** readOnlyHint false, destructiveHint false, idempotentHint true, openWorldHint false
- **Purpose:** Set per-layer minimums as named custom rules in the board's `.kicad_dru` (A-VER-10).
- **Input:**
  | Field | Type | Req | Notes |
  |---|---|---|---|
  | `board` | string | yes | `.kicad_dru` is the board's sibling with the same stem |
  | `layer` | string | yes | Must be a layer of the board (canonical or board name; written canonical) |
  | `min_clearance` | number or null | no | null removes this tool's rule for that kind |
  | `min_track_width` | number or null | no | |
  | `min_via_diameter` | number or null | no | |
  | `min_hole_size` | number or null | no | KiCad `hole_size`: applies to pad holes on the layer as well as vias |
  | `expected_revision` | string | no | Revision of `.kicad_dru` |
  At least one kind given.
- **Output:** `rules_file`, `layer`, `rules[]` `{name, kind, min|null, action: inserted|replaced|removed|unchanged}`, `later_rules[]` (names of rules after ours in the file that also constrain that kind and may take precedence), `revision`, `changed`.
- **Side effects:** Creates `.kicad_dru` with `(version 1)` if missing. One rule per (layer, kind), with a deterministic name built from a fixed `okm_layer_` prefix, the layer and the kind; replaced in place on re-run. Other rules, comments and formatting are preserved. Atomic write.
- **Errors:** `invalid_argument` (layer not on the board; layer name containing a quote, backslash, parenthesis or newline; no kinds; negative values); `plan_blocked` (`rules_file_unparseable`: the existing file would be ignored by KiCad, A-VER-10); `conflict`.
- **KiCad versions:** 9, 10.
- **Aliases:** none.
- **Notes:** Rules are per kind, so updating one kind never drops another. The layer must exist. `later_rules` warns of rules that may take precedence, and an unparseable rules file is refused.
- **Scenarios:** SC-VER-016.

### `set_voltage_clearance_rules`
- **Toolset:** verification · **Access:** write-project-file · **Board access class:** project_file
- **Annotations:** readOnlyHint false, destructiveHint false, idempotentHint true, openWorldHint false
- **Purpose:** Generate voltage-graded clearance and creepage rules between net classes as a managed block at the end of `.kicad_dru` (A-VER-11).
- **Input:**
  | Field | Type | Req | Default | Notes |
  |---|---|---|---|---|
  | `board` | string | yes | | |
  | `classes` | array of `{name, voltage}` | yes | | ≥ 1; `voltage` is a number or `[min, max]` volts against one shared reference |
  | `spacing` | array of `{up_to, clearance, creepage?}` | yes | | ≥ 1; `up_to` in V inclusive; mm |
  | `pairs` | array of `{a, b, voltage}` | no | | Explicit working voltage for a class pair |
  | `other_nets_voltage` | number, `[min, max]` or null | no | 0 | null: no rules against unlisted nets |
  | `exclude_unconnected_nets` | bool | no | false | Leave KiCad's `unconnected-*` nets out of the catch-all rules |
  | `dry_run` | bool | no | false | Return rules and the rendered text without writing |
  | `expected_revision` | string | no | | |
- **Output:** `rules[]` `{a, b ("(other nets)" for catch-all), voltage, voltage_source: difference|pair|other_nets, clearance, creepage|null, rule_name}`, `rules_text` (dry run), `rules_file`, `revision`/`changed` when written, `warnings` (class not defined in `.kicad_pro`; creepage rules on a board without a closed Edge.Cuts outline, which some kicad-cli releases cannot evaluate).
- **Side effects:** Replaces the managed block (or appends it) at the end of `.kicad_dru`; creates the file with `(version 1)` if missing; atomic.
- **Errors:** `invalid_argument` (empty or duplicate classes; class name with quote, backslash, parenthesis or newline; range min > max; negative spacing; duplicate `up_to`; clearance or creepage falling as voltage rises; creepage dropped at a higher row; a working voltage above the last row; a pair with an unknown or identical class; negative pair voltage); `plan_blocked` (`rules_file_unparseable`; `managed_block_unterminated` when a begin marker has no end marker); `unsupported_capability` (`capability: creepage_rules`, `required_version: 9`) when the kicad-cli used for DRC is older than 9.
- **KiCad versions:** 9+ (creepage constraint and net-class conditions).
- **Aliases:** none.
- **Notes:** The gate uses the version of the kicad-cli that will run DRC. The outline warning uses parsed Edge.Cuts geometry, not a text search.
- **Scenarios:** SC-VER-017, SC-VER-018.

### `check_clearance`
- **Toolset:** verification · **Access:** read · **Board access class:** live_preferred
- **Annotations:** readOnlyHint true, destructiveHint false, idempotentHint true, openWorldHint false
- **Purpose:** Measure the spacing between two board objects: footprint anchors, footprint courtyards, or the true copper gap between two copper items (A-VER-12). Not a substitute for DRC.
- **Input:**
  | Field | Type | Req | Default | Notes |
  |---|---|---|---|---|
  | `board` | string | yes | | |
  | `board_source` | enum | no | `auto` | |
  | `item1`, `item2` | `{reference}` or `{uuid}` or `{reference, pin}` | yes | | `reference` = footprint; `reference`+`pin` = pad; `uuid` = track, arc, via, pad or zone |
  | `mode` | enum `anchor|courtyard|copper` | no | `anchor` | `anchor`/`courtyard` need footprints |
  | `layer` | string | no | | `copper` mode: measure only on this layer |
- **Output:** common: `mode`, `item1`, `item2` (resolved descriptions), `source`. `anchor`: `pos1`, `pos2`, `anchor_distance`. `courtyard`: `available`, `applicable`, `courtyard_clearance` (0 when overlapping), `overlaps`, `side1`, `side2`, `geometry1/2 {bbox, rotation}`, `reason_code` (`no_courtyard`, `malformed_courtyard`, `opposite_sides`), `unavailable_reference`. `copper`: `distance` (edge-to-edge, 0 if touching or overlapping; mm, 1 nm resolution), `closest_points [{x,y},{x,y}]`, `layer`, `required_clearance` (max of the two nets' effective net-class clearances and the board minimum), `required_source`, `meets_requirement`, `same_net` (bool; when true `meets_requirement` is null), `note` (custom rules not evaluated).
- **Side effects:** none.
- **Errors:** `not_found` (item); `ambiguous_target`; `invalid_argument` (mode/item mismatch; `copper` with items sharing no copper layer and no `layer`; zone without fill in `copper` mode, `reason: zone_unfilled`).
- **KiCad versions:** same.
- **Aliases:** none.
- **Notes:** Two modes measure footprint spacing (`anchor`, `courtyard`). The `copper` mode uses exact copper geometry and a net-class-aware required clearance, not bounding boxes.
- **Scenarios:** SC-VER-019, SC-VER-020.

### `audit_via_nets`
- **Toolset:** verification · **Access:** read · **Board access class:** file_only (reads the saved file, or a live copy when KiCad holds the board: convention 8)
- **Annotations:** readOnlyHint true, destructiveHint false, idempotentHint true, openWorldHint false
- **Purpose:** Detect vias whose net, position or existence changed relative to a reference version of the board (a file or a git revision) (A-VER-13).
- **Input:** `board` (req); `reference` (req): a `.kicad_pcb` path, or a git revision (`HEAD`, `HEAD~1`, sha, tag) of the same board file.
- **Output:** `reference` (description: file path or `git:<rev> (<sha>)`), `vias_reference`, `vias_board`, `vias_compared`, `net_changed_count`, `net_changed[]` `{uuid, position, start_layer, end_layer, reference_net, board_net, matched_by: uuid|position}`, `net_transitions {"A -> B": n}` (empty net shown as `<no net>`), `moved_count`, `moved[]` `{uuid, from, to}`, `added_count`, `added[]`, `removed_count`, `removed[]`, `summary`, `checked_source` (`saved_file` | `live_copy`), `warnings` (`unsaved_editor_changes_not_checked` when KiCad may hold unsaved work that was not compared).
- **Side effects:** Runs `git` (rev-parse, show) into a private temp file; removed afterwards.
- **Errors:** `not_found` (board, reference file); `invalid_argument` (empty reference or one starting with `-`; reference neither a file nor a commit; board not in a git repository for a revision reference); `invalid_argument` (`reason: not_a_board`) when either side does not parse; `external_tool_failed` (git missing).
- **KiCad versions:** 9 (net codes resolved through the net table) and 10 (net names on the via).
- **Aliases:** none.
- **Scenarios:** SC-VER-021, SC-VER-022.

### `check_pcb_readiness`
- **Toolset:** verification · **Access:** read (optional report file) · **Board access class:** live_preferred
- **Annotations:** readOnlyHint false, destructiveHint false, idempotentHint true, openWorldHint false
- **Purpose:** One gate answering "is this board ready to send to fabrication from the design-data side?" with verdict `READY` / `NOT READY` / `INCOMPLETE` and evidence for each check (A-VER-14).
- **Input:**
  | Field | Type | Req | Default | Notes |
  |---|---|---|---|---|
  | `project` | string | yes | | Root schematic and board resolved from the project |
  | `board_source` | enum | no | `auto` | For the sync dry run, `board_outline` and `zones_filled`; for the DRC checks, `saved` checks the saved file and `auto`/`live` a live copy when KiCad holds the board (convention 8) |
  | `checks` | string[] | no | all | Subset of the check ids below; skipped checks are reported as `not_requested` and make the verdict at best `INCOMPLETE` |
  | `output` | string | no | | `.json` report path |
  | `timeout_seconds` | int | no | 600 | per kicad-cli run |
- **Checks (ids):** `erc` (no active ERC errors), `erc_exclusions` (every exclusion `accepted`), `schematic_board_sync` (dry run of `update_pcb_from_schematic` has no additions, removals or conflicts), `drc` (no error-severity DRC violations), `unconnected` (zero unconnected items), `schematic_parity` (zero parity findings, and parity actually ran), `board_outline` (one closed Edge.Cuts outer loop), `zones_filled` (every copper zone has current fill). ERC/DRC warnings never block; they are listed.
- **Output:** `verdict` (`READY` | `NOT READY` | `INCOMPLETE`), `gate_status` (`pass` | `fail` | `blocked`), `checks[]` `{id, status: pass|fail|blocked|not_requested, summary, evidence {tool, counts, report_kicad_version, revision, checked_source: saved_file|live_copy|null (DRC checks only)}, blockers[] {code, message, reference|null, location|null}, warnings[]}`, `blockers_total`, `revisions {schematic, board, project}`, `kicad_cli_version`, `output|null`.
- **Side effects:** Runs ERC and DRC via kicad-cli (refill for analysis only); runs the sync planner without applying; optional report file (atomic).
- **Errors:** `not_found` (project, root schematic, board); `invalid_argument` (unknown check id; `output` not `.json`). A check that cannot run is never an error: it is `blocked` with the reason (e.g. `kicad_unavailable` for a sync dry run that needs the live board, `external_tool_failed`).
- **KiCad versions:** 9 and 10.
- **Aliases:** none.
- **Notes:** The full check set is defined here. Verdict lattice: any blocked → `INCOMPLETE`, else any fail → `NOT READY`, else `READY`.
- **Scenarios:** SC-VER-023, SC-VER-024, SC-VER-025.

### `validate_schematic_file`
- **Toolset:** verification · **Access:** read · **Board access class:** n/a
- **Annotations:** readOnlyHint true, destructiveHint false, idempotentHint true, openWorldHint false
- **Purpose:** Structural lint of one `.kicad_sch` with line and column for every fault, optionally confirmed by kicad-cli loading a copy (A-VER-15).
- **Input:** `schematic` (req); `run_kicad_cli` (bool, default true); `timeout_seconds` (default 180).
- **Output:** `path`, `valid` (no error-severity issues), `error_count`, `warning_count`, `issues[]` `{severity, code, message, line, column}` sorted by line then column, `semantic_checks_ran`, `component_count` (only when semantic checks ran), `kicad_cli` `{ran: false, reason} | {ran: true, ok, exit_code, output (≤ 2000 chars)}`, `summary`.
- **Issue codes:** `unterminated_string`, `unbalanced_close`, `unclosed_form`, `trailing_content`, `empty_file`, `wrong_root`, `indent_depth_mismatch`, `orphan_fragment`, `item_in_sheet_instances` (error), `reference_mismatch` (warning), `missing_lib_symbols` (warning), `kicad_cli_rejected` (error).
- **Side effects:** none on the file. kicad-cli runs on a copy in a private temp dir.
- **Errors:** `not_found`; `invalid_argument` (`reason: not_utf8`). Invalid content is a successful result with `valid: false`.
- **KiCad versions:** confirmation uses the kicad-cli schematic upgrade command as a load probe on the copy (9+); skipped with a reason when unavailable, when the file exceeds 64 MiB, or on timeout.
- **Aliases:** `validate_schematic`.
- **Scenarios:** SC-VER-026, SC-VER-027.

### `validate_symbol_library_file`
- **Toolset:** verification · **Access:** read · **Board access class:** n/a
- **Annotations:** readOnlyHint true, destructiveHint false, idempotentHint true, openWorldHint false
- **Purpose:** Structural lint of one `.kicad_sym` library, optionally confirmed by kicad-cli (A-VER-15).
- **Input:** `library` (req, `.kicad_sym`); `run_kicad_cli` (default true); `timeout_seconds` (default 180).
- **Output:** as `validate_schematic_file`, with `symbol_count` (distinct top-level symbols, duplicates and escaped units included) instead of `component_count`.
- **Issue codes:** the structural codes (root must be `kicad_symbol_lib`), `orphan_fragment` (under the root, or effects/hide/at/font/justify directly inside a symbol), `unnamed_symbol` (error), `duplicate_symbol` (warning), `escaped_unit` (warning), `unit_name_mismatch` (error), `kicad_cli_rejected`.
- **Side effects / Errors / KiCad versions:** as `validate_schematic_file`, using the symbol-library upgrade command on a copy.
- **Aliases:** `validate_symbol_library`.
- **Scenarios:** SC-VER-028.


---

## Inventory-derived additions

These checking features were not covered by the core tools: ERC/DRC severity settings and the ERC pin-conflict map, exclusions with comments, the full custom-rules language (only two managed rule generators existed), DRC marker injection, a board/footprint file validator with repair, and constraint resolution ("which rule sets this clearance"). Seven tools are added to the `verification` toolset, plus one parameter on `check_clearance`. Harness scenarios check them against this spec and kicad-cli oracles.

| Toolset | New tools | Tools |
|---|---|---|
| `verification` | 7 | `get_check_settings`, `set_check_settings`, `manage_exclusions`, `get_custom_rules`, `set_custom_rules`, `inject_drc_marker`, `validate_pcb_file` |

**Owner ruling on open files (DECISIONS.md).** For the new project-file writers below, domain convention 4's `project_open_in_kicad` warning does not apply: when KiCad has the project open, they write nothing and fail with `not_permitted` (`reason: file_open_in_kicad`, `path`, hint "Close the project in KiCad and retry"). There is no override.

---

### `get_check_settings`
- **Toolset:** verification · **Access:** read · **Mode class:** read · **Board access class:** n/a
- **Annotations:** readOnlyHint true, destructiveHint false, idempotentHint true, openWorldHint false
- **Purpose:** Read the ERC or DRC settings of a project: per-rule severities, the ERC pin-conflict map and the ERC "show all errors" option.
- **Input:**
  | Field | Type | Req | Default | Notes |
  |---|---|---|---|---|
  | `project` | string | yes | — | |
  | `kind` | `erc` \| `drc` | yes | — | |
  | `include_defaults` | bool | no | `true` | Also list rules the file does not mention, with KiCad's default severity for the detected version. |
- **Output:** `kind`, `project_file`, `revision`, `severities [{rule, severity: error|warning|ignore, source: file|default, description}]`, ERC only: `pin_map {electrical_types: [12 names], matrix: [[ok|warning|error]] (12×12, symmetric as KiCad shows it)}`, `show_all_errors` (bool|null), `unknown_rules [names in the file this version does not know]`.
- **Side effects:** none.
- **Errors:** `not_found`; `invalid_argument` (`reason: parse_failed`).
- **KiCad versions:** File route (`.kicad_pro` `erc.rule_severities`, `erc.pin_map`; `board.design_settings.rule_severities`); 9, 10, 11. The rule list and defaults per version come from the adapter table (A-INV-VER-05), seeded from the rule ids kicad-cli reports. KiCad 11 (unconfirmed) adds DRC severity settings over IPC; not used.
- **Aliases:** none.
- **Covers:** F-SCH-SETUP-003, F-PCB-RULE-004
- **Scenarios:** SC-INV-VER-001

### `set_check_settings`
- **Toolset:** verification · **Access:** write-project-file · **Mode class:** write · **Board access class:** project_file
- **Annotations:** readOnlyHint false, destructiveHint false, idempotentHint true, openWorldHint false
- **Purpose:** Change ERC or DRC rule severities (including "ignore" a test), the ERC pin-conflict map, or the ERC "show all errors" option.
- **Input:**
  | Field | Type | Req | Default | Notes |
  |---|---|---|---|---|
  | `project` | string | yes | — | |
  | `kind` | `erc` \| `drc` | yes | — | |
  | `severities` | `{rule: error \| warning \| ignore \| null}` | no | — | `null` resets the rule to KiCad's default (removes the key). |
  | `pin_map` | `{"<type_a>/<type_b>": ok \| warning \| error}` | no | — | ERC only. Types: `input`, `output`, `bidirectional`, `tri_state`, `passive`, `free`, `unspecified`, `power_in`, `power_out`, `open_collector`, `open_emitter`, `no_connect`. Both orders are set. |
  | `pin_matrix` | 12 × 12 array of `0`/`1`/`2` or `ok`/`warning`/`error` | no | — | ERC only (spec addition). The whole map exactly as `erc.pin_map` in a `.kicad_pro`, rows and columns in the order of `pin_map`'s types. Written as given; an uneven map (a pair with a different level in each order) warns `pin_map_not_symmetric`. `pin_map` entries apply on top of it. Not with `reset_pin_map`. |
  | `reset_pin_map` | bool | no | `false` | ERC only: restore KiCad's default matrix. |
  | `show_all_errors` | bool | no | — | ERC only. |
  | `expected_revision` | string | no | — | Revision of `.kicad_pro`. |
  At least one change is required.
- **Output:** `changes [{target, before, after}]`, `revision`, `changed`, `warnings`.
- **Side effects:** One atomic rewrite of `.kicad_pro`; other keys preserved.
- **Retired rule names (spec addition):** a severity for a check that older KiCad versions wrote and the project's version no longer has (ERC `bus_label_syntax`, `conflicting_netclasses`, and on KiCad 10 `global_label_dangling`; DRC `hole_near_hole`, `overlapping_pads`, `zone_has_empty_net`) is not written and gives warning `retired_rule`. KiCad loads such projects and ignores those keys. Any other unknown name is still refused.
- **Errors:** `invalid_argument` (unknown rule id, with `known_rules`; unknown pin type; `pin_matrix` not 12 × 12 levels, or with `reset_pin_map`; ERC-only field with `kind: drc`; nothing to change); `not_permitted` (`file_open_in_kicad`); `conflict`; `not_found`.
- **KiCad versions:** File route; 9, 10, 11. A rule id that exists only in 10 (for example the 10.0 DRC checks for track endpoints off via centre or footprint type mismatch) is refused on a 9 project with `unsupported_capability` (`capability: rule:<id>`, `required_version: "10"`).
- **Aliases:** none.
- **Covers:** F-SCH-SETUP-003, F-SCH-ERC-004, F-SCH-ERC-005, F-PCB-RULE-004
- **Scenarios:** SC-INV-VER-001, SC-INV-VER-002, SC-INV-VER-012

### `manage_exclusions`
- **Toolset:** verification · **Access:** write-project-file · **Mode class:** write · **Board access class:** project_file
- **Annotations:** readOnlyHint false, destructiveHint false, idempotentHint true, openWorldHint false
- **Purpose:** Add, remove or re-comment ERC or DRC exclusions in the project file, or exclude every violation of one rule, using violations exactly as `run_erc` / `run_drc` returned them. (Listing is `run_erc`/`run_drc` with `include_exclusions`.)
- **Input:**
  | Field | Type | Req | Default | Notes |
  |---|---|---|---|---|
  | `project` | string | yes | — | |
  | `kind` | `erc` \| `drc` | yes | — | |
  | `action` | `add` \| `remove` \| `update_comment` \| `exclude_rule` | yes | — | `exclude_rule` sets the rule's severity to `ignore` (same effect as KiCad's "Exclude all violations of this type"; it is not an exclusion entry). |
  | `violations` | `[{rule, items: [{uuid}], pos?: {x,y}}]` | add/remove/update_comment | — | 1–1000, as returned in `run_erc.violations` / `run_drc` / `get_drc_violations`. Items order as reported. |
  | `comment` | string | no | `""` | Exclusion comment (≤ 1000 chars, no newlines). For `add` and `update_comment`. |
  | `rule` | string | exclude_rule | — | |
  | `expected_revision` | string | no | — | |
- **Output:** `entries [{rule, items, comment, action: added|removed|updated|unchanged|not_found}]`, `exclusion_count`, `revision`, `changed`, `warnings` (`comment_not_supported_in_this_version`).
- **Side effects:** One atomic rewrite of `.kicad_pro` (`erc.erc_exclusions` or `board.design_settings.drc_exclusions`), in the entry syntax of the file's version (A-INV-VER-02).
- **Errors:** `invalid_argument` (unknown rule; empty item list; comment too long); `not_found` (`remove`/`update_comment` entry absent is reported per entry, not as an error); `not_permitted` (`file_open_in_kicad`); `conflict`.
- **KiCad versions:** File route; 9, 10, 11. Entry string formats differ by version and are produced by the adapter; where a version stores no comment, the comment is dropped with a warning. Verify the exact syntax against KiCad-written files early (OQ-60).
- **Aliases:** none.
- **Covers:** F-SCH-ERC-003, F-PCB-DRC-004
- **Scenarios:** SC-INV-VER-003, SC-INV-VER-004

### `get_custom_rules`
- **Toolset:** verification · **Access:** read · **Mode class:** read · **Board access class:** project_file (reads `.kicad_dru`)
- **Annotations:** readOnlyHint true, destructiveHint false, idempotentHint true, openWorldHint false
- **Purpose:** Parse a board's custom design rules file into structured rules, report syntax errors with line and column, and optionally ask kicad-cli whether KiCad accepts the file.
- **Input:**
  | Field | Type | Req | Default | Notes |
  |---|---|---|---|---|
  | `board` | string | one of | — | The `.kicad_dru` beside it is read. |
  | `rules_file` | string | one of | — | Explicit `.kicad_dru`. |
  | `validate` | bool | no | `false` | Also run `kicad-cli pcb drc` on a temp copy of the board (needs `board`) and collect rule-parse errors KiCad reports. |
  | `timeout_seconds` | int | no | 120 | For `validate`. |
- **Output:** `rules_file {path, exists, revision}`, `version`, `rules [{name, index, layer|null, condition|null, severity|null, constraints [{type, min|null, opt|null, max|null, unit: mm|ps|deg|none, raw}], managed_by: okm_layer|okm_voltage|null, span {line_start, line_end}}]`, `comments_preserved`, `syntax_errors [{line, column, message}]`, `kicad_validation {ran, accepted: bool|null, messages[]}`, `unknown_constraint_types [names]`.
- **Side effects:** With `validate`, a temp copy of board and rules file, deleted afterwards.
- **Errors:** `not_found`; `invalid_argument` (neither or both of `board`/`rules_file`; `validate` without `board`); `external_tool_failed` (validate).
- **KiCad versions:** File route; 9, 10, 11 (A-INV-VER-03). Constraint types the version does not know are reported in `unknown_constraint_types` (for example time-domain `*_delay` constraints on 9). KiCad 11 (unconfirmed) Get/SetCustomDesignRules over IPC is not used.
- **Aliases:** none.
- **Covers:** F-PCB-RULE-005, F-PCB-RULE-009
- **Scenarios:** SC-INV-VER-005

### `set_custom_rules`
- **Toolset:** verification · **Access:** write-project-file · **Mode class:** write · **Board access class:** project_file
- **Annotations:** readOnlyHint false, destructiveHint true (`replace_all`, `delete`), idempotentHint true, openWorldHint false
- **Purpose:** Add, replace or delete named rules in a board's `.kicad_dru` using the full custom-rules language (conditions, layers, severities and any constraint), with syntax validation before writing. Also the headless form of KiCad 10's graphical DRC Rule Editor, which edits the same file.
- **Input:**
  | Field | Type | Req | Default | Notes |
  |---|---|---|---|---|
  | `board` | string | yes | — | |
  | `action` | `upsert` \| `delete` \| `replace_all` | yes | — | `replace_all` keeps OKM-managed blocks unless `include_managed: true`. |
  | `rules` | array | upsert/replace_all | — | Structured rules, below. |
  | `raw` | string | no | — | Alternative to `rules` for upsert/replace_all: rule text (one or more `(rule …)` forms) parsed and checked the same way. |
  | `names` | string[] | delete | — | Rule names. |
  | `position` | `end` \| `start` \| `{before: name}` \| `{after: name}` | no | `end` | Where new rules go (order matters: later rules win). Replaced rules stay in place. |
  | `include_managed` | bool | no | `false` | Allow touching rules in `set_layer_constraints` / `set_voltage_clearance_rules` managed blocks. |
  | `dry_run` | bool | no | `true` | Return the resulting file text and validation only. |
  | `validate_with_kicad` | bool | no | `true` | Also run kicad-cli on a temp copy before applying. |
  | `expected_plan_revision` | string | apply | — | |
  | `expected_revision` | string | no | — | Revision of `.kicad_dru`. |

  Structured rule:
  | Field | Type | Req | Notes |
  |---|---|---|---|
  | `name` | string | yes | No `"`, `\`, newline. Unique in the file. |
  | `condition` | string | no | KiCad rule expression (`A.NetClass == 'HV'`, `A.insideCourtyard('U1')`, `A.memberOfSheet('/power/')`, `A.hasComponentClass('X')`, `A.getField('Voltage') > 50`, `A.fromTo('U1-1','U2-3')`, `A.intersectsArea('keepout1')`, …). Checked for balanced quotes and parentheses and known function names for the version (A-INV-VER-03); unknown functions give warning `unknown_function`, not an error. |
  | `layer` | string | no | Layer name, `outer` or `inner`. |
  | `severity` | `error` \| `warning` \| `ignore` \| `exclusion` | no | |
  | `constraints` | `[{type, min?, opt?, max?, value?}]` | yes | `type`: `clearance`, `hole_clearance`, `edge_clearance`, `hole_size`, `hole_to_hole`, `courtyard_clearance`, `silk_clearance`, `text_height`, `text_thickness`, `track_width`, `annular_width`, `via_diameter`, `connection_width`, `diff_pair_gap`, `diff_pair_uncoupled`, `skew`, `length`, `via_count`, `thermal_relief_gap`, `thermal_spoke_width`, `min_resolved_spokes`, `zone_connection`, `disallow`, `creepage`, `physical_clearance`, `physical_hole_clearance`, `assertion`, `track_angle`, `track_segment_length`, `solder_mask_expansion`, `solder_paste_abs_margin`, `solder_paste_rel_margin`, `max_uncoupled_length`, delay types (10). Lengths in mm, delays in ps, angles in degrees; `disallow` and `zone_connection` take `value`. The list per version is the adapter's table (taken from KiCad's documentation of the custom rules language). |
- **Output:** `plan {text (full resulting file), diff (unified, against current), rules [{name, action: inserted|replaced|deleted|unchanged}]}`, `validation {okm_parse: ok|errors[], kicad: {ran, accepted, messages[]}}`, `later_rules_overriding [{rule, overridden_by}]`, `plan_revision`; on apply `revision`, `changed`.
- **Side effects:** Creates `.kicad_dru` with `(version 1)` if missing. Edits spans in place, preserving comments and formatting of untouched rules (A-VER-10, A-INV-VER-03). Atomic write.
- **Errors:** `invalid_argument` (bad name, duplicate name, missing constraints, unknown constraint type, unbalanced condition, `raw` unparseable with `line`/`column`); `plan_blocked` (`rules_file_unparseable` for an existing file KiCad would ignore; `kicad_rejected` when kicad-cli reports a rule error, with messages; `managed_rule` without `include_managed`); `unsupported_capability` (`capability: fmt_drc_delay_constraints`, `required_version: "10"`, for delay constraints on a KiCad 9 board); `not_permitted` (`file_open_in_kicad`); `stale_target`; `conflict`; `not_found` (delete of absent names is reported as `unchanged`, not an error).
- **KiCad versions:** File route plus kicad-cli validation; 9, 10, 11. KiCad 10 adds time-domain constraints and the graphical rule editor (which reads and writes this same file). KiCad 11 (unconfirmed) IPC custom-rules commands are not used.
- **Aliases:** none.
- **Covers:** F-PCB-RULE-005, F-PCB-RULE-006, F-PCB-RULE-007, F-PCB-RULE-008, F-PCB-RULE-009, F-PCB-RULE-010, F-PCB-TUNE-008, F-PCB-KEEP-002
- **Scenarios:** SC-INV-VER-006, SC-INV-VER-007

### `inject_drc_marker`
- **Toolset:** verification · **Access:** write-live · **Mode class:** write · **Board access class:** live_only
- **Annotations:** readOnlyHint false, destructiveHint false, idempotentHint false, openWorldHint false
- **Purpose:** Place a custom DRC marker in the open PCB editor, so a finding from OKM (or any review) appears in KiCad's DRC list and on the canvas.
- **Input:**
  | Field | Type | Req | Default | Notes |
  |---|---|---|---|---|
  | `board` | string | yes | — | Board KiCad must hold. |
  | `message` | string | yes | — | 1–500 chars. |
  | `severity` | `error` \| `warning` | no | `warning` | |
  | `position` | `{x, y}` | no | first item's position | mm. |
  | `items` | `[{uuid} \| {reference} \| {reference, pad}]` | no | — | Up to 2 items KiCad attaches the marker to. |
- **Output:** `marker {uuid|null, position, severity}`, `revision` (live commit id), `changed: true`.
- **Side effects:** One IPC call; the marker lives in KiCad's DRC results and is not saved in the board file (KiCad decides; reported as `persisted: false` unless the readback shows otherwise).
- **Errors:** `unsupported_capability` (`capability: ipc_inject_drc_error`, `required_version: "10"`); `kicad_unavailable`; `wrong_document`; `not_found` (item); `invalid_argument`.
- **KiCad versions:** IPC InjectDrcError, KiCad 10 (`ipc_inject_drc_error`). KiCad 9: always `unsupported_capability`. KiCad 11: probed.
- **Aliases:** none.
- **Covers:** F-PCB-DRC-006
- **Scenarios:** SC-INV-VER-008

### `validate_pcb_file`
- **Toolset:** verification · **Access:** read (writes only a repaired copy to `repair_output`) · **Mode class:** export · **Board access class:** file_only (reads the saved file)
- **Annotations:** readOnlyHint false, destructiveHint false, idempotentHint true, openWorldHint false
- **Purpose:** Structural and semantic lint of one `.kicad_pcb` or `.kicad_mod` with line and column for every fault, optionally writing a repaired copy (KiCad's "Repair Board" / "Repair Footprint" equivalents). The input file is never modified.
- **Input:**
  | Field | Type | Req | Default | Notes |
  |---|---|---|---|---|
  | `file` | string | yes | — | `.kicad_pcb` or `.kicad_mod`. |
  | `checks` | string[] | no | all | `structure`, `duplicate_uuids`, `dangling_net_references`, `footprint_lib_links`, `zero_size_pads`, `unknown_layers`, `unclosed_outline`, `orphan_group_members`, `invalid_padstack`, `duplicate_pad_numbers`. |
  | `run_kicad_cli` | bool | no | `true` | Confirm by loading a copy with kicad-cli (`pcb upgrade` on 10, `pcb export svg` load probe on 9; footprints via `fp upgrade` on a temp library). |
  | `repair_output` | string | no | — | Write a repaired copy here (new file only, never the input path). |
  | `repairs` | string[] | no | all safe repairs | `regenerate_duplicate_uuids`, `remove_dangling_net_refs`, `remove_orphan_group_members`, `drop_zero_size_pads` (opt-in only), `normalise_layer_names`. |
- **Output:** `file {path, kind, format_version}`, `valid`, `issues [{code, severity: error|warning, line, column, message, object {kind, uuid|reference}|null, repairable}]`, `semantic_checks_ran`, `kicad_cli {ran, exit_code, output_head}`, `repair {output, applied [{code, count}], skipped [{code, reason}], revision}|null`.
- **Side effects:** Temp copy for kicad-cli; optional atomic write of `repair_output`.
- **Errors:** `not_found`; `invalid_argument` (`wrong_root`, `not_utf8`, `repair_output` equals the input or an existing design file); `path_not_allowed`; `external_tool_failed` (only when `run_kicad_cli` was requested and kicad-cli is missing: reported as `kicad_cli.ran: false` with reason, not an error, unless no checks could run).
- **KiCad versions:** Pure-Python scan (A-INV-VER-04) for 9, 10, 11 formats; unknown tokens are not errors. Load probe through kicad-cli 9+.
- **Aliases:** none.
- **Notes:** The inventory lists "repair" as GUI actions that change the open document. Writing a repaired copy keeps the tool safe under the open-file ruling and lets the user review before replacing.
- **Covers:** F-PCB-INSP-008, F-FPE-REP-001
- **Scenarios:** SC-INV-VER-009, SC-INV-VER-010

---

### Parameter extensions to existing tools

#### `check_clearance` (+explain_rules)
  | Field | Type | Req | Default | Notes |
  |---|---|---|---|---|
  | `explain_rules` | bool | no | `false` | `copper` mode: explain where the required clearance comes from. |
- **Output additions:** `resolution {required_clearance, winning_source: board_minimum|netclass|custom_rule|footprint_override|pad_override|zone, winning_rule|null, candidates [{source, name, value, applies: true|false|unknown, reason}], unevaluated [{rule, reason: unsupported_function|needs_kicad_geometry}], complete: bool}`. When a candidate's applicability is `unknown`, `complete` is false and `meets_requirement` is reported against the largest value that may apply, with `note`.
- **Side effects / Errors:** unchanged; the rules file is read with the `get_custom_rules` parser (an unparseable file gives `resolution.complete: false`, `reason: rules_file_unparseable`).
- **KiCad versions:** Pure-Python, best effort (A-INV-VER-01). KiCad's Clearance Resolution inspector is GUI-only on 9/10; KiCad itself remains the authority through `run_drc`.
- **Covers:** F-PCB-RULE-011 · **Scenarios:** SC-INV-VER-011
