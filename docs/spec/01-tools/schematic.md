# Schematic tools

SPDX-License-Identifier: Apache-2.0

> **Inventory-derived additions:** 23 more tools from the KiCad feature inventory (`sch_edit` +13, `sch_hierarchy` +2, `design_blocks` +4, `simulation` +2, `drawing_sheets` +2), plus new parameters on existing tools, are specified in the section "Inventory-derived additions" at the end of this file. Counts in the tables below cover the core tools only.

This file covers, in part A, placing and editing schematic symbols, drawing connectivity (wires, labels, power symbols, no-connect flags, junctions, buses), free graphics (text, rectangles), deleting items, and the built-in reference-circuit templates. Part B (second half of this file) covers analysis, layout lint, rendering, hierarchy and variants. Both parts rely on the shared conventions below.

| Toolset | Tools | Purpose |
|---|---|---|
| `sch_edit` | 24 | Place, inspect, edit, move, rotate, replace, annotate symbols; embedded library cache; free text and rectangles; generic delete |
| `sch_wiring` | 21 | Wires, labels, power symbols, no-connects, junctions, buses, connection helpers |
| `templates` | 4 | Built-in reference sub-circuits |
| `sch_analysis` | 17 | (part B) Connectivity queries, validators, netlist summary, near-miss repair |
| `sch_layout` | 12 | (part B) Overlap/legibility checks, grid and cosmetic lint, field placement, rendering, visual baselines |
| `sch_hierarchy` | 18 | (part B) Sheet files, page setup, hierarchical sheets, sheet pins, assembly variants |

Active tools: 96 (part A 49, part B 47). Alternative names are listed in each entry's **Aliases** line.

---

## Schematic domain conventions (apply to every tool in `schematic.md`)

These rules apply to part A and part B. A tool entry states only where it deviates.

### C.1 File editing model

- Every schematic tool works on saved `.kicad_sch` files (KiCad S-expression format). No schematic edit goes through KiCad's IPC API; KiCad 10's IPC cannot reload an open schematic, so live schematic editing is not offered.
- Edits are structural: the file is parsed into an S-expression tree, the tree is changed, and the whole file is serialised again. Text splicing and regular-expression edits of the file are not allowed. Parenthesis matching must treat quoted strings as opaque (KiCad does not escape parentheses inside strings; pin names such as `PA13(JTMS` occur in real files).
- Serialisation keeps the input's line-ending style and indentation style and keeps every token the server does not understand, in place and unchanged (KiCad 11 forward compatibility). Unchanged subtrees should serialise byte-identically where practical, so diffs stay small.
- **Format version.** The file is written back with the `version` it was read with. A token that only a newer format allows (for example KiCad 10 symbol attributes such as `body_style` and `in_pos_files`, or a rectangle corner `radius`) is written only when the file's format version admits it, as given by the version adapter table (00-architecture). When a caller asks for a feature the file's version cannot hold, the call fails with `unsupported_capability` (`capability`, `required_version`). New files are written in KiCad 10 format.
- **Paths.** `schematic` is required on every tool here (absolute, or relative to `project` when that is given). `project` (optional on tools that need project context) is the `.kicad_pro` or its directory; when omitted it is discovered as in C.5.
- **Revisions.** Every mutating tool accepts `expected_revision` and returns the new `revision` of the file it changed (`revisions` map path → revision when several files changed). See README, "Optimistic concurrency".
- Algorithm: A-SCH-01.

### C.2 Write safety

- **Atomic replace.** Writes go to a temporary sibling file, are flushed and fsynced, take the original file's permissions, and are renamed over the original; the directory is then synced. A failed write leaves the original untouched and removes the temporary file best-effort.
- **Cooperative lock.** Concurrent OKM writers on one file are serialised by an advisory lock kept under `<user data dir>/open-kicad-mcp/locks/` (never inside the project), keyed by the canonical path. Readers take the shared lock.
- **KiCad lock-file refusal.** If KiCad's editor lock file `~<file name>.lck` (for example `~main.kicad_sch.lck`) exists beside the target, any write fails with `not_permitted` (`reason: file_open_in_kicad`, `path`, `lock_file`) (owner ruling, DECISIONS.md "Owner rulings", 2026-12-16). The message says that KiCad's schematic editor has the file open; the hint asks the caller to close the schematic editor and retry, and says that the PCB editor can stay open. The check runs before planning and again just before the rename. The lock file is never removed or judged stale by the server, whatever it contains. Reads are not refused (see "Reads while the editor holds the file" below).
- **Open-in-KiCad refusal.** In addition, when KiCad is reachable over IPC and reports the target project's schematic as open, writes fail with `not_permitted` (`reason: file_open_in_kicad`, `path`, `paths`), with the same message and hint: close the schematic editor, the PCB editor can stay open. The match is by project folder (the target's folder or up to three folders above it) when KiCad reports one. KiCad 10.0.6's schematic editor reports only the open file's name, without a folder or project; such a name matches when it is the target's own name or the root schematic name (`<stem>.kicad_sch`) of a `.kicad_pro` in those folders. This errs towards "open": an unrelated project with the same root file name also counts. KiCad 9/10 have no IPC for schematic edits, so there is no live route; on KiCad 11 a schematic change goes through IPC only when the capability probe finds it. If KiCad is unreachable this check is skipped (the lock-file check still applies). There is no override setting for either refusal.
- **Reads while the editor holds the file.** Schematic reads always use the saved files; KiCad 10's schematic editor cannot hand over its unsaved state. Every read tool of `sch_edit`, `sch_layout`, `sch_analysis` and `sch_hierarchy` that reads a schematic (those with a `schematic` input, and `list_variants`) adds the warning `unsaved_editor_changes_not_included` when the schematic editor has the file's project open (the IPC match above) or, failing that, when the sheet's lock file is present. The read still succeeds. The check asks only the KiCad the server may use (endpoint resolution, 00-architecture §4.5); with no IPC endpoint found it makes no connection, so it costs nothing when KiCad is not running.
- **Readback.** After writing, the file is parsed again and the tool builds its response from that readback, not from its inputs. If the readback differs from the intended result the call fails with `readback_mismatch`. If the write may or may not have landed (for example the rename raised an error after the data was flushed) the call fails with `outcome_uncertain` and `retry: {safe: false}`; the caller must re-read before retrying.
- **No backups.** Schematic tools make no backup copies. Destructive tools say so in their entry.
- Algorithm: A-SCH-01.

### C.3 Multi-file journal

Tools that change more than one file in one call (`annotate_schematic` with `scope: hierarchy`, `update_symbols_from_library` over several sheets, part B hierarchy tools) use a write-ahead journal at `<project dir>/.okm/journal/<id>.json` (private permissions). It records, per target, the expected before-content (or "must not exist") and the full replacement. The journal is persisted before the first target changes; every before-image is verified, the targets are replaced one by one, the after-images verified, and the journal deleted. Recovery after a crash rolls forward only targets that still equal their before-image or already equal their after-image; a target that matches neither is left alone and the journal stays for explicit resolution (02-behaviours, journal recovery). Algorithm: A-SCH-02.

### C.4 Coordinates, grid and snapping

- Millimetres in sheet coordinates: origin at the sheet's top-left, +X right, **+Y down**. Angles in degrees, counter-clockwise as seen on screen. Symbol, label and text rotations accept only 0, 90, 180 and 270; any other value is `invalid_argument`.
- **Grid.** The connection grid is 1.27 mm (50 mil). Each axis is rounded independently to the nearest multiple, and the stored value is rounded to 4 decimals to keep float noise out of the file.

| Item | Snapped to grid? |
|---|---|
| Symbol origin (place, move, region/batch move offsets result) | yes |
| Power-symbol origin | yes |
| Wire and bus vertices | yes, after pin snapping (below) |
| Template placement origins | yes |
| Net, global, hierarchical labels | no: placed exactly; warning `off_grid` if more than 0.001 mm off grid and not on a pin or wire |
| Junctions, no-connect flags | no: placed exactly (they belong on pin or wire points) |
| Bus-entry wire-side point | no |
| Free text, rectangles | no (graphics) |
| Field text positions | no |

- **Pin snapping for wires.** When a wire endpoint lies within `pin_snap_tolerance` (default 0.635 mm, half a grid step) of a pin connection point, it is moved exactly onto that pin instead of the grid. This keeps connections to libraries whose pins are off grid.
- Every response reports the coordinates as written. Algorithm: A-SCH-05.

### C.5 Library frame and pin transform

Library symbols are drawn with +Y up; sheets have +Y down. A library pin's `(at x y angle)` is its connection point and its angle points from that point toward the body. Sheet position of a pin = flip library Y, rotate by the instance rotation (screen counter-clockwise; in Y-down coordinates 90° maps (x, y) to (y, −x)), then apply the mirror (`mirror x` negates sheet Y, `mirror y` negates sheet X), then translate by the instance origin. The outward direction of a pin (where a wire leaves it) is its library angle + 180° pushed through the same rotation and mirror, reported as 0 (east), 90 (up on screen), 180 (west) or 270 (down). Only pins of the placed unit and common (unit 0) pins exist on a placement; pins of other units must never be used for geometry or connectivity. Algorithm: A-SCH-04.

Reference check: an unrotated `Device:R` at (100.33, 49.53) has pin 1 at (100.33, 45.72) pointing up (90) and pin 2 at (100.33, 53.34) pointing down (270).

### C.6 Hierarchy, project ownership and the `instances` block

- Every placed symbol stores, per use of its sheet in the design, `(instances (project "<name>" (path "/<root uuid>/<sheet uuid>…" (reference "R1") (unit 1))))`. The path is the chain of sheet-block UUIDs from the root sheet. KiCad resolves designators per path; a missing or wrong entry makes KiCad treat the part as unannotated.
- **Owning project.** Search the sheet's directory and up to three parents for the first directory holding a `.kicad_pro`. The root schematic is the `.kicad_sch` with the same stem. If several projects share that directory, the owner is the one whose root's sheet tree reaches the sheet. A sheet with no `.kicad_pro` found is its own root, with project name = file stem and path `/<own uuid>`.
- **Preflight (symbol-adding tools).** Before writing, tools that add symbols compute the sheet's set of instance paths (one per use; a sheet used twice has two) and check every existing symbol's entries against it. The call fails, writing nothing, when: the directory has a project whose root does not reach the sheet (`conflict`, `reason: no_unique_project_owner`, naming the candidate roots); or any existing symbol has entries that are missing, foreign, duplicated, obsolete, or disagree on unit or reference prefix (`stale_target`, `reason: stale_instance_metadata`, listing symbols and observed paths). Use `annotate_schematic` (which repairs missing per-use entries) or the hierarchy tools to fix the design first.
- **New symbols** get one entry per path. The first path gets the requested reference. For additional paths: an unannotated reference (`R?`) stays unannotated; an annotated one takes the reference another unit of the same part already has in that path, else the lowest free number with the same prefix across the whole project. The response lists `instances` so the caller does not reuse those references.
- Algorithm: A-SCH-06.

### C.7 Embedded library symbols (`lib_symbols`)

- A placed `lib_id` (`Library:Symbol`) must have a self-contained definition in the sheet's `lib_symbols` section. Placing a symbol copies the definition in when absent; an existing one is reused, never duplicated.
- Library resolution order: the project `sym-lib-table`, then the user's global `sym-lib-table`, then the installed KiCad symbol directory (`KICAD10_SYMBOL_DIR` or the 9 equivalent, when set, else the platform install location). Both single-file `<lib>.kicad_sym` and KiCad 10 per-symbol `<lib>.kicad_symdir` directories are supported. One resolver is shared with the `libraries` domain.
- Derived symbols (`extends`) are flattened: parent graphics and pins are merged in, child properties override, sub-units are renamed to the child's name, and the `extends` token is removed. A missing parent is an error (`not_found`, `what: parent_symbol`), never a silently incomplete copy.
- The embedded top-level name is `Library:Symbol`; unit sub-symbols keep their short names (`Symbol_<unit>_<style>`).
- Unknown library → `not_found` (`what: symbol_library`) with a hint to register it (`register_symbol_library`). Unknown symbol → `not_found` (`what: symbol`) with up to five nearest names by edit distance. A `lib_id` without a colon is `invalid_argument`.
- Removing the last instance of a definition does not remove the definition (KiCad prunes unused entries on its own next save).
- Algorithm: A-SCH-03.

### C.8 Identifying things

- **Symbols** by `reference` (the designator as stored, including unannotated `R?`). A multi-unit part is one reference with several placed units; tools act on all units unless they take a `unit`. A reference that is not on the sheet is `not_found`. A reference string is compared exactly (no trimming of trailing characters).
- **Pins** by `pin`, a string. It matches the pin number first; if no pin has that number, a pin with that exact name; if several pins share the name, `ambiguous_target` listing the numbers.
- **Other items** (wires, labels, junctions, no-connects, texts, rectangles, buses, bus entries) by `uuid`, or by geometry where the tool says so. Geometry matching uses a tolerance of 0.01 mm unless the tool has a `match_tolerance` input.
- **Points** are objects `{x, y}` everywhere in this domain.

### C.9 Connectivity used by writers

Writers use one sheet-level connectivity model (A-SCH-08): connection points are wire endpoints, pin connection points, label anchors, power-symbol pins, junctions, sheet pins and bus-entry ends. Two points within 0.0001 mm (one KiCad internal unit) are the same point. A label anchor lying anywhere on a wire connects to it. Labels with the same text join their groups (local and hierarchical labels within the sheet; global labels and global power symbols by name across the project). Wires that merely cross do not connect.

### C.10 Junction maintenance and wire splitting

The server keeps the file in the shape Eeschema itself produces, so connectivity never depends on a mid-span contact:
- When a new wire endpoint, a pin connection point, or a junction lands strictly inside an existing wire, that wire is split into two segments at the point (stroke kept).
- A junction is required at a point where three or more connection arms meet (wire ends, pin points, bus-entry ends; a wire passing straight through counts as two arms) and at least one wire is involved. Required junctions are added; junctions in the edited area that are no longer required are removed. Junctions outside the area the call touched are left as they are.
- Tools report `junctions_added`, `junctions_removed` (lists of points) and `wires_split` (count).
- Algorithm: A-SCH-10.

### C.11 Net safety (`plan_blocked`)

Every tool that adds or moves connectable geometry plans the change, recomputes connectivity on the planned result, and compares it with the current connectivity (A-SCH-09):
- **Unintended contact** (connection helpers: `connect_to_net`, `batch_connect_to_net`, `connect_pins`, `batch_connect_pins`, `connect_passthrough`, `batch_add_and_connect`, `connect_pins_to_bus`, `apply_template` with `connect`, `split_schematic_wire`): the planned geometry may touch only the items the call targets. Touching any other pin, wire, label or junction fails with `plan_blocked`, `reasons: [{code: unintended_contact, item, at, net}]`.
- **Net merge** (all writers, including moves, raw wires, labels, junctions and power symbols): if the change would join two groups that carry different names, the call fails with `plan_blocked`, `reasons: [{code: net_merge, nets: [..], at}]`. Raw drawing tools (`add_schematic_wire`, `add_junction`, `add_schematic_net_label`, `add_power_symbol`, `add_schematic_bus`) accept `allow_net_merge: true` to override; connection helpers and move tools have no override.
- Batches are all-or-nothing for these refusals and name every offending item.
- Joining an unnamed group to a named group is not a merge.

### C.12 Following attachments

- Moving or rotating a symbol carries along what sits on its pins (A-SCH-14): no-connect flags always; wire endpoints and labels when `wire_mode: drag` (the default). With `wire_mode: detach`, wires and labels stay and the broken connections are listed in `detached`.
- A no-connect flag on a pin that cannot be mapped one-to-one to the pin's new position (replace, update) refuses the whole call (`plan_blocked`, `code: no_connect_unmappable`).
- Deleting a symbol removes no-connect flags on its pins.

### C.13 Outcome envelope

Every mutating tool returns, in addition to its own fields:

| Field | Type | Notes |
|---|---|---|
| `schematic` | string | canonical path written |
| `revision` | string | new file revision (`revisions` map when several files) |
| `changed` | bool | false for a no-op (nothing written) |
| `warnings` | `[{code, message}]` | non-fatal notes |
| `outcome` | object | batch and placement tools: `{status: complete|partial|failed|uncertain, requested, completed, failed_items: [{index, kind, message}], source: saved_file_readback|dry_run_plan, retry: {safe, scope, instruction}|null}` |

Batch tools declare atomicity. `atomic` (default for anything that changes connectivity): the whole call is planned first; any failed item fails the call with `failed_items` and nothing is written. `per_item`: valid items are written in one write, failed ones listed in `outcome.failed_items`; the call is an error only if no item succeeded. Tools with an `atomic` boolean input let the caller choose; the default is stated per tool.

### C.14 Standard write errors

Every schematic writer can fail with: `path_not_allowed`; `not_found` (`what: file`); `invalid_argument` (schema or semantic validation, or `reason: unparseable_schematic` when the file does not parse; nothing written); `conflict` (`reason: revision_mismatch`); `not_permitted` (`reason: file_open_in_kicad`); `outcome_uncertain`; `readback_mismatch`. Entries below list only the additional errors.

### C.15 KiCad versions (domain-wide)

- KiCad 10: baseline. KiCad 9 files: read and written in 9 format; KiCad-10-only tokens are not written to them (C.1). KiCad 11: unknown tokens preserved; newer format versions accepted on read and written back unchanged in version.
- `kicad-cli` is not needed by part A tools; acceptance oracles use `kicad-cli sch export netlist` and `kicad-cli sch erc`.

---

## Toolset `sch_edit`

### `add_schematic_component`
- **Toolset:** `sch_edit` · **Access:** write-file
- **Annotations:** readOnlyHint false, destructiveHint false, idempotentHint false, openWorldHint false
- **Purpose:** Place one library symbol, or one unit of a multi-unit symbol, on a sheet.
- **Input:**
  | Field | Type | Req | Default | Notes (units) |
  |---|---|---|---|---|
  | `schematic` | string | yes | | target `.kicad_sch` |
  | `lib_id` | string | yes | | `Library:Symbol`, e.g. `Device:R` |
  | `x`, `y` | number | yes | | origin, mm; snapped to 1.27 mm |
  | `reference` | string | no | library prefix + `?` (e.g. `R?`) | for power symbols (definition has the `power` flag) an omitted, empty, `#PWR`, `#PWR?`, `#FLG` or `#FLG?` reference gets the next free `#PWR0n`/`#FLG0n` project-wide (A-SCH-17) |
  | `value` | string | no | library Value | |
  | `footprint` | string | no | library Footprint | `Library:Footprint` |
  | `fields` | object string→string | no | | extra fields; created hidden at the origin |
  | `rotation` | number | no | 0 | 0/90/180/270 |
  | `mirror` | enum `none`\|`x`\|`y` | no | `none` | KiCad meaning: `x` flips about the horizontal axis (negates sheet Y), `y` about the vertical axis; applied after rotation |
  | `unit` | integer ≥1 | no | 1 | must be ≤ the symbol's unit count |
  | `include_pins` | bool | no | false | add `pins` to the output |
  | `verbose` | bool | no | false | full readback (below) |
  | `project` | string | no | discovered (C.6) | |
  | `expected_revision` | string | no | | |
- **Output:** `reference`, `lib_id`, `value`, `footprint`, `uuid`, `x`, `y` (as written), `rotation`, `mirror`, `unit`, `unit_count` (placed units of this reference after the write), `instances` (`[{project, path, reference, unit}]`), `junctions_added`, `wires_split`, optional `pins` (`[{number, name, unit, x, y, orientation_degrees}]`), `outcome` (source `saved_file_readback`). With `verbose`: `fields` (`{name: {value, x, y, rotation, hide}}`), `datasheet`, `description`.
- **Side effects:** A-SCH-07. Embeds the definition into `lib_symbols` if absent (C.7). Writes the placed symbol: `lib_id`, `at`, optional `mirror`, `unit`, the attribute flags (`exclude_from_sim no`, `in_bom yes`, `on_board yes`, `dnp no`, plus KiCad 10 attribute tokens only in 10-format files), fresh UUID, fields Reference/Value/Footprint/Datasheet/Description copied from the library (Datasheet `~` written as empty) with library field positions carried through rotation and mirror (A-SCH-15), one `(pin "<n>" (uuid …))` per pin of the placed unit and unit 0, and the `instances` block (C.6). A pin landing inside a wire splits it and adds a junction (C.10).
- **Errors:** C.14; `not_found` (library, symbol, parent of a derived symbol); `invalid_argument` (`unit` outside 1..N with the valid range, bad rotation, `lib_id` without colon); `conflict` `no_unique_project_owner`; `stale_target` `stale_instance_metadata`; `plan_blocked` `net_merge` when a placed pin would join two named nets.
- **Warnings:** `duplicate_reference` when an annotated reference already exists on the sheet with the same unit or a different `lib_id` (placement still happens; annotation reports it).
- **KiCad versions:** 10 baseline. 9: no 10-only attribute tokens. `.kicad_symdir` libraries are a KiCad 10 feature but are read for any file version.
- **Aliases:** none
- **Notes:** The unit is validated. A `lib_id` without a library prefix is refused; there is no default library. Power references are allocated project-wide so two sheets never both get `#PWR01`. Field offsets honour mirroring.
- **Scenarios:** SC-SCH-001, SC-SCH-002, SC-SCH-003, SC-SCH-004, SC-SCH-005, SC-SCH-006, SC-SCH-007, SC-SCH-008, SC-SCH-009, SC-SCH-010, SC-SCH-089, SC-SCH-091

### `batch_add_schematic_components`
- **Toolset:** `sch_edit` · **Access:** write-file
- **Annotations:** readOnlyHint false, destructiveHint false, idempotentHint false, openWorldHint false
- **Purpose:** Place many symbols on one sheet with one preflight, one write and one readback.
- **Input:**
  | Field | Type | Req | Default | Notes (units) |
  |---|---|---|---|---|
  | `schematic` | string | yes | | |
  | `items` | array (1..500) | yes | | each: `lib_id` (req), `x`, `y` (req, mm), `reference`, `value`, `footprint`, `fields`, `rotation`, `mirror`, `unit`, `include_pins` — same meaning as `add_schematic_component` |
  | `origin_x`, `origin_y` | number | no | 0 | added to every item position before snapping |
  | `auto_position_fields` | bool | no | false | move Reference/Value outside the body using pin geometry (A-SCH-24); never applied to power symbols |
  | `atomic` | bool | no | true | false = `per_item` |
  | `project`, `expected_revision` | string | no | | |
- **Output:** `placed` (`[{index, reference, lib_id, unit, uuid, x, y, rotation, mirror, reference_position, value_position, body_bbox: {x_min, y_min, x_max, y_max}, instances, pins?}]`), `placed_count`, `placement_bbox` (union of body boxes or null), `junctions_added`, `wires_split`, `outcome`.
- **Side effects:** Every item is validated and resolved (library, unit, references, preflight C.6) before the single write. Power references in one batch are allocated consecutively. Each placed item follows `add_schematic_component`. `body_bbox` comes from the transformed symbol graphics and pins (text excluded); if no graphics, from pins ± 1.27 mm. A footprint not found in any footprint library is written anyway with warning `footprint_not_found` (index given).
- **Errors:** C.14; any item error from `add_schematic_component` (atomic: call fails with `outcome.failed_items`; per_item: item listed, others written; error only if none placed).
- **KiCad versions:** as `add_schematic_component`.
- **Aliases:** `batch_place_components`, `batch_add_components`
- **Notes:** One atomic write for the whole batch. Auto-positioned fields are opt-in so single and batch placement give the same result by default. Structured per-item results are returned.
- **Scenarios:** SC-SCH-011, SC-SCH-012, SC-SCH-013

### `delete_schematic_component`
- **Toolset:** `sch_edit` · **Access:** write-file
- **Annotations:** readOnlyHint false, destructiveHint true, idempotentHint true, openWorldHint false
- **Purpose:** Remove one or more components (all placed units, or one unit) by reference.
- **Input:**
  | Field | Type | Req | Default | Notes |
  |---|---|---|---|---|
  | `schematic` | string | yes | | |
  | `reference` | string | one of | | |
  | `references` | string[] | one of | | batch form |
  | `unit` | integer | no | all units | only with `reference` |
  | `delete_attached_labels` | bool | no | false | also remove labels left touching nothing at the removed pin points (A-SCH-10 note) |
  | `atomic` | bool | no | true | batch: false = skip unknown references |
  | `expected_revision` | string | no | | |
- **Output:** `deleted` (`[{reference, units: [int], uuids: [..]}]`), `deleted_count`, `removed_no_connects` (uuids), `removed_labels` (`[{uuid, net, type, x, y}]`), `junctions_added`, `junctions_removed`, `not_found` (per_item only).
- **Side effects:** Removes the symbol blocks. Removes no-connect flags on their pins. Wires stay; junctions at the removed pin points are re-judged. The `lib_symbols` definition stays. With `delete_attached_labels`, a label within 0.01 mm of a removed pin point is removed unless it still touches a pin, a wire end, or a wire span. Destructive, no backup.
- **Errors:** C.14; `not_found` (reference, or `unit` not placed, listing placed units).
- **KiCad versions:** all.
- **Aliases:** `batch_delete_schematic_components`
- **Notes:** Deleting an absent reference is `not_found`. Junctions are re-judged after the delete.
- **Scenarios:** SC-SCH-014, SC-SCH-015

### `edit_schematic_component`
- **Toolset:** `sch_edit` · **Access:** write-file
- **Annotations:** readOnlyHint false, destructiveHint false, idempotentHint true, openWorldHint false
- **Purpose:** Change a component's fields consistently on every placed unit, rename it, and move, hide or justify field text.
- **Input:**
  | Field | Type | Req | Default | Notes |
  |---|---|---|---|---|
  | `schematic`, `reference` | string | yes | | |
  | `new_reference` | string | no | | written to the Reference field and to every `instances` entry of every unit (all paths) |
  | `sheet_instance_path` | string | no | | with `new_reference` only: rename the part in this one use of a sheet used more than once. The UUID path of the `instances` entry or the readable path (`/ch2/`); `reference` is then the designator in that use. Only that path's entry changes, on every unit; the Reference field follows only when the path is the sheet's first use in page order. Refusals: without `new_reference` `invalid_argument` (`needs_new_reference`); unknown use `not_found` (`what: sheet_instance_path`, candidates); no entry for the use `stale_target` (`stale_instance_metadata`); a designator used by another part, or by this part in another use, `conflict` (`reference_in_use`). Spec addition, 2026-12-17. |
  | `value`, `footprint`, `datasheet`, `description` | string | no | | built-in fields |
  | `fields` | object string→string | no | | set custom fields; missing ones created hidden at the unit origin when `create_missing` |
  | `create_missing` | bool | no | true | false: unknown custom field → `not_found` |
  | `remove_fields` | string[] | no | | custom fields to delete; built-ins refused; absent names ignored |
  | `field_placements` | object name→`{x?, y?, rotation?, hide?, justify?, font_size?}` | no | | absolute sheet mm; `rotation` 0/90 only; `justify` string of at most one of `left`/`right` and one of `top`/`bottom`, or `center` (clears justification) |
  | `unit` | integer | cond. | | required with `field_placements` when more than one unit is placed |
  | `expected_revision` | string | no | | |
  At least one change field must be given.
- **Output:** `changes` (`[{field, action: set|created|removed|moved, units: int}]`), plus the readback of `get_schematic_component` (`reference`, `lib_id`, `fields`, `units`).
- **Side effects:** One write. Value/footprint/fields apply to all units of the reference. New fields: hidden, size 1.27 mm, at the unit origin unless a placement is given. Visibility is written in the `(hide yes|no)` form of the file's format version. Renaming to an existing annotated reference of a different part is refused.
- **Errors:** C.14; `not_found` (reference; field when `create_missing:false`); `invalid_argument` (no change requested, built-in in `remove_fields`, empty field name, bad justify); `ambiguous_target` (`field_placements` without `unit` on a multi-unit placement); `conflict` (`reason: reference_in_use`).
- **KiCad versions:** 9 files keep 9's hide syntax.
- **Aliases:** none
- **Notes:** Edits apply to every unit, so multi-unit parts stay consistent.
- **Scenarios:** SC-SCH-016, SC-SCH-017, SC-SCH-018

### `batch_edit_schematic_components`
- **Toolset:** `sch_edit` · **Access:** write-file
- **Annotations:** readOnlyHint false, destructiveHint false, idempotentHint true, openWorldHint false
- **Purpose:** Apply field edits to many components in one write.
- **Input:**
  | Field | Type | Req | Default | Notes |
  |---|---|---|---|---|
  | `schematic` | string | yes | | |
  | `items` | array | yes | | each: `reference` (req) plus any change field of `edit_schematic_component` (`new_reference`, `value`, `footprint`, `datasheet`, `description`, `fields`, `remove_fields`, `field_placements`, `unit`) |
  | `create_missing` | bool | no | true | as in the single tool |
  | `atomic` | bool | no | true | |
  | `expected_revision` | string | no | | |
- **Output:** `updated` (`[{reference, changes, fields: [{name, updated_units, created_units}]}]`), `updated_count`, `outcome`.
- **Side effects:** Renames are resolved as a set, so swapping two references in one call works. Built-in fields are never created.
- **Errors:** C.14; per item as `edit_schematic_component`.
- **Aliases:** none
- **Notes:** `create_missing` defaults to true to match the single editor; pass false to refuse unknown fields. One write for the whole batch.
- **Scenarios:** SC-SCH-019

### `set_schematic_component_property`
- **Toolset:** `sch_edit` · **Access:** write-file
- **Annotations:** readOnlyHint false, destructiveHint false, idempotentHint true, openWorldHint false
- **Purpose:** Add or update one field on every unit of one or several components (e.g. MPN, LCSC, Group).
- **Input:**
  | Field | Type | Req | Default | Notes |
  |---|---|---|---|---|
  | `schematic` | string | yes | | |
  | `reference` | string | one of | | |
  | `references` | string[] | one of | | same field and value on each |
  | `name` | string | yes | | non-empty; built-ins allowed (they are updated) |
  | `value` | string | yes | | empty string clears |
  | `x`, `y` | number | no | unit origin for new fields | absolute mm |
  | `rotation` | number | no | 0 | 0/90 |
  | `hide` | bool | no | true for new fields; unchanged otherwise | |
  | `font_size` | number | no | 1.27 | mm, > 0 |
  | `justify` | string | no | unchanged | as in `edit_schematic_component` |
  | `expected_revision` | string | no | | |
