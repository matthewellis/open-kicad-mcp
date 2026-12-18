# Review tools

SPDX-License-Identifier: Apache-2.0

## Purpose

These tools run heuristic design audits on saved designs and combine them into one evidence-gated review. They also keep a machine-checkable design requirements record. No tool in this file changes a schematic or a board. `set_design_requirements` writes only `.okm/requirements.json`.

| Toolset | Active | Deferred | Tools |
|---|---|---|---|
| `review` | 9 | 0 | `audit_decoupling`, `audit_connections`, `audit_power_rails`, `audit_manufacturing`, `check_bom_health`, `run_design_review`, `get_design_requirements`, `set_design_requirements`, `check_design_requirements` |

## Domain conventions

### R1. What the audits read

- The schematic audits (decoupling, connections, power rails) work from the **netlist of the owning root schematic**. That netlist comes from a temporary `kicad-cli sch export netlist --format kicadxml` export, which is parsed as in A-EXP-07 and described in A-REV-01.
- Because the netlist covers the whole hierarchy, nets that cross sheets are merged correctly. A capacitor on another sheet counts.
- `check_bom_health` reads the saved schematic files directly, without kicad-cli.
- `audit_manufacturing` reads the saved board file.
- Every audit reads saved files only. When a KiCad lock file is present, the result carries the warning `open_in_kicad`.

### R2. `schematic_scope`

The schematic audits take `schematic_scope`:
- `file` (default): only the parts placed on the given file count as audit **subjects**. Their nets are still evaluated across the whole project netlist. The owning root is found by searching the project for the root whose hierarchy contains the file. If the file is not reachable from any root, it is treated as its own root.
- `hierarchy`: `schematic` must be a root, and every part in the hierarchy is a subject. A non-root input fails with `invalid_argument` (`reason: not_root_sheet`).
- Any other value fails with `invalid_argument`.

### R3. Finding object

Every audit finding has these fields:
- `severity`: `error` | `warning` | `info`.
- `code`: a stable snake_case identifier, listed per audit.
- `category`: the audit name.
- `references`: array, possibly empty.
- `net`: string or null.
- `pin`: `{reference, pin, pin_name}` or null.
- `sheet_path`: string or null.
- `message`: human text.
- `recommendation`: human text.

### R4. Audit result envelope

Every audit returns:
- `audit` (name).
- `schematic_scope`.
- `status`: `complete` | `partial` | `failed`.
- `coverage`: `{root, sheet_instances, schematic_files, subject_parts, nets}`.
- `findings[]`.
- `counts`: `{error, warning, info}`.
- `diagnostics[]`: `{code, message, source}`. Codes include `netlist_export_failed`, `sheet_missing`, `sheet_cycle`, `schematic_parse_failed` and `unresolved_library_symbol`.
- `not_checked[]`: the checks this audit deliberately does not perform, each `{check, reason}`. These are the v1 deferrals listed per tool, so a caller never assumes a check ran when it did not.
- `warnings`.

If any diagnostic is present, `status` is `partial`. If no subject could be evaluated, `status` is `failed` and the call still succeeds, so callers see the evidence. Infrastructure faults are errors: kicad-cli not found → `external_tool_failed`.

### R5. Heuristic classifiers

The classifiers are shared and live in one place (A-REV-02): power and ground nets, capacitors, bulk capacitance, pull-ups, test points, and part-number fields. Where a classifier uses KiCad pin electrical types, those come from the netlist (`pintype`).

### R6. Annotations

- The audits and `get`/`check_design_requirements`: readOnlyHint true, destructiveHint false, idempotentHint true, openWorldHint false.
- `set_design_requirements`: readOnlyHint false, destructiveHint true (it replaces the whole record), idempotentHint true, openWorldHint false.

### R7. Later-phase checks

Each check below is part of OKM's contract but is scheduled in a later roadmap phase (M9, see 06-roadmap.md). Until a check ships, the audit lists it in `not_checked`, so a verdict never implies it ran:

| Audit | Later-phase check | Why later / interim coverage |
|---|---|---|
| `audit_connections` | LED series-resistor check | High false-positive rate with constant-current drivers. Needs part-role data, which the design requirements record could supply later. |
| `audit_connections` | Floating inputs, shorted or conflicting outputs | Already covered by KiCad ERC (`pin_not_connected`, `pin_to_pin`). `run_design_review` includes ERC. |
| `audit_power_rails` | Regulator output-capacitor check | Needs knowledge of regulator pin roles. Only indirectly covered, by "rail has no capacitor". |
| `audit_power_rails` | Current budget | Covered by `check_design_requirements` when the record has rail budgets. |
| `check_bom_health` | Lifecycle, stock and preferred-distributor checks | Online or catalogue data. Covered by the parts-sourcing domain (`qualify_part`, `get_jlcpcb_part`). |
| `audit_manufacturing` | Via-in-pad, acid traps, silkscreen-over-pad overlap | Need copper and silk geometry analysis beyond v1. DRC covers silk-to-pad clearance where the rules enable it. |
| `audit_decoupling` | Physical capacitor-to-pin distance on the PCB | Schematic-only audit. Placement tools cover proximity. |

---

## Toolset: `review`

### `audit_decoupling`
- **Toolset:** review · **Access:** read · **Board access class:** n/a
- **Annotations:** R6
- **Purpose:** Find IC power-input pins whose net has no capacitor on it.
- **Input:**

  | Field | Type | Req | Default | Notes |
  |---|---|---|---|---|
  | `schematic` | string | yes | | `.kicad_sch` |
  | `schematic_scope` | enum `file`\|`hierarchy` | no | `file` | R2 |
  | `include_named_power_pins` | bool | no | false | Also treat pins whose *name* matches the power-pin name pattern as power inputs, even when their electrical type is not `power_in`. |

- **Output:** R4, plus `total_power_pins`, `pass_count`, `pcb_distance_checked` (true only when a `board` was given and every passing pin was judged).
- **Behaviour (A-REV-03):**
  - **Subjects.** Every `power_in` pin on a subject part, plus the named power pins when that option is set.
  - **Excluded:**
    - pins on a ground net;
    - pins with a no-connect;
    - pins whose net has only that one pin;
    - parts that are DNP or not on the board;
    - capacitors themselves.
  - **Result.** A pin passes when its net, across the hierarchy, contains a pin of any capacitor that is not DNP. A failing pin gives finding `missing_decoupling` (error), recommending a 100 nF ceramic capacitor close to the pin.
- **Side effects:** none (temporary netlist file).
- **Errors:** `not_found`, `path_not_allowed`, `invalid_argument`, `external_tool_failed` (netlist export).
- **KiCad versions:** 9 and 10.
- **Aliases:** none.
- **Notes:**
  - Pins are selected by electrical type `power_in` from the netlist, so cross-sheet capacitors count. Matching by pin name is an opt-in (`include_named_power_pins`).
  - Pins on ground nets and DNP parts are excluded.
- **Scenarios:** SC-REV-001, SC-REV-002, SC-REV-003

### `audit_connections`
- **Toolset:** review · **Access:** read · **Board access class:** n/a
- **Annotations:** R6
- **Purpose:** Check that I2C lines and active-low reset pins have pull-up resistors.
- **Input:** `schematic` (required), `schematic_scope` (default `file`).
- **Output:** R4, plus `checked_nets` (`{i2c: n, reset: n}`).
- **Behaviour (A-REV-04):**
  - **I2C.** For a subject part that has both an SDA-like and an SCL-like pin, the net of each of those pins must have a pull-up. A pull-up is a resistor with one pin on that net and its other pin on a supply rail. A resistor to ground is a pull-down and does not count. Missing pull-up → `missing_i2c_pullup` (warning).
  - **Reset.** Pins named RESET, NRST, RST, MCLR (with optional `~`/`/`/`n`/`_N` active-low markers), but not names containing OUT, must have a pull-up on their net. Missing → `missing_reset_pullup` (warning).
  - Unnamed nets are checked as well. Findings report the KiCad net name, for example `Net-(U1-SDA)`.
  - A net already reported for one part is not reported again for another part.
- **Not checked (v1):** LED series resistors, floating inputs, shorted outputs (R7).
- **Side effects:** none.
- **Errors:** as `audit_decoupling`.
- **KiCad versions:** 9 and 10.
- **Aliases:** none.
- **Notes:**
  - Unnamed nets are checked too.
  - A pull-up must reach a supply rail.
  - The checks that were described but never implemented are deferred and declared in `not_checked`.
- **Scenarios:** SC-REV-004, SC-REV-005, SC-REV-006