- **Output:** `name`, `value`, `components` (`[{reference, added_units, updated_units}]`).
- **Errors:** C.14; `not_found` (reference, atomic over `references`); `invalid_argument`.
- **Aliases:** `add_component_annotation`, `group_components`, `set_schematic_component_group`
- **Notes:** Grouping several components is this tool with `name: "Group"` and several references.
- **Scenarios:** SC-SCH-020

### `remove_schematic_component_property`
- **Toolset:** `sch_edit` · **Access:** write-file
- **Annotations:** readOnlyHint false, destructiveHint true, idempotentHint true, openWorldHint false
- **Purpose:** Delete one custom field from every unit of a component.
- **Input:** `schematic` (string, req), `reference` (string, req), `name` (string, req), `expected_revision`.
- **Output:** `name`, `removed_units` (int). Absent field: `changed: false`, nothing written.
- **Errors:** C.14; `not_found` (reference); `invalid_argument` (`name` is Reference, Value, Footprint, Datasheet or Description).
- **Aliases:** none
- **Notes:** A no-op does not rewrite the file. All units are affected.
- **Scenarios:** SC-SCH-020

### `get_schematic_component`
- **Toolset:** `sch_edit` · **Access:** read
- **Annotations:** readOnlyHint true, destructiveHint false, idempotentHint true, openWorldHint false
- **Purpose:** Read one component's shared fields and every placed unit.
- **Input:** `schematic` (string, req), `reference` (string, req), `include_pins` (bool, default false).
- **Output:** `reference`, `lib_id`, `value`, `footprint`, `datasheet`, `description`, `unit_count` (placed), `symbol_unit_count` (in the definition), `fields` (`{name: value}`), `attributes` (`{in_bom, on_board, dnp, exclude_from_sim}`), `units` (`[{unit, uuid, x, y, rotation, mirror, field_placements: {name: {x, y, rotation, hide, justify}}, instances: [{project, path, reference, unit}], pins?}]`), `revision`.
- **Errors:** `not_found` (file, reference); `invalid_argument` (unparseable).
- **Aliases:** none
- **Scenarios:** SC-SCH-005, SC-SCH-018

### `list_schematic_components`
- **Toolset:** `sch_edit` · **Access:** read
- **Annotations:** readOnlyHint true, destructiveHint false, idempotentHint true, openWorldHint false
- **Purpose:** Enumerate every placed symbol unit on a sheet, including power symbols and flags.
- **Input:**
  | Field | Type | Req | Default | Notes |
  |---|---|---|---|---|
  | `schematic` | string | yes | | |
  | `lib_id_contains` | string | no | | substring filter, case-sensitive |
  | `reference_prefix` | string | no | | prefix filter |
  | `include_power` | bool | no | true | include symbols whose definition has the power flag |
  | `include_properties` | bool | no | false | add all fields |
  | `include_pins` | bool | no | false | add pin points |
- **Output:** `count`, `components` (`[{reference, lib_id, value, footprint, uuid, unit, x, y, rotation, mirror, is_power, properties?, pins?: [{number, name, x, y, orientation_degrees}]}]`) in file order, `revision`.
- **Errors:** `not_found` (file); `invalid_argument` (unparseable).
- **Aliases:** none
- **Scenarios:** SC-SCH-003, SC-SCH-021

### `move_schematic_component`
- **Toolset:** `sch_edit` · **Access:** write-file
- **Annotations:** readOnlyHint false, destructiveHint false, idempotentHint true, openWorldHint false
- **Purpose:** Move a component (all units, or one unit) and, by default, drag its attached wiring so connections survive.
- **Input:**
  | Field | Type | Req | Default | Notes |
  |---|---|---|---|---|
  | `schematic`, `reference` | string | yes | | |
  | `x`, `y` | number | one of | | absolute target of the lowest-numbered placed unit (or of `unit`); snapped |
  | `dx`, `dy` | number | one of | | relative offset, mm; the result is snapped |
  | `unit` | integer | no | all units | move only this unit |
  | `wire_mode` | enum `drag`\|`detach` | no | `drag` | `drag`: wire ends, labels and junctions on the moved pins follow (A-SCH-14); `detach`: they stay and are reported |
  | `straighten` | bool | no | true | drag only: keep dragged segments horizontal/vertical by moving their free ends |
  | `expected_revision` | string | no | | |
- **Output:** `reference`, `moved_units` (`[{unit, from: {x,y}, to: {x,y}}]`), `wires_moved`, `wires_removed` (zero-length), `wires_added` (bridges), `wires_straightened`, `wires_left_diagonal` (`[{uuid, reason}]`), `labels_moved`, `no_connects_moved` (`[{uuid, from, to}]`), `detached` (`[{item, uuid, at}]`), `junctions_added`, `junctions_removed`.
- **Side effects:** A-SCH-14. Field text moves with the body (offsets kept). Other units shift by the same delta when `unit` is omitted. When a moved pin touched a stationary pin directly, `drag` adds a bridging wire from the old point to the new one.
- **Errors:** C.14; `not_found` (reference; `unit` not placed, listing placed units); `plan_blocked` (`net_merge`: a moved pin, dragged wire or label would join another named net).
- **Aliases:** `move_connected`
- **Notes:** Dragging is the default, so a move never silently breaks connections. The target is snapped so pins stay on grid. Moves that would merge nets are refused. Moving with connected wires is the default mode.
- **Scenarios:** SC-SCH-022, SC-SCH-023, SC-SCH-024, SC-SCH-025

### `batch_move_schematic_components`
- **Toolset:** `sch_edit` · **Access:** write-file
- **Annotations:** readOnlyHint false, destructiveHint false, idempotentHint false, openWorldHint false
- **Purpose:** Move a set of components together by one offset; wiring between them travels as a unit.
- **Input:**
  | Field | Type | Req | Default | Notes |
  |---|---|---|---|---|
  | `schematic` | string | yes | | |
  | `references` | string[] | yes | | |
  | `dx`, `dy` | number | yes | | mm; rounded to a 1.27 mm multiple (warning `offset_snapped` when changed) |
  | `wire_mode` | enum `drag`\|`detach` | no | `drag` | applies to connections leaving the set |
  | `straighten` | bool | no | true | |
  | `expected_revision` | string | no | | |
- **Output:** `dx`, `dy` (applied), `moved` (`[{reference, units, placements: [{unit, old_x, old_y, new_x, new_y}]}]`), `moved_count`, `internal_items_moved` (wires, labels, junctions, no-connects counts), plus all move counters of `move_schematic_component`.
- **Side effects:** A-SCH-14 step 8. Items whose every connection lies on the moved set (wires between two moved pins, labels and junctions on them) are translated rigidly. Connections to items left in place are dragged or detached per `wire_mode`. Atomic, one write.
- **Errors:** C.14; `not_found` (any reference; atomic); `plan_blocked` (`net_merge`).
- **Aliases:** `bulk_move_schematic_components`
- **Scenarios:** SC-SCH-026

### `move_schematic_region`
- **Toolset:** `sch_edit` · **Access:** write-file
- **Annotations:** readOnlyHint false, destructiveHint false, idempotentHint false, openWorldHint false
- **Purpose:** Move everything inside a rectangle by an offset.
- **Input:**
  | Field | Type | Req | Default | Notes |
  |---|---|---|---|---|
  | `schematic` | string | yes | | |
  | `x1`, `y1`, `x2`, `y2` | number | yes | | box corners, any order |
  | `dx`, `dy` | number | yes | | rounded to 1.27 mm multiples |
  | `include` | enum `symbols`\|`all` | no | `all` | `symbols`: units whose origin is inside; `all`: also wires, labels, junctions, no-connects, texts and rectangles lying wholly inside |
  | `wire_mode`, `straighten` | | no | `drag`, true | as in `batch_move_schematic_components` |
  | `expected_revision` | string | no | | |
- **Output:** as `batch_move_schematic_components`, plus `selected` (`{symbols, wires, labels, junctions, no_connects, texts, rectangles}` counts).
- **Errors:** C.14; `plan_blocked` (`net_merge`). An empty selection is `changed: false`.
- **Aliases:** `move_region`
- **Notes:** Region selection moves wiring with the symbols.
- **Scenarios:** SC-SCH-027

### `rotate_schematic_component`
- **Toolset:** `sch_edit` · **Access:** write-file
- **Annotations:** readOnlyHint false, destructiveHint false, idempotentHint true, openWorldHint false
- **Purpose:** Set a component's absolute rotation and optionally its mirror, carrying attached wiring.
- **Input:**
  | Field | Type | Req | Default | Notes |
  |---|---|---|---|---|
  | `schematic`, `reference` | string | yes | | |
  | `rotation` | number | yes | | absolute, 0/90/180/270, for the lowest unit (or `unit`); other units rotate by the same delta |
  | `mirror` | enum `none`\|`x`\|`y` | no | keep current | `none` clears a mirror |
  | `unit` | integer | no | all units | |
  | `wire_mode`, `straighten` | | no | `drag`, true | |
  | `expected_revision` | string | no | | |
- **Output:** `reference`, `rotated_units` (`[{unit, rotation, mirror}]`) and the move counters of `move_schematic_component`.
- **Side effects:** The origin does not move. Field positions rotate about the unit origin, keeping their offset in the body frame; field text angles stay readable (0 or 90) (A-SCH-15). Pins are recomputed and attachments follow per `wire_mode`.
- **Errors:** C.14; `not_found`; `invalid_argument` (rotation); `plan_blocked` (`net_merge`).
- **Aliases:** none
- **Notes:** Fields rotate with the body. Mirror can be cleared with `none`. Drag default as for move.
- **Scenarios:** SC-SCH-028, SC-SCH-029

### `annotate_schematic`
- **Toolset:** `sch_edit` · **Access:** write-file
- **Annotations:** readOnlyHint false, destructiveHint false, idempotentHint true, openWorldHint false
- **Purpose:** Assign designator numbers the way KiCad's Annotate does with default options.
- **Input:**
  | Field | Type | Req | Default | Notes |
  |---|---|---|---|---|
  | `schematic` | string | yes | | any sheet of the design |
  | `scope` | enum `sheet`\|`hierarchy` | no | `sheet` | `hierarchy`: every sheet reachable from the root (multi-file, journaled C.3) |
  | `project` | string | no | owning project | whose `instances` records are annotated; ambiguous → `ambiguous_target` with candidates |
  | `dry_run` | bool | no | false | plan only |
  | `resolve_duplicates` | bool | no | false | renumber distinct parts that share a designator |
  | `reannotate` | object designator→prefix | no | | force renumbering, e.g. `{"RBIAS1": "R"}`; unknown designator or a prefix that is not letters (optionally starting `#`) refuses the call |
  | `expected_revision` | string | no | | `sheet` scope only |