### `audit_power_rails`
- **Toolset:** review · **Access:** read · **Board access class:** n/a
- **Annotations:** R6
- **Purpose:** For each supply rail, report missing decoupling, missing bulk capacitance and a missing test point.
- **Input:** `schematic` (required), `schematic_scope` (default `file`), `bulk_threshold_uf` (number, default 10.0).
- **Output:** R4, plus `rails[]` (`{net, capacitor_count, bulk_capacitor_count, max_capacitance_uf, test_points[]}`).
- **Behaviour (A-REV-05):**
  - **Rails** are nets driven by a power symbol, or with a power-net name (A-REV-02), excluding ground nets. In `file` scope, only rails that touch a subject part are reported.
  - No non-DNP capacitor on the rail → `rail_without_capacitor` (error).
  - Capacitors present, but none whose parsed value is at least `bulk_threshold_uf` → `rail_without_bulk_capacitor` (warning).
  - A capacitor whose value cannot be parsed never counts as bulk, and produces `unparsed_capacitor_value` (info).
  - No test point on the rail → `rail_without_test_point` (info).
- **Not checked (v1):** regulator output capacitors, current budget (R7).
- **Side effects:** none.
- **Errors:** as `audit_decoupling`.
- **KiCad versions:** 9 and 10.
- **Aliases:** none.
- **Notes:** Bulk capacitance is decided by parsing the value and comparing it with a threshold, not by matching a fixed list of value strings. Values such as 15 µF or 33 µF count as bulk.
- **Scenarios:** SC-REV-007, SC-REV-008

### `audit_manufacturing`
- **Toolset:** review · **Access:** read · **Board access class:** n/a (saved file)
- **Annotations:** R6
- **Purpose:** A quick design-for-manufacture audit of the saved board against the fab house's capability. It does not run DRC.
- **Input:** `board` (required); `fab_house` (`jlcpcb`|`pcbway`|`oshpark`|`generic`; resolved argument → project config → user config → `jlcpcb`, as in export-manufacturing.md).
- **Output:** R4 (without `schematic_scope`), plus `fab_house`, `fab_house_source`, `fab_capability`, `components {front, back}`, `min_track_width_on_board_mm` (or null).
- **Behaviour (A-REV-07):**
  - **Outline.** No Edge.Cuts geometry → `missing_outline` (error). Geometry is detected by parsing, not by text search.
  - **Narrow tracks.** Any track or arc narrower than the fab minimum → `track_below_fab_minimum` (error, with count and smallest width).
  - **Design rule.** The project's minimum track width rule below the fab minimum → `rule_below_fab_minimum` (warning).
  - **Two-sided assembly.** Footprints on both sides → `two_sided_assembly` (info, with counts).
  - **Footprint origins.** Two footprint origins less than 1.0 mm apart → `footprint_origins_close` (warning, naming both references). This is a proximity test only; it is not presented as a silkscreen or courtyard check.
- **Not checked (v1):** via-in-pad, acid traps, silkscreen overlap (R7).
- **Side effects:** none.
- **Errors:** `not_found`, `path_not_allowed`, `invalid_argument` (unknown fab house).
- **KiCad versions:** 9 and 10 board files.
- **Aliases:** none.
- **Notes:**
  - An unknown fab-house value is refused rather than replaced by a default.
  - The track check looks at real track widths and keeps the rule check as a warning.
  - The finding names describe what is actually measured.
- **Scenarios:** SC-REV-009, SC-REV-010

### `check_bom_health`
- **Toolset:** review · **Access:** read · **Board access class:** n/a
- **Annotations:** R6
- **Purpose:** Check that every BOM part has a value, a footprint and a part number.
- **Input:**

  | Field | Type | Req | Default | Notes |
  |---|---|---|---|---|
  | `schematic` | string | yes | | |
  | `schematic_scope` | enum | no | `file` | R2 |
  | `require_part_number` | enum `all`\|`ics`\|`none` | no | `all` | `ics` means references starting with `U` or `IC` |
  | `part_number_fields` | string[] | no | `MPN`, `Manufacturer Part Number`, `Manufacturer_Part_Number`, `MANUFACTURER_PART_NUMBER`, `LCSC`, `LCSC Part`, `LCSC Part #`, `JLCPCB Part #` | Field names, matched case-sensitively, any one of which satisfies the part-number check |

- **Output:** R4, plus `total_parts`, `missing_value`, `missing_footprint`, `missing_part_number` (each a count of distinct references).
- **Behaviour (A-REV-06):**
  - Power symbols and parts that are not in the BOM or are DNP are skipped. A multi-unit part counts once.
  - Empty or `~` value → `missing_value` (warning).
  - Empty or `~` footprint on a part that goes on the board → `missing_footprint` (error).
  - No non-empty part-number field, under the `require_part_number` rule → `missing_part_number` (warning).
  - This tool does not use kicad-cli.
- **Not checked (v1):** lifecycle, stock, distributor (R7).
- **Side effects:** none.
- **Errors:** `not_found`, `path_not_allowed`, `invalid_argument`.
- **KiCad versions:** 9 and 10.
- **Aliases:** none.
- **Notes:** The scope is BOM parts only, one count per reference, footprint checked only for on-board parts, and a broad list of part-number fields. Checking only ICs is an option (`require_part_number: ics`).
- **Scenarios:** SC-REV-011

### `run_design_review`
- **Toolset:** review · **Access:** read · **Board access class:** n/a (saved files)
- **Annotations:** R6
- **Purpose:** One consolidated review. It runs ERC, all four schematic audits over the hierarchy and, when a board is given, the DFM audit and DRC. It returns capped findings with exact counts and an evidence-gated verdict.
- **Input:**

  | Field | Type | Req | Default | Notes |
  |---|---|---|---|---|
  | `schematic` | string | yes | | Root `.kicad_sch` |
  | `board` | string | no | | `.kicad_pcb` |
  | `fab_house` | enum | no | resolved | For the DFM audit |
  | `run_erc` | bool | no | true | |
  | `run_drc` | bool | no | true | Only when `board` is given |
  | `severity_filter` | enum `error`\|`warning`\|`info` | no | `warning` | The minimum severity listed in `findings`. Counts are never filtered. |
  | `max_findings_per_check` | integer 1–1000 | no | 50 | |

- **Output:**
  - `verdict`: `READY` | `NEEDS_REVIEW` | `NOT_READY` | `INCOMPLETE`.
  - `gate`: `pass` | `fail` | `blocked`.
  - `status`: `complete` | `partial` | `failed`.
  - `counts`: `{error, warning, info}`, over all checks and before any filtering or capping.
  - `checks`: one object per check, keyed `erc`, `decoupling`, `connections`, `power_rails`, `bom_health`, `manufacturing` and `drc`. Each is `{status: complete|partial|failed|skipped, counts, findings_listed, findings_truncated (bool), skipped_reason?}`.
  - `findings[]`:
    - each an R3 finding plus `check`;
    - ERC and DRC findings also carry `rule`, `location {x, y}` and `items[]`;
    - filtered by `severity_filter`, sorted error → warning → info, then by check, then by reference;
    - at most `max_findings_per_check` per check.
  - `coverage`:
    - `schematic`: `{sheet_instances, schematic_files, symbol_instances, resolved_symbols, unresolved_symbols, named_nets, multi_unit_symbols}`;
    - `board`: `{footprints, pads, named_nets}` or null.
  - `diagnostics[]`: `{code, message, source}`.
  - `not_checked[]`: the union of the audits' `not_checked`, plus `{check: "drc", reason: "no board given"}` when there is no board.
  - `retry`: `{safe: true, scope: [failed check names], instruction}` or null.