- **Output:** `assigned` (`[{from, to, uuid, unit, path, schematic}]`), `unannotated_before`, `remaining_unannotated`, `duplicates_before` (`[{reference, uuids, paths}]`), `unresolved` (`[{reference, uuids, paths, reason}]`), `reannotate_count`, `sheets_consulted`, `sheets_unreadable`, `dry_run`, `written` (bool), `outcome` (status `partial` with a safe retry hint `resolve_duplicates: true` when duplicates remain).
- **Side effects:** First, symbols missing an `instances` entry for a use of their sheet get one (the first real use keeps the stored reference). Then numbering per A-SCH-16: per sheet instance, ascending X then Y; lowest free number per prefix, reserving every number used anywhere in the project; units of one package share a number; power symbols and flags get the `#PWR0n` form. Both the Reference field and each `instances` reference are written. Counts come from the readback.
- **Errors:** C.14; `ambiguous_target` (project); `invalid_argument` (`reannotate`); `not_found` (designator in `reannotate`).
- **KiCad versions:** all; implemented natively (kicad-cli cannot annotate).
- **Aliases:** none
- **Notes:** Numbering follows position order (KiCad's default), not file order. Duplicates are reported, and `reannotate` renumbers existing references. Missing per-use entries are repaired first. `scope: hierarchy` annotates a whole design in one call. Kept as a direct tool with `dry_run` default false (not plan/apply): numbering is deterministic and fully reported.
- **Scenarios:** SC-SCH-030, SC-SCH-031, SC-SCH-032, SC-SCH-033, SC-SCH-034, SC-SCH-035

### `get_schematic_pin_locations`
- **Toolset:** `sch_edit` · **Access:** read
- **Annotations:** readOnlyHint true, destructiveHint false, idempotentHint true, openWorldHint false
- **Purpose:** Exact sheet coordinates and outward directions of every pin of one or many components.
- **Input:** `schematic` (string, req); `reference` (string) or `references` (string[]) — one required.
- **Output:** single: `reference`, `unit_count`, `units` (`[{unit, x, y, rotation, mirror}]`), `pins` (`[{number, name, unit, electrical_type, x, y, orientation_degrees, length_mm, hidden}]`). Batch: `components` — one entry per requested reference in that shape, or `{reference, error: {kind, message}}` for an unknown one (the call still succeeds). `revision`.
- **Behaviour:** A-SCH-04. Only pins of placed units and unit 0 are listed. If a definition holds two pins with one number, the longer pin wins (workaround for zero-length duplicates). The embedded definition is found by exact `lib_id` only.
- **Errors:** `not_found` (file; single reference); `invalid_argument`.
- **Aliases:** `batch_get_schematic_pin_locations`
- **Notes:** There is no fallback to a bare-name definition lookup, which could pick another library's symbol.
- **Scenarios:** SC-SCH-036, SC-SCH-037

### `replace_schematic_symbol`
- **Toolset:** `sch_edit` · **Access:** write-file
- **Annotations:** readOnlyHint false, destructiveHint false, idempotentHint true, openWorldHint false
- **Purpose:** Swap the library symbol behind every unit of a component while keeping identity, placement and user fields.
- **Input:**
  | Field | Type | Req | Default | Notes |
  |---|---|---|---|---|
  | `schematic`, `reference` | string | yes | | |
  | `new_lib_id` | string | yes | | |
  | `unit` | integer | no | keep | only when exactly one unit is placed: place it as this unit of the new symbol |
  | `rotation` | number | no | keep | 0/90/180/270 |
  | `allow_pin_moves` | bool | no | false | allow connected pins to change position; broken connections are reported, wires not moved |
  | `dry_run` | bool | no | false | |
  | `expected_revision` | string | no | | |
- **Output:** `reference`, `old_lib_id`, `new_lib_id`, `units_replaced`, `fields_taken_from_library` (names), `pin_changes` (`[{pin, unit, from, to, connected}]`), `broken_connections`, `no_connects_moved`, `junctions_added`, `junctions_removed`, plus the readback of `get_schematic_component`.
- **Side effects:** Embeds the new definition. For each unit block: `lib_id` changes; UUID, position, unit number, mirror, attribute flags, Reference, Footprint, custom fields and field placements stay. Value, Datasheet and Description are taken from the new symbol unless the instance's value differs from the old embedded definition's value (i.e. the user edited it). Pin UUID entries are rebuilt for the new pin set. Planning applies pin stability (A-SCH-18) before writing; nothing is written on refusal.
- **Errors:** C.14; `not_found` (reference, library, symbol); `invalid_argument` (`unit` with several placed units); `plan_blocked` with codes `unit_missing` (a placed unit number does not exist in the new symbol), `connected_pin_moved` (unless `allow_pin_moves`), `no_connect_unmappable`, `net_merge`.
- **Aliases:** `replace_component`, `replace_schematic_component`
- **Notes:** The swap is non-destructive and in place: the symbol keeps its UUID, and nothing is removed when the new symbol is missing. A connected pin that would move is refused unless `allow_pin_moves` is set.
- **Scenarios:** SC-SCH-038, SC-SCH-039, SC-SCH-040

### `update_symbols_from_library`
- **Toolset:** `sch_edit` · **Access:** write-file
- **Annotations:** readOnlyHint false, destructiveHint false, idempotentHint true, openWorldHint false
- **Purpose:** Refresh embedded symbol definitions from the current libraries (KiCad's "Update Symbols from Library"), optionally across several sheets; inject definitions that placed symbols use but the cache lacks.
- **Input:**
  | Field | Type | Req | Default | Notes |
  |---|---|---|---|---|
  | `schematic` | string | one of | | single sheet |
  | `schematics` | string[] | one of | | several sheets (journaled) |
  | `project` | string | one of | | every sheet reachable from the root |
  | `library` | string | no | all | only `lib_id`s of this library nickname |
  | `lib_ids` | string[] | no | all | only these |
  | `references` | string[] | no | all | only definitions used by these (single sheet only) |
  | `allow_pin_moves` | bool | no | false | refresh even when a used pin moved or vanished; attached wires are not moved |
  | `dry_run` | bool | no | true | plan/apply |
  | `expected_plan_revision` | string | cond. | | required when `dry_run:false` |
- **Output:** `dry_run`, `plan_revision` (dry run), `results` (`[{schematic, updated: [lib_id], injected: [lib_id], unchanged: [lib_id], pins_moved: [{lib_id, pins}], unresolved: [{lib_id, reason}]}]`), totals `updated_count`, `injected_count`, `unchanged_count`, `pins_moved_count`, `revisions` (apply).
- **Side effects:** For each candidate (`lib_symbols` entries plus every `lib_id` used by an instance, filtered; A-SCH-19), the library definition is fetched and flattened (C.7) and compared structurally with the cache: identical → unchanged; different → replaced; absent → injected. A definition whose used pins moved or vanished is not replaced unless `allow_pin_moves`. Placed instances (fields, positions) are not touched. One write per changed file; several files use the journal (C.3). Sheets whose definitions are all unchanged are not written.
- **Errors:** C.14; `stale_target` (plan revision differs); `not_found` (a sheet in `schematics`, atomic); `invalid_argument` (`references` with several sheets).
- **Aliases:** `update_symbol_from_library`
- **Notes:** Pin moves are refused, a per-reference filter is offered, several sheets can be refreshed at once and missing definitions are injected. Plan/apply because a refresh can silently disconnect wiring. Sweeping other project folders and repairing mirror variants from backup folders are not offered (owner question in notes). Comparison is structural rather than textual, so a file is not reformatted when nothing changed.
- **Scenarios:** SC-SCH-041, SC-SCH-042, SC-SCH-043

### `set_embedded_symbol_property`
- **Toolset:** `sch_edit` · **Access:** write-file
- **Annotations:** readOnlyHint false, destructiveHint false, idempotentHint true, openWorldHint false
- **Purpose:** Add or update a property on a symbol definition inside the sheet's `lib_symbols` cache (not on placed instances, not in the library file).
- **Input:**
  | Field | Type | Req | Default | Notes |
  |---|---|---|---|---|
  | `schematic` | string | yes | | |
  | `lib_id` | string | yes | | cache entry name `Library:Symbol` |
  | `name`, `value` | string | yes | | |
  | `x`, `y` | number | no | 0,0 for new; kept on update | definition frame (Y up), mm |
  | `hide` | bool | no | false for new; kept on update | |
  | `expected_revision` | string | no | | |
- **Output:** `lib_id`, `name`, `value`, `action` (`created`|`updated`), `instances_without_property` (count of placed instances of this `lib_id` lacking the field).
- **Side effects:** The property becomes a direct child of the definition, before the unit sub-symbols. Placed instances are unchanged; KiCad's BOM reads instance fields, so the tool warns `instances_not_updated` when `instances_without_property` > 0 and suggests `set_schematic_component_property`. A later `update_symbols_from_library` overwrites the change.
- **Errors:** C.14; `not_found` (`lib_id` not in `lib_symbols`); `invalid_argument`.
- **Aliases:** `add_library_symbol_property`
- **Scenarios:** SC-SCH-044

### `remap_symbol_lib_ids`
- **Toolset:** `sch_edit` · **Access:** write-file
- **Annotations:** readOnlyHint false, destructiveHint false, idempotentHint true, openWorldHint false
- **Purpose:** Rewrite the `lib_id` of placed instances by an explicit old→new map (library migration, e.g. after an Eagle import).
- **Input:**
  | Field | Type | Req | Default | Notes |
  |---|---|---|---|---|
  | `schematic` | string | yes | | |
  | `mapping` | object old→new | yes | | full `lib_id`s, non-empty |
  | `source_library` | string | no | any | only instances of this library are candidates |
  | `mirror_suffix_rotation` | bool | no | true | an old name ending `__m0`, `__m90`, `__m180` or `__m270` (importer mirror-variant convention) adds that angle to the instance rotation, mod 360 |
  | `embed_definitions` | bool | no | true | fetch and embed the new definitions (C.7) |
  | `allow_pin_moves` | bool | no | false | as in `replace_schematic_symbol` |
  | `dry_run` | bool | no | false | |
  | `expected_revision` | string | no | | |
- **Output:** `replaced` (`[{reference, unit, old_lib_id, new_lib_id, rotation}]`), `replaced_count`, `remaining` (instances still using `source_library`), `pin_changes`, `embedded` (lib_ids).
- **Side effects:** A-SCH-20. Instance `lib_id` and rotation change; UUIDs, fields and mirror flags stay. Matching is structural (any angle, any token order). With `embed_definitions`, an unresolvable new `lib_id` fails the call; without it, the cache is untouched and warning `definition_missing` lists the ids (run `update_symbols_from_library`). Pin stability as A-SCH-18.
- **Errors:** C.14; `invalid_argument` (empty mapping); `not_found` (new symbol, when embedding); `plan_blocked` (`connected_pin_moved`, `net_merge`).
- **Aliases:** `replace_instance_lib_ids`
- **Notes:** Matching is structural, so non-integer angles are handled. There is no default source library. Embedding is on by default so the result is loadable.
- **Scenarios:** SC-SCH-045

### `add_schematic_text`
- **Toolset:** `sch_edit` · **Access:** write-file
- **Annotations:** readOnlyHint false, destructiveHint false, idempotentHint false, openWorldHint false
- **Purpose:** Add free text with no electrical meaning.
- **Input:**
  | Field | Type | Req | Default | Notes |
  |---|---|---|---|---|
  | `schematic`, `text` | string | yes | | newlines allowed |
  | `x`, `y` | number | yes | | not snapped |
  | `rotation` | number | no | 0 | 0/90/180/270 |
  | `size` | number | no | 1.27 | mm, > 0 |
  | `thickness` | number | no | | mm, > 0 |
  | `bold`, `italic` | bool | no | false | |
  | `color` | `[r,g,b]` or `[r,g,b,a]` | no | default colour | r,g,b integers 0–255; a 0–1 (default 1) |
  | `justify` | string | no | `left bottom` | at most one of `left`/`right` and one of `top`/`bottom`; an omitted axis is centred; `center` alone centres both; other tokens refused |
  | `expected_revision` | string | no | | |
- **Output:** `uuid`, `text`, `x`, `y`, `rotation`, `size`, `justify`, `bold`, `italic`, `color`.
- **Errors:** C.14; `invalid_argument` (justify token, size ≤ 0, colour range, rotation).
- **Aliases:** none
- **Scenarios:** SC-SCH-046, SC-SCH-090

### `list_schematic_texts`
- **Toolset:** `sch_edit` · **Access:** read
- **Annotations:** readOnlyHint true, destructiveHint false, idempotentHint true, openWorldHint false
- **Purpose:** List the free text items of a sheet.
- **Input:** `schematic` (string, req); `contains` (string, optional, case-insensitive substring filter); `include_text_boxes` (bool, default false).
- **Output:** `count`, `texts` (`[{uuid, kind: text|text_box, text, x, y, rotation, size, bold, italic, justify (full string), color, box?: {x, y, width, height}}]`), `revision`. Missing file values are reported with KiCad defaults (rotation 0, size 1.27, not bold/italic, justify `left bottom`).
- **Errors:** `not_found` (file); `invalid_argument`.
- **Aliases:** none
- **Scenarios:** SC-SCH-046

### `list_schematic_rectangles`
- **Toolset:** `sch_edit` · **Access:** read
- **Annotations:** readOnlyHint true, destructiveHint false, idempotentHint true, openWorldHint false
- **Purpose:** List the top-level graphic rectangles of a sheet (not those inside symbol bodies).
- **Input:** `schematic` (string, req).
- **Output:** `count`, `rectangles` (`[{uuid, start: {x,y}, end: {x,y}, stroke: {width, type, color?}, fill: {type, color?}, radius?, locked?}]`), `revision`. Unset stroke: width 0, type `default`; unset fill: `none`; colours `[r,g,b,a]`.
- **Errors:** `not_found` (file); `invalid_argument`.
- **Aliases:** none
- **Scenarios:** SC-SCH-047

### `set_schematic_rectangle`
- **Toolset:** `sch_edit` · **Access:** write-file
- **Annotations:** readOnlyHint false, destructiveHint true, idempotentHint false, openWorldHint false
- **Purpose:** Create, edit or delete one sheet rectangle.
- **Input:**
  | Field | Type | Req | Default | Notes |
  |---|---|---|---|---|
  | `schematic` | string | yes | | |
  | `uuid` | string | no | | omit to create |
  | `start`, `end` | `{x,y}` | create: yes | | mm, not snapped |
  | `stroke` | `{width?, type?, color?}` | no | width 0 (KiCad default), `default` | type `default`\|`solid`\|`dash`\|`dot`\|`dash_dot`\|`dash_dot_dot`; width ≥ 0 |
  | `fill` | `{type?, color?}` | no | `none` | type `none`\|`outline`\|`background`\|`color`; `color` needs `fill.color` |
  | `radius` | number | no | | corner radius mm ≥ 0; KiCad 10 format only |
  | `delete` | bool | no | false | with `uuid` only; no other fields allowed |
  | `expected_revision` | string | no | | |
- **Output:** `uuid`, `action` (`created`|`updated`|`deleted`), `rectangle` (as in the list tool; absent after delete), `changed_fields`.
- **Side effects:** Edit rewrites only given fields; partial stroke/fill objects merge with current values; a fill type other than `color` drops the fill colour. Everything else in the block (including tokens unknown to the server, UUID, `locked`) is preserved. Delete is destructive, no backup.
- **Errors:** C.14; `not_found` (uuid, listing the rectangle UUIDs on the sheet); `invalid_argument` (malformed point/colour/stroke/fill, unknown keys, `delete` combined with other fields, nothing to change, `color` fill without colour); `unsupported_capability` (`radius` on a KiCad 9 file, `required_version: 10`).
- **Aliases:** none
- **Notes:** `radius` is allowed on KiCad 10 files and refused on 9 files, per the version rule.
- **Scenarios:** SC-SCH-047

### `delete_schematic_items`
- **Toolset:** `sch_edit` · **Access:** write-file
- **Annotations:** readOnlyHint false, destructiveHint true, idempotentHint true, openWorldHint false
- **Purpose:** Delete any mix of items by UUID (wires, buses, bus entries, labels, junctions, no-connects, texts, rectangles, power or other symbols) and components by reference in one write.
- **Input:**
  | Field | Type | Req | Default | Notes |
  |---|---|---|---|---|
  | `schematic` | string | yes | | |
  | `uuids` | string[] | one of | | top-level item UUIDs; a symbol unit's UUID deletes that unit |
  | `references` | string[] | one of | | all units of each |
  | `atomic` | bool | no | true | false: unknown ids/references are reported and skipped |
  | `expected_revision` | string | no | | |
- **Output:** `deleted_items` (`[{uuid, type}]`), `deleted_components` (`[{reference, units, uuids}]`), `deleted_count`, `not_found` (per_item), `removed_no_connects`, `junctions_added`, `junctions_removed`.
- **Side effects:** As `delete_schematic_component` for symbols; junctions re-judged at the endpoints of deleted wires. Sheet blocks and sheet pins are not deleted here (part B hierarchy tools). Destructive, no backup.
- **Errors:** C.14; `not_found` (atomic); `invalid_argument` (UUID of a sheet block or of an item inside a symbol).
- **Aliases:** `batch_delete`
- **Scenarios:** SC-SCH-048

---

## Toolset `sch_wiring`

### `add_schematic_wire`
- **Toolset:** `sch_wiring` · **Access:** write-file
- **Annotations:** readOnlyHint false, destructiveHint false, idempotentHint false, openWorldHint false
- **Purpose:** Draw one or more wires, each a polyline of orthogonal segments.
- **Input:**
  | Field | Type | Req | Default | Notes |
  |---|---|---|---|---|
  | `schematic` | string | yes | | |
  | `points` | `{x,y}`[] (≥2) | one of | | one polyline |
  | `x1`, `y1`, `x2`, `y2` | number | one of | | one segment (shorthand) |
  | `wires` | array of `{points}` or `{x1,y1,x2,y2}` | one of | | several polylines in one write |
  | `diagonal` | enum `refuse`\|`route_hv`\|`route_vh`\|`allow` | no | `refuse` | for a pair of consecutive points not on one axis after snapping: refuse; insert a corner going horizontal first; vertical first; or write the diagonal as given |
  | `snap_to_pins` | bool | no | true | polyline end points within `pin_snap_tolerance` of a pin move onto it (C.4); inner points only grid-snap |
  | `pin_snap_tolerance` | number | no | 0.635 | mm, 0–1.27 |
  | `allow_net_merge` | bool | no | false | C.11 |
  | `expected_revision` | string | no | | |
- **Output:** `wires` (`[{segments: [{uuid, x1, y1, x2, y2}], start: {x, y, snapped_to: {reference, pin}|null}, end: {…}}]`), `segment_count`, `junctions_added`, `wires_split`, `warnings` (`floating_end` for an end touching nothing).
- **Side effects:** Each consecutive pair becomes one two-point `wire` with stroke width 0 and type `default`. Zero-length segments (after snapping) are dropped with warning `zero_length_segment`. Splits and junctions per C.10. Atomic over `wires`.
- **Errors:** C.14; `invalid_argument` (fewer than 2 points, `reason: diagonal_segment` with the segment index under `diagonal: refuse`, malformed item `wires[i].x2`); `plan_blocked` (`net_merge`).
- **Aliases:** `add_wire`, `batch_add_wire`, `batch_add_schematic_wires`
- **Notes:** **Diagonal wires:** a diagonal segment is refused by default (`invalid_argument`, `reason: diagonal_segment`). Automatic L corners are offered (`route_hv`/`route_vh`), and raw diagonals are allowed only on request (KiCad itself permits them). Several wires can be added in one call with the `wires` array. Ends snap to the grid and then to a nearby pin, with a half-grid default tolerance so an on-grid point never jumps to a pin two grid steps away.
- **Scenarios:** SC-SCH-049, SC-SCH-050, SC-SCH-051, SC-SCH-052, SC-SCH-053, SC-SCH-088

### `delete_schematic_wire`
- **Toolset:** `sch_wiring` · **Access:** write-file
- **Annotations:** readOnlyHint false, destructiveHint true, idempotentHint true, openWorldHint false
- **Purpose:** Delete wire segments by UUID or by end points.
- **Input:**
  | Field | Type | Req | Default | Notes |
  |---|---|---|---|---|
  | `schematic` | string | yes | | |
  | `uuid` | string | one of | | |
  | `uuids` | string[] | one of | | |
  | `x1`, `y1`, `x2`, `y2` | number | one of | | stored segment ends, either direction |
  | `match_tolerance` | number | no | 0.01 | mm, ≤ 0.635, for end-point matching |
  | `atomic` | bool | no | true | false: unknown UUIDs reported, others deleted |
  | `expected_revision` | string | no | | |
- **Output:** `deleted` (`[{uuid, x1, y1, x2, y2}]`), `deleted_count`, `not_found`, `junctions_removed`, `junctions_added`.
- **Side effects:** Junctions no longer required at the removed ends are removed. Destructive, no backup.
- **Errors:** C.14; `not_found` — for an end-point miss, details list the stored segments touching each given point (`wires_at_start`, `wires_at_end`, each `[{uuid, x1, y1, x2, y2, at: start|end|middle}]`) so a split run can be deleted segment by segment.
- **Aliases:** `batch_delete_schematic_wire`
- **Scenarios:** SC-SCH-054, SC-SCH-055

### `split_schematic_wire`
- **Toolset:** `sch_wiring` · **Access:** write-file
- **Annotations:** readOnlyHint false, destructiveHint false, idempotentHint false, openWorldHint false
- **Purpose:** Split a wire into two at an interior point, adding a junction, without creating any new connection.
- **Input:** `schematic` (string, req), `x`, `y` (number, req; strictly inside one wire, not at an end; not snapped), `expected_revision`.
- **Output:** `split_at` `{x,y}`, `wire_a`, `wire_b` (`{uuid, x1, y1, x2, y2}`), `junction` `{uuid, x, y}`.
- **Errors:** C.14; `not_found` (no wire passes strictly through the point); `ambiguous_target` (two wires cross there); `plan_blocked` — `unintended_contact` naming the wire when another wire ends there without a junction, or naming the pin when a pin or sheet pin sits there unjoined.
- **Aliases:** `split_wire_at_point`
- **Notes:** A split is never needed for connectivity because the server splits automatically (C.10), so this tool exists for manual cleanup.
- **Scenarios:** SC-SCH-056

### `add_schematic_net_label`
- **Toolset:** `sch_wiring` · **Access:** write-file
- **Annotations:** readOnlyHint false, destructiveHint false, idempotentHint false, openWorldHint false
- **Purpose:** Add local, global or hierarchical labels at points or on pins.
- **Input:**
  | Field | Type | Req | Default | Notes |
  |---|---|---|---|---|
  | `schematic` | string | yes | | |
  | `net` | string | one of | | label text; bus names allowed (`D[0..7]`, `{SDA SCL}`) |
  | `x`, `y` | number | cond. | | anchor; or give `reference`+`pin` |
  | `reference`, `pin` | string | cond. | | anchor on the pin's connection point |
  | `labels` | array | one of | | each: `net`, and `x`,`y` or `reference`,`pin`, optional `label_type`, `shape`, `rotation` |
  | `label_type` | enum `net_label`\|`global_label`\|`hierarchical_label` | no | `net_label` | default for items |
  | `shape` | enum `input`\|`output`\|`bidirectional`\|`tri_state`\|`passive` | no | `input` (global/hierarchical) | refused with `net_label` |
  | `rotation` | number | no | pin outward direction on a pin, else 0 | 0/90/180/270 |
  | `allow_net_merge` | bool | no | false | |
  | `expected_revision` | string | no | | |
- **Output:** `added` (`[{index, uuid, net, type, shape, x, y, rotation, justify, attached_to: {kind: pin|wire|wire_end|none, reference?, pin?, uuid?}}]`), `added_count`, `warnings` (`floating_label`, `case_variant` naming existing labels differing only in case, `off_grid`).
- **Side effects:** Font 1.27 mm. Justification follows rotation so the text reads away from the anchor (0/90 left, 180/270 right; local labels also `bottom`). Global and hierarchical labels are written with their `shape` token, and global labels with KiCad's inter-sheet-references field (hidden) as KiCad writes it. A label landing inside a wire connects (no split needed). Atomic over `labels`.
- **Errors:** C.14; `not_found` (reference/pin); `invalid_argument` (`shape` with `net_label`, rotation, both or neither anchor form, empty net); `plan_blocked` (`net_merge`: the anchor touches a group carrying another name).
- **Aliases:** `add_schematic_hierarchical_label`
- **Notes:** Shapes are validated against KiCad's five, and global and hierarchical labels are always written with a shape. Labels that would merge nets are refused.
- **Scenarios:** SC-SCH-057, SC-SCH-058, SC-SCH-059

### `delete_schematic_net_label`
- **Toolset:** `sch_wiring` · **Access:** write-file
- **Annotations:** readOnlyHint false, destructiveHint true, idempotentHint true, openWorldHint false
- **Purpose:** Delete labels by UUID, or by name and position.
- **Input:** `schematic` (req); one of `uuid`, `net` (+ optional `x`,`y`, `label_type`), or `labels` (array of `{uuid}` or `{net, x, y, label_type?}`); `match_tolerance` (default 0.01, ≤ 0.635); `atomic` (default true); `expected_revision`.
- **Output:** `deleted` (`[{uuid, net, type, x, y}]`), `deleted_count`, `not_found`.
- **Side effects:** Power symbols are not labels; use `delete_schematic_component` or `delete_schematic_items`. Destructive.
- **Errors:** C.14; `not_found`; `ambiguous_target` (name without position matching several labels; `candidates` with positions).
- **Aliases:** none
- **Scenarios:** SC-SCH-060

### `edit_schematic_net_label`
- **Toolset:** `sch_wiring` · **Access:** write-file
- **Annotations:** readOnlyHint false, destructiveHint false, idempotentHint true, openWorldHint false
- **Purpose:** Rotate, move or reshape one label.
- **Input:**
  | Field | Type | Req | Default | Notes |
  |---|---|---|---|---|
  | `schematic` | string | yes | | |
  | `uuid` | string | one of | | |
  | `net` + `x`,`y` | | one of | | locate by name and current position; `label_type` narrows |
  | `net` alone | string | one of | | allowed only when exactly one label has the name |
  | `rotation` | number | no | | 0/90/180/270; justification recomputed |
  | `new_x`, `new_y` | number | no | | new anchor (not snapped) |
  | `shape` | enum | no | | global/hierarchical only |
  | `allow_detach` | bool | no | false | allow moving an attached label to a point where it touches nothing |
  | `expected_revision` | string | no | | |
- **Output:** `uuid`, `net`, `type`, `from` `{x,y}`, `x`, `y`, `rotation`, `justify`, `shape`, `attached_to`.
- **Side effects:** Moving a label does not drag wires. Attachment check per A-SCH-26.
- **Errors:** C.14; `not_found`; `ambiguous_target`; `invalid_argument` (no change, shape on a local label); `plan_blocked` (`label_detached` when the label was attached and would touch nothing, unless `allow_detach`; `net_merge` at the new point).
- **Aliases:** `rotate_schematic_label`, `move_schematic_net_label`
- **Notes:** An ambiguous name is refused instead of moving the first match.
- **Scenarios:** SC-SCH-061

### `batch_edit_schematic_net_labels`
- **Toolset:** `sch_wiring` · **Access:** write-file
- **Annotations:** readOnlyHint false, destructiveHint false, idempotentHint false, openWorldHint false
- **Purpose:** Rotate or move many labels in one atomic write, or shift every label of one net by an offset.
- **Input:**
  | Field | Type | Req | Default | Notes |
  |---|---|---|---|---|
  | `schematic` | string | yes | | |
  | `items` | array | one of | | each: (`uuid` or `net`+`x`+`y`) plus `rotation` and/or `new_x`,`new_y` |
  | `offset` | `{net, dx, dy}` | one of | | every label (any type) with that name moves by dx, dy |
  | `allow_detach` | bool | no | false | |
  | `expected_revision` | string | no | | |
- **Output:** `edited` (`[{uuid, net, from, x, y, rotation, justify}]`), `edited_count`.
- **Side effects:** A-SCH-26. Atomic: the whole call is refused if any item is malformed, names an absent label, repeats another item, has an invalid rotation, or would leave an attached label touching nothing (unless `allow_detach`) or merge nets.
- **Errors:** C.14; `not_found`; `invalid_argument` (duplicate item); `plan_blocked` (`label_detached`, `net_merge`).
- **Aliases:** `batch_rotate_labels`, `move_labels_by_offset`
- **Scenarios:** SC-SCH-062

### `add_power_symbol`
- **Toolset:** `sch_wiring` · **Access:** write-file
- **Annotations:** readOnlyHint false, destructiveHint false, idempotentHint false, openWorldHint false
- **Purpose:** Place power-port symbols (GND, +3V3, VCC, PWR_FLAG, …).
- **Input:**
  | Field | Type | Req | Default | Notes |
  |---|---|---|---|---|
  | `schematic` | string | yes | | |
  | `net` | string | one of | | power net name; symbol `power:<net>` unless `lib_id` |
  | `x`, `y` | number | cond. | | snapped; or `reference`+`pin` to put the power pin on a component pin |
  | `reference`, `pin` | string | cond. | | |
  | `rotation` | number | no | 0 | |
  | `lib_id` | string | no | `power:<net>` | any symbol whose definition has the power flag |
  | `symbols` | array | one of | | each: `net`, position or pin, optional `rotation`, `lib_id` |
  | `allow_net_merge` | bool | no | false | |
  | `project`, `expected_revision` | string | no | | |
- **Output:** `added` (`[{index, reference, lib_id, value, uuid, x, y, rotation}]`), `added_count`, `junctions_added`, `wires_split`, `outcome`.
- **Side effects:** Value = net name. Reference: next free `#PWR0n` (or `#FLG0n` for `PWR_FLAG`) across the project (A-SCH-17); in a batch, consecutive. Same preflight and placement rules as `add_schematic_component`. A `lib_id` without the power flag is refused. Atomic over `symbols`.
- **Errors:** C.14; `not_found` (`power:<net>` absent: `suggestions` with the nearest power-symbol names; use a global label for arbitrary rail names); `invalid_argument` (not a power symbol); C.6 preflight refusals; `plan_blocked` (`net_merge`).
- **Aliases:** none
- **Notes:** Numbering is project-wide, not per sheet. KiCad's form is the prefix, a `0`, then the number (`#PWR01`, `#PWR09`, `#PWR010`); numbers compare as integers.
- **Scenarios:** SC-SCH-063, SC-SCH-064

### `add_no_connect`
- **Toolset:** `sch_wiring` · **Access:** write-file
- **Annotations:** readOnlyHint false, destructiveHint false, idempotentHint true, openWorldHint false
- **Purpose:** Place a no-connect flag on a pin's connection point.
- **Input:** `schematic` (req); `x`,`y` or `reference`+`pin` (one form required); `expected_revision`.
- **Output:** `uuid`, `x`, `y`, `pin` (`{reference, pin}`).
- **Side effects:** Writes `(no_connect (at x y) (uuid …))`. A flag already on that point: `changed: false`.
- **Errors:** C.14; `not_found` (reference/pin); `plan_blocked` — `not_a_pin` (no pin connection point there), `power_symbol_pin` (the pin belongs to a power symbol), `pin_connected` (a wire, label or other pin touches it).
- **Aliases:** none
- **Notes:** A duplicate is a no-op rather than a refusal, so repeated runs are safe and never stack duplicates.
- **Scenarios:** SC-SCH-065

### `batch_add_no_connects`
- **Toolset:** `sch_wiring` · **Access:** write-file
- **Annotations:** readOnlyHint false, destructiveHint false, idempotentHint true, openWorldHint false
- **Purpose:** Place many no-connect flags in one write.
- **Input:** `schematic` (req); `items` (array of `{x,y}` or `{reference, pin}`; required); `atomic` (bool, default false); `expected_revision`.
- **Output:** `added` (`[{index, uuid, x, y, reference?, pin?}]`), `added_count`, `already_present` (indices), `outcome` (failed items carry `kind` and, for unknown pins, `available_pins`).
- **Side effects:** Same rules per item as `add_no_connect`. Single-pin symbols (power symbols, test points) accept any pin name and use their only pin. One write. Default `per_item`: invalid positions are listed; the call errors only when no item is valid.
- **Errors:** C.14; per item as `add_no_connect`.
- **Aliases:** `batch_add_no_connect`
- **Notes:** Kept as a separate tool. One write for all flags.
- **Scenarios:** SC-SCH-066

### `delete_no_connect`
- **Toolset:** `sch_wiring` · **Access:** write-file
- **Annotations:** readOnlyHint false, destructiveHint true, idempotentHint true, openWorldHint false
- **Purpose:** Remove no-connect flags by point, pin or UUID.
- **Input:** `schematic` (req); one of `x`,`y` / `reference`+`pin` / `uuid` / `items` (array of those forms); `atomic` (default true); `expected_revision`.
- **Output:** `deleted` (`[{uuid, x, y}]`), `deleted_count`, `not_found`.
- **Errors:** C.14; `not_found` (atomic, or per_item when nothing matched at all).
- **Aliases:** `batch_delete_no_connect`
- **Scenarios:** SC-SCH-065

### `add_junction`
- **Toolset:** `sch_wiring` · **Access:** write-file
- **Annotations:** readOnlyHint false, destructiveHint false, idempotentHint true, openWorldHint false
- **Purpose:** Add junction dots explicitly (normally the server maintains them, C.10).
- **Input:** `schematic` (req); `x`,`y` or `positions` (array of `{x,y}`, each with numeric x and y); `allow_net_merge` (default false); `expected_revision`.
- **Output:** `added` (`[{uuid, x, y}]`), `already_present`, `wires_split`.
- **Side effects:** Not snapped. A wire passing through the point is split there. A junction on a point with fewer than three arms is still written, with warning `junction_not_required`. Atomic.
- **Errors:** C.14; `invalid_argument` (any position lacking numeric x/y refuses the whole call); `plan_blocked` (`net_merge`, e.g. at a crossing of two differently named nets).
- **Aliases:** `batch_add_junction`
- **Scenarios:** SC-SCH-067

### `connect_to_net`
- **Toolset:** `sch_wiring` · **Access:** write-file
- **Annotations:** readOnlyHint false, destructiveHint false, idempotentHint true, openWorldHint false
- **Purpose:** Attach one pin (or one point) to a named net with a short stub wire and a net-naming item at its end.
- **Input:**
  | Field | Type | Req | Default | Notes |
  |---|---|---|---|---|
  | `schematic`, `net` | string | yes | | |
  | `reference`, `pin` | string | one of | | both together |
  | `x`, `y` | number | one of | | a pin point, a wire end, or (with `allow_floating`) an empty point |
  | `direction` | enum `auto`\|`right`\|`left`\|`up`\|`down` | no | `auto` | `up` is −Y |
  | `stub_length` | number | no | 2.54 | mm, ≥ 0, multiple of 1.27 when the anchor is on grid; 0 = item placed on the anchor, no wire |
  | `label_type` | enum `auto`\|`net_label`\|`global_label`\|`hierarchical_label`\|`power_symbol` | no | `auto` | A-SCH-12 |
  | `shape` | enum | no | `input` | global/hierarchical only; refused with `net_label` |
  | `allow_floating` | bool | no | false | point mode with nothing at the point |
  | `project`, `expected_revision` | string | no | | |
- **Output:** `net`, `direction` (resolved), `wire` (`{uuid, x1, y1, x2, y2}` or null), `item` (`{kind: net_label|global_label|hierarchical_label|power_symbol, uuid, x, y, rotation, reference?}`), `label_type` (resolved), `pin` (`{reference, pin, x, y}` or null), `junctions_added`, `wires_split`.
- **Side effects:** Direction and orientation per A-SCH-11, item kind per A-SCH-12. `auto` direction: the pin's outward direction; for a bare point, the outward direction of the single pin there, else `right`; if that stub would touch anything else, the two perpendicular directions are tried (never toward the body). Label rotation keeps text horizontal: 180 when the stub points west, else 0. A `hierarchical_label` adds the net to the sheet's interface. A `power_symbol` item is placed with its pin on the stub end (A-SCH-17 numbering; definition copied from the library). If the anchor already belongs to a group named `net`, nothing is written (`changed: false`).
- **Errors:** C.14; `invalid_argument` (only one of reference/pin; neither form; shape with `net_label`); `not_found` (reference, pin, power symbol for `power_symbol`); `plan_blocked` (`unintended_contact` when no direction is clean; or with an explicit direction that is not clean; `net_merge` when the anchor already belongs to a differently named net; `floating_anchor` without `allow_floating`).
- **Aliases:** `connect_passthrough` (point form)
- **Notes:** `label_type: auto` makes a project-aware choice (global label if the net is already global, power symbol if a power symbol already names it) using parsed files, not text search. Idempotent: repeated calls never stack duplicates. Net safety applies. PCB pad assignment is not done here (stateless server; use `update_pcb_from_schematic`). A stub and label at a point (`connect_passthrough` point form) is this tool; the `connect_passthrough` name itself is the connector-mapping tool.
- **Scenarios:** SC-SCH-068, SC-SCH-069, SC-SCH-070, SC-SCH-071, SC-SCH-072

### `batch_connect_to_net`
- **Toolset:** `sch_wiring` · **Access:** write-file
- **Annotations:** readOnlyHint false, destructiveHint false, idempotentHint true, openWorldHint false
- **Purpose:** Label many pins onto one or several nets in one planned, atomic write.
- **Input:**
  | Field | Type | Req | Default | Notes |
  |---|---|---|---|---|
  | `schematic` | string | yes | | |
  | `items` | array | one of | | each: `reference`, `pin`, `net`, optional `direction`, `stub_length`, `label_type`, `shape` |
  | `net` + `pins` | string + `[{reference, pin, direction?, stub_length?}]` | one of | | single-net shorthand |
  | `direction` | enum | no | `auto` | default for items |
  | `stub_length` | number | no | 0 | label sits on the pin end |
  | `label_type` | enum (as `connect_to_net`) | no | `auto` | |
  | `shape` | enum | no | `input` | |
  | `replace` | bool | no | false | first remove labels (and stub wires leading only to them) already on these pins |
  | `reuse_facing_labels` | bool | no | false | for local labels, wire to a same-net label straight ahead within 14 mm instead of adding a label (A-SCH-21) |
  | `project`, `expected_revision` | string | no | | |
- **Output:** `connected` (`[{index, reference, pin, net, x, y, item: {kind, uuid, x, y, rotation}, wire?, note?: deduped|wired_to_existing_label|already_connected}]`), `connected_count`, `nets` (`[{net, count, label_type}]`), `removed` (with `replace`), `warnings` (`power_net_without_pwr_flag`, `pin_on_two_nets`).
- **Side effects:** A-SCH-21. All pins are resolved against the unchanged file, the plan is checked for net safety as a whole, and everything (removals, wires, labels) is written once. Label rotation follows each pin's outward direction so text reads away from the body (0/90 left-justified, 180/270 right). A pin listed twice for one net is deduplicated. If a pin's single named pin is not found but the symbol has exactly one pin, that pin is used. The supply-flag heuristic warns about supply-like nets that have no PWR_FLAG on this sheet (A-SCH-21).
- **Errors:** C.14; `invalid_argument` (conflicting `net` forms, bad enum); `not_found` (atomic: any unknown reference/pin, with `available_pins`); `plan_blocked` (every offending pin listed: `unintended_contact`, `net_merge`, two nets requested on one pin).
- **Aliases:** `batch_connect`
- **Notes:** Atomic, with whole-batch `plan_blocked` rather than per-pin failures. The whole batch is planned for a single write; `replace` and the PWR_FLAG warning are included. Facing-label reuse is opt-in so one pin gives one label by default.
- **Scenarios:** SC-SCH-073, SC-SCH-074, SC-SCH-075, SC-SCH-076

### `connect_pins`
- **Toolset:** `sch_wiring` · **Access:** write-file
- **Annotations:** readOnlyHint false, destructiveHint false, idempotentHint true, openWorldHint false
- **Purpose:** Wire two pins, or two points, with a straight or one-corner orthogonal route that touches nothing else.
- **Input:**
  | Field | Type | Req | Default | Notes |
  |---|---|---|---|---|
  | `schematic` | string | yes | | |
  | `from`, `to` | `{reference, pin}` or `{x, y}` | yes | | points are grid-snapped unless on a pin |
  | `route` | enum `auto`\|`hv`\|`vh` | no | `auto` | `auto`: straight if aligned, else horizontal-first L, else vertical-first L, first clean one wins |
  | `expected_revision` | string | no | | |
- **Output:** `from`, `to` (`{reference?, pin?, x, y}`), `route` (used), `wires` (`[{uuid, x1, y1, x2, y2}]`), `junctions_added`, `wires_split`. Already directly connected: `changed: false`.
- **Side effects:** Routing per A-SCH-13. A route ending inside an existing wire joins it (split + junction). A route that is not clean is never written.
- **Errors:** C.14; `not_found`; `plan_blocked` (`unintended_contact` naming the pin, wire, label or junction a candidate route touches, for each candidate tried; `net_merge` when the two ends carry different names).
- **Aliases:** `add_schematic_connection`
- **Notes:** Routes that touch another net are refused; the vertical-first alternative is tried before refusing.
- **Scenarios:** SC-SCH-077, SC-SCH-078

### `batch_connect_pins`
- **Toolset:** `sch_wiring` · **Access:** write-file
- **Annotations:** readOnlyHint false, destructiveHint false, idempotentHint true, openWorldHint false
- **Purpose:** Wire many pin pairs in one atomic write; later routes avoid earlier planned ones.
- **Input:** `schematic` (req); `connections` (array of `{from, to, route?}` as in `connect_pins`; required); `expected_revision`.
- **Output:** `connected` (`[{index, from, to, route, wires}]`), `connected_count`, `junctions_added`.
- **Side effects:** A-SCH-13 per pair. Pairs are planned in order against the file plus the routes already planned in this call. Atomic.
- **Errors:** C.14; `not_found`; `plan_blocked` naming every offending pair.
- **Aliases:** none
- **Scenarios:** SC-SCH-079

### `connect_passthrough`
- **Toolset:** `sch_wiring` · **Access:** write-file
- **Annotations:** readOnlyHint false, destructiveHint false, idempotentHint true, openWorldHint false
- **Purpose:** Join pin N of a source connector to pin N of a target connector through nets named `<prefix>_<N + offset>`.
- **Input:**
  | Field | Type | Req | Default | Notes |
  |---|---|---|---|---|
  | `schematic` | string | yes | | |
  | `source_reference`, `target_reference` | string | yes | | |
  | `net_prefix` | string | no | `PIN` | |
  | `pin_offset` | integer | no | 0 | added to numeric pin numbers |
  | `pins` | string[] | no | all source pins | subset |
  | `stub_length`, `direction`, `label_type` | | no | 2.54, `auto`, `auto` | as `connect_to_net` |
  | `project`, `expected_revision` | string | no | | |
- **Output:** `connected` (`[{pin, net, source: {x, y, item}, target: {x, y, item}}]`), `connected_count`, `unmatched_pins` (source pins missing on the target), `already_connected`.
- **Side effects:** A-SCH-25. Source pins in ascending numeric order (non-numeric pins after, sorted as text; their net is `<prefix>_<pin>`). Each pin pair is labelled like `connect_to_net`, all in one atomic write with net safety over the whole plan. Pins missing on the target are skipped and reported (not an error).
- **Errors:** C.14; `not_found` (either reference); `invalid_argument` (a connector with no pins); `plan_blocked` (any pin's stub; all offenders listed).
- **Aliases:** none
- **Notes:** This name is the connector-mapping tool. A stub and label at a single point is the point form of `connect_to_net`. Atomic, with net safety and real error flags: a call where every connection fails is an error, not a success.
- **Scenarios:** SC-SCH-080

### `batch_add_and_connect`
- **Toolset:** `sch_wiring` · **Access:** write-file
- **Annotations:** readOnlyHint false, destructiveHint false, idempotentHint false, openWorldHint false
- **Purpose:** Place components and label their pins onto nets in one call and one write (build a sub-circuit in one round trip).
- **Input:**
  | Field | Type | Req | Default | Notes |
  |---|---|---|---|---|
  | `schematic` | string | yes | | |
  | `items` | array | yes | | each: the fields of a `batch_add_schematic_components` item (incl. `unit`) plus `nets` (object pin → net) |
  | `origin_x`, `origin_y` | number | no | 0 | |
  | `auto_position_fields` | bool | no | false | |
  | `label_type`, `stub_length`, `reuse_facing_labels` | | no | `auto`, 0, false | as `batch_connect_to_net` |
  | `project`, `expected_revision` | string | no | | |
- **Output:** `placed` (as `batch_add_schematic_components`), `connected` (as `batch_connect_to_net`), `placement_bbox`, `warnings`, `outcome`.
- **Side effects:** Placement is planned first; each item's `nets` are bound to the reference actually assigned (auto-numbered power symbols included; entries sharing a reference merge); the connection plan runs against the planned placement; net safety covers both; one atomic write.
- **Errors:** C.14; all errors of the two underlying tools; any failure writes nothing.
- **Aliases:** none
- **Notes:** Atomic. Multi-unit parts are supported through `unit`, and a call where every connection fails is an error.
- **Scenarios:** SC-SCH-081

### `add_schematic_bus`
- **Toolset:** `sch_wiring` · **Access:** write-file
- **Annotations:** readOnlyHint false, destructiveHint false, idempotentHint false, openWorldHint false
- **Purpose:** Draw bus segments.
- **Input:** `schematic` (req); `points` (`{x,y}`[] ≥2) or `x1,y1,x2,y2` or `buses` (array of either); `diagonal` (as `add_schematic_wire`, default `refuse`); `allow_net_merge` (default false); `expected_revision`.
- **Output:** `buses` (`[{segments: [{uuid, x1, y1, x2, y2}]}]`), `segment_count`, `junctions_added`.
- **Side effects:** Vertices snapped to grid. Bus members come from a bus label on the bus (vector `NAME[0..7]` or group `{A B C}`, KiCad syntax, added with `add_schematic_net_label`); wires join a bus only through bus entries. Bus-to-bus T joints get junctions (C.10). Atomic.
- **Errors:** C.14; `invalid_argument` (`diagonal_segment`, malformed item); `plan_blocked` (`net_merge` of two differently labelled buses).
- **Aliases:** `add_bus`, `batch_add_bus`
- **Scenarios:** SC-SCH-082

### `add_bus_entry`
- **Toolset:** `sch_wiring` · **Access:** write-file
- **Annotations:** readOnlyHint false, destructiveHint false, idempotentHint false, openWorldHint false
- **Purpose:** Add one 45° bus entry linking a wire end to a bus.
- **Input:** `schematic` (req); `x`, `y` (req; wire-side end, not snapped); `direction` (enum `down_right`\|`down_left`\|`up_right`\|`up_left`, default `down_right`; "up" is −Y); `expected_revision`.
- **Output:** `uuid`, `wire_side` `{x,y}`, `bus_side` `{x,y}` (wire side ± 2.54 mm per axis), `bus_attached` (bool).
- **Side effects:** Writes a 2.54 × 2.54 mm entry. When no bus passes through the bus-side end, warning `no_bus_at_entry`.
- **Errors:** C.14; `invalid_argument` (direction).
- **Aliases:** none
- **Scenarios:** SC-SCH-082

### `connect_pins_to_bus`
- **Toolset:** `sch_wiring` · **Access:** write-file
- **Annotations:** readOnlyHint false, destructiveHint false, idempotentHint false, openWorldHint false
- **Purpose:** Fan pins onto an existing straight bus: a stub per pin, a bus entry, and a member-name label.
- **Input:**
  | Field | Type | Req | Default | Notes |
  |---|---|---|---|---|
  | `schematic` | string | yes | | |
  | `bus_y` | number | one of | | horizontal bus at this Y |
  | `bus_x` | number | one of | | vertical bus at this X |
  | `connections` | `[{reference, pin, member}]` | yes | | `member` = bus member net name, e.g. `D0` |
  | `atomic` | bool | no | true | false: unresolvable pins reported and skipped (net-safety refusals still abort) |
  | `expected_revision` | string | no | | |
- **Output:** `connected` (`[{reference, pin, member, pin_at, entry_at, label_uuid, wire_uuid, entry_uuid}]`), `connected_count`, `outcome`.
- **Side effects:** A-SCH-22: a straight wire runs from the pin toward the bus and stops 2.54 mm before it, a 45° bus entry bridges the gap, and the pin carries a local label naming the bus member. Pins must be aligned so the stub is straight (pin X for a horizontal bus); otherwise the item fails. The bus segment itself must already exist (warning `no_bus_at_entry` otherwise).
- **Errors:** C.14; `not_found`; `invalid_argument` (both or neither of `bus_x`/`bus_y`; `reason: pin_not_facing_bus`); `plan_blocked` (`unintended_contact`, `net_merge`).
- **Aliases:** none
- **Scenarios:** SC-SCH-083

---

## Toolset `templates`

Built-in reference sub-circuits are static data shipped with the server (authored for OKM under Apache-2.0; values and notes are our own, the topologies are standard). Each template has: `id`, `name`, `category` (`<area>/<sub>`), `description`, `tags`, `components` (each `{id, lib_id, value, footprint?, quantity?, notes}` where `id` is a template-local designator such as `R1`), `connections` (each `{from: "<component id>.<pin number or name>", net, notes}`), `nets`, `design_notes`, `references` (datasheet or application-note citations). A build-time test resolves every `lib_id` against the KiCad 10 standard libraries.

| id | category | Content (functional) |
|---|---|---|
| `usb_c_5v_sink` | connectivity/usb | USB-C receptacle (USB 2.0), 5.1 kΩ pull-down on each CC pin, ESD protection array on D+/D−, VBUS decoupling; nets VUSB, GND, USB_DP, USB_DN |
| `ldo_3v3` | power/regulator | 3.3 V LDO (AMS1117 class) with input and output bulk caps and 100 nF bypass caps; nets VIN, VCC_3V3, GND |
| `stm32_minimal` | mcu/stm32 | STM32F4-class MCU with HSE crystal and load caps, per-supply 100 nF decoupling, bulk and VDDA caps, NRST pull-up and cap, SWD header; nets VCC_3V3, GND, NRST, HSE_IN, HSE_OUT, SWDIO, SWCLK |
| `i2c_pullups` | connectivity/i2c | 4.7 kΩ pull-ups on SDA and SCL to the bus supply; nets SDA, SCL, VCC |
| `led_indicator` | misc/led | LED with series current-limiting resistor; nets LED_IN, GND |
| `buck_converter` | power/switching | synchronous buck regulator IC with input/output caps, inductor and feedback divider; nets VIN, VOUT, GND, SW, FB |

### `list_template_categories`
- **Toolset:** `templates` · **Access:** read
- **Annotations:** readOnlyHint true, destructiveHint false, idempotentHint true, openWorldHint false
- **Purpose:** List template categories with counts.
- **Input:** none.
- **Output:** `categories` (`[{category, count}]`, sorted by name), `total_templates`.
- **Errors:** none.
- **Aliases:** none
- **Scenarios:** SC-SCH-084

### `search_templates`
- **Toolset:** `templates` · **Access:** read
- **Annotations:** readOnlyHint true, destructiveHint false, idempotentHint true, openWorldHint false
- **Purpose:** Find templates by keyword.
- **Input:** `query` (string, req; may be empty with `category`), `category` (string, optional; matches the top-level area such as `power`, or a full `area/sub`).
- **Output:** `query`, `count`, `templates` (`[{id, name, category, description, tags, component_count}]`) in library order. No match: `count: 0`, not an error.
- **Behaviour:** Case-insensitive; the query is split on whitespace and a template matches when every token is a substring of its id, name, description or one of its tags.
- **Errors:** `invalid_argument` (both empty).
- **Aliases:** none
- **Scenarios:** SC-SCH-084

### `get_template`
- **Toolset:** `templates` · **Access:** read
- **Annotations:** readOnlyHint true, destructiveHint false, idempotentHint true, openWorldHint false
- **Purpose:** Return one template in full.
- **Input:** `template_id` (string, req).
- **Output:** the template object (fields above).
- **Errors:** `not_found` (`what: template`, message suggests `search_templates`).
- **Aliases:** none
- **Scenarios:** SC-SCH-084

### `apply_template`
- **Toolset:** `templates` · **Access:** write-file
- **Annotations:** readOnlyHint false, destructiveHint false, idempotentHint false, openWorldHint false
- **Purpose:** Place a template's components on a sheet and either return a wiring checklist or wire the nets as well.
- **Input:**
  | Field | Type | Req | Default | Notes |
  |---|---|---|---|---|
  | `schematic`, `template_id` | string | yes | | |
  | `x`, `y` | number | no | 101.6, 101.6 | top of the placement column, snapped |
  | `spacing` | number | no | 15.24 | mm between components, rounded to 1.27 mm |
  | `ref_start` | integer ≥1 | no | per prefix: one above the highest number used in the project | |
  | `net_mappings` | object string→string | no | | template net → design net |
  | `connect` | bool | no | false | also label every connection with `batch_connect_to_net` rules (`stub_length` 0, `label_type` auto) in the same write |
  | `project`, `expected_revision` | string | no | | |
- **Output:** `template`, `placed` (`[{component_id, reference, lib_id, value, uuid, x, y, notes}]`), `reference_map` (`{component_id: reference}`), `connections` (`[{from: "<assigned reference>.<pin>", net, mapped_from?, notes, done: bool}]`), `design_notes`, `next_steps`, `outcome`.
- **Side effects:** A-SCH-23. Components are placed in one vertical column at `x`, starting at `y`, `spacing` apart, rotation 0, unit 1, each repeated `quantity` times. References are `<prefix><n>` with one counter per prefix. Placement follows `add_schematic_component` rules (C.6, C.7). One atomic write; the readback must contain every placed UUID and reference. With `connect`, net safety applies to the whole plan.
- **Errors:** `not_found` (template; library symbol — nothing written); C.6 preflight refusals; C.14; `plan_blocked` (with `connect`).
- **Aliases:** none
- **Notes:** The checklist names the references actually assigned, which differ from the template's nominal ones on a second application. Wiring is optional (`connect`): placement only, or placement and wires. Numbering is per prefix instead of one shared start number.
- **Scenarios:** SC-SCH-085, SC-SCH-086, SC-SCH-087

---

# Part B: analysis, layout, rendering, hierarchy, variants

The shared schematic conventions (C.1 onwards, above) apply unchanged.

This part covers the read-side and housekeeping toolsets of the schematic domain: `sch_analysis` (17 tools: connectivity queries, net membership, orphan/short/single-pin detection, connection validators, netlist summary, near-miss repair), `sch_layout` (12 tools: overlap and legibility checks, layout reads, grid and cosmetic lint, field placement, rendering and visual baselines) and `sch_hierarchy` (18 tools: sheet files, page setup, hierarchical sheets and sheet pins, KiCad 10 assembly variants).
Two connectivity engines are used and every connectivity answer says which one produced it (`connectivity_source`): design-wide net membership comes from a `kicad-cli` netlist of the saved design (A-SCH-53), geometric questions about one sheet come from our own sheet tracer (A-SCH-51); algorithms referenced as A-SCH-5x/6x/7x and scenarios SC-SCH-5xx are in this part's companion files.

---

## Toolset: sch_analysis

Read-only connectivity queries over saved schematic files, plus one repair tool (`fix_connectivity`). All read tools return `revision` (the revision of the schematic file read) or `revisions` (map of file path to revision) when several files of the hierarchy were read, so a caller can pass it as `expected_revision` to a later write.

### `list_schematic_wires`
- **Toolset:** sch_analysis · **Access:** read
- **Annotations:** readOnlyHint true, destructiveHint false, idempotentHint true, openWorldHint false
- **Purpose:** List the wire (and optionally bus) segments of one sheet file with their UUIDs and end points.
- **Input:**
  | Field | Type | Req | Default | Notes (units) |
  |---|---|---|---|---|
  | `schematic` | string | yes | | `.kicad_sch` path |
  | `include_buses` | bool | no | false | also list `bus` items |
  | `region` | object `{x1,y1,x2,y2}` | no | | mm; corners normalised, bounds inclusive. A segment is listed when an end lies inside or the segment crosses the rectangle |
- **Output:** `revision`, `count`, `wires[]`: `{uuid, kind: wire|bus, x1, y1, x2, y2, points}`. `points` (array of `[x,y]`) is present only for a polyline with more than two points; `x1..y2` are then its first and last points.
- **Side effects:** none.
- **Errors:** `not_found` (file); `invalid_argument` (`reason: schematic_parse_failed`; bad region).
- **KiCad versions:** 9 and 10 identical; unknown tokens ignored (11).
- **Aliases:** none.
- **Scenarios:** SC-SCH-501.

### `list_schematic_nets`
- **Toolset:** sch_analysis · **Access:** read
- **Annotations:** readOnlyHint true, destructiveHint false, idempotentHint true, openWorldHint false
- **Purpose:** List the net names used on a sheet (labels of every kind and power symbols), optionally with the pins on each net design-wide.
- **Input:**
  | Field | Type | Req | Default | Notes |
  |---|---|---|---|---|
  | `schematic` | string | yes | | any sheet of the design |
  | `scope` | enum `file` \| `hierarchy` | no | `file` | `hierarchy`: names from every sheet reachable from the project root (A-SCH-54) |
  | `include_pins` | bool | no | false | add `pins[]` per net, resolved per A-SCH-53 |
  | `connectivity_source` | enum `auto` \| `netlist` \| `file_trace` | no | `auto` | only used when `include_pins` is true; see A-SCH-53 |
- **Output:** `count`, `nets[]` sorted by name (Unicode code point order): `{name, sources[]` (subset of `local_label`, `global_label`, `hierarchical_label`, `power_symbol`), `label_count`, `pins[]` and `pin_count` (only with `include_pins`; `pins[]` items `{reference, pin, sheet_instance_path}`; power-symbol and PWR_FLAG pins are never counted)}. `connectivity_source` when pins were resolved. `revision` or `revisions`. `warnings`.
- **Side effects:** none (a netlist export goes to a private temp directory).
- **Errors:** `not_found`; `invalid_argument` (parse); `external_tool_failed` (forced `netlist` source and kicad-cli failed).
- **KiCad versions:** power-symbol naming per A-SCH-51 (KiCad 7+ rule; same in 9, 10).
- **Aliases:** none.
- **Notes:** Every naming item is listed, including nets named only by power symbols and hierarchical labels. Pin counts and pin lists come from one source.
- **Scenarios:** SC-SCH-502, SC-SCH-503.

### `list_schematic_labels`
- **Toolset:** sch_analysis · **Access:** read
- **Annotations:** readOnlyHint true, destructiveHint false, idempotentHint true, openWorldHint false
- **Purpose:** List every label instance (local, global, hierarchical) and power symbol on one sheet.
- **Input:**
  | Field | Type | Req | Default | Notes |
  |---|---|---|---|---|
  | `schematic` | string | yes | | |
  | `net` | string | no | | exact, case-sensitive text filter |
  | `types` | array of `local` \| `global` \| `hierarchical` \| `power` \| `power_flag` | no | all except `power_flag` | |
  | `group_by_net` | bool | no | false | also return `groups[]` |
- **Output:** `revision`, `count` (instances), `labels[]`: `{uuid, type, net, x, y, rotation, shape` (global/hierarchical only: `input|output|bidirectional|tri_state|passive`), `reference` (power only)`}`. For power symbols `x, y` is the connection point of the power pin, not the symbol origin. With `group_by_net`: `groups[]` `{net, type, at: [[x, y, rotation], ...]}`.
- **Side effects:** none.
- **Errors:** `not_found`; `invalid_argument` (parse, unknown type).
- **KiCad versions:** 9, 10 identical.
- **Aliases:** none.
- **Notes:** A symbol is a power symbol when its embedded definition carries KiCad's power flag (A-SCH-51), not when its reference starts with `#PWR`. PWR_FLAG-type symbols are listed only on request (`power_flag`) because they name no net.
- **Scenarios:** SC-SCH-502.

### `get_net_connections`
- **Toolset:** sch_analysis · **Access:** read
- **Annotations:** readOnlyHint true, destructiveHint false, idempotentHint true, openWorldHint false
- **Purpose:** Every component pin and every label on one net, design-wide and hierarchy-aware.
- **Input:**
  | Field | Type | Req | Default | Notes |
  |---|---|---|---|---|
  | `schematic` | string | yes | | any sheet of the design; the project root is found per A-SCH-54 |
  | `net` | string | yes | | KiCad full name (`/SDA`, `/Power/EN`) or a label/power name (`SDA`); resolved per A-SCH-53 |
  | `scope` | enum `hierarchy` \| `file` | no | `hierarchy` | `file`: keep only pins and labels located in `schematic` |
  | `include_labels` | bool | no | true | |
  | `connectivity_source` | enum `auto` \| `netlist` \| `file_trace` | no | `auto` | A-SCH-53 |
- **Output:** `net` (resolved KiCad full name), `net_names[]` (every label/power text on the net), `connectivity_source`, `pin_count`, `pins[]`: `{reference, pin, pin_name, pin_type, unit, sheet_file, sheet_instance_path, x, y}` (`x, y` in `sheet_file` coordinates; omitted when the pin's geometry cannot be resolved), `label_count`, `labels[]`: `{uuid, type, text, sheet_file, x, y}`, `revisions`, `warnings`. Power-symbol and PWR_FLAG pins are not listed as pins.
- **Side effects:** none.
- **Errors:** `not_found` (`what: net`, with up to 5 `candidates` of similar names); `ambiguous_target` (a bare name that lies on several distinct nets, e.g. the same local label text on two sheets; `candidates` are the full names); `external_tool_failed` (forced `netlist`); `invalid_argument` (parse).
- **KiCad versions:** netlist export available in 9 and 10. KiCad 9 and 10 name nets the same way for our purposes; differences in auto-generated unconnected names are normalised (A-SCH-53).
- **Aliases:** none.
- **Notes:** Membership comes from the kicad-cli netlist, so sheets are joined through sheet pins and per-instance references are respected. Pins are listed per sheet instance, labels are included, and unknown or ambiguous names are refused instead of returning an empty success.
- **Scenarios:** SC-SCH-504, SC-SCH-505.

### `get_net_connectivity`
- **Toolset:** sch_analysis · **Access:** read
- **Annotations:** readOnlyHint true, destructiveHint false, idempotentHint true, openWorldHint false
- **Purpose:** The drawn geometry of one net on one sheet: its wires, labels, junctions, T points and pins, for debugging a connection.
- **Input:**
  | Field | Type | Req | Default | Notes |
  |---|---|---|---|---|
  | `schematic` | string | yes | | one sheet file |
  | `net` | string | yes | | a label or power name present on this sheet |
- **Output:** `revision`, `net`, `groups` (number of separate drawn groups carrying this name on the sheet), `wires[]` `{uuid, x1, y1, x2, y2}`, `labels[]` `{uuid, type, text, x, y}`, `junctions[]` `{uuid, x, y}`, `t_points[]` `{x, y, wire_uuid` (the wire whose span is touched)`, has_junction}`, `pins[]` `{reference, pin, pin_name, x, y}`, `sheet_pins[]` `{sheet_name, pin, x, y}`. A T point without a junction is reported with `has_junction:false` and is not part of the net (A-SCH-51).
- **Side effects:** none.
- **Errors:** `not_found` (no item on this sheet carries the name; `candidates`); `invalid_argument` (parse).
- **KiCad versions:** 9, 10 identical.
- **Aliases:** none.
- **Notes:** KiCad joins a wire end landing mid-span on another wire only when a junction is present. We follow KiCad and expose the difference through `has_junction` (verified by the netlist oracle in SC-SCH-506).
- **Scenarios:** SC-SCH-506.

### `get_pin_connections`
- **Toolset:** sch_analysis · **Access:** read
- **Annotations:** readOnlyHint true, destructiveHint false, idempotentHint true, openWorldHint false
- **Purpose:** The net of one component pin and the other pins on that net.
- **Input:**
  | Field | Type | Req | Default | Notes |
  |---|---|---|---|---|
  | `schematic` | string | yes | | sheet containing the symbol |
  | `reference` | string | yes | | designator |
  | `pin` | string | yes | | pin number; if no pin has that number, a unique pin name is accepted |
  | `sheet_instance_path` | string | no | | required when the sheet is used more than once and `reference` alone does not identify the instance |
  | `include_connected` | bool | no | true | list the other pins on the net |
  | `connectivity_source` | enum | no | `auto` | A-SCH-53 |
- **Output:** `reference`, `pin`, `pin_name`, `pin_type`, `unit`, `x`, `y`, `net` (KiCad full name, or `null` when the pin is on no net with another item), `net_names[]`, `net_named` (bool: some label or power symbol names the net), `no_connect` (bool: NC flag on the pin or pin type `no_connect`), `hidden_power` (bool: invisible power-input pin tied by name), `connected[]` `{reference, pin, pin_name, sheet_instance_path}`, `connectivity_source`, `revisions`.
- **Side effects:** none.
- **Errors:** `not_found` (reference, pin); `ambiguous_target` (pin name matches several pins; several instances and no `sheet_instance_path`); `external_tool_failed`.
- **KiCad versions:** 9, 10. Hidden power pins report the net KiCad ties them to.
- **Aliases:** `get_pin_net_name`.
- **Scenarios:** SC-SCH-504, SC-SCH-507.

### `get_component_nets`
- **Toolset:** sch_analysis · **Access:** read
- **Annotations:** readOnlyHint true, destructiveHint false, idempotentHint true, openWorldHint false
- **Purpose:** Every pin of one component (all units) with its net.
- **Input:**
  | Field | Type | Req | Default | Notes |
  |---|---|---|---|---|
  | `schematic` | string | yes | | sheet containing (a unit of) the symbol |
  | `reference` | string | yes | | |
  | `sheet_instance_path` | string | no | | as in `get_pin_connections` |
  | `connectivity_source` | enum | no | `auto` | |
- **Output:** `reference`, `value`, `lib_id`, `units[]` (placed unit numbers), `pins[]` (each pin once): `{pin, name, pin_type, unit, net` (full name or null)`, net_names[], net_named, no_connect, x, y}`, `connectivity_source`, `revisions`. Pins of units not placed anywhere are listed with `unit` and `placed:false`.
- **Side effects:** none.
- **Errors:** `not_found`; `ambiguous_target`; `external_tool_failed`.
- **KiCad versions:** 9, 10.
- **Aliases:** none.
- **Scenarios:** SC-SCH-507.

### `get_net_components`
- **Toolset:** sch_analysis · **Access:** read
- **Annotations:** readOnlyHint true, destructiveHint false, idempotentHint true, openWorldHint false
- **Purpose:** The components that have at least one pin on a net, grouped per component.
- **Input:**
  | Field | Type | Req | Default | Notes |
  |---|---|---|---|---|
  | `schematic` | string | yes | | |
  | `net` | string | yes | | resolved as in `get_net_connections` |
  | `scope` | enum `hierarchy` \| `file` | no | `hierarchy` | |
  | `connectivity_source` | enum | no | `auto` | |
- **Output:** `net`, `net_names[]`, `component_count`, `components[]`: `{reference, value, lib_id, sheet_file, sheet_instance_path, pins[]: {pin, name, pin_type}}`, `connectivity_source`, `revisions`. Power symbols and PWR_FLAGs are not components here.
- **Side effects:** none.
- **Errors:** `not_found` (net, with `candidates`); `ambiguous_target`; `external_tool_failed`.
- **KiCad versions:** 9, 10.
- **Aliases:** none.
- **Scenarios:** SC-SCH-504.

### `trace_from_point`
- **Toolset:** sch_analysis · **Access:** read
- **Annotations:** readOnlyHint true, destructiveHint false, idempotentHint true, openWorldHint false
- **Purpose:** Starting from a sheet point or a pin, report what is there and everything electrically joined to it on this sheet, with the net name.
- **Input:**
  | Field | Type | Req | Default | Notes |
  |---|---|---|---|---|
  | `schematic` | string | yes | | one sheet file |
  | `x`, `y` | number | one mode | | mm |
  | `reference`, `pin` | string | other mode | | the pin's connection point is used; `unit` optional when several units are placed |
  | `unit` | integer | no | | |
  | `tolerance` | number | no | 0.05 | mm, search radius around the query point for items "here"; 0 ≤ value ≤ 1.27. Electrical joining always uses the exact rule of A-SCH-51 |
  | `resolve_hierarchical_net` | bool | no | false | also return the design-wide KiCad net name (A-SCH-53) |
- **Output:** `query_point {x, y}`, `hit` (one of `wire_end`, `wire_interior`, `pin`, `label`, `junction`, `sheet_pin`, `no_connect`, `bus_entry`, `nothing`; the strongest hit in that order of priority: pin, label, sheet_pin, wire_end, junction, wire_interior, bus_entry, no_connect), `here` `{wires[], labels[], pins[], junctions[], sheet_pins[], no_connects[]}` (items within `tolerance`), `net` (sheet-level name per A-SCH-51 or null), `net_source` (`local_label|global_label|hierarchical_label|power_symbol|null`), `group` `{wires[] {uuid,x1,y1,x2,y2}, pins[] {reference, pin, pin_name, pin_type, x, y}, labels[], sheet_pins[], junctions[], no_connects[]}`, `leaves_sheet` (bool: the group contains a global or hierarchical label, power symbol or sheet pin, so more connections may exist on other sheets), `kicad_net` (only with `resolve_hierarchical_net`), `revision`. A query on a wire interior traces that wire; nothing at the point is a success with `hit:"nothing"` and an empty group.
- **Side effects:** none.
- **Errors:** `invalid_argument` (both modes, neither, or only one of `reference`/`pin`; tolerance out of range); `not_found` (reference, pin).
- **KiCad versions:** 9, 10 identical.
- **Aliases:** `get_wire_connections`, `get_net_at_point`.
- **Notes:** One tracer serves every point query: mid-wire points trace the wire, empty points succeed, and every connectable item kind is reported, including sheet pins and no-connects.
- **Scenarios:** SC-SCH-508, SC-SCH-509.

### `get_connected_items`
- **Toolset:** sch_analysis · **Access:** read
- **Annotations:** readOnlyHint true, destructiveHint false, idempotentHint true, openWorldHint false
- **Purpose:** For one component on one sheet, the wires, labels and other components reachable from each of its pins.
- **Input:**
  | Field | Type | Req | Default | Notes |
  |---|---|---|---|---|
  | `schematic` | string | yes | | |
  | `reference` | string | yes | | all placed units on this sheet are included |
- **Output:** `reference`, `pins[]` `{pin, name, unit, net` (sheet-level name or null)`, connected_pins[] {reference, pin, name}}`, `connected_components[]` `{reference, value, connected_pins[] {pin, name}, via_pins[]` (own pins that reach it)`}`, `connected_wires` (count), `wires[]` `{uuid, x1, y1, x2, y2}`, `labels[]` `{uuid, type, text, x, y}`, `nets[]` (named nets reached), `leaves_sheet`, `revision`. Sheet-level trace (A-SCH-51); same-named labels on the sheet are followed.
- **Side effects:** none.
- **Errors:** `not_found` (reference not on this sheet).
- **KiCad versions:** 9, 10.
- **Aliases:** none.
- **Scenarios:** SC-SCH-510.

### `find_orphan_items`
- **Toolset:** sch_analysis · **Access:** read
- **Annotations:** readOnlyHint true, destructiveHint false, idempotentHint true, openWorldHint false
- **Purpose:** Find loose ends on one sheet: dangling wire ends, floating labels, labels whose network reaches no pin, unconnected pins, and T contacts that lack a junction.
- **Input:**
  | Field | Type | Req | Default | Notes |
  |---|---|---|---|---|
  | `schematic` | string | yes | | |
  | `kinds` | array of `dangling_wire_end` \| `floating_label` \| `label_without_pins` \| `unconnected_pin` \| `t_without_junction` | no | all | |
  | `near_miss_radius` | number | no | 0.05 | mm, 0..0.635; a dangling end or unconnected pin with a possible target within this radius gets `near_target` (see `fix_connectivity`) |
  | `max_items` | integer | no | 500 | 1..10000; counts are always complete |
- **Output:** `revision`, `orphan_count`, `counts` (per kind), `truncated`, `orphans[]`, each with `kind` and:
  - `dangling_wire_end`: `wire_uuid`, `end` (`start|end`), `x`, `y`, `near_target` `{kind, x, y, distance, reference?, pin?, uuid?}` or null.
  - `floating_label`: `uuid`, `type`, `text`, `x`, `y` (anchor touches no wire end or span, pin, sheet pin or bus entry).
  - `label_without_pins`: `uuid`, `text`, `x`, `y` (local labels only: the label's sheet-level group, after joining same-named local labels, contains no component pin and no sheet pin).
  - `unconnected_pin`: `reference`, `unit`, `pin`, `pin_name`, `pin_type`, `x`, `y`, `power_symbol` (bool), `near_target`.
  - `t_without_junction`: `x`, `y`, `wire_uuid` (end that lands mid-span), `span_wire_uuid`.
- **Side effects:** none.
- **Errors:** `not_found`; `invalid_argument` (parse; radius out of range; unknown kind).
- **KiCad versions:** 9, 10.
- **Aliases:** `find_orphaned_wires`, `list_floating_labels`.
- **Notes:** "Floating" has two useful meanings: the label touches nothing, or the label's network reaches no pin. They are reported as two kinds. Rules per A-SCH-55.
- **Scenarios:** SC-SCH-511, SC-SCH-512.

### `find_shorted_nets`
- **Toolset:** sch_analysis · **Access:** read
- **Annotations:** readOnlyHint true, destructiveHint false, idempotentHint true, openWorldHint false
- **Purpose:** Find places where two or more different net names end up on one electrical net.
- **Input:**
  | Field | Type | Req | Default | Notes |
  |---|---|---|---|---|
  | `schematic` | string | yes | | |
  | `scope` | enum `file` \| `hierarchy` | no | `file` | `hierarchy` uses the hierarchical trace (A-SCH-52) over every sheet reachable from the root |
- **Output:** `short_count`, `shorts[]`: `{names[]` (sorted), `items[] {type, text, uuid, sheet_file, x, y}` (the naming items involved), `joined_by` (`wire|name|both`)`}`, `scope`, `revision` or `revisions`.
- **Side effects:** none.
- **Errors:** `not_found`; `invalid_argument`.
- **KiCad versions:** 9, 10.
- **Aliases:** none.
- **Notes:** A hierarchical label whose name differs from the parent-side net name is normal hierarchy, not a short; only the name pairs listed in A-SCH-56 count.
- **Scenarios:** SC-SCH-513.

### `find_single_pin_nets`
- **Toolset:** sch_analysis · **Access:** read
- **Annotations:** readOnlyHint true, destructiveHint false, idempotentHint true, openWorldHint false
- **Purpose:** Find named nets that reach at most one component pin, a common sign of a typo or a missing connection.
- **Input:**
  | Field | Type | Req | Default | Notes |
  |---|---|---|---|---|
  | `schematic` | string | yes | | |
  | `schematic_scope` | enum `file` \| `hierarchy` | no | `file` | `file`: report nets whose single pin, or whose naming items when there is no pin, lie in this sheet; `hierarchy`: every such net in the design |
  | `include_unnamed` | bool | no | false | also report unnamed nets with one pin plus wiring (a pin with only a wire stub) |
  | `connectivity_source` | enum | no | `auto` | A-SCH-53 |
- **Output:** `single_pin_net_count`, `nets[]`: `{net, net_names[], pin_count` (0 or 1)`, pins[] {reference, pin, pin_name, pin_type, sheet_instance_path}, label_count, label_types[]` (includes `power_symbol`)`, location {sheet_file, x, y}, cross_sheet_unverified}`, `connectivity_source`, `revisions`, `warnings`. `cross_sheet_unverified` is true only for `file_trace` results whose net leaves the sheet; netlist results are design-wide and always false. Power-symbol pins and PWR_FLAG pins are not pins.
- **Side effects:** none.
- **Errors:** `not_found`; `external_tool_failed` (forced `netlist`).
- **KiCad versions:** 9, 10.
- **Aliases:** none.
- **Notes:** The netlist answers design-wide by default; a sheet with no owning project falls back to `file_trace` with warning `no_project_root`.
- **Scenarios:** SC-SCH-514.

### `validate_wire_connections`
- **Toolset:** sch_analysis · **Access:** read
- **Annotations:** readOnlyHint true, destructiveHint false, idempotentHint true, openWorldHint false
- **Purpose:** Pass/fail check that every wire end on a sheet is attached to something.
- **Input:** `schematic` (string, required).
- **Output:** `valid` (bool), `floating_count`, `floating_endpoints[]` `{wire_uuid, end, x, y, near_target}`, `t_without_junction_count`, `revision`. `valid` is false when any end dangles. The end rule is the `dangling_wire_end` rule of A-SCH-55.
- **Side effects:** none.
- **Errors:** `not_found`; `invalid_argument`.
- **KiCad versions:** 9, 10.
- **Aliases:** none.
- **Scenarios:** SC-SCH-515.

### `validate_component_connections`
- **Toolset:** sch_analysis · **Access:** read
- **Annotations:** readOnlyHint true, destructiveHint false, idempotentHint true, openWorldHint false
- **Purpose:** Pass/fail check that every connectable pin on a sheet has a wire, label or no-connect flag.
- **Input:**
  | Field | Type | Req | Default | Notes |
  |---|---|---|---|---|
  | `schematic` | string | yes | | one sheet file |
  | `references` | string[] | no | all | restrict to these components |
  | `ignore_power_pins` | bool | no | false | skip pins of type `power_in`/`power_out` |
- **Output:** `valid`, `checked_pin_count`, `unconnected_count`, `unconnected_pins[]` `{reference, value, unit, pin, pin_name, pin_type, x, y}`, `revision`. Exempt: pins of type `no_connect`, pins under a no-connect flag, invisible power-input pins (tied by name), pins of power symbols (checked by `find_orphan_items`). A pin is connected when a wire end, a label anchor, a sheet pin, another pin, or a wire span with a junction is at its connection point.
- **Side effects:** none.
- **Errors:** `not_found` (an entry of `references` is not on the sheet); `invalid_argument` (`reason: symbol_geometry_unresolved`, listing references whose embedded definition is missing, since their pins cannot be located).
- **KiCad versions:** 9, 10.
- **Aliases:** none.
- **Notes:** Every connectable pin is checked, and unknown references and unresolved geometry are refused.
- **Scenarios:** SC-SCH-515.

### `get_netlist_summary`
- **Toolset:** sch_analysis · **Access:** read
- **Annotations:** readOnlyHint true, destructiveHint false, idempotentHint true, openWorldHint false
- **Purpose:** One JSON view of the design's components, their pins and nets, and the net list with members; a compact alternative to exporting a netlist file.
- **Input:**
  | Field | Type | Req | Default | Notes |
  |---|---|---|---|---|
  | `schematic` | string | yes | | any sheet |
  | `scope` | enum `hierarchy` \| `file` | no | `hierarchy` | `file`: only components placed in this sheet |
  | `include_pin_positions` | bool | no | false | add `x, y` (sheet coordinates of the pin's own sheet) |
  | `connectivity_source` | enum | no | `auto` | A-SCH-53 |
- **Output:** `component_count`, `components[]` (sorted by reference, natural order): `{reference, value, lib_id, footprint, dnp, sheet_instance_path, pin_count, pins[] {number, name, pin_type, net, x?, y?}}`; `net_count`, `nets[]`: `{name, named` (bool)`, pin_count, pins[] {reference, pin}}`; `unconnected_pin_count`; `connectivity_source`; `revisions`. Unconnected pins have `net: null`; unnamed nets carry KiCad's generated name with `named:false`. Power symbols and PWR_FLAGs are excluded from `components`.
- **Side effects:** none.
- **Errors:** `not_found`; `external_tool_failed`; `invalid_argument`.
- **KiCad versions:** 9, 10.
- **Aliases:** `export_netlist_summary`.
- **Notes:** Named `get_` rather than `export_` because it writes no file. Uses the same connectivity source rule as the other net queries so that all answers agree.
- **Scenarios:** SC-SCH-516.

### `fix_connectivity`
- **Toolset:** sch_analysis · **Access:** write-file
- **Annotations:** readOnlyHint false, destructiveHint false, idempotentHint true, openWorldHint false
- **Purpose:** Repair near-miss wire ends: move a dangling wire end that lies within a small distance of exactly one pin, label anchor or wire end onto it.
- **Input:**
  | Field | Type | Req | Default | Notes |
  |---|---|---|---|---|
  | `schematic` | string | yes | | |
  | `snap_tolerance` | number | no | 0.05 | mm, > 0 and ≤ 0.635 |
  | `dry_run` | bool | no | true | plan/apply |
  | `expected_plan_revision` | string | when applying | | from the dry run |
  | `expected_revision` | string | no | | file revision |
- **Output:** `fixes_found`, `fixes[]` `{wire_uuid, end, from {x, y}, to {x, y}, distance, target {kind: pin|label|wire_end, reference?, pin?, uuid?, text?}}`, `plan_revision`, `dry_run`, `applied` (bool), `changed`, `revision` (after apply). Junctions are re-evaluated after the move (part A junction rules) and reported as `junctions_added[]`, `junctions_removed[]`.
- **Side effects:** with `dry_run:false`, rewrites the wire end coordinates in one atomic write.
- **Errors:** `ambiguous_target` (a wire end has two or more distinct candidates within tolerance; the whole call is refused, `candidates` lists every such end and its targets); `plan_blocked` (a fix would join two differently named nets; `reasons` names them); `stale_target` (plan revision mismatch); `conflict` (file revision, lock file, schematic open in KiCad); `invalid_argument`.
- **KiCad versions:** 9, 10 (written in the file's own version).
- **Aliases:** none.
- **Notes:** Plan/apply by default because it changes connectivity; net-merge refusal added to match the safety rule used by the wiring tools. Algorithm A-SCH-57.
- **Scenarios:** SC-SCH-517.

---
## Toolset: sch_layout

Geometric checks, layout reads, cosmetic clean-up and rendering. No tool in this toolset may change connectivity: every writer here compares the sheet's connectivity (A-SCH-51) before and after its edit and refuses with `plan_blocked` (`reasons: ["connectivity_changed"]`) if anything differs, writing nothing. Cosmetic writers default to writing (`dry_run: false`) because they cannot change the netlist; `suggest_schematic_declutter` defaults to a dry run because it is a proposal tool.

### `check_schematic_overlaps`
- **Toolset:** sch_layout · **Access:** read
- **Annotations:** readOnlyHint true, destructiveHint false, idempotentHint true, openWorldHint false
- **Purpose:** Find symbols whose bodies collide, labels stacked on one another, and wires that run on top of each other.
- **Input:**
  | Field | Type | Req | Default | Notes |
  |---|---|---|---|---|
  | `schematic` | string | yes | | |
  | `tolerance` | number | no | 0.5 | mm, finite, ≥ 0: label anchor distance, wire collinearity distance, origin-fallback distance |
  | `kinds` | array of `component` \| `label` \| `wire` | no | all | |
- **Output:** `revision`, `overlap_count`, `counts`, `bounds_resolved`, `bounds_unresolved[]` (references without embedded geometry), `overlaps[]` by `kind`:
  - `component_overlap`: `a`, `unit_a`, `b`, `unit_b`, `power` (both are power symbols), `overlap_x_mm`, `overlap_y_mm`, `bounds_a`, `bounds_b` (`{x_min, y_min, x_max, y_max}`), `detection` `symbol_geometry`; or `x`, `y`, `distance`, `detection` `origin_fallback`.
  - `label_overlap`: `a`, `b` (`{uuid, type, text, x, y}`), `distance`, `same_net` (bool; false means two different names at one spot, which is also a short).
  - `wire_overlap`: `wire_a`, `wire_b` (UUIDs), `overlap_length`, `from {x,y}`, `to {x,y}`.
- **Side effects:** none.
- **Errors:** `not_found`; `invalid_argument` (negative or non-finite tolerance, parse).
- **KiCad versions:** 9, 10.
- **Aliases:** `find_overlapping_elements`.
- **Notes:** Symbol collision uses a positive-depth envelope test (touching is normal) rather than plain box intersection. Wire and same-name label checks are included, and so are hierarchical labels. Algorithm A-SCH-58.
- **Scenarios:** SC-SCH-518.

### `find_wires_crossing_symbols`
- **Toolset:** sch_layout · **Access:** read
- **Annotations:** readOnlyHint true, destructiveHint false, idempotentHint true, openWorldHint false
- **Purpose:** Find wires drawn across a symbol body, and pins that sit on the interior of a wire without being connected to it.
- **Input:** `schematic` (string, required); `references` (string[], optional: only these symbols are tested).
- **Output:** `revision`, `crossing_count`, `crossings[]` `{wire {uuid, x1, y1, x2, y2}, reference, unit, lib_id}`, `pins_on_wire_interior_count`, `pins_on_wire_interior[]` `{reference, unit, pin, x, y, wire_uuid}`. Power symbols are excluded from the crossing test but included in the pin test; a pin with a junction at its point is not reported (it is connected).
- **Side effects:** none.
- **Errors:** `not_found`; `invalid_argument`.
- **KiCad versions:** 9, 10.
- **Aliases:** none.
- **Scenarios:** SC-SCH-519.

### `check_schematic_legibility`
- **Toolset:** sch_layout · **Access:** read
- **Annotations:** readOnlyHint true, destructiveHint false, idempotentHint true, openWorldHint false
- **Purpose:** Report what makes a sheet hard for a person to read: overlapping text, text on bodies or wires, overlapping bodies, content on the title block or outside the frame, upside-down fields.
- **Input:**
  | Field | Type | Req | Default | Notes |
  |---|---|---|---|---|
  | `schematic` | string | yes | | one sheet; sub-sheets are not followed |
  | `max_problems` | integer | no | 200 | 1..5000; counts are always complete |
  | `kinds` | array | no | all | subset of the kinds below |
- **Output:** `revision`, `page {paper, width, height}` (mm, orientation applied), `total`, `counts` (per kind), `truncated`, `problems[]` `{kind, items[] {type: field|label|text|symbol|wire, reference?, field?, uuid?, text?}, box {x0, y0, x1, y1}}` (box rounded to 0.01 mm). Kinds: `text_over_text`, `text_over_body`, `field_over_own_body`, `body_over_body`, `text_over_wire`, `on_title_block`, `outside_frame`, `upside_down`.
- **Side effects:** none.
- **Errors:** `not_found`; `invalid_argument`.
- **KiCad versions:** 9, 10. Custom (`User`) paper sizes supported.
- **Aliases:** none.
- **Notes:** All visible fields are considered, not only Reference and Value, using the text model of A-SCH-60.
- **Scenarios:** SC-SCH-520.

### `get_schematic_layout`
- **Toolset:** sch_layout · **Access:** read
- **Annotations:** readOnlyHint true, destructiveHint false, idempotentHint true, openWorldHint false
- **Purpose:** Positions and transformed bounds of everything on a sheet, optionally limited to a rectangle, so a caller can plan placement without rendering.
- **Input:**
  | Field | Type | Req | Default | Notes |
  |---|---|---|---|---|
  | `schematic` | string | yes | | |
  | `region` | object `{x1, y1, x2, y2}` | no | whole sheet | mm, corners normalised, bounds inclusive |
  | `include_wires` | bool | no | true | |
  | `include_labels` | bool | no | true | |
  | `include_pins` | bool | no | false | absolute pin connection points per component |
  | `include_sheets` | bool | no | true | hierarchical sheet boxes and their pins |
- **Output:** `revision`, `page {paper, width, height}`, `region` (echo or null), `component_count`, `components[]` `{reference, lib_id, value, unit, x, y, rotation, mirror_x, mirror_y, is_power, bounds {x_min, y_min, x_max, y_max}` (transformed drawing and pins, text excluded; null when unresolved)`, pins[] {pin, name, x, y}?}`, `bounding_box {x_min, y_min, x_max, y_max, width, height}` (of the listed components), `bounds_resolved`, `bounds_unresolved[]`, `wires[] {uuid, x1, y1, x2, y2}`, `labels[] {uuid, net, type, x, y, rotation}`, `label_count`, `junctions[] {uuid, x, y}`, `no_connects[] {uuid, x, y}`, `sheets[] {name, uuid, x, y, width, height, pins[]}`. In a region: a component is included when its bounds intersect the region (origin inside when unresolved); a wire when an end is inside or it crosses the region; labels, junctions and no-connects when their anchor is inside; a sheet when its box intersects.
- **Side effects:** none.
- **Errors:** `not_found`; `invalid_argument` (zero-area region, parse).
- **KiCad versions:** 9, 10.
- **Aliases:** `get_elements_in_region`.
- **Scenarios:** SC-SCH-521.

### `lint_schematic_offgrid`
- **Toolset:** sch_layout · **Access:** read (write-file when `fix` is true)
- **Annotations:** readOnlyHint false, destructiveHint false, idempotentHint true, openWorldHint false
- **Purpose:** Report connection-relevant coordinates that are off the schematic grid; optionally snap the small offsets in place without disturbing the rest of the file.
- **Input:**
  | Field | Type | Req | Default | Notes |
  |---|---|---|---|---|
  | `schematic` | string | yes | | |
  | `grid` | number | no | 1.27 | mm, > 0. A value of 2.54 is accepted with warning `coarse_grid` (half of all valid pin positions sit on odd multiples of 1.27) |
  | `kinds` | array of `wire_endpoint` \| `bus_endpoint` \| `symbol_origin` \| `label` \| `junction` \| `no_connect` \| `bus_entry` \| `sheet` \| `sheet_pin` | no | all | |
  | `fix` | bool | no | false | snap offenders whose offset ≤ `max_auto_offset` |
  | `max_auto_offset` | number | no | 0.5 | mm, must be < `grid`/2 |
  | `expected_revision` | string | no | | only with `fix` |
- **Output:** `revision`, `grid`, `offender_count`, `counts` (per kind), `offenders[]` `{kind, uuid, reference?, x, y, snapped_x, snapped_y, offset_mm, needs_human}`, `fixed` (count), `needs_human` (count), `changed`, `warnings`. `offset_mm` is the larger of the x and y distances to the nearest grid node; offsets ≤ 0.0001 mm are not offenders.
- **Side effects:** with `fix`, rewrites only the coordinate tokens of fixed items (and translates the fields of a snapped symbol by the same delta); one atomic write; nothing written when nothing is fixed.
- **Errors:** `invalid_argument` (grid ≤ 0, `max_auto_offset` ≥ grid/2, unknown kind); `plan_blocked` (`connectivity_changed`: the snapped file would join or split a connection; nothing written); `conflict`; `not_found`.
- **KiCad versions:** 9, 10. Version token unchanged.
- **Aliases:** `lint_offgrid`, `snap_to_grid`.
- **Notes:** Fixes are made in place; the file is never reformatted as a whole. Symbol snapping moves fields with the body, sheets and sheet pins are covered, and a connectivity comparison guards every fix. Algorithm A-SCH-61.
- **Scenarios:** SC-SCH-522, SC-SCH-523.

### `lint_schematic_cosmetic`
- **Toolset:** sch_layout · **Access:** write-file
- **Annotations:** readOnlyHint false, destructiveHint false, idempotentHint true, openWorldHint false
- **Purpose:** Netlist-neutral clean-up: hide uninformative pin names on embedded symbols and turn labels sitting on pins so their text runs away from the body.
- **Input:**
  | Field | Type | Req | Default | Notes |
  |---|---|---|---|---|
  | `schematic` | string | yes | | |
  | `passes` | array of `hide_pin_names` \| `orient_labels` | no | both | run in the order given |
  | `references` | string[] | no | all | limit both passes to these components (their embedded definitions, labels on their pins) |
  | `dry_run` | bool | no | false | report without writing |
  | `expected_revision` | string | no | | |
- **Output:** `dry_run`, `changed`, `counts {hide_pin_names, orient_labels}`, `changes[] {pass, target` (embedded symbol name or label UUID)`, from, to}`, `skipped_labels` (labels not on a pin), `revision`.
- **Side effects:** one atomic write when something changed and not a dry run. Only the edited tokens change.
- **Errors:** `invalid_argument` (unknown pass); `plan_blocked` (`connectivity_changed`); `conflict`; `not_found`.
- **KiCad versions:** 9, 10. The pin-name hide token is written in the syntax of the file's version.
- **Aliases:** none.
- **Notes:** Only names that are empty, `~`, or equal to the pin number are hidden, so IC pin names stay visible. An explicit `hide no` is honoured, and labels are matched structurally, including labels written without an angle. Algorithm A-SCH-65.
- **Scenarios:** SC-SCH-524.

### `suggest_schematic_declutter`
- **Toolset:** sch_layout · **Access:** read (write-file when applied)
- **Annotations:** readOnlyHint false, destructiveHint false, idempotentHint true, openWorldHint false
- **Purpose:** Propose new orientations (0/90/180/270) for local, global and hierarchical labels whose text collides with other labels or symbol bodies; anchors never move.
- **Input:**
  | Field | Type | Req | Default | Notes |
  |---|---|---|---|---|
  | `schematic` | string | yes | | |
  | `margin` | number | no | 0.3 | mm, ≥ 0 |
  | `obstacle_references` | string[] | no | all | which symbol bodies count as obstacles |
  | `dry_run` | bool | no | true | plan/apply |
  | `expected_plan_revision` | string | when applying | | |
- **Output:** `proposals[] {label_uuid, type, name, at [x, y], from_angle, to_angle, from_justify, to_justify}`, `score {overlaps_before, overlaps_after}`, `summary {labels, obstacles, reoriented, margin_mm}`, `plan_revision`, `dry_run`, `applied`, `changed`, `revision`.
- **Side effects:** when applied, rewrites angle and horizontal justification of exactly the proposed labels (by UUID).
- **Errors:** `stale_target`; `plan_blocked` (`connectivity_changed`); `conflict`; `not_found`; `invalid_argument`.
- **KiCad versions:** 9, 10.
- **Aliases:** none.
- **Notes:** Labels are addressed by UUID, so only proposed labels are rewritten, and `applied` is reported only when a write happened. Algorithm A-SCH-64.
- **Scenarios:** SC-SCH-525.

### `autoplace_schematic_fields`
- **Toolset:** sch_layout · **Access:** write-file
- **Annotations:** readOnlyHint false, destructiveHint false, idempotentHint true, openWorldHint false
- **Purpose:** Move symbol fields to tidy positions: either back to the library-defined anchors (`library`) or to collision-free spots outside the body and its pin labels (`auto`).
- **Input:**
  | Field | Type | Req | Default | Notes |
  |---|---|---|---|---|
  | `schematic` | string | yes | | |
  | `mode` | enum `auto` \| `library` | no | `auto` | |
  | `references` | string[] | no | all non-power symbols | components whose fields move; every symbol is always an obstacle |
  | `fields` | string[] | no | `["Reference","Value"]` | other visible fields may be named |
  | `clearance` | number | no | 1.27 | mm, `auto` only |
  | `keep_visibility` | bool | no | true | false makes moved fields visible |
  | `dry_run` | bool | no | false | |
  | `expected_revision` | string | no | | |
- **Output:** `moved[] {reference, unit, field, from {x, y, angle}, to {x, y, angle}}`, `moved_count`, `unchanged[]`, `no_library_anchor[]` (`library` mode: field has no anchor in the embedded definition), `no_property[]`, `not_found[]` (references), `failed[] {reference, reason}` (`auto`: no free side, field left at the first-choice side and listed), `dry_run`, `changed`, `revision`.
- **Side effects:** one atomic write unless a dry run or nothing moved. Every placed unit of a multi-unit part is handled.
- **Errors:** `invalid_argument` (unknown mode, negative clearance); `plan_blocked` (`connectivity_changed`); `conflict`; `not_found` (file).
- **KiCad versions:** 9, 10.
- **Aliases:** `reset_schematic_field_positions`.
- **Notes:** Hidden fields stay hidden, and parts not listed still count as obstacles. Algorithm A-SCH-63.
- **Scenarios:** SC-SCH-526, SC-SCH-527.

### `set_schematic_field_position`
- **Toolset:** sch_layout · **Access:** write-file
- **Annotations:** readOnlyHint false, destructiveHint false, idempotentHint true, openWorldHint false
- **Purpose:** Place one or many symbol fields at absolute sheet positions with a chosen drawn angle, visibility and justification.
- **Input:**
  | Field | Type | Req | Default | Notes |
  |---|---|---|---|---|
  | `schematic` | string | yes | | |
  | `items` | array | yes | | one or more of the item object below (a single object is also accepted) |
  | `items[].reference` | string | yes | | |
  | `items[].unit` | integer | no | | required when several units of the reference are placed on this sheet |
  | `items[].field` | string | yes | | any existing field name (`Reference`, `Value`, `Footprint`, custom) |
  | `items[].x`, `items[].y` | number | yes | | mm, absolute sheet coordinates |
  | `items[].angle` | number | no | keep | drawn angle as seen on the sheet, multiple of 90 |
  | `items[].visible` | bool | no | keep | |
  | `items[].justify` | string | no | keep | drawn justification, `left`/`right`/`center` and `top`/`bottom` tokens |
  | `expected_revision` | string | no | | |
- **Output:** `applied[] {index, reference, unit, field, x, y, stored_angle, drawn_angle, visible, stored_justify, effective_justify {horizontal, vertical}, symbol_rotation, symbol_mirror}` (read back), `outcome` (atomicity `per_item`; `failed_items[] {index, kind, message}`), `changed`, `revision`.
- **Side effects:** one atomic write if at least one item applies.
- **Errors:** whole-call `invalid_argument` (empty `items`, schema errors); per-item `not_found` (reference, field), `ambiguous_target` (unit), `invalid_argument` (angle not a multiple of 90); `conflict`.
- **KiCad versions:** 9, 10.
- **Aliases:** `set_schematic_property_position`, `batch_set_schematic_property_positions`.
- **Notes:** Batch input; any field can be placed; units addressable; `visible` keeps the stored value when omitted. Angle conversion A-SCH-62.
- **Scenarios:** SC-SCH-528.

### `render_schematic`
- **Toolset:** sch_layout · **Access:** read (writes only render outputs)
- **Annotations:** readOnlyHint true, destructiveHint false, idempotentHint true, openWorldHint false
- **Purpose:** A picture of one sheet, whole or cropped to a region, as PNG or SVG, for visual feedback.
- **Input:**
  | Field | Type | Req | Default | Notes |
  |---|---|---|---|---|
  | `schematic` | string | yes | | the sheet to render |
  | `format` | enum `png` \| `svg` | no | `png` | |
  | `width_px` | integer | no | 1600 | 64..4096 (PNG) |
  | `height_px` | integer | no | | optional; the image is fitted inside `width_px × height_px` keeping the aspect ratio |
  | `region` | object `{x1, y1, x2, y2}` | no | | mm, sheet coordinates; corners normalised; must have positive area and overlap the page |
  | `sheet_instance_path` | string | no | | render a sub-sheet in the context of one of its instances (references as in that instance) |
  | `monochrome` | bool | no | false | |
  | `theme` | string | no | KiCad default | colour theme name passed to kicad-cli |
  | `background` | enum `white` \| `transparent` | no | `white` | PNG only |
  | `inline` | bool | no | true | include the image (PNG) or SVG text in the result |
  | `output` | string | no | | also write the result to this file path (inside allowed roots) |
- **Output:** `format`, `width_px`, `height_px` (true pixel size, PNG), `bytes`, `path` (written file, or a file in the server's temp render directory when `inline` is false and no `output`), `page {width, height}` (mm), `region` (echo), `sheet_instance_path`, `renderer` (rasteriser identity and version), `source_revision`, `warnings` (e.g. `crop_by_pixels`). With `inline`: an MCP `image` content item (`image/png`), or for SVG an extra text item with the markup (refused above 2 MiB with `invalid_argument` asking for `output`).
- **Side effects:** runs `kicad-cli sch export svg` into a private temp directory; writes `output` when given. Never writes next to the schematic unless asked.
- **Errors:** `not_found`; `invalid_argument` (sizes, region); `external_tool_failed` (kicad-cli; no SVG produced; page not identifiable); `path_not_allowed` (output).
- **KiCad versions:** 9, 10 kicad-cli; option availability (theme, page selection) is probed at runtime.
- **Aliases:** `get_schematic_view`, `render_schematic_png`, `get_schematic_view_region`.
- **Notes:** Rendering uses a deterministic in-process rasteriser with an Apache-compatible licence. The aspect ratio is kept, sub-sheets are rendered in context, regions have an SVG fallback, and one tool covers whole and cropped views. Algorithm A-SCH-66.
- **Scenarios:** SC-SCH-529, SC-SCH-530.

### `set_visual_baseline`
- **Toolset:** sch_layout · **Access:** write-project-file (`.okm/` only)
- **Annotations:** readOnlyHint false, destructiveHint true (overwrites a previous baseline of the same name), idempotentHint true, openWorldHint false
- **Purpose:** Save the current render of a sheet as a named baseline for later visual regression checks.
- **Input:**
  | Field | Type | Req | Default | Notes |
  |---|---|---|---|---|
  | `schematic` | string | yes | | |
  | `name` | string | no | sheet file stem (plus `-<instance index>` when `sheet_instance_path` given) | `[A-Za-z0-9._-]`, 1..64 chars |
  | `width_px` | integer | no | 1600 | 64..4096 |
  | `sheet_instance_path` | string | no | | |
- **Output:** `name`, `baseline_png`, `baseline_meta` (paths), `width_px`, `height_px`, `png_bytes`, `source_sha256` (of the schematic file), `renderer`, `replaced` (bool).
- **Side effects:** writes `<project dir>/.okm/baselines/<name>.png` and `<name>.json` atomically (project dir = directory of the owning `.kicad_pro`, else the sheet's directory). Metadata: width, height, source hash, renderer identity, sheet path, instance path, creation time.
- **Errors:** `not_found`; `invalid_argument`; `external_tool_failed`; `path_not_allowed`.
- **KiCad versions:** as `render_schematic`.
- **Aliases:** none.
- **Scenarios:** SC-SCH-531.

### `compare_visual_baseline`
- **Toolset:** sch_layout · **Access:** read
- **Annotations:** readOnlyHint true, destructiveHint false, idempotentHint true, openWorldHint false
- **Purpose:** Re-render a sheet at the baseline's width and report how much of the drawing changed.
- **Input:**
  | Field | Type | Req | Default | Notes |
  |---|---|---|---|---|
  | `schematic` | string | yes | | |
  | `name` | string | no | as in `set_visual_baseline` | |
  | `threshold_pct` | number | no | 2.0 | 0..100, share of content pixels |
  | `inline_current` | bool | no | false | add the current render as an image item |
  | `diff_output` | string | no | | write a diff image (changed pixels highlighted) to this path |
- **Output:** no baseline: `{status: "no_baseline", name, detail}` (a success, not an error). Otherwise `status` (`PASS` \| `DRIFT`), `changed_pct_of_content`, `changed_pct_of_page` (3 decimals), `changed_pixels`, `content_pixels`, `total_pixels`, `threshold_pct`, `changed_bbox_px {x0, y0, x1, y1}` or null, `source_changed_since_baseline`, `baseline_renderer`, `current_renderer`, `warnings` (`renderer_changed`).
- **Side effects:** none besides `diff_output`.
- **Errors:** `invalid_argument` (`reason: baseline_metadata_incomplete`, e.g. width missing: re-set the baseline); `external_tool_failed`; `not_found` (schematic).
- **KiCad versions:** a different kicad-cli version can change rendering; it is reported through `renderer` identity (which includes the kicad-cli version).
- **Aliases:** none.
- **Notes:** Diff rule A-SCH-67; the threshold is a parameter.
- **Scenarios:** SC-SCH-531.

---
## Toolset: sch_hierarchy

Sheet files, page setup, hierarchical sheets, sheet pins and KiCad 10 assembly variants. Sheets are addressed in their parent by `sheet_name` (the `Sheetname` property; KiCad requires it to be unique within one parent) or by `sheet_uuid`; giving both requires them to agree. The project name used in symbol instance data is the stem of the owning `.kicad_pro` (A-SCH-54); for a loose sheet it is the sheet's own stem. Tools that change several files (sheet add, duplicate, delete with instance pruning, page renumbering) commit all files together or none, using the multi-file transaction of 02-behaviours. Variants live here because their overrides are stored per hierarchical instance path.

### `create_schematic`
- **Toolset:** sch_hierarchy · **Access:** write-file
- **Annotations:** readOnlyHint false, destructiveHint false, idempotentHint false, openWorldHint false
- **Purpose:** Create a new, empty schematic sheet file.
- **Input:**
  | Field | Type | Req | Default | Notes |
  |---|---|---|---|---|
  | `path` | string | yes | | target `.kicad_sch` (extension added if missing); parent directory must exist |
  | `paper` | enum `A5` `A4` `A3` `A2` `A1` `A0` `A` `B` `C` `D` `E` `USLetter` `USLegal` `USLedger` `User` | no | `A4` | case-insensitive; written in KiCad's spelling |
  | `portrait` | bool | no | false | |
  | `width_mm`, `height_mm` | number | with `User` | | custom size, 10..10000 mm |
  | `title` | string | no | | title-block title |
- **Output:** `created` (absolute path), `uuid` (root UUID), `paper`, `portrait`, `width_mm`, `height_mm` (orientation applied), `format_version` (the `(version …)` written), `revision`.
- **Side effects:** writes a new file with a fresh root UUID, paper token, optional title block, empty `lib_symbols` and `sheet_instances` with page `1`. Never creates a `.kicad_pro` (see `create_project`). Format version: KiCad 10, unless the directory's project root schematic is in KiCad 9 format, in which case the new file uses that root's version and warning `matched_project_format` is returned.
- **Errors:** `conflict` (`reason: target_exists`; never overwrites); `invalid_argument` (unknown paper, missing User size); `not_found` (directory); `path_not_allowed`.
- **KiCad versions:** 10 default; 9 format when matching a 9 project.
- **Aliases:** none.
- **Notes:** An existing file is never overwritten.
- **Scenarios:** SC-SCH-540.

### `set_schematic_page`
- **Toolset:** sch_hierarchy · **Access:** write-file
- **Annotations:** readOnlyHint false, destructiveHint false, idempotentHint true, openWorldHint false
- **Purpose:** Set a sheet's paper size and orientation (KiCad's Page Settings).
- **Input:** `schematic` (req); `paper` (req, enum as in `create_schematic`); `portrait` (bool, default false); `width_mm`, `height_mm` (with `User`); `expected_revision`.
- **Output:** `paper`, `portrait`, `width_mm`, `height_mm`, `changed`, `revision`, `warnings` (`content_outside_frame` with the layout bounding box when existing items extend past the new page).
- **Side effects:** replaces or inserts the root paper token only; line endings and all other bytes kept.
- **Errors:** `invalid_argument` (unknown size; file unchanged); `conflict`; `not_found`.
- **KiCad versions:** 9, 10.
- **Aliases:** `set_schematic_paper`.
- **Notes:** The file's newline style is kept. Custom `User` sizes are supported.
- **Scenarios:** SC-SCH-540.

### `add_hierarchical_sheet`
- **Toolset:** sch_hierarchy · **Access:** write-file (several files)
- **Annotations:** readOnlyHint false, destructiveHint false, idempotentHint false, openWorldHint false
- **Purpose:** Add a hierarchical sheet box to a parent, linking a child file that is created when missing or reused when present.
- **Input:**
  | Field | Type | Req | Default | Notes |
  |---|---|---|---|---|
  | `schematic` | string | yes | | parent sheet |
  | `sheet_file` | string | yes | | child path, relative to the parent's directory or absolute (inside allowed roots) |
  | `child_mode` | enum `auto` \| `create` \| `link` | no | `auto` | `create`: refuse if the file exists; `link`: refuse if it does not |
  | `sheet_name` | string | no | `Sheet`, then `Sheet2`, … (first unused) | must be unique among the parent's sheets |
  | `x`, `y` | number | no | 50.8, 50.8 | mm, top-left corner, snapped to 1.27 grid |
  | `width`, `height` | number | no | 81.28, 50.8 | mm, snapped to 1.27 grid, ≥ 2.54 |
  | `expected_revision` | string | no | | parent revision |
- **Output:** `added` (sheet name), `child_file` (absolute), `sheetfile_property` (as written: relative path with forward slashes), `created_child_file` (bool), `reused_existing_file` (bool), `pages[]` (one per use of the parent), `patched_symbol_instances` (count of instance entries added in the child tree), `reference_changes[] {sheet_file, symbol_uuid, sheet_instance_path, reference}` (new per-instance references), `sheet {name, file, uuid, x, y, width, height, page, pins[]}`, `revisions` (every file written).
- **Side effects:** inserts a sheet block (border, Sheetname/Sheetfile fields, instance page entries) in the parent; creates the child (same format version as the parent) when needed; adds missing instance entries to every placed symbol in the child and its descendants for the new instance paths (A-SCH-68). All files in one transaction.
- **Errors:** `conflict` (duplicate sheet name; `create` and file exists; lock files; revision); `not_found` (`link` and file missing); `plan_blocked` (`reason: hierarchy_cycle`, the child is the parent or an ancestor); `invalid_argument` (sizes, path not a `.kicad_sch`); `path_not_allowed`.
- **KiCad versions:** 9, 10; child format follows parent.
- **Aliases:** `create_hierarchical_subsheet`.
- **Notes:** Default geometry is on the 1.27 mm grid so that sheet pins land on grid. Cycles and duplicate names are refused. Child paths outside the parent's folder are written relative with `..`, never absolute.
- **Scenarios:** SC-SCH-541, SC-SCH-542, SC-SCH-547.

### `edit_hierarchical_sheet`
- **Toolset:** sch_hierarchy · **Access:** write-file
- **Annotations:** readOnlyHint false, destructiveHint false, idempotentHint true, openWorldHint false
- **Purpose:** Rename, resize, move, repoint or set custom properties of a sheet box.
- **Input:**
  | Field | Type | Req | Default | Notes |
  |---|---|---|---|---|
  | `schematic` | string | yes | | parent |
  | `sheet_name` / `sheet_uuid` | string | one | | selector |
  | `new_name` | string | no | | unique among siblings |
  | `new_file` | string | no | | repoint `Sheetfile`; the file must exist (never renames files) |
  | `x`, `y` | number | no | | both or neither |
  | `width`, `height` | number | no | | both or neither |
  | `properties` | object name → string \| null | no | | custom properties; `null` removes; `Sheetname`/`Sheetfile` refused; new ones are hidden at the box origin |
  | `expected_revision` | string | no | | |
  At least one change is required.
- **Output:** `edited` (name), `changed`, `changed_fields[]` (`name`, `file`, `position`, `size`, `properties`), `requested_fields[]`, `pins_moved[] {pin, from, to}`, `sheet {…}` (read back), `revision`, `warnings` (`detached_wire_ends[]` where a moved pin left a parent wire end behind).
- **Side effects:** one write. Moving carries sheet pins; resizing keeps left/top pins in place and moves right/bottom pins with their edge; `new_file` repointing to a file that was used elsewhere adds instance entries as in `add_hierarchical_sheet`.
- **Errors:** `invalid_argument` (nothing to change; half a coordinate pair; size < 2.54); `not_found` (sheet, `new_file`); `conflict` (name taken, revision); `plan_blocked` (resize would put an existing pin past a corner; cycle).
- **KiCad versions:** 9, 10.
- **Aliases:** `edit_sheet`, `set_sheet_property`.
- **Scenarios:** SC-SCH-543.

### `move_hierarchical_sheet`
- **Toolset:** sch_hierarchy · **Access:** write-file
- **Annotations:** readOnlyHint false, destructiveHint false, idempotentHint true, openWorldHint false
- **Purpose:** Move a sheet box (and its pins) to a new top-left position.
- **Input:** `schematic` (req), `sheet_name`/`sheet_uuid` (one req), `x`, `y` (req, mm), `expected_revision`.
- **Output:** `moved` (name), `changed`, `x`, `y`, `pins[] {name, x, y}` (read back), `revision`, `warnings` (`detached_wire_ends[]`).
- **Side effects:** one write; parent wires are not dragged.
- **Errors:** `not_found`; `conflict`; `invalid_argument`.
- **KiCad versions:** 9, 10.
- **Aliases:** `move_sheet`.
- **Scenarios:** SC-SCH-543.

### `delete_hierarchical_sheet`
- **Toolset:** sch_hierarchy · **Access:** write-file (several files)
- **Annotations:** readOnlyHint false, destructiveHint true, idempotentHint false, openWorldHint false
- **Purpose:** Remove a sheet box from its parent. The child file is kept.
- **Input:** `schematic` (req), `sheet_name`/`sheet_uuid`/`sheet_file` (one req; `sheet_file` matches the `Sheetfile` value after path normalisation and must match exactly one box), `prune_instances` (bool, default true), `expected_revision`.
- **Output:** `deleted` (name), `sheet_uuid`, `child_file_preserved` (true), `pruned_instance_entries` (count), `detached_wire_ends[]` (parent wire ends that met the removed pins), `note` (suggests `renumber_sheet_pages`), `revisions`.
- **Side effects:** removes the block (and any legacy page entry for it in the parent's `sheet_instances`); with `prune_instances`, removes from the child tree the symbol instance entries whose paths ran through this box (entries for other uses stay).
- **Errors:** `not_found`; `ambiguous_target` (`sheet_file` matches several boxes); `conflict`.
- **KiCad versions:** 9, 10.
- **Aliases:** `delete_sheet`, `remove_hierarchical_sheet`.
- **Notes:** Stale instance entries are pruned by default (KiCad drops them on its next save anyway), and dangling wires are reported instead of being left silently.
- **Scenarios:** SC-SCH-544.

### `duplicate_hierarchical_sheet`
- **Toolset:** sch_hierarchy · **Access:** write-file (several files)
- **Annotations:** readOnlyHint false, destructiveHint false, idempotentHint false, openWorldHint false
- **Purpose:** Make an independent copy of a sub-circuit: copy the child file under a new name and add a second sheet box pointing at the copy.
- **Input:** `schematic` (req, parent), `source_sheet_name`/`source_sheet_uuid` (one req), `new_sheet_name` (req, unique), `new_file` (req, must not exist), `x`, `y` (optional; default source position + 20.32 mm each), `expected_revision`.
- **Output:** `duplicated_from`, `child_file` (absolute), `patched_symbol_instances`, `reference_changes[]`, `sheet {name, file, uuid, x, y, width, height, page, pins[]}`, `revisions`.
- **Side effects:** writes the copied child with a fresh root UUID and fresh UUIDs for every item, instance paths rewritten for the new box; the copy's symbols receive new references (next free numbers per prefix, project-wide) so the design stays annotated; sheet pins copied onto the new box; next page number assigned. Sub-sheets referenced by the copied child are shared, not copied (warning `nested_sheets_shared`).
- **Errors:** `conflict` (`new_file` exists, name taken); `not_found`; `invalid_argument`.
- **KiCad versions:** 9, 10; copy keeps the source file's format version.
- **Aliases:** `duplicate_sheet`.
- **Open point:** whether the copy's references should be renumbered (here: yes) is listed for the owner.
- **Scenarios:** SC-SCH-545.

### `get_sheet_hierarchy`
- **Toolset:** sch_hierarchy · **Access:** read
- **Annotations:** readOnlyHint true, destructiveHint false, idempotentHint true, openWorldHint false
- **Purpose:** The sheet tree of a design (or the sheet boxes of one file) with geometry, pages, pins and properties.
- **Input:** `schematic` (req; root, or any sheet when `recursive` is false), `recursive` (bool, default true), `sheet_name` (optional filter on the top level), `include_properties` (bool, default true).
- **Output:** `root {file, uuid, page, children[]}`; each child `{name, file, uuid, x, y, width, height, page, sheet_instance_path, pins[] {name, pin_type, side, x, y}, properties {name: value}, status: ok|missing_file|cycle|unparseable, children[]}`. Missing files, cycles and parse failures are reported in-tree, never as call errors. `sheet_count`, `revisions`.
- **Side effects:** none.
- **Errors:** `not_found` (the given file); `not_found` (`sheet_name` filter matches nothing).
- **KiCad versions:** 9, 10.
- **Aliases:** `get_sheet_properties`.
- **Scenarios:** SC-SCH-546.

### `renumber_sheet_pages`
- **Toolset:** sch_hierarchy · **Access:** write-file (several files)
- **Annotations:** readOnlyHint false, destructiveHint false, idempotentHint true, openWorldHint false
- **Purpose:** Give every sheet instance a sequential page number in depth-first order.
- **Input:** `schematic` (req, root), `dry_run` (bool, default false), `expected_revision`.
- **Output:** `pages[] {sheet_name, file, sheet_instance_path, old_page, page}`, `renumbered_count`, `files_written[]`, `changed`, `revisions`.
- **Side effects:** root page 1; others 2, 3, … per A-SCH-70; only files whose page entries change are written, all in one transaction.
- **Errors:** `not_found`; `conflict`; `invalid_argument` (not a root).
- **KiCad versions:** 9, 10.
- **Aliases:** none.
- **Scenarios:** SC-SCH-544.

### `import_sheet_pins`
- **Toolset:** sch_hierarchy · **Access:** write-file
- **Annotations:** readOnlyHint false, destructiveHint false, idempotentHint true, openWorldHint false
- **Purpose:** Create a sheet pin on the parent box for every hierarchical label in the child that has no pin yet.
- **Input:** `schematic` (req, parent), `sheet_name`/`sheet_uuid` (one req), `side` (`right`|`left`|`top`|`bottom`, default `right`), `expected_revision`.
- **Output:** `sheet`, `side` (null if nothing imported), `imported_pins[] {name, pin_type, x, y}`, `skipped_existing[]`, `changed`, `revision`.
- **Side effects:** one write. Pins stack at 2.54 mm after the furthest existing pin on that edge, type copied from the label shape (A-SCH-69).
- **Errors:** `plan_blocked` (`reason: edge_overflow`: the stack would pass the corner; nothing written); `not_found` (sheet, child file); `conflict`.
- **KiCad versions:** 9, 10.
- **Aliases:** none.
- **Scenarios:** SC-SCH-548.

### `add_sheet_pin`
- **Toolset:** sch_hierarchy · **Access:** write-file
- **Annotations:** readOnlyHint false, destructiveHint false, idempotentHint false, openWorldHint false
- **Purpose:** Add one pin to a sheet box (the parent-side partner of a hierarchical label).
- **Input:**
  | Field | Type | Req | Default | Notes |
  |---|---|---|---|---|
  | `schematic` | string | yes | | parent |
  | `sheet_name` / `sheet_uuid` | string | one | | |
  | `pin_name` | string | yes | | unique on this box |
  | `pin_type` | enum `input` `output` `bidirectional` `tri_state` `passive` | yes | | |
  | `x`, `y` | number | yes | | mm, on the box edge |
  | `side` | enum `right` `left` `top` `bottom` | no | inferred | when omitted, the edge the point lies on (corners excluded); a point on no edge is refused |
  | `expected_revision` | string | no | | |
- **Output:** `added_pin`, `pin_type`, `sheet`, `side`, `x`, `y` (read back), `child_label_exists` (bool), `revision`, `warnings` (`no_matching_hierarchical_label`).
- **Side effects:** one write; rotation from side (right 0, top 90, left 180, bottom 270), justification so the name reads into the box.
- **Errors:** `invalid_argument` (point not on the stated or any edge, or past a corner: names the expected coordinate); `conflict` (duplicate pin name, revision); `not_found` (sheet).
- **KiCad versions:** 9, 10.
- **Aliases:** none.
- **Notes:** Edge validation always applies (KiCad would move an off-edge pin on load); duplicate names are refused; all five KiCad pin types are offered.
- **Scenarios:** SC-SCH-549.

### `edit_sheet_pin`
- **Toolset:** sch_hierarchy · **Access:** write-file
- **Annotations:** readOnlyHint false, destructiveHint false, idempotentHint true, openWorldHint false
- **Purpose:** Rename a sheet pin, change its type, slide it along its edge or move it to another edge.
- **Input:** `schematic`, `sheet_name`/`sheet_uuid`, `pin_name` (req); at least one of `new_name`, `pin_type`, `side`, `x`+`y`; `expected_revision`.
- **Output:** `edited_pin`, `changed`, `changed_fields[]`, `requested_fields[]`, `pin {name, pin_type, side, x, y}` (read back), `sheet`, `revision`, `warnings` (`detached_wire_ends`).
- **Side effects:** one write; a request that restates current values writes nothing (`changed:false`).
- **Errors:** `invalid_argument` (nothing requested; combined side+position inconsistent); `not_found`; `conflict` (new name taken).
- **KiCad versions:** 9, 10.
- **Aliases:** none.
- **Scenarios:** SC-SCH-549.

### `delete_sheet_pin`
- **Toolset:** sch_hierarchy · **Access:** write-file
- **Annotations:** readOnlyHint false, destructiveHint true, idempotentHint false, openWorldHint false
- **Purpose:** Remove one pin from a sheet box.
- **Input:** `schematic`, `sheet_name`/`sheet_uuid`, `pin_name` (req); `expected_revision`.
- **Output:** `deleted_pin`, `sheet`, `revision`, `warnings` (`detached_wire_ends[]`).
- **Side effects:** one write; the child's hierarchical label is untouched.
- **Errors:** `not_found`; `conflict`.
- **KiCad versions:** 9, 10.
- **Aliases:** none.
- **Scenarios:** SC-SCH-549.

### `validate_sheet_pins`
- **Toolset:** sch_hierarchy · **Access:** read
- **Annotations:** readOnlyHint true, destructiveHint false, idempotentHint true, openWorldHint false
- **Purpose:** Check every sheet box in the design against its child: labels without pins, pins without labels, type mismatches, and pins off their edge.
- **Input:** `schematic` (req, root; a non-root sheet checks only its own boxes).
- **Output:** `issue_count`, `issues[]` per box: `{sheet, sheet_uuid, file, labels_without_pins[], pins_without_labels[], type_mismatches[] {name, pin_type, label_shape}, geometry[] {pin, x, y, expected_side, problem: off_edge|past_corner, suggested {x, y}}}`, `sheets_checked`, `revisions`.
- **Side effects:** none.
- **Errors:** `not_found`.
- **KiCad versions:** 9, 10.
- **Aliases:** none.
- **Scenarios:** SC-SCH-550.

### `list_variants`
- **Toolset:** sch_hierarchy · **Access:** read
- **Annotations:** readOnlyHint true, destructiveHint false, idempotentHint true, openWorldHint false
- **Purpose:** List a project's registered assembly variants and, for one variant, the resolved state of every component.
- **Input:** `project` (req; `.kicad_pro` or its directory), `variant` (optional; resolve components for this variant), `references` (optional filter when resolving).
- **Output:** `variants[] {name, description, extra}` (`extra` = any other stored keys); with `variant`: `components[] {reference, sheet_instance_path, sheet_file, unit, value, footprint, fields {}, dnp, in_bom, on_board, exclude_from_sim, in_pos_files, overridden[]` (names of values and flags the variant changes)`}`; `fingerprint {files: {path: sha256}}`; `diagnostics[] {code, message, reference?, sheet_file?}` with codes `unregistered_variant_in_schematic`, `orphaned_override` (override on an instance path the hierarchy no longer reaches), `inconsistent_units` (units of one part disagree), `unverified` (a sheet could not be read).
- **Side effects:** none.
- **Errors:** `not_found` (project; `variant` not registered); `invalid_argument` (project JSON malformed: `schematic` or `variants` of the wrong shape; a UTF-8 BOM is accepted); `unsupported_capability` (resolving components on KiCad 9-format sheets; `required_version: 10`).
- **KiCad versions:** 10 only for overrides; listing the registry works on any project (empty for 9).
- **Aliases:** none.
- **Scenarios:** SC-SCH-551, SC-SCH-555.

### `create_variant`
- **Toolset:** sch_hierarchy · **Access:** write-project-file
- **Annotations:** readOnlyHint false, destructiveHint false, idempotentHint false, openWorldHint false
- **Purpose:** Register a new assembly variant name in the project.
- **Input:** `project` (req), `name` (req), `description` (optional), `expected_revision` (of the `.kicad_pro`; with `live_board`, the live revision of the board in KiCad), `target` (`project` \| `live_board`, default `project`), `board` (with `live_board`; default the project's board).
- **Output:** `variant {name, description}`, `variant_count`, `revision` (with `live_board`: the variants and live revision of the board in KiCad).
- **Side effects:** `project`: appends `{name, description?}` to `schematic.variants` in the `.kicad_pro`, creating the keys if absent; key order, 2-space indentation and trailing newline kept; and adds `(variant (name …) (description …))` to the board's own `(variants …)` list (created after `(setup …)` when absent) when the project has a KiCad 10 board that does not list the name in any case; one transaction. `live_board`: only the board open in KiCad's PCB editor changes, with `AddVariant`, read back with `GetVariants`; no file is written, the warning `variant_changed_on_board_only` says so (the PCB editor makes no undo step for it).
- **Errors:** `invalid_argument` (empty; leading/trailing whitespace; non-printable; starts with `-`; equals the reserved default name `< Default >` case-insensitively; `live_board`: the board already has the name in any case, `reason: name_in_use`); `conflict` (name exists case-insensitively; KiCad lock file beside the project, root schematic or board; revision); `not_permitted` (`file_open_in_kicad`: KiCad holds the project; the hint names `target: "live_board"`); `kicad_unavailable`, `wrong_document` (`live_board`); `unsupported_capability` (`capability: ipc_board_variants` when the live KiCad has no variant commands, as 10.0.6).
- **KiCad versions:** 10 feature; on a project whose root schematic is KiCad 9 format, refused with `unsupported_capability` (`required_version: 10`). `live_board` needs KiCad 10.0.9's variant commands.
- **Notes:** KiCad 10's PCB editor lists the variants of the board's own `(variants …)` list, not those of the project file, and rewrites the `.kicad_pro` from its loaded copy whenever it saves, so the project's list cannot change while KiCad has the project open.
- **Aliases:** none.
- **Scenarios:** SC-SCH-551.

### `get_component_variant`
- **Toolset:** sch_hierarchy · **Access:** read
- **Annotations:** readOnlyHint true, destructiveHint false, idempotentHint true, openWorldHint false
- **Purpose:** A component's overrides for one variant, per placed unit and instance.
- **Input:** `project` (req), `schematic` (req; root or a sheet reachable from it), `reference` (req), `variant` (req; registered, not the default).
- **Output:** `reference`, `variant`, `units[] {unit, sheet_instance_path, dnp, in_bom, on_board, exclude_from_sim, in_pos_files` (each bool, or null = inherits base)`, fields {name: value}}` sorted by unit then path, `revision`.
- **Side effects:** none.
- **Errors:** `not_found` (variant not registered; no instance of the reference on this sheet for this project; sheet not in the project); `invalid_argument` (unknown input keys; malformed variant clause: unknown children, non yes/no flags, duplicate fields); `ambiguous_target` (a unit appears twice for one path); `unsupported_capability` (file version older than KiCad 10).
- **KiCad versions:** 10 only; any format version at or above the first KiCad 10 schematic version is accepted, newer (11) versions best effort.
- **Aliases:** none.
- **Notes:** Any version at or after the first KiCad 10 date is accepted, not a fixed list of dates.
- **Scenarios:** SC-SCH-552, SC-SCH-554.

### `set_component_variant`
- **Toolset:** sch_hierarchy · **Access:** write-file
- **Annotations:** readOnlyHint false, destructiveHint false, idempotentHint true, openWorldHint false
- **Purpose:** Set or clear a component's DNP, inclusion flags and field overrides for a variant, on every matching unit and instance.
- **Input:**
  | Field | Type | Req | Default | Notes |
  |---|---|---|---|---|
  | `project`, `schematic`, `reference`, `variant` | string | yes | | as in `get_component_variant` |
  | `sheet_instance_path` | string | no | all reachable instances | limit to one instance |
  | `dnp` | bool | no | | |
  | `in_bom`, `on_board`, `exclude_from_sim`, `in_pos_files` | bool \| null | no | | `null` removes the override |
  | `fields` | object name → string \| null | no | | existing properties only; `Reference` never; `null` or a value equal to the base removes the override; no control characters except tab, CR, LF |
  | `reset` | bool | no | false | remove the whole variant clause; not combinable with other changes |
  | `expected_revision` | string | no | | |
  At least one change is required.
- **Output:** the `get_component_variant` result after the edit, plus `changed` and `revision`.
- **Side effects:** minimal in-place edit of the variant clauses only; a flag equal to the base value is not stored; a clause left empty is removed; re-parsed before an atomic write; refused if the file changed since it was read. A no-op leaves the file byte-identical.
- **Errors:** `invalid_argument` (nothing to change; `reset` combined; unknown keys; `Reference`; bad characters); `not_found` (field, variant, instance); `conflict` (file changed during edit, lock file, revision, schematic open in KiCad); `unsupported_capability` (pre-10 file).
- **KiCad versions:** 10 only.
- **Aliases:** none.
- **Notes:** The inclusion flags the KiCad 10 variant clause can hold are exposed as well as DNP, for reading and writing. Algorithm A-SCH-71.
- **Scenarios:** SC-SCH-552, SC-SCH-553, SC-SCH-554.


---

## Inventory-derived additions

These tools and parameters close the gaps found when every feature of the KiCad feature inventory (`docs/kicad-feature-inventory.md`) was mapped to this catalogue. Their scenarios (`SC-INV-SCH-*`) are verified against this spec and kicad-cli oracles. Algorithms are `A-INV-SCH-*` in 03-algorithms.

| Toolset | New tools |
|---|---|
| `sch_edit` (existing) | 13: `set_schematic_text_item`, `set_schematic_shape`, `set_schematic_image`, `set_schematic_table`, `restyle_schematic_items`, `repeat_schematic_item`, `swap_schematic_items`, `align_schematic_items`, `set_schematic_group`, `search_schematic`, `replace_schematic_text`, `copy_schematic_items`, `assign_footprints` |
| `sch_hierarchy` (existing) | 2: `set_top_level_sheets`, `edit_variant` |
| `design_blocks` (new) | 4: `list_design_blocks`, `save_design_block`, `place_design_block`, `update_design_block` |
| `simulation` (new) | 2: `set_simulation_model`, `run_simulation` |
| `drawing_sheets` (new) | 2: `get_drawing_sheet`, `set_drawing_sheet` |

23 new tools in this file. Parameter extensions to existing schematic tools are listed at the end of this section.

**Conventions for this section (in addition to C.1–C.15).**
- **Files open in KiCad (owner ruling, 2026-12-16).** While KiCad holds a file this section writes (its lock file is present, or IPC reports the document open), the tool writes nothing and fails with `not_permitted` (`reason: file_open_in_kicad`, `path`, hint "Close <file> in KiCad and retry"; for a schematic file, the hint of C.2: close the schematic editor, the PCB editor can stay open). KiCad 9 and 10 have no schematic IPC write path, so there is no live alternative for schematic files. There is no override. Wherever an entry below says "C.14 errors", read the lock-file and open-in-KiCad `conflict` reasons of C.14 as this `not_permitted` refusal.
- **KiCad 10-only file features.** On a file whose format version is KiCad 9, a request that needs a KiCad 10 token fails with `unsupported_capability` (`capability: fmt_…`, `required_version: "10"`, `detected: "<file version>"`) before anything is planned; the file stays byte-identical. Reads of such features on a 9 file return empty lists, not errors.
- **KiCad 11.** Unknown tokens are kept in place (C.1). No tool here requires an 11-only path.
- **Token names.** KiCad's published file-format pages lag the software for groups, tables, rule areas, variants and design blocks. The token spellings these tools write come from the version adapter table and are pinned by round-trip tests (kicad-cli load + re-save on 9 and 10), not from this text.

---

### `set_schematic_text_item`
- **Toolset:** `sch_edit` · **Mode class:** write · **Access:** write-file
- **Annotations:** readOnlyHint false, destructiveHint false (true when `delete`), idempotentHint true, openWorldHint false
- **Purpose:** Create, edit or delete one free text item or text box on a sheet. Text boxes wrap their text inside a frame with optional border and fill. Closes the "no edit tool for free text or text boxes" gap (OQ-11).
- **Input:**

  | Field | Type | Req | Default | Notes |
  |---|---|---|---|---|
  | `schematic` | string | yes | | |
  | `uuid` | string | no | | existing text or text box; absent = create |
  | `kind` | enum `text` \| `textbox` | cond. | `text` | required on create; on edit must match the item (`invalid_argument`, `reason: kind_mismatch`) |
  | `text` | string | cond. | | required on create; may contain markup (`^{}`, `_{}`, `~{}`) and text variables, stored verbatim |
  | `x`, `y` | number | cond. | | `text` anchor, mm; required on create of `text` |
  | `start`, `end` | `{x, y}` | cond. | | `textbox` corners, mm; required on create of `textbox`; normalised so start is top-left |
  | `rotation` | number | no | 0 | 0/90/180/270 (C.4) |
  | `size` | number > 0 | no | 1.27 | glyph height and width, mm |
  | `thickness` | number ≥ 0 | no | auto | stroke, mm; 0 = KiCad default for the size |
  | `font` | string | no | KiCad stroke font | TrueType family name; not checked against installed fonts (warning `font_not_found` when OKM can see the system has none of that name) |
  | `bold`, `italic` | bool | no | false | |
  | `color` | `{r, g, b, a}` \| null | no | null | 0–255, `a` 0–1; null = theme colour |
  | `justify` | enum `left` \| `center` \| `right` | no | `left` | horizontal; vertical always `bottom` for text, `top` for text boxes |
  | `href` | string \| null | no | | hyperlink: `http(s)://`, `file://`, or `#<page number>` for an internal page link |
  | `border` | `{width, style, color}` \| null | no | default border | `textbox` only; `style` `solid`\|`dash`\|`dot`\|`dash_dot`\|`dash_dot_dot`; null = no border |
  | `fill` | `{color}` \| null | no | null | `textbox` only |
  | `margins` | `{left, top, right, bottom}` | no | KiCad default | `textbox` only, mm |
  | `delete` | bool | no | false | delete the item given by `uuid`; no other field allowed |
  | `expected_revision` | string | no | | |

- **Output:** `uuid`, `kind`, `text`, `x`, `y` or `start`/`end`, `rotation`, `size`, `thickness`, `font`, `bold`, `italic`, `color`, `justify`, `href`, `border`, `fill`, `margins` (all read back), `deleted` (bool), plus C.13 fields.
- **Side effects:** One write. Text items have no electrical meaning; this tool never touches connectivity. A text containing `${ERC_ERROR …}` or `${ERC_WARNING …}` is written verbatim and surfaces in `run_erc` (KiCad's custom ERC markers). Algorithm A-INV-SCH-01.
- **Errors:** C.14; `not_found` (`uuid`); `invalid_argument` (missing create fields, `kind_mismatch`, rotation not a right angle, empty text, `href` scheme not allowed, textbox-only field on `text`, `delete` combined with changes).
- **KiCad versions:** 9 and 10 (text boxes and hyperlinks exist in both; file route). TrueType font names are written in both. 11: unknown text attributes kept.
- **Aliases:** none
- **Covers:** F-SCH-GFX-001, F-SCH-GFX-002
- **Scenarios:** SC-INV-SCH-001, SC-INV-SCH-002

### `set_schematic_shape`
- **Toolset:** `sch_edit` · **Mode class:** write · **Access:** write-file
- **Annotations:** readOnlyHint false, destructiveHint false (true when `delete`), idempotentHint true, openWorldHint false
- **Purpose:** Create, edit or delete one graphic shape on a sheet: polyline (open line or closed polygon), circle, arc, Bézier curve, or a schematic rule area. Rectangles stay on `set_schematic_rectangle`.
- **Input:**

  | Field | Type | Req | Default | Notes |
  |---|---|---|---|---|
  | `schematic` | string | yes | | |
  | `uuid` | string | no | | absent = create |
  | `kind` | enum `polyline` \| `circle` \| `arc` \| `bezier` \| `rule_area` | cond. | | required on create; on edit must match |
  | `points` | `{x, y}`[] | cond. | | `polyline`: ≥ 2 points; `rule_area`: ≥ 3 points (closed implicitly); mm |
  | `closed` | bool | no | false | `polyline` only: repeat the first point at the end |
  | `center`, `radius` | `{x, y}`, number > 0 | cond. | | `circle` |
  | `start`, `mid`, `end` | `{x, y}` | cond. | | `arc` (three points on the arc, not collinear) |
  | `control_points` | `{x, y}`[4] | cond. | | `bezier`: start, control 1, control 2, end |
  | `stroke` | `{width, style, color}` | no | width 0 (default), `solid`, theme colour | width mm |
  | `fill` | enum `none` \| `outline` \| `background` \| `color` | no | `none` | `color` needs `fill_color` |
  | `fill_color` | `{r, g, b, a}` | cond. | | |
  | `rule_area` | object | no | all false | `rule_area` only: `{exclude_from_sim, in_bom, on_board, dnp}` flags applied to symbols inside the area |
  | `delete` | bool | no | false | |
  | `expected_revision` | string | no | | |

- **Output:** `uuid`, `kind`, geometry read back, `stroke`, `fill`, `rule_area` (flags plus `directives`: names of directive labels whose anchor lies on the area border, and `contained_references`: symbols whose origin is inside), plus C.13 fields.
- **Side effects:** One write. Shapes have no electrical meaning. A rule area changes no file other than the sheet; the effect on netlists and BOM (net classes and component classes from attached directive labels, attribute flags) is applied by KiCad and is what the scenario oracles check. Algorithm A-INV-SCH-02.
- **Errors:** C.14; `not_found` (`uuid`); `invalid_argument` (point counts, collinear arc points, zero radius, `fill_color` missing, `rule_area` flags on another kind, `kind_mismatch`).
- **KiCad versions:** Polylines, circles, arcs, Béziers: 9 and 10 (file). Schematic rule areas: KiCad 9 and 10 per the inventory (F-SCH-NC-006); the token is taken from the version table and round-trip tested on both. A Bézier on a format version that does not hold one → `unsupported_capability` (`capability: fmt_sch_bezier`). 11: rule areas gain an IPC type (unconfirmed); not used.
- **Aliases:** none
- **Covers:** F-SCH-GFX-004, F-SCH-NC-005, F-SCH-NC-006
- **Scenarios:** SC-INV-SCH-003, SC-INV-SCH-004

### `set_schematic_image`
- **Toolset:** `sch_edit` · **Mode class:** write · **Access:** write-file
- **Annotations:** readOnlyHint false, destructiveHint false (true when `delete`), idempotentHint true, openWorldHint false
- **Purpose:** Place, move, scale or delete a bitmap image on a sheet. The image is embedded in the schematic file, as KiCad does.
- **Input:**

  | Field | Type | Req | Default | Notes |
  |---|---|---|---|---|
  | `schematic` | string | yes | | |
  | `uuid` | string | no | | absent = create |
  | `image` | string | cond. | | path to PNG, JPEG, BMP, GIF or TIFF (allowed roots apply); required on create; re-encoded as PNG |
  | `x`, `y` | number | cond. | | image centre, mm; required on create |
  | `scale` | number > 0 | no | 1.0 | KiCad image scale factor |
  | `width` | number > 0 | no | | alternative to `scale`: target width in mm at the image's own DPI (300 DPI assumed when the file has none, warning `dpi_assumed`) |
  | `greyscale` | bool | no | false | convert pixels to greyscale before embedding (OKM-side conversion; KiCad has no stored greyscale flag) |
  | `delete` | bool | no | false | |
  | `expected_revision` | string | no | | |

- **Output:** `uuid`, `x`, `y`, `scale`, `size_mm {width, height}`, `pixels {width, height}`, `bytes_embedded`, `deleted`, plus C.13 fields.
- **Side effects:** One write. Image data is stored base64-encoded inside the image item (A-INV-SCH-02). Images larger than 20 MiB after PNG encoding are refused. Pillow (HPND licence) decodes inputs.
- **Errors:** C.14; `not_found` (`image` file, `uuid`); `invalid_argument` (`reason: image_decode_failed`, `image_too_large`, `scale` with `width`).
- **KiCad versions:** 9 and 10 (file route). 11: no change expected.
- **Aliases:** none
- **Covers:** F-SCH-GFX-006
- **Scenarios:** SC-INV-SCH-005

### `set_schematic_table`
- **Toolset:** `sch_edit` · **Mode class:** write · **Access:** write-file
- **Annotations:** readOnlyHint false, destructiveHint false (true when `delete`), idempotentHint true, openWorldHint false
- **Purpose:** Create, edit, delete or export a table on a sheet: cells with text, column widths, row heights, merged cells, borders and an optional header row.
- **Input:**

  | Field | Type | Req | Default | Notes |
  |---|---|---|---|---|
  | `schematic` | string | yes | | |
  | `action` | enum `create` \| `edit` \| `delete` \| `export_csv` | yes | | |
  | `uuid` | string | cond. | | required unless `create` |
  | `origin` | `{x, y}` | cond. | | top-left, mm; required on `create` |
  | `column_widths` | number[] | cond. | | mm; length = column count; required on `create` |
  | `row_heights` | number[] | no | 5.08 each | mm; length = row count (from `cells`) |
  | `cells` | string[][] | cond. | | row-major text; all rows equal length; required on `create`; on `edit` replaces the whole grid unless `cell_updates` is used |
  | `cell_updates` | `[{row, col, text}]` | no | | `edit` only; 0-based |
  | `merge` | `[{row, col, rows, cols}]` | no | | merged ranges; must not overlap; text of covered cells is dropped (warning `merged_text_dropped`) |
  | `header` | bool | no | false | first row drawn as header |
  | `border` | `{external, header, width, color}` | no | KiCad default | |
  | `separators` | `{rows, cols, width, color}` | no | KiCad default | |
  | `text` | `{size, font, bold, italic, justify}` | no | 1.27 mm, stroke font | applied to all cells |
  | `output` | string | cond. | | `export_csv`: CSV file path (UTF-8, RFC 4180 quoting) |
  | `expected_revision` | string | no | | |

- **Output:** `uuid`, `rows`, `cols`, `bbox`, `merged`, `output` (export), plus C.13 fields (not for `export_csv`, which writes no design file).
- **Side effects:** `create`/`edit`/`delete`: one schematic write. `export_csv`: writes only `output`. Algorithm A-INV-SCH-04.
- **Errors:** C.14; `not_found` (`uuid`); `invalid_argument` (ragged `cells`, width count mismatch, overlapping merges, merge out of range, `output` missing).
- **KiCad versions:** Tables exist in the 9 and 10 schematic formats (file route). On a format version without tables → `unsupported_capability` (`capability: fmt_sch_table`). 11: unchanged.
- **Aliases:** none
- **Covers:** F-SCH-GFX-003
- **Scenarios:** SC-INV-SCH-006

### `restyle_schematic_items`
- **Toolset:** `sch_edit` · **Mode class:** write · **Access:** write-file
- **Annotations:** readOnlyHint false, destructiveHint false, idempotentHint true, openWorldHint false
- **Purpose:** Change line style and text style of many items at once (KiCad's "Edit Text & Graphic Properties"): wire, bus and shape strokes, text and field fonts and sizes, junction diameters.
- **Input:**

  | Field | Type | Req | Default | Notes |
  |---|---|---|---|---|
  | `schematic` | string | yes | | |
  | `uuids` | string[] | one of | | explicit items |
  | `kinds` | enum[] of `wire`, `bus`, `bus_entry`, `shape`, `rectangle`, `text`, `textbox`, `label`, `global_label`, `hierarchical_label`, `directive_label`, `field`, `junction`, `sheet` | one of | | selects every item of these kinds, optionally limited by `region` |
  | `region` | `{x1, y1, x2, y2}` | no | whole sheet | items whose bounding box lies fully inside |
  | `references`, `fields` | string[], string[] | no | | with kind `field`: limit to these symbols and field names |
  | `stroke` | `{width, style, color}` | no | | any member may be omitted to keep it; `color: null` resets to theme |
  | `text` | `{size, thickness, bold, italic, font, color}` | no | | as above |
  | `junction_diameter` | number ≥ 0 | no | | 0 = project default |
  | `dry_run` | bool | no | false | report what would change |
  | `expected_revision` | string | no | | |
  At least one of `stroke`, `text`, `junction_diameter`.
- **Output:** `changed_items` (`[{uuid, kind, properties: [..]}]`), `skipped` (`[{uuid, kind, reason: not_applicable}]`, e.g. `text` on a wire), `count`, plus C.13 fields.
- **Side effects:** One write, atomic. Geometry and connectivity are never changed. Algorithm A-INV-SCH-12.
- **Errors:** C.14; `not_found` (uuid, reference); `invalid_argument` (no selector, no style, unknown kind).
- **KiCad versions:** 9 and 10 (file route).
- **Aliases:** none
- **Covers:** F-SCH-WIRE-002, F-SCH-FLD-007
- **Scenarios:** SC-INV-SCH-007

### `repeat_schematic_item`
- **Toolset:** `sch_edit` · **Mode class:** write · **Access:** write-file
- **Annotations:** readOnlyHint false, destructiveHint false, idempotentHint false, openWorldHint false
- **Purpose:** KiCad's "Repeat Last Item" and increment hotkeys: copy one item several times at a fixed pitch, incrementing the trailing number of labels and text, or increment an item's own text in place.
- **Input:**

  | Field | Type | Req | Default | Notes |
  |---|---|---|---|---|
  | `schematic` | string | yes | | |
  | `uuid` | string | cond. | | source item: label of any kind, text, wire, no-connect, junction, sheet pin, or a symbol unit (give `reference` instead for symbols) |
  | `reference` | string | cond. | | symbol source; copies get unannotated references (`R?`) |
  | `count` | integer 1..256 | cond. | 1 | number of copies; required unless `in_place` |
  | `dx`, `dy` | number | no | 0, 2.54 | pitch per copy, mm (KiCad's default repeat step is one grid of 2.54 mm down) |
  | `increment` | integer | no | 1 | added to the trailing integer of label/text/pin-number text per copy; 0 = no increment; negative allowed |
  | `in_place` | bool | no | false | change the item's own text by `increment` instead of copying (KiCad "increment label") |
  | `allow_net_merge` | bool | no | false | as C.11 |
  | `expected_revision` | string | no | | |

- **Output:** `created` (`[{uuid, kind, text?, x, y}]`), `updated` (in place), `junctions_added`, `wires_split`, plus C.13 fields.
- **Side effects:** One write, atomic. Copies are snapped per C.4 for their kind. Net-safety check (C.11) runs on the whole batch: a copy that lands on another net's geometry and would merge names fails the call. Text without a trailing integer with `increment ≠ 0` is copied unchanged and warned (`no_number_to_increment`). Algorithm A-INV-SCH-09.
- **Errors:** C.14; `not_found`; `invalid_argument` (both `uuid` and `reference`, `count` with `in_place`); `plan_blocked` (`net_merge`).
- **KiCad versions:** 9 and 10 (file route).
- **Aliases:** none
- **Covers:** F-SCH-SYM-017, F-SCH-FLD-008
- **Scenarios:** SC-INV-SCH-008

### `swap_schematic_items`
- **Toolset:** `sch_edit` · **Mode class:** write · **Access:** write-file
- **Annotations:** readOnlyHint false, destructiveHint false, idempotentHint false, openWorldHint false
- **Purpose:** Swap two items: their positions (Alt+S), the labels attached to two pins or two units, or two pins or two units of one part (pin swap and gate swap). Pin and gate swaps change the netlist on purpose and say exactly how.
- **Input:**

  | Field | Type | Req | Default | Notes |
  |---|---|---|---|---|
  | `schematic` | string | yes | | |
  | `kind` | enum `positions` \| `pin_labels` \| `unit_labels` \| `pins` \| `units` | yes | | |
  | `a`, `b` | object | yes | | `positions`: `{uuid}` or `{reference, unit?}`; `pin_labels`/`pins`: `{reference, pin}` (same reference for `pins`); `unit_labels`/`units`: `{reference, unit}` (same reference) |
  | `allow_unconstrained` | bool | no | false | `pins`/`units`: allow swapping pins that are not declared swappable (different electrical type, or units not interchangeable); also needs the project setting "allow unconstrained pin swaps" (`set_kicad_project_settings` section `pin_swap`) |
  | `dry_run` | bool | no | false | |
  | `expected_revision` | string | no | | |

- **Output:** `swapped` (what moved where), `net_changes` (`[{reference, pin, net_before, net_after}]`; empty for `positions` of unconnected items), plus C.13 fields.
- **Side effects:**
  - `positions`: exchanges anchor positions (symbols keep rotation; wiring is dragged per C.12). Net-safety refusals of C.11 apply; there is no override.
  - `pin_labels`: the label or power symbol attached to pin a moves to pin b and vice versa (their stubs are re-drawn by A-SCH-11 rules).
  - `unit_labels`: every label attached to unit a's pins moves to the pin with the same pin position index on unit b, and back.
  - `pins`: the library pin definitions are not changed; the *connections* at the two pins are exchanged on the sheet (wires/labels re-attached), which is how KiCad 10 records a pin swap for back-annotation.
  - `units`: the two placed units exchange unit numbers (and therefore pin sets) while keeping their positions.
  - `net_changes` lists every pin whose net changed. Algorithm A-INV-SCH-08.
- **Errors:** C.14; `not_found`; `invalid_argument` (mismatched references, same item twice); `plan_blocked` (`net_merge` for `positions`; `code: swap_not_allowed` when pins/units are not swappable and `allow_unconstrained` is false or the project setting is off).
- **KiCad versions:** `positions`, `pin_labels`, `unit_labels`: 9 and 10. `pins`/`units` with `allow_unconstrained`: the project setting is KiCad 10 (`capability: fmt_pin_swap_setting`); on a KiCad 9 project, unconstrained swaps fail with `unsupported_capability` (`required_version: "10"`) and constrained swaps (interchangeable units, same-type pins) still work.
- **Aliases:** none
- **Covers:** F-SCH-GRP-003, F-SCH-GRP-004, F-SCH-LBL-009
- **Scenarios:** SC-INV-SCH-009, SC-INV-SCH-010

### `align_schematic_items`
- **Toolset:** `sch_edit` · **Mode class:** write · **Access:** write-file
- **Annotations:** readOnlyHint false, destructiveHint false, idempotentHint true, openWorldHint false
- **Purpose:** Align a set of items to a common edge or centre line, and optionally distribute them evenly, carrying attached wiring.
- **Input:**

  | Field | Type | Req | Default | Notes |
  |---|---|---|---|---|
  | `schematic` | string | yes | | |
  | `references` | string[] | one of | | symbols (all placed units, or `reference:unit` strings) |
  | `uuids` | string[] | one of | | other movable items (labels, text, sheets, images, shapes) |
  | `mode` | enum `left` \| `center_x` \| `right` \| `top` \| `center_y` \| `bottom` \| `none` | yes | | alignment uses each item's bounding box (symbols: body envelope, A-SCH-58) |
  | `distribute` | enum `none` \| `centers` \| `gaps` | no | `none` | along the axis not aligned; first and last items stay |
  | `anchor` | enum `first` \| `extreme` | no | `extreme` | align to the extreme edge of the set, or to the first listed item |
  | `snap` | bool | no | true | snap resulting symbol origins to the 1.27 mm grid |
  | `wire_mode` | enum `drag` \| `detach` | no | `drag` | C.12 |
  | `dry_run` | bool | no | false | |
  | `expected_revision` | string | no | | |

- **Output:** `moves` (`[{id, from {x, y}, to {x, y}}]`), `detached`, `junctions_added`, `junctions_removed`, plus C.13 fields.
- **Side effects:** One write, atomic. Net-safety refusals (C.11) apply without override. Algorithm A-INV-SCH-07.
- **Errors:** C.14; `not_found`; `invalid_argument` (fewer than 2 items; `none` with `distribute: none`); `plan_blocked` (`net_merge`).
- **KiCad versions:** 9 and 10 (file route; KiCad's align commands are new in 10 but produce ordinary moves, so 9 files are fine).
- **Aliases:** none
- **Covers:** F-SCH-GRP-002
- **Scenarios:** SC-INV-SCH-011

### `set_schematic_group`
- **Toolset:** `sch_edit` · **Mode class:** write · **Access:** write-file
- **Annotations:** readOnlyHint false, destructiveHint false, idempotentHint true, openWorldHint false
- **Purpose:** Manage KiCad 10 schematic groups: create a group from items, ungroup, add or remove members, rename, lock or unlock, and link a group to a design block. Closes the OQ-11 "schematic groups as native objects" gap.
- **Input:**

  | Field | Type | Req | Default | Notes |
  |---|---|---|---|---|
  | `schematic` | string | yes | | |
  | `action` | enum `create` \| `ungroup` \| `add` \| `remove` \| `rename` \| `lock` \| `unlock` \| `list` | yes | | `list` returns groups and writes nothing |
  | `group` | string | cond. | | group UUID or name (names must be unique for name lookup; else `ambiguous_target`) |
  | `name` | string | no | | `create`/`rename` |
  | `members` | `{uuids?, references?}` | cond. | | `create`/`add`/`remove`; symbols by reference add every placed unit on this sheet; members may be groups (nesting) |
  | `design_block` | string \| null | no | | `create`/`rename`: library link `Library:Block`; null removes the link |
  | `expected_revision` | string | no | | |

- **Output:** `groups` (`[{uuid, name, locked, design_block, members: [{uuid, kind, reference?}], parent}]`) after the change, plus C.13 fields (not for `list`).
- **Side effects:** One write. An item belongs to at most one group; adding an item that is in another group moves it (warning `moved_from_group`). Ungrouping keeps the members. Removing the last member deletes the group. Locking marks the group locked; OKM move tools refuse to move members of a locked group (`plan_blocked`, `code: locked_group`) unless the tool's caller first unlocks it. Algorithm A-INV-SCH-06.
- **Errors:** C.14; `not_found` (group, member); `ambiguous_target` (name); `invalid_argument` (cycle in nesting, member on another sheet); `unsupported_capability` (`capability: fmt_groups_sch`, `required_version: "10"`) on a KiCad 9 file for any action except `list`, which returns `groups: []`.
- **KiCad versions:** 10 only (file route). 9: see Errors. 11: a schematic Group IPC type exists in master (unconfirmed); not used.
- **Aliases:** none
- **Covers:** F-SCH-GRP-001
- **Scenarios:** SC-INV-SCH-012, SC-INV-SCH-013

### `search_schematic`
- **Toolset:** `sch_edit` · **Mode class:** read · **Access:** read
- **Annotations:** readOnlyHint true, destructiveHint false, idempotentHint true, openWorldHint false
- **Purpose:** Find items by text across one sheet or the whole hierarchy (KiCad's Find and Search panel), or select items by UUID or region and return their S-expression text ("Copy as Text").
- **Input:**

  | Field | Type | Req | Default | Notes |
  |---|---|---|---|---|
  | `schematic` | string | yes | | a sheet; with `scope: hierarchy`, any sheet of the design |
  | `scope` | enum `sheet` \| `hierarchy` | no | `sheet` | |
  | `query` | string | cond. | | required unless `uuids` or `region` |
  | `regex` | bool | no | false | Python `re` syntax; invalid pattern → `invalid_argument` |
  | `match_case`, `whole_word` | bool | no | false | |
  | `in` | enum[] of `references`, `values`, `fields`, `hidden_fields`, `labels`, `text`, `pins`, `nets`, `sheet_names` | no | all except `hidden_fields`, `pins` | where to look; `nets` uses the connectivity of A-SCH-53 |
  | `uuids` | string[] | no | | select by id |
  | `region` | `{x1, y1, x2, y2}` | no | | select items fully inside (sheet scope only) |
  | `include_text` | bool | no | false | add `sexpr` (the item's S-expression, as KiCad would copy it) per match |
  | `limit` | integer | no | 500 | |

- **Output:** `matches` (`[{schematic, sheet_instance_path, uuid, kind, reference?, field?, text, at {x, y}, bbox, sexpr?}]`), `total`, `truncated`.
- **Side effects:** None. Algorithm A-INV-SCH-10.
- **Errors:** `not_found` (file); `invalid_argument` (no selector, bad regex, `region` with `hierarchy`).
- **KiCad versions:** 9 and 10 (file route; `nets` needs kicad-cli 9+ or the fallback tracer, OQ-32).
- **Aliases:** none
- **Covers:** F-SCH-GRP-005 (find), F-SCH-INSP-001, F-SCH-GRP-007
- **Scenarios:** SC-INV-SCH-014

### `replace_schematic_text`
- **Toolset:** `sch_edit` · **Mode class:** write · **Access:** write-file
- **Annotations:** readOnlyHint false, destructiveHint false, idempotentHint false, openWorldHint false
- **Purpose:** Find and replace text in references, values, fields, labels and free text, across a sheet or a hierarchy, with a reviewed plan first.
- **Input:**

  | Field | Type | Req | Default | Notes |
  |---|---|---|---|---|
  | `schematic`, `scope`, `query`, `regex`, `match_case`, `whole_word` | | | | as `search_schematic` (`query` required) |
  | `in` | enum[] of `values`, `fields`, `hidden_fields`, `labels`, `text`, `references` | no | `values`, `fields`, `text` | `pins`, `nets`, `sheet_names` are not replaceable here |
  | `replacement` | string | yes | | with `regex`, `\1`-style group references |
  | `dry_run` | bool | no | true | plan/apply (README) |
  | `expected_plan_revision` | string | cond. | | required when `dry_run: false` |

- **Output:** `plan` (`[{schematic, uuid, kind, field?, before, after}]`), `plan_revision`, and on apply `applied` count, `revisions`, `changed`, `warnings`.
- **Side effects:** Multi-file writes use the journal (C.3). Label renames change net names: the planned result is checked with A-SCH-09, and a rename that joins two differently named groups fails with `plan_blocked` (`net_merge`). Renaming references re-checks uniqueness per instance path (`conflict`, `reason: reference_in_use`). Algorithm A-INV-SCH-10.
- **Errors:** C.14; `invalid_argument`; `stale_target` (plan revision); `plan_blocked` (`net_merge`); `conflict` (`reference_in_use`).
- **KiCad versions:** 9 and 10 (file route).
- **Aliases:** none
- **Covers:** F-SCH-GRP-005
- **Scenarios:** SC-INV-SCH-015

### `copy_schematic_items`
- **Toolset:** `sch_edit` · **Mode class:** write · **Access:** write-file
- **Annotations:** readOnlyHint false, destructiveHint false, idempotentHint false, openWorldHint false
- **Purpose:** Copy a selection of items (symbols, wires, labels, text, graphics, sheets) from one sheet to the same or another sheet at an offset, with KiCad's Paste Special annotation choices.
- **Input:**

  | Field | Type | Req | Default | Notes |
  |---|---|---|---|---|
  | `schematic` | string | yes | | source sheet |
  | `uuids`, `references`, `region` | | one of | | selection; `region` takes items fully inside |
  | `target` | string | no | source sheet | target `.kicad_sch` (same project) |
  | `dx`, `dy` | number | yes | | offset, mm; the resulting symbol origins are snapped (C.4) |
  | `annotation` | enum `keep` \| `reset` \| `increment` | no | `reset` | `keep`: copy references (refused if they collide in the target's instance paths: `conflict`, `reason: reference_in_use`); `reset`: references become `X?`; `increment`: next free number per prefix (A-SCH-16 reservation) |
  | `include_sheets` | bool | no | true | copy hierarchical sheet boxes (pointing at the same child file: a reuse, C.6) |
  | `allow_net_merge` | bool | no | false | |
  | `dry_run` | bool | no | false | |
  | `expected_revision` | string | no | | of the target |

- **Output:** `created` (`[{source_uuid, uuid, kind, reference?}]`), `uuid_map`, `junctions_added`, `wires_split`, plus C.13 fields.
- **Side effects:** One write to the target. All copies get fresh UUIDs; symbols get one `instances` entry per instance path of the target (C.6); missing `lib_symbols` definitions are copied from the source sheet's cache. Net-safety (C.11) applies. Copying a sheet box into its own descendant is refused (`invalid_argument`, `reason: recursive_sheet`). Algorithm A-INV-SCH-11.
- **Errors:** C.14; C.6 preflight refusals; `not_found`; `plan_blocked` (`net_merge`); `conflict` (`reference_in_use`).
- **KiCad versions:** 9 and 10 (file route). Copying KiCad 10-only objects (groups, 10 attributes) into a 9 target → `unsupported_capability`.
- **Aliases:** none
- **Covers:** F-SCH-GRP-006
- **Scenarios:** SC-INV-SCH-016

### `assign_footprints`
- **Toolset:** `sch_edit` · **Mode class:** write · **Access:** write-file
- **Annotations:** readOnlyHint false, destructiveHint false, idempotentHint true, openWorldHint false
- **Purpose:** KiCad's Footprint Assignment Tool without the GUI: suggest footprints for symbols from their footprint filters, pin counts, libraries and equivalence (`.equ`) files; apply chosen assignments; or import a legacy `.cmp` assignment file.
- **Input:**

  | Field | Type | Req | Default | Notes |
  |---|---|---|---|---|
  | `action` | enum `suggest` \| `apply` \| `import_cmp` | yes | | `suggest` writes nothing |
  | `schematic` | string | yes | | any sheet; acts on the hierarchy |
  | `project` | string | no | owning project | |
  | `references` | string[] | no | all symbols with an empty Footprint field (`suggest`) | |
  | `sources` | enum[] of `equ_files`, `footprint_filters`, `pin_count`, `library` | no | all | `suggest` filters, combined as KiCad's four filters |
  | `equ_files` | string[] | no | | `.equ` paths |
  | `library` | string | no | | restrict to one footprint library nickname |
  | `limit` | integer | no | 10 | candidates per symbol |
  | `assignments` | `[{reference, footprint}]` | cond. | | `apply`: `Library:Footprint` values; validated against the resolver |
  | `cmp_file` | string | cond. | | `import_cmp` |
  | `overwrite` | bool | no | false | `apply`/`import_cmp`: replace non-empty Footprint fields |
  | `dry_run` | bool | no | false | `apply`/`import_cmp` |
  | `expected_plan_revision` | string | no | | used when the hierarchy has several files |

- **Output:** `suggest`: `suggestions` (`[{reference, value, lib_id, pin_count, candidates: [{footprint, score, reasons: [equ_match|filter_match|pad_count_match|library_match]}]}]`). `apply`/`import_cmp`: `assigned` (`[{reference, from, to, schematic}]`), `skipped` (`[{reference, reason: not_found|non_empty|unknown_footprint}]`), `revisions`, `changed`.
- **Side effects:** `apply`/`import_cmp` write the Footprint field on every unit of each reference (multi-file journal, C.3). Footprints are checked to exist (`unknown_footprint` skip; with `dry_run` reported only). `.cmp` is read in KiCad's legacy `Cmp-Mod V01` format; matching by timestamp/UUID path first, then reference (A-INV-SCH-03). Exporting `.cmp` is `export_board_report` (`format: cmp`).
- **Errors:** C.14; `not_found` (`cmp_file`, `equ_files`); `invalid_argument` (`reason: cmp_parse_failed`, `equ_parse_failed`, missing `assignments`).
- **KiCad versions:** 9 and 10 (file route; library resolver per A-LIB-02).
- **Aliases:** none
- **Covers:** F-SCH-FPA-002, F-SCH-FPA-003, F-SCH-FPA-004
- **Scenarios:** SC-INV-SCH-017, SC-INV-SCH-018

### `set_top_level_sheets`
- **Toolset:** `sch_hierarchy` · **Mode class:** write · **Access:** write-project-file
- **Annotations:** readOnlyHint false, destructiveHint false, idempotentHint true, openWorldHint false
- **Purpose:** Manage KiCad 10's multiple top-level sheets: list, add, remove, rename and reorder the sheets that sit at the root of the design (several roots instead of one root with subsheets).
- **Input:**

  | Field | Type | Req | Default | Notes |
  |---|---|---|---|---|
  | `project` | string | yes | | |
  | `action` | enum `list` \| `add` \| `remove` \| `rename` \| `reorder` | yes | | `list` writes nothing |
  | `file` | string | cond. | | `add`/`remove`/`rename`: `.kicad_sch` relative to the project; `add` creates the file (KiCad 10 format) when missing |
  | `name` | string | cond. | | sheet display name (`add`, `rename`) |
  | `order` | string[] | cond. | | `reorder`: every current top-level file exactly once |
  | `delete_file` | bool | no | false | `remove`: also delete the file (refused if another sheet references it) |
  | `expected_revision` | string | no | | of the `.kicad_pro` |

- **Output:** `top_level_sheets` (`[{file, name, uuid, page}]`) after the change, `created_files`, `revision`, `changed`, `warnings`.
- **Side effects:** Edits the project file's top-level sheet list (the key comes from the version table; A-INV-SCH-13) and, for `add`, creates the sheet file. Page numbers of later sheets are not renumbered (use `renumber_sheet_pages`). Removing the last top-level sheet is refused. Annotation is not changed; symbols on an added existing file get `instances` entries for their new root path on the next `annotate_schematic`.
- **Errors:** `not_found`; `invalid_argument` (`order` mismatch, removing the last sheet, file already top-level); `not_permitted` (`reason: file_open_in_kicad` for the project); `unsupported_capability` (`capability: fmt_multi_top_sheets`, `required_version: "10"`) on a KiCad 9 project for any action except `list`, which returns the single root sheet.
- **KiCad versions:** 10 only (file route). 9: see Errors.
- **Aliases:** none
- **Covers:** F-SCH-HIER-003
- **Scenarios:** SC-INV-SCH-019, SC-INV-SCH-020

### `edit_variant`
- **Toolset:** `sch_hierarchy` · **Mode class:** write · **Access:** write-project-file (`set_current` on a live board: write-live)
- **Annotations:** readOnlyHint false, destructiveHint true (for `delete`), idempotentHint true, openWorldHint false
- **Purpose:** Rename, copy, delete or describe an assembly variant, and select the current variant. Closes the OQ-11 rename/delete gap next to `create_variant`.
- **Input:**

  | Field | Type | Req | Default | Notes |
  |---|---|---|---|---|
  | `project` | string | yes | | |
  | `action` | enum `rename` \| `copy` \| `delete` \| `describe` \| `set_current` | yes | | |
  | `variant` | string | yes | | existing variant name |
  | `new_name` | string | cond. | | `rename`/`copy`; must be unused |
  | `description` | string | cond. | | `describe` (empty clears) |
  | `target` | enum `project` \| `live_board` | no | `project` | `project`: the project file, the schematic and a closed board (`set_current`: refused, `fmt_current_variant`). `live_board`: only the board open in KiCad's PCB editor, through its variant commands |
  | `board` | string | no | the project's board | with `live_board` |
  | `dry_run` | bool | no | true | `rename`/`copy`/`delete` touch every schematic file that holds variant clauses: plan/apply |
  | `expected_plan_revision` | string | cond. | | when applying |

- **Output:** `variants` (`[{name, description, current}]`), `plan` (`[{file, clauses_changed}]`), `plan_revision`, on apply `revisions`, `changed`; `set_current` live: `current_variant` read back from KiCad.
- **Side effects:** `project`: `rename`/`copy`/`delete` rewrite the project's variant registry and every per-symbol and per-sheet variant clause naming the variant, and on the board every footprint clause and the entry of the board's own `(variants …)` list (journal, C.3; A-INV-SCH-14); `describe` changes the description in the project and in the board's list. `delete` removes all overrides of that variant, and the board's list when it is left empty. `live_board`: `rename`/`copy`/`delete`/`describe` go to KiCad's PCB editor as `RenameVariant`/`CopyVariant` (keeping the description)/`DeleteVariant`/`SetVariantDescription`, which change the board's list and its footprint clauses; the dry run plans `[{file: board, clauses_changed}]` against the board's live revision; the result is read back with `GetVariants` and the board's content (`readback_mismatch` otherwise); no file is written (warning `variant_changed_on_board_only`; the PCB editor makes no undo step). Deleting the current variant makes the default current. `set_current` with `live_board` changes only KiCad's editor state (no file write); names match without regard to case and KiCad's spelling is returned.
- **Errors:** `not_found` (variant; with `live_board`, a variant the board in KiCad does not list, with `registered`); `invalid_argument` (name in use, empty name); `stale_target`; `not_permitted` (`file_open_in_kicad` for a schematic or the project; the hint names `target: "live_board"`); `kicad_unavailable`, `wrong_document` (`live_board`); `readback_mismatch`, `outcome_uncertain` (`live_board`); `unsupported_capability` (`capability: fmt_variants`, `required_version: "10"` on a KiCad 9 project; `capability: ipc_current_variant` or `ipc_board_variants` when the live KiCad lacks the commands, as 9.0.6 and 10.0.6).
- **KiCad versions:** 10 only. File route for the registry and clauses; IPC `SetCurrentVariant`/`GetCurrentVariant` (capability `ipc_current_variant`) and `Rename/Copy/DeleteVariant`, `SetVariantDescription` (capability `ipc_board_variants`) for the live board, from KiCad 10.0.9. 9: `unsupported_capability`.
- **Aliases:** none
- **Covers:** F-SCH-VAR-001, F-SCH-VAR-004, F-PCB-VAR-001
- **Scenarios:** SC-INV-SCH-021, SC-INV-SCH-022

---

### Toolset `design_blocks` (new)

Design blocks are reusable circuit fragments kept in design-block libraries (`<lib>.kicad_blocks` directories holding one `<name>.kicad_block` directory per block, with a schematic, from KiCad 10 optionally a board, and a metadata file). Libraries are registered in `design-block-lib-table` (`register_design_block_library`, libraries.md). The board half of a block is a KiCad 10 feature (`fmt_design_block_pcb`). Algorithm A-INV-SCH-15.

### `list_design_blocks`
- **Toolset:** `design_blocks` · **Mode class:** read · **Access:** read
- **Annotations:** readOnlyHint true, destructiveHint false, idempotentHint true, openWorldHint false
- **Purpose:** List and search the design blocks visible to a project (global and project design-block tables), with what each block contains.
- **Input:**

  | Field | Type | Req | Default | Notes |
  |---|---|---|---|---|
  | `project` | string | no | | adds the project table; without it only the global table |
  | `library` | string | no | | one nickname |
  | `query` | string | no | | matches name, description, keywords, fields (A-LIB-04 ranking) |
  | `limit` | integer | no | 200 | |

- **Output:** `blocks` (`[{id: "Lib:Block", library, name, description, keywords, fields, has_schematic, has_board, symbol_count, footprint_count, path}]`), `libraries` (`[{nickname, uri, scope, status: ok|missing|unreadable}]`), `truncated`.
- **Side effects:** None.
- **Errors:** `not_found` (library nickname); `invalid_configuration` (unreadable table).
- **KiCad versions:** Design-block libraries: 9 and 10. `has_board` is always false for blocks made by KiCad 9.
- **Aliases:** none
- **Covers:** F-SCH-DB-001, F-SCH-DB-005
- **Scenarios:** SC-INV-SCH-023

### `save_design_block`
- **Toolset:** `design_blocks` · **Mode class:** write · **Access:** write-file
- **Annotations:** readOnlyHint false, destructiveHint false, idempotentHint false, openWorldHint false
- **Purpose:** Save a whole sheet, a schematic selection, and optionally the matching board selection as a new design block in a library.
- **Input:**

  | Field | Type | Req | Default | Notes |
  |---|---|---|---|---|
  | `project` | string | yes | | |
  | `library` | string | yes | | design-block library nickname (must be writable) |
  | `name` | string | yes | | block name; filename-safe |
  | `source` | object | yes | | `{schematic, mode: sheet|selection, uuids?, references?, region?}` |
  | `board` | object | no | | `{board, references?|uuids?|region?, include: [footprints, tracks, vias, zones, graphics]}`; default: the footprints of the selected symbols and the copper between them |
  | `description`, `keywords` | string | no | | |
  | `fields` | object string→string | no | | default fields applied to placed instances |
  | `overwrite` | bool | no | false | |

- **Output:** `id`, `path`, `files_written`, `symbol_count`, `footprint_count`, `has_board`, `warnings` (`dangling_selection`: wires leaving the selection, listed).
- **Side effects:** Creates the block directory with a self-contained schematic (embedded `lib_symbols`, references kept), optional board, and metadata. Source design files are not changed.
- **Errors:** `not_found`; `conflict` (`reason: block_exists`); `invalid_argument` (empty selection, bad name); `unsupported_capability` (`capability: fmt_design_block_pcb`, `required_version: "10"` when `board` is given on KiCad 9, the schematic-only block is not written either).
- **KiCad versions:** schematic blocks 9 and 10; board half 10 only. File route.
- **Aliases:** none
- **Covers:** F-SCH-DB-002, F-PCB-DB-001
- **Scenarios:** SC-INV-SCH-024

### `place_design_block`
- **Toolset:** `design_blocks` · **Mode class:** write · **Access:** write-file (board half: live_preferred)
- **Annotations:** readOnlyHint false, destructiveHint false, idempotentHint false, openWorldHint false
- **Purpose:** Place a design block into a schematic (inline, or as a new hierarchical sheet), optionally linked to its library block, and apply its board layout to the matching footprints.
- **Input:**

  | Field | Type | Req | Default | Notes |
  |---|---|---|---|---|
  | `block` | string | yes | | `Lib:Block` |
  | `schematic` | string | cond. | | target sheet (schematic placement) |
  | `mode` | enum `inline` \| `sheet` | no | `inline` | `sheet`: copy the block schematic to a new child file and add a sheet box |
  | `x`, `y` | number | cond. | | insertion point (block origin), mm; snapped |
  | `sheet_file`, `sheet_name` | string | no | from block name | `sheet` mode |
  | `repeat` | `{count, dx, dy}` | no | 1 | multiple placements |
  | `annotation` | enum `keep` \| `reset` \| `increment` | no | `reset` | as `copy_schematic_items` |
  | `linked` | bool | no | false | record the library link on a group around the placed items (10, `fmt_groups_sch`) |
  | `board` | string | no | | apply the block's board layout |
  | `board_mode` | enum `place` \| `apply_layout` | no | `apply_layout` | `place`: add the block's footprints and copper at `board_x`, `board_y`; `apply_layout`: move existing footprints whose symbols came from this placement and copy routing |
  | `board_x`, `board_y` | number | cond. | | `place` origin |
  | `dry_run` | bool | no | true | plan/apply |
  | `expected_plan_revision` | string | cond. | | |

- **Output:** `plan`, `plan_revision`; on apply `schematic_created` (`[{uuid, kind, reference}]`), `sheet` (when `mode: sheet`), `group` (when linked), `board_changes` (`[{reference, from, to}]`, tracks/vias added), `revisions`, `changed`, `warnings`.
- **Side effects:** Schematic: as `copy_schematic_items` from the block file (C.6 instances, C.11 net safety, `lib_symbols` merge; a block definition that differs from the sheet's cached definition of the same `lib_id` is refused, `conflict`, `reason: lib_symbol_conflict`). Board: footprints matched by the symbol paths created here; routing copied with net mapping (A-RTE-11). Multi-file journal.
- **Errors:** C.14; `not_found` (block); `plan_blocked` (`net_merge`); `conflict`; `stale_target`; `not_permitted` (`file_open_in_kicad`) for schematic targets; board half per §P (live via IPC when KiCad holds the board); `unsupported_capability` (`linked` or `board` on KiCad 9: `fmt_groups_sch` / `fmt_design_block_pcb`, `required_version: "10"`).
- **KiCad versions:** schematic placement 9 and 10 (file). Linked blocks and board layout 10 only.
- **Aliases:** none
- **Covers:** F-SCH-DB-003, F-SCH-DB-004, F-SCH-HIER-007, F-PCB-DB-002
- **Scenarios:** SC-INV-SCH-025, SC-INV-SCH-026

### `update_design_block`
- **Toolset:** `design_blocks` · **Mode class:** write · **Access:** write-file
- **Annotations:** readOnlyHint false, destructiveHint true, idempotentHint true, openWorldHint false
- **Purpose:** Keep linked design blocks and their library copies in step: save a changed placement back to the library, or update every linked placement from the library.
- **Input:**

  | Field | Type | Req | Default | Notes |
  |---|---|---|---|---|
  | `action` | enum `save_from_selection` \| `save_from_sheet` \| `update_instances` | yes | | |
  | `block` | string | yes | | `Lib:Block` |
  | `project` | string | yes | | |
  | `source` | object | cond. | | save actions: as `save_design_block.source` (selection form, usually `{schematic, group}` of a linked group) |
  | `targets` | `[{schematic, group}]` | no | every linked group of this block in the project | `update_instances` |
  | `keep_annotation` | bool | no | true | `update_instances`: keep references of matching symbols |
  | `dry_run` | bool | no | true | |
  | `expected_plan_revision` | string | cond. | | |

- **Output:** `plan` (per target: symbols added/removed/changed, wires changed), `plan_revision`, on apply `revisions`, `changed`, `warnings`.
- **Side effects:** Save actions overwrite the library block (its old files are replaced atomically). `update_instances` replaces the contents of each linked group with the library block, matching symbols by their path inside the block to keep references and field overrides; net safety (C.11) per target. Journal across files.
- **Errors:** C.14; `not_found`; `stale_target`; `plan_blocked`; `unsupported_capability` (`fmt_groups_sch`, `required_version: "10"`: linking does not exist on 9).
- **KiCad versions:** 10 only (linked blocks).
- **Aliases:** none
- **Covers:** F-SCH-DB-004, F-PCB-DB-001
- **Scenarios:** SC-INV-SCH-027

---

### Toolset `simulation` (new)

SPICE simulation with ngspice, run as an external program (ngspice is BSD-licensed and never bundled; `OKM_NGSPICE` points at the executable, else `ngspice` on PATH). The netlist comes from `kicad-cli sch export netlist --format spice`, so OKM simulates exactly what KiCad would. Algorithms A-INV-SCH-05 (run) and A-INV-SCH-16 (model fields).

### `set_simulation_model`
- **Toolset:** `simulation` · **Mode class:** write · **Access:** write-file
- **Annotations:** readOnlyHint false, destructiveHint false, idempotentHint true, openWorldHint false
- **Purpose:** Assign or clear a symbol's simulation model (inferred passive, built-in device model, SPICE library model, IBIS model, or raw SPICE element), its pin mapping, and its exclude-from-simulation flag.
- **Input:**

  | Field | Type | Req | Default | Notes |
  |---|---|---|---|---|
  | `schematic` | string | yes | | |
  | `references` | string[] | yes | | every unit of each is updated |
  | `model` | object \| null | no | | null removes every `Sim.*` field (back to inferred) |
  | `model.kind` | enum `inferred` \| `builtin` \| `spice_library` \| `ibis` \| `raw` | yes | | |
  | `model.device` | enum `R`, `C`, `L`, `V`, `I`, `D`, `NPN`, `PNP`, `NJFET`, `PJFET`, `NMOS`, `PMOS`, `NMES`, `PMES`, `SW`, `TLINE`, `XSPICE`, `SUBCKT`, `SPICE` | cond. | | `builtin`/`raw` |
  | `model.type` | string | no | | device sub-type (e.g. `DC`, `SIN`, `PULSE`, `PWL` for sources; transistor level) |
  | `model.params` | object string→string\|number | no | | written as `name=value` pairs |
  | `model.library` | string | cond. | | `spice_library`/`ibis`: path, project-relative preferred (`${KIPRJMOD}`) |
  | `model.name` | string | cond. | | model or subcircuit name in the library; IBIS component |
  | `model.ibis_pin`, `model.ibis_model` | string | cond. | | `ibis` |
  | `pin_map` | object symbol_pin→model_pin | no | identity by order | e.g. `{"1": "2", "2": "1"}` |
  | `exclude_from_sim` | bool | no | | |
  | `expected_revision` | string | no | | |

- **Output:** per reference `{reference, fields: {Sim.Device, Sim.Type, Sim.Pins, Sim.Params, Sim.Library, Sim.Name, …}, exclude_from_sim}` read back; `warnings` (`library_not_found` when the model file does not exist yet; `pin_count_mismatch` when the subcircuit's port count differs from the symbol's pins), plus C.13 fields.
- **Side effects:** One write. Fields are hidden by default. The model library is read (not executed) to check that `name` exists; `.subckt` port counts are compared with `pin_map`.
- **Errors:** C.14; `not_found` (reference); `invalid_argument` (missing kind-specific fields, unknown device, pin_map naming unknown pins).
- **KiCad versions:** 9 and 10 use the same `Sim.*` field scheme (file route). 11: unchanged as far as known.
- **Aliases:** none
- **Covers:** F-SCH-SIM-001, F-SCH-SIM-002, F-SCH-SIM-004
- **Scenarios:** SC-INV-SCH-028

### `run_simulation`
- **Toolset:** `simulation` · **Mode class:** export · **Access:** external
- **Annotations:** readOnlyHint false, destructiveHint false, idempotentHint true, openWorldHint false
- **Purpose:** Simulate the schematic with ngspice: operating point, DC sweep, AC, transient, pole-zero, noise, S-parameters, FFT or a custom command, with probes, measurements, parameter sweeps (the tuning tool) and CSV/PNG export of the results.
- **Input:**

  | Field | Type | Req | Default | Notes |
  |---|---|---|---|---|
  | `project` or `schematic` | string | yes | | root schematic used for the netlist |
  | `analysis` | object | yes | | `{kind: op|dc|ac|tran|pz|noise|sp|fft|custom, …}`; `dc`: `source, start, stop, step` (optional second source); `ac`: `scale dec|oct|lin, points, fstart, fstop`; `tran`: `step, stop, start?, max_step?`; `pz`: `in+, in-, out+, out-, type`; `noise`: `output, ref, input_source, scale, points, fstart, fstop`; `sp`: `ports, scale, points, fstart, fstop`; `fft`: on top of `tran`, `signals, window`; `custom`: `command` (one ngspice analysis line). Units: SI numbers or SPICE suffixes |
  | `directives` | string[] | no | | extra SPICE lines (`.param`, `.include`, `.options`); directives in schematic text items are already in the netlist |
  | `probes` | string[] | no | all node voltages | `V(<net>)`, `I(<reference>)`, `I(<reference>:<pin>)`, `P(<reference>)` |
  | `measurements` | `[{signal, kind: min|max|avg|rms|pp|integral|value_at|fourier, from?, to?, at?, fundamental?}]` | no | | computed on the returned vectors (A-INV-SCH-05) |
  | `sweep` | object | no | | `{reference, field?: "Value", values?: [..], e_series?: "E12", min?, max?}` runs the analysis once per value (KiCad's tuning/multi-run) |
  | `save` | `{voltages, currents, power}` bools | no | voltages only | KiCad's "save all" options |
  | `compatibility_mode` | enum `ngspice` \| `psa` \| `lta` \| `ltpsa` \| `hspice` \| `spice3` | no | `ngspice` | ngspice `compatmode` |
  | `variant` | string | no | | KiCad 10 variant for the netlist (`cli_variant`) |
  | `output_dir` | string | no | | writes `results.csv` (all vectors), `plot.png` when `plot`, `netlist.cir`, `ngspice.log` |
  | `plot` | `{signals, x_scale: lin|log, y_scale}` | no | | PNG plot (matplotlib, PSF licence; optional dependency) |
  | `workbook` | string | no | | write a KiCad `.wbk` workbook describing the analysis and signals (best effort; format pinned by round-trip, warning `workbook_unverified` until then) |
  | `max_points` | integer | no | 2000 | vectors decimated for the JSON reply; full data in CSV |
  | `timeout_seconds` | number | no | 120 | |

- **Output:** `analysis`, `runs` (`[{sweep_value?, op?: {nets: {net: volts}, currents: {ref: amps}}, vectors: [{name, unit, x?, values (decimated)}], measurements: [{signal, kind, value, unit}]}]`), `files` (`[{kind, path}]`), `ngspice_version`, `netlist_warnings`, `errors_from_ngspice` (stderr tail), `elapsed_seconds`.
- **Side effects:** Runs `kicad-cli sch export netlist --format spice` to a temporary file, appends the analysis, probes and `.control` block, and runs ngspice in batch mode (`ngspice -b`) in a temporary directory; reads the raw output. Writes files only under `output_dir`. No design file changes; operating-point results are returned (the equivalent of KiCad's OP annotation and probe tool), never written into the schematic.
- **Errors:** `external_tool_failed` (`tool: ngspice` or `kicad-cli`, `reason: ngspice_not_found` with locations searched, non-zero exit with `stderr_tail`, `reason: no_convergence` when ngspice reports it); `invalid_argument` (analysis parameters, unknown probe net or reference → `not_found`); `unsupported_capability` (`variant` without `cli_variant`; `sp` when the installed ngspice lacks the `sp` analysis, probed by `ngspice -v` and a dry `.control` run).
- **KiCad versions:** 9 and 10 (kicad-cli netlist; ngspice ≥ 38 recommended; KiCad's netlist emits `.include` lines with absolute paths resolved from `${KIPRJMOD}`). 11: the simulator GUI rework does not affect this tool.
- **Aliases:** none
- **Covers:** F-SCH-SIM-003, F-SCH-SIM-005, F-SCH-SIM-006, F-SCH-SIM-007, F-SCH-SIM-008, F-SCH-SIM-009, F-SCH-SIM-010, F-SCH-SIM-011, F-SCH-SIM-012
- **Scenarios:** SC-INV-SCH-029, SC-INV-SCH-030, SC-INV-SCH-031

---

### Toolset `drawing_sheets` (new)

Drawing sheets (`.kicad_wks`) define the page frame and title block used by schematics and boards. Algorithm A-INV-SCH-17.

### `get_drawing_sheet`
- **Toolset:** `drawing_sheets` · **Mode class:** read · **Access:** read
- **Annotations:** readOnlyHint true, destructiveHint false, idempotentHint true, openWorldHint false
- **Purpose:** Read a drawing sheet: setup values and every item (lines, rectangles, text with keywords, polygons, bitmaps) with its repeat and page options; optionally render a preview.
- **Input:**

  | Field | Type | Req | Default | Notes |
  |---|---|---|---|---|
  | `path` | string | cond. | | `.kicad_wks` file |
  | `project` | string | cond. | | instead of `path`: the sheet the project uses (schematic and board settings), or KiCad's built-in default when none is set (`source: builtin`) |
  | `render` | enum `none` \| `png` \| `svg` | no | `none` | preview on a blank page of `paper` |
  | `paper` | string | no | `A4` | preview page size |
  | `title_block` | object | no | | values to fill keywords in the preview |
  | `output` | string | no | | preview file; omitted → returned inline (base64 PNG ≤ 2 MiB or SVG text) |

- **Output:** `source` (`file|project|builtin`), `path`, `version`, `setup` (`{text_size, line_width, text_line_width, margins {left, right, top, bottom}}`), `items` (`[{index, kind, name, start?, end?, pos?, corner, repeat {count, incr_x, incr_y, incr_label}, page_option: all|first|not_first, text?, keywords?: [..], font?, justify?, rotation?, line_width?, polygon_points?, bitmap? {scale, pixels}}]`), `preview` (inline or path).
- **Side effects:** None, except writing `output`. The preview is made by writing a temporary blank schematic that references the sheet and running `kicad-cli sch export svg` (and OKM's SVG→PNG renderer for PNG).
- **Errors:** `not_found`; `invalid_argument` (`reason: parse_failed`, neither `path` nor `project`); `external_tool_failed` (preview).
- **KiCad versions:** 9 and 10 share the `.kicad_wks` S-expression format (file route).
- **Aliases:** none
- **Covers:** F-WKS-ITEM-001, F-WKS-ITEM-003, F-WKS-ITEM-004, F-WKS-ITEM-005
- **Scenarios:** SC-INV-SCH-032

### `set_drawing_sheet`
- **Toolset:** `drawing_sheets` · **Mode class:** write · **Access:** write-file
- **Annotations:** readOnlyHint false, destructiveHint false (true for `delete`), idempotentHint false, openWorldHint false
- **Purpose:** Create a drawing sheet, add, edit or delete its items, change its setup, or append another drawing sheet's items (KiCad's Drawing Sheet Editor without the GUI).
- **Input:**

  | Field | Type | Req | Default | Notes |
  |---|---|---|---|---|
  | `path` | string | yes | | `.kicad_wks` |
  | `action` | enum `create` \| `add` \| `edit` \| `delete` \| `append_sheet` \| `set_setup` | yes | | `create` fails if the file exists unless `overwrite`; `create` with `from: default` copies KiCad's default frame |
  | `from` | enum `empty` \| `default` | no | `empty` | `create` |
  | `items` | array | cond. | | `add`: new items; `edit`: items with `index` or `name`; `delete`: `[{index}|{name}]` |
  | `items[].kind` | enum `line` \| `rect` \| `text` \| `polygon` \| `bitmap` | cond. | | |
  | `items[].start`, `end`, `pos` | `{x, y}` | cond. | | mm, relative to `corner` |
  | `items[].corner` | enum `top_left` \| `top_right` \| `bottom_left` \| `bottom_right` | no | `bottom_right` | reference corner (KiCad `ltcorner`…`rbcorner`) |
  | `items[].repeat` | `{count, incr_x, incr_y, incr_label}` | no | count 1 | repeated copies; `incr_label` increments a trailing number or letter in text |
  | `items[].page_option` | enum `all` \| `first` \| `not_first` | no | `all` | |
  | `items[].text` | string | cond. | | `text`: may use keywords `${TITLE}`, `${REVISION}`, `${DATE}`, `${COMPANY}`, `${COMMENT1}`…`${COMMENT9}`, `${SHEETNAME}`, `${SHEETPATH}`, `${FILENAME}`, `${PAPER}`, `${KICAD_VERSION}`, `${#}`, `${##}` and project text variables |
  | `items[].font` | `{size_x, size_y, bold, italic, face}` | no | setup defaults | |
  | `items[].justify`, `rotation`, `max_len`, `max_height` | | no | | text |
  | `items[].line_width` | number | no | setup default | |
  | `items[].points` | `{x, y}`[] | cond. | | `polygon` |
  | `items[].image`, `items[].scale` | string, number | cond. | | `bitmap`: PNG/JPEG/BMP path, embedded |
  | `items[].name`, `comment` | string | no | | |
  | `setup` | object | cond. | | `set_setup`: `{text_size, line_width, text_line_width, margins}` |
  | `source_sheet` | string | cond. | | `append_sheet`: another `.kicad_wks` whose items are appended |
  | `overwrite` | bool | no | false | `create` |
  | `expected_revision` | string | no | | |

- **Output:** the `get_drawing_sheet` item list after the change, `revision`, `changed`, `warnings` (`unknown_keyword` for `${…}` names that are neither keywords nor project variables).
- **Side effects:** One atomic write of the `.kicad_wks`. A sheet in use by a project changes that project's plots. Refused with `not_permitted` (`file_open_in_kicad`) while KiCad's drawing sheet editor holds the file (lock file).
- **Errors:** `not_found` (`edit`/`delete` index or name, `source_sheet`, image); `conflict` (`create` without `overwrite`, revision); `invalid_argument`; `not_permitted` (`file_open_in_kicad`).
- **KiCad versions:** 9 and 10 (file route; written in the version read, new files in 10 format).
- **Aliases:** none
- **Covers:** F-WKS-ITEM-001, F-WKS-ITEM-002, F-WKS-ITEM-003, F-WKS-ITEM-004
- **Scenarios:** SC-INV-SCH-033, SC-INV-SCH-034

---

### Parameter extensions to existing tools

Each extension adds rows to the existing entry's input table; existing behaviour is unchanged when the new fields are absent.

#### `add_power_symbol` (+`power_scope`)

| Field | Type | Req | Default | Notes |
|---|---|---|---|---|
| `power_scope` | enum `global` \| `local` | no | `global` | `local`: a KiCad 10 local power symbol, whose net is local to its sheet (does not join same-named power nets on other sheets). The `lib_id` must be a local power symbol (library flag), or OKM uses the stock local power symbol of that name when one exists; else `not_found` with suggestions. Also accepted per item in `symbols[]`. |

- **Output additions:** `power_scope` per added symbol.
- **Connectivity:** A-SCH-08 and A-SCH-53 treat local power names like local labels (sheet scope). Net-safety merge checks use that scope.
- **KiCad versions:** `local` needs KiCad 10 (`capability: fmt_local_power`); on a 9 file → `unsupported_capability` (`required_version: "10"`). `global` unchanged on 9 and 10.
- **Covers:** F-SCH-SYM-003 · **Scenarios:** SC-INV-SCH-035

#### `add_schematic_component` (+`body_style`)

| Field | Type | Req | Default | Notes |
|---|---|---|---|---|
| `body_style` | integer ≥ 1 | no | 1 | alternate body style to place (KiCad 9: 1 = normal, 2 = De Morgan; KiCad 10: any of the symbol's named body styles). A style the symbol does not define → `invalid_argument` naming the valid range and names. |

- **Output additions:** `body_style`, `body_style_name` (10).
- **KiCad versions:** styles 1–2 on 9 and 10; styles ≥ 3 need KiCad 10 (`capability: fmt_body_styles`; 9 file → `unsupported_capability`).
- **Covers:** F-SCH-SYM-007 · **Scenarios:** SC-INV-SCH-036

#### `edit_schematic_component` and `batch_edit_schematic_components` items (+`attributes`, +`body_style`, +`pin_alternates`)

| Field | Type | Req | Default | Notes |
|---|---|---|---|---|
| `attributes` | object | no | | `{dnp, in_bom, on_board, exclude_from_sim, in_pos_files}` bools; applied to every placed unit; `in_pos_files` is KiCad 10 |
| `body_style` | integer ≥ 1 | no | | change the placed style of the unit(s) (`unit` selects one unit); pins of the old and new styles must sit at the same positions, else `plan_blocked` (`code: pin_moved`, as A-SCH-18) unless wires are absent on those pins |
| `pin_alternates` | object pin→string \| null | no | | choose a pin's alternate function by name (from the library's alternates); null restores the primary function |

- **Output additions:** `attributes` and `body_style` per unit, `pin_alternates` read back.
- **Side effects:** Attributes are the base (non-variant) flags; per-variant flags stay on `set_component_variant`. The netlist does not change for `pin_alternates` (alternates change name and type, not number); ERC results may.
- **KiCad versions:** `dnp`, `in_bom`, `on_board`, `exclude_from_sim` on 9 and 10; `in_pos_files` and `body_style` ≥ 3 need 10 (`fmt_body_styles`, `capability: fmt_in_pos_files`; 9 file → `unsupported_capability`, nothing written). Closes OQ-11's attribute-input gap.
- **Covers:** F-SCH-SYM-005, F-SCH-SYM-007, F-SCH-SYM-008 · **Scenarios:** SC-INV-SCH-037, SC-INV-SCH-038

#### `add_schematic_net_label` (+`label_type: directive`, +`fields`)

| Field | Type | Req | Default | Notes |
|---|---|---|---|---|
| `label_type` | adds `directive` | no | | a directive (net-class flag) label; `net` is ignored and may be omitted |
| `shape` | adds `dot`, `round`, `diamond`, `rectangle` | no | `round` | directive label shapes |
| `length` | number > 0 | no | 2.54 | directive label stem length, mm |
| `fields` | object name→string | no | | user fields on any label kind; for `directive`, the well-known names `Net Class` and `Component Class` attach a net class or component class to the wire or rule area the label touches |

- **Output additions:** `fields`, `label_type: directive`.
- **Side effects:** A directive label anchored on a wire applies its Net Class to that net; anchored on a schematic rule area's border (`set_schematic_shape` kind `rule_area`) it applies to everything inside. A Net Class name that is not defined in the project gives warning `undefined_net_class` (KiCad will flag it in ERC).
- **KiCad versions:** directive labels and label fields: 9 and 10. `Component Class` on directive labels: 9+ per the inventory; written verbatim.
- **Covers:** F-SCH-LBL-004, F-SCH-LBL-006, F-SCH-NC-005 · **Scenarios:** SC-INV-SCH-039

#### `edit_schematic_net_label` (+`change_type`, +`fields`)

| Field | Type | Req | Default | Notes |
|---|---|---|---|---|
| `change_type` | enum `local` \| `global` \| `hierarchical` \| `directive` \| `text` \| `textbox` | no | | KiCad's "Change To": keeps position, rotation, text and font; `text`/`textbox` makes it non-electrical (warning `connection_removed` listing affected pins); converting to `hierarchical` on a sheet without a matching parent sheet pin warns `no_sheet_pin` |
| `fields` | object name→string \| null | no | | set or remove (null) label fields |

- **Side effects:** Changing type is a connectivity change: global↔local changes the label's scope, and the A-SCH-09 net-merge check applies (`plan_blocked`, `net_merge`; `allow_net_merge` overrides as for `add_schematic_net_label`). A new UUID is not assigned; the item's UUID is kept.
- **KiCad versions:** 9 and 10.
- **Covers:** F-SCH-LBL-006, F-SCH-LBL-008 · **Scenarios:** SC-INV-SCH-040

#### `annotate_schematic` (+`action`, +`order`, +`numbering`, +`start_number`, +`allow_reuse`)

| Field | Type | Req | Default | Notes |
|---|---|---|---|---|
| `action` | enum `annotate` \| `clear` | no | `annotate` | `clear`: reset references to `<prefix>?` in the scope (power symbols included only with `include_power: true`) |
| `include_power` | bool | no | false | `clear` only |
| `order` | enum `x` \| `y` | no | `x` | `x`: sort by X then Y (default, as before); `y`: by Y then X |
| `numbering` | enum `first_free` \| `sheet_x100` \| `sheet_x1000` | no | `first_free` | `sheet_x100`/`x1000`: numbers start at page number × 100 (or × 1000) + 1 per sheet instance, as KiCad's option |
| `start_number` | integer ≥ 0 | no | 1 | lowest number used with `first_free` ("increment annotations from"; KiCad 10's option) |
| `only_unannotated` | bool | no | true | false: renumber every symbol in the scope (KiCad "reset existing annotation") |
| `allow_reuse` | bool | no | false | allow numbers freed by deleted parts to be reused within the run (KiCad 10 "allow reference reuse"); default keeps every number ever used in the project reserved as before |

- **Algorithm:** A-INV-SCH-18 (extends A-SCH-16).
- **KiCad versions:** all options are OKM-side algorithm choices and work on 9 and 10 files. The project-level defaults for unit notation and reuse are read from `.kicad_pro` (`set_kicad_project_settings` section `annotation`).
- **Covers:** F-SCH-ANN-001, F-SCH-ANN-003, F-SCH-ANN-004, F-SCH-ANN-005 · **Scenarios:** SC-INV-SCH-041, SC-INV-SCH-042

#### `edit_hierarchical_sheet` (+`attributes`, +`page_number`)

| Field | Type | Req | Default | Notes |
|---|---|---|---|---|
| `attributes` | object | no | | `{dnp, in_bom, on_board, exclude_from_sim}`; sheet-level flags that apply to every symbol inside the sheet instance |
| `page_number` | string | no | | the page number of this sheet instance (`sheet_instance_path` selects one use when the sheet is reused) |
| `sheet_instance_path` | string | cond. | | required with `page_number` when the sheet box has several instance paths |

- **KiCad versions:** sheet attributes: 9 and 10 (inventory F-SCH-HIER-009); token per the version table. Page numbers: 9 and 10.
- **Covers:** F-SCH-HIER-006, F-SCH-HIER-009 · **Scenarios:** SC-INV-SCH-043

#### `set_component_variant` (+sheet target)

| Field | Type | Req | Default | Notes |
|---|---|---|---|---|
| `sheet_uuid` / `sheet_name` | string | one of with `reference` | | target a sheet box instead of a component: its variant clause sets `dnp`, `in_bom`, `on_board`, `exclude_from_sim` for everything inside that sheet for this variant; `fields` not allowed for sheets |

- **KiCad versions:** 10 only, as the rest of the tool (`fmt_variants`).
- **Covers:** F-SCH-VAR-003 · **Scenarios:** SC-INV-SCH-044

#### `set_schematic_page` (+`title_block`, +`drawing_sheet`)

| Field | Type | Req | Default | Notes |
|---|---|---|---|---|
| `title_block` | object | no | | `{title, date, revision, company, comments: {1..9: string}}`; a member set to null removes it; `paper` becomes optional when only the title block changes |
| `drawing_sheet` | string \| null | no | | path of a `.kicad_wks` (stored project-relative where possible) for the project's schematic drawing sheet; written to the project file; null resets to KiCad's default |
| `embed_drawing_sheet` | bool | no | false | embed the drawing sheet in the schematic (`manage_embedded_files`) and reference it with `kicad-embed://` |

- **Side effects:** title block: the root `title_block` of that sheet file. `drawing_sheet`: the project file (refused with `not_permitted` while KiCad has the project open).
- **KiCad versions:** 9 and 10 (comments 1–9 on both).
- **Covers:** F-SCH-GFX-008 · **Scenarios:** SC-INV-SCH-045

#### `render_schematic` (+`highlight_nets`)

| Field | Type | Req | Default | Notes |
|---|---|---|---|---|
| `highlight_nets` | string[] | no | | wires, buses, labels and pins of these nets are drawn in a highlight colour and everything else is dimmed (OKM post-processes the SVG using the A-SCH-51 geometry; KiCad's own highlighting is GUI state) |
| `highlight_color` | string | no | `#ff7f00` | |

- **Output additions:** `highlighted` (`[{net, items}]`), `unknown_nets`.
- **KiCad versions:** as `render_schematic`.
- **Covers:** F-SCH-INSP-002 · **Scenarios:** SC-INV-SCH-046

#### `add_schematic_text` (+`font`, +`href`)

| Field | Type | Req | Default | Notes |
|---|---|---|---|---|
| `font` | string | no | stroke font | TrueType family |
| `href` | string | no | | hyperlink, as `set_schematic_text_item` |

- **KiCad versions:** 9 and 10. For later edits use `set_schematic_text_item`.
- **Covers:** F-SCH-GFX-001 · **Scenarios:** SC-INV-SCH-001