- **Behaviour (A-REV-08):**
  1. Validate that `schematic` is a root. If it is a sheet owned by another root in the project, add the diagnostic `not_root_sheet`. The review still runs what it can, but the gate is blocked.
  2. Walk the hierarchy and collect coverage. Missing children and cycles become diagnostics.
  3. Run ERC on the root through the verification domain's engine (verification.md, `run_erc`).
  4. Run the four schematic audits in `hierarchy` scope.
  5. If a board is given, run `audit_manufacturing` and DRC (verification.md, `run_drc`). DRC violations, unconnected items and schematic-parity items become findings. Each DRC category the report does not contain becomes a diagnostic (`drc_category_not_reported`, quoting KiCad's reason for parity).
  6. Diagnostics are raised for:
     - `zero_symbol_instances`, `zero_named_nets`, `unresolved_library_symbol`;
     - `zero_footprints`, `zero_pads`, `board_parse_failed`;
     - `erc_unavailable`, `drc_unavailable`;
     - `check_failed` (any check that raised).
  7. Status:
     - `failed` if no check completed;
     - `partial` if any check failed or any diagnostic exists;
     - else `complete`.
     A check that the caller switched off (`run_erc: false` or `run_drc: false`) is `skipped`, and it makes the gate `blocked`. A skipped check is missing evidence, not a pass.
  8. Gate and verdict, first match wins:
     - status not `complete`, or a check skipped → `blocked` / `INCOMPLETE`;
     - any error → `fail` / `NOT_READY`;
     - any warning → `pass` / `NEEDS_REVIEW`;
     - else `pass` / `READY`.
- **Side effects:** none (temporary files only).
- **Errors:**
  - `not_found` and `path_not_allowed` for the inputs.
  - `invalid_argument`.
  - A check that cannot run is **never** an error and never a pass. It is reported as a failed check plus a diagnostic.
- **KiCad versions:** 9 and 10. ERC coordinate handling follows the verification domain.
- **Aliases:** none.
- **Notes:**
  - **Verdict precedence.** Blocked outranks fail, following the global evidence rule: an incomplete review is `INCOMPLETE` even when errors were found. The error count is still visible in `counts`.
  - **Switched-off checks.** Turning off ERC or DRC can never produce READY.
- **Scenarios:** SC-REV-012, SC-REV-013, SC-REV-014, SC-REV-015, SC-REV-016, SC-REV-017

### Design requirements record

The record is a JSON file at `<project dir>/.okm/requirements.json`. It holds the designer's intent so that it can be checked against the netlist. OKM defines it as follows (A-REV-09). Every object rejects unknown keys. All `id` values are non-empty strings of `[A-Za-z0-9_.-]`, at most 64 characters, unique within their array. Requirement ids are also unique across the record.

| Key | Type | Content |
|---|---|---|
| `format` | string, `"okm.requirements"` | required |
| `version` | integer, `1` | required |
| `project` | string | Project name. Informational. |
| `blocks[]` | `{id, title, description?, references[]}` | Functional blocks and the parts that belong to them. A reference may belong to one block only. |
| `ports[]` | `{id, block, net, direction: input\|output\|bidirectional\|power_in\|power_out\|passive, peer?, description?}` | Block interfaces. `block` must name a block. `peer` names another port that is expected on the same net. |
| `rails[]` | `{id, net, nominal_v, tolerance_pct? (default 5), source_reference?, capacity_ma?, loads[]: {reference, typical_ma?, max_ma}}` | Supply rails and their current budget. |
| `components[]` | `{reference, role, ratings?: {voltage_v?, current_a?, power_w?}, notes?}` | Part roles and the ratings used for limit checks. `role` is free text, for example `ldo`, `decoupling`, `esd`. |
| `pin_dispositions[]` | `{reference, pin, disposition: intentionally_unconnected\|reserved\|test_only\|tied_off, reason}` | Why a pin is deliberately left unconnected. |
| `requirements[]` | `{id, text, kind: limit\|connectivity\|presence\|note, targets[], limit?, conclusion?}` | Checkable statements. See below. |

- **`targets[]`** entries, one of:
  - `{kind: net, name}`
  - `{kind: component, reference}`
  - `{kind: pin, reference, pin}`
  - `{kind: block, id}`
  - `{kind: rail, id}`
  - `{kind: port, id}`
- **`limit`:** `{quantity, comparator: lt|le|ge|gt, value, unit}`. The quantities v1 can evaluate are:
  - `rail_load_ma`: the sum of `max_ma` over the rail target's loads;
  - `rail_headroom_ma`: `capacity_ma` minus the load;
  - `rated_voltage_margin_v`: the component rating minus the nominal voltage of the highest rail on its pins.
  Any other quantity is accepted, but always concludes `unverified`.
- **`kind: connectivity`:** all `net` and `pin` targets must resolve to the same net.
- **`kind: presence`:** every `component` target must exist and must not be DNP.
- **`conclusion`:** `{status: met|not_met|unverified|waived, by, at (RFC 3339), evidence[]: {kind: tool_result|document|measurement|note, ref, summary}, subject_sha256}`. This records a human or agent judgement. `subject_sha256` is the subject hash (A-REV-10) captured when the conclusion was made.

### `get_design_requirements`
- **Toolset:** review · **Access:** read
- **Annotations:** R6
- **Purpose:** Read the project's design requirements record.
- **Input:** `project` (string, required; `.kicad_pro` or its directory).
- **Output:**
  - `path`.
  - `record` (object, or null if the file is absent).
  - `record_sha256`: SHA-256 of the file bytes, or null.
  - `validation`: `{valid: bool, problems[]: {path (JSON pointer), reason}}`. An invalid file is returned as read and is never repaired.
- **Side effects:** none.
- **Errors:** `not_found` (project), `path_not_allowed`, `invalid_argument` (the file is not valid JSON; `reason: malformed_json`, with line and column).
- **KiCad versions:** independent of the KiCad version.
- **Aliases:** none.
- **Scenarios:** SC-REV-018

### `set_design_requirements`
- **Toolset:** review · **Access:** write-project-file
- **Annotations:** R6
- **Purpose:** Replace the whole requirements record, on the condition that the file still has the hash the caller read.
- **Input:**

  | Field | Type | Req | Default | Notes |
  |---|---|---|---|---|
  | `project` | string | yes | | |
  | `record` | object | yes | | The complete new record |
  | `expected_sha256` | string \| null | yes | | The hash from `get_design_requirements`. `null` means "create; the file must not exist". |
  | `dry_run` | bool | no | false | Validate and report without writing |

- **Output:** `path`, `changed` (bool), `record_sha256` (of the written or unchanged file), `previous_sha256`, `validation` (as in get), `dry_run`.
- **Behaviour:**
  - The record is validated in full before anything is written (A-REV-09). Validation covers:
    - schema and types;
    - duplicate ids;
    - references to blocks, ports and rails that do not exist;
    - a peer port pointing at itself;
    - a reference that belongs to two blocks.
    It does **not** check the record against the design; `check_design_requirements` does that.
  - The record is written as canonical JSON: UTF-8, 2-space indent, the key order given, a trailing newline.
  - If the canonical bytes equal the current file, the result is `changed: false` and nothing is written.
  - The write is atomic: a temporary file, then a rename. `.okm/` is created if missing.
- **Side effects:** Writes `<project dir>/.okm/requirements.json`. This is destructive, because it replaces the whole previous record.
- **Errors:**
  - `conflict` (`reason: hash_mismatch`, with the current hash) when `expected_sha256` does not match. This includes a `null` hash given when the file already exists, and a non-null hash given when it does not.
  - `invalid_argument` (`problems[]`) when validation fails.
  - `not_found` and `path_not_allowed`.
  - `outcome_uncertain` if the rename fails after the temporary file was written.
- **KiCad versions:** independent of the KiCad version.
- **Aliases:** none.
- **Scenarios:** SC-REV-019, SC-REV-020

### `check_design_requirements`
- **Toolset:** review · **Access:** read
- **Annotations:** R6
- **Purpose:** Check the requirements record against the current design netlist. It reports typed findings and a per-requirement verdict.
- **Input:** `project` (required); `schematic` (optional, root; default `<project>.kicad_sch`).
- **Output:**
  - `record_sha256`.
  - `netlist_sha256`: a hash of the canonical netlist used.
  - `findings[]`: `{code, severity, path (JSON pointer into the record), message, margin?}`.
  - `requirements[]`: `{id, verdict: met|not_met|unverified|waived|stale, evaluated (bool), subject_sha256, recorded_conclusion|null}`.
  - `counts`.
  - `gate`: `pass` | `fail` | `blocked`.
- **Finding codes (A-REV-10):**
  - `dangling_target` (error): the target names a net, reference, pin, block, rail or port that does not exist.
  - `ambiguous_target` (error): a net name matches several nets, for example sheet-local nets.
  - `stale_conclusion` (warning): the conclusion's `subject_sha256` differs from the current subject hash.
  - `unresolved_requirement` (warning): no conclusion, or `unverified`, and OKM cannot evaluate it either.
  - `missing_peer` (error): a port's peer is not on the same net.
  - `unbudgeted_rail` (warning): a design power net has no `rails` entry.
  - `unclassified_pin` (warning): an unconnected pin has neither a no-connect flag nor a disposition.
  - `limit_violated` (error, with `margin` in the limit's unit): an evaluable limit fails, including a rail load above `capacity_ma` and a part rating below the rail voltage.
- **Gate:**
  - `blocked` if the record is absent or invalid, or the netlist could not be produced;
  - else `fail` if any error finding exists;
  - else `pass`.
- **Side effects:** none.
- **Errors:** `not_found`, `path_not_allowed`, `external_tool_failed` (netlist export). An absent record is not an error: the result has `gate: blocked` and a finding `record_missing`.
- **KiCad versions:** 9 and 10.
- **Aliases:** none.
- **Scenarios:** SC-REV-021, SC-REV-022, SC-REV-023
