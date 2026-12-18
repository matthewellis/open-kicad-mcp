# Libraries: discovery, library tables, symbol and footprint authoring

SPDX-License-Identifier: Apache-2.0

> **Inventory-derived additions:** 15 more tools from the KiCad feature inventory (`library_authoring` +11, `libraries` +2, `pcm` +2), plus new parameters on existing tools, are specified in the section "Inventory-derived additions" at the end of this file. Counts in the tables below cover the core tools only.

## Domain intro

This domain finds, inspects, registers and authors KiCad libraries: symbol libraries (`.kicad_sym` single files and `.kicad_symdir` directory libraries) and footprint libraries (`.pretty` directories of `.kicad_mod` files), plus the `sym-lib-table` / `fp-lib-table` files that register them. Every tool works on files. None needs KiCad running, and none touches a board or schematic, except `repair_flat_symbols` (which can edit the embedded `lib_symbols` block of a `.kicad_sch`).

| Toolset | Tools | Count |
|---|---|---|
| `libraries` (read) | `list_footprint_libraries`, `list_symbol_libraries`, `list_library_table`, `search_footprints`, `search_symbols`, `list_library_footprints`, `list_library_symbols`, `get_footprint_info`, `get_symbol_info`, `list_symbol_pins`, `find_duplicate_symbols` | 11 |
| `library_authoring` (write) | `register_footprint_library`, `register_symbol_library`, `remove_library_table_entry`, `set_library_table_uri`, `create_symbol`, `delete_symbol`, `rename_symbol`, `copy_symbol`, `export_symbol`, `set_symbol_property`, `set_symbol_pin_type`, `repair_flat_symbols`, `create_footprint`, `create_footprint_from_image`, `edit_footprint_pad`, `set_footprint_graphics`, `set_footprint_metadata`, `set_footprint_models`, `import_3d_model` | 19 |

Total: 30 active tools, none deferred.

### Domain conventions

- **Coordinate frames.** Symbol-library coordinates are symbol-local, +Y **up** (KiCad's library convention); this is the one exception to the +Y-down rule of the shared conventions, and every symbol tool states it in its output as `coordinate_space: "symbol_local_y_up"`. Footprint-library coordinates are footprint-local, +Y down, origin at the footprint anchor (`coordinate_space: "footprint_local"`). Lengths mm, angles degrees.
- **Pin geometry.** A pin's `x`, `y` is its connection point (where a wire attaches). Its `angle` is the direction from the connection point towards the body: 0 = pin points right (sits on the left edge of the body), 90 = up (bottom edge), 180 = left (right edge), 270 = down (top edge).
- **Pin type tokens (12):** `input`, `output`, `bidirectional`, `tri_state`, `passive`, `free`, `unspecified`, `power_in`, `power_out`, `open_collector`, `open_emitter`, `no_connect`. **Pin style tokens (9):** `line`, `inverted`, `clock`, `inverted_clock`, `input_low`, `clock_low`, `output_low`, `edge_clock_high`, `non_logic`. These are KiCad's file tokens; any other token is `invalid_argument` before any I/O, except the documented aliases (`falling_edge_clock` → `edge_clock_high`, reported as a warning).
- **Library addressing.** Tools that read a library accept either a nickname (resolved through the tables, A-LIB-02) or a path. `library` input forms: nickname (`Device`), `.kicad_sym` file, `.kicad_symdir` directory, or `.pretty` directory. A lib id is `Nickname:Item`; a string counts as a lib id when it contains `:`, contains no `/` or `\`, and the part before the first `:` is not a single letter (so `C:\x` stays a path) (A-LIB-03).
- **Project context.** `project` (`.kicad_pro` or its directory) adds that project's tables and sets `${KIPRJMOD}`. A `.kicad_sch` / `.kicad_pcb` path is also accepted: the nearest ancestor directory holding a `.kicad_pro` is used (not merely the file's own folder). Without `project`, only global tables and stock libraries are consulted.
- **Table precedence.** Project table rows shadow global rows with the same nickname (KiCad behaviour). Nested `Table` rows (KiCad 10) are followed with cycle detection and a depth limit of 4 (A-LIB-02).
- **No stale indexes.** Any cached index (table contents, parsed libraries, footprint listings) is keyed by the file's revision (content hash or size+mtime of every file it was built from). A library registered or written by any tool is visible to the very next call. There is no "open project" refresh step.
- **Writes.** All library and table writes use the guarded atomic write of 02-behaviours: build the new content in memory, validate every nested argument before any I/O, splice changes into the original text so every untouched byte is preserved (A-LIB-06), re-parse the result, and rename over the target only if the file still has the revision first read; otherwise `conflict` and nothing written. Line endings (LF/CRLF) and indentation style (tabs/spaces) of an existing file are kept. A KiCad lock file beside a target (`~<filename>.lck`) refuses the write with `not_permitted` (`reason: file_open_in_kicad`, hint to close it in KiCad; no override) (owner ruling, DECISIONS.md "Owner rulings", 2026-12-16). No backup copies are made (safety comes from revision checks; optional backups are an owner question).
- **Format versions.** An existing file keeps the format version it was read with; tools never bump it. New files are written in KiCad 10 format, except that a new symbol library created inside a KiCad 9 project is written in KiCad 9 format with a warning (A-LIB-15). Content that a KiCad 9 file cannot hold (for example `in_pos_files` on a symbol) is omitted with a warning, never forced.
- **Multi-file libraries.** A `.kicad_symdir` holds one `.kicad_sym` per symbol. Tools that change several shard files stage every new file first and then rename them in order; if a rename fails part-way the result is `outcome_uncertain` naming which shards were replaced. The `revision` of a directory library is the hash over its shards' revisions.
- **Global tables.** The global table is the user's KiCad config file. Reading it is always allowed; writing it requires the KiCad config directory to be inside the allowed roots (`OKM_ALLOWED_ROOTS`), otherwise `path_not_allowed`. A missing global table is never created (KiCad treats an existing global table as "already set up" and would then skip installing its stock libraries).
- **Name validity.** New symbol, footprint and nickname names must be non-empty, contain no control characters, no path separators, and none of `<>:"/\|?*`; footprint and symbol names must not consist only of dots and spaces. Nicknames must also not contain `:`.

---

## Toolset `libraries` (read)

### `list_footprint_libraries`
- **Toolset:** libraries · **Access:** read · **Board access class:** n/a
- **Annotations:** readOnlyHint true, destructiveHint false, idempotentHint true, openWorldHint false
- **Purpose:** List the footprint libraries KiCad would see (global and/or project `fp-lib-table`, nested tables followed), optionally also `.pretty` folders found by scanning directories.
- **Input:**
  | Field | Type | Req | Default | Notes |
  |---|---|---|---|---|
  | `scope` | enum `global`\|`project`\|`all` | no | `all` | `project` and the project half of `all` need `project`; without it they contribute nothing. |
  | `project` | string | no | — | Project path (see conventions). |
  | `scan_dirs` | string[] | no | — | Extra directories; every direct child ending `.pretty` is listed with `scope: "scanned"`. Missing directories are reported in `warnings`, not errors. |
  | `include_counts` | bool | no | false | Add `footprint_count` per library (lists each directory). |
  | `include_missing` | bool | no | true | Keep rows whose URI does not resolve to an existing directory (with `exists: false`). |
- **Output:** `count`, `libraries[]`: `{nickname, scope: global|project|scanned, uri (raw, variables kept), resolved_path|null, exists, type, options, description, via_table: string[] (nicknames of the `Table` rows it was reached through, outermost first), shadowed: bool (a global row hidden by a project row of the same nickname), footprint_count?}`, in effective order (project rows first, then global, in table order; scanned last). `global_table` (path or null), `global_table_source`: `user` | `kicad_template` (fresh install fallback) | `none`, `project_table` (path or null), `warnings[]` (unreadable nested table, depth limit reached, cycle).
- **Side effects:** none.
- **Errors:** `not_found` (`project` path does not exist); `invalid_argument` (a table exists but does not parse or has the wrong root, `field: table`, naming the file); `path_not_allowed` (`scan_dirs` or `project` outside roots).
- **KiCad versions:** 10: nested `Table` rows. 9: no nested rows expected; config dir `9.0`. 11: config dir `11.0` is used only when the detected KiCad is 11.
- **Aliases:** `list_libraries`.
- **Notes:** One tool serves both the table-based list and a filesystem scan (`scan_dirs`). Missing-URI rows are listed with `exists: false` rather than silently omitted.
- **Scenarios:** SC-LIB-001, SC-LIB-002, SC-LIB-003, SC-LIB-004.

### `list_symbol_libraries`
- **Toolset:** libraries · **Access:** read · **Board access class:** n/a
- **Annotations:** readOnlyHint true, destructiveHint false, idempotentHint true, openWorldHint false
- **Purpose:** List the symbol libraries from the global and/or project `sym-lib-table`, nested tables followed.
- **Input:**
  | Field | Type | Req | Default | Notes |
  |---|---|---|---|---|
  | `scope` | enum `global`\|`project`\|`all` | no | `all` | As for footprints. |
  | `project` | string | no | — | Project path. |
  | `include_counts` | bool | no | false | Add `symbol_count` (top-level symbols) per library. |
  | `include_missing` | bool | no | true | Keep unresolved rows with `exists: false`. |
- **Output:** as `list_footprint_libraries`, with `symbol_count?` and `layout`: `file` (`.kicad_sym`) | `directory` (`.kicad_symdir`) | `unknown` (missing). No `scan_dirs`.
- **Side effects:** none.
- **Errors:** as `list_footprint_libraries`.
- **KiCad versions:** `.kicad_symdir` libraries are KiCad 10; on 9 they are still listed when present.
- **Aliases:** none.
- **Scenarios:** SC-LIB-003, SC-LIB-005.

### `list_library_table`
- **Toolset:** libraries · **Access:** read · **Board access class:** n/a
- **Annotations:** readOnlyHint true, destructiveHint false, idempotentHint true, openWorldHint false
- **Purpose:** Report every row of one library table file exactly as written, with each URI resolved and checked, so stale rows can be found before editing.
- **Input:**
  | Field | Type | Req | Default | Notes |
  |---|---|---|---|---|
  | `table_type` | enum `symbol`\|`footprint` | yes | — | `sym-lib-table` or `fp-lib-table`. |
  | `scope` | enum `project`\|`global` | no | `project` | `project` needs `project`. |
  | `project` | string | cond. | — | Required for project scope. |
  | `table_path` | string | no | — | The table file itself; overrides `scope`/`project`. Its directory stands in for `${KIPRJMOD}`. Must be named `sym-lib-table` or `fp-lib-table` or have the matching root. |
- **Output:** `table_path`, `table_type`, `format_version` (the table's `version` token or null), `entry_count`, `missing_count`, `table_reference_count`, `referenced_library_count`, `entries[]`: `{name, type, uri, options, description, disabled: bool, hidden: bool, resolved_path|null, exists, unresolved_variables: string[], is_table_reference: bool, included_library_count?: int}` in file order. `revision` (of the table file, for later edits).
- **Side effects:** none.
- **Errors:** `invalid_argument` (bad `table_type`/`scope`; project scope without `project`; root element does not match `table_type`, e.g. a `.kicad_pcb` passed as `table_path`); `not_found` (table file missing; global scope with no global table, listing the directories searched); `path_not_allowed`.
- **KiCad versions:** `Table` rows and `hidden` flags are KiCad 10; reported when present on any version.
- **Aliases:** none.
- **Notes:** The table type is required, to avoid editing the wrong table by accident.
- **Scenarios:** SC-LIB-010, SC-LIB-011, SC-LIB-016.

### `search_footprints`
- **Toolset:** libraries · **Access:** read · **Board access class:** n/a
- **Annotations:** readOnlyHint true, destructiveHint false, idempotentHint true, openWorldHint false
- **Purpose:** Find footprints by name pattern across all registered (global and project) footprint libraries or one library.
- **Input:**
  | Field | Type | Req | Default | Notes |
  |---|---|---|---|---|
  | `query` | string | yes | — | Case-insensitive; `*` matches any run of characters; every other character is literal. Matched anywhere in the footprint name. Empty or `*` matches all. |
  | `library` | string | no | — | Restrict to this nickname (exact, case-insensitive) or `.pretty` path. Applied before scanning. |
  | `project` | string | no | — | Adds the project table. |
  | `match_metadata` | bool | no | false | Also match `query` against each footprint's description and tags (parses files; slower). |
  | `limit` | int 1..1000 | no | 50 | |
- **Output:** `query`, `count`, `total_matches` (before `limit`), `truncated`, `results[]`: `{library, name, lib_id, path, match: exact|prefix|substring|metadata, description?}` (description present when `match_metadata` is on), ordered per A-LIB-04.
- **Side effects:** none.
- **Errors:** `invalid_argument` (empty-after-trim `library`; `limit` out of range); `not_found` (`library` given but unknown).
- **KiCad versions:** none specific.
- **Aliases:** none.
- **Notes:** Both tables are searched, results are ranked globally (exact, prefix, substring), and `limit` is applied after ranking.
- **Scenarios:** SC-LIB-006, SC-LIB-007.

### `search_symbols`
- **Toolset:** libraries · **Access:** read · **Board access class:** n/a
- **Annotations:** readOnlyHint true, destructiveHint false, idempotentHint true, openWorldHint false
- **Purpose:** Find symbols across registered symbol libraries by name, LCSC number, value, keywords, description, MPN, manufacturer or category, ranked by relevance.
- **Input:**
  | Field | Type | Req | Default | Notes |
  |---|---|---|---|---|
  | `query` | string | yes | — | Non-empty after trimming. Case-insensitive. |
  | `library` | string | no | — | Keep only libraries whose nickname contains this text (case-insensitive). |
  | `project` | string | no | — | Adds the project table. |
  | `fields` | enum `name`\|`all` | no | `all` | `name` restricts matching to symbol names. |
  | `limit` | int 1..500 | no | 20 | |
- **Output:** `query`, `count`, `total_matches`, `truncated`, `results[]`: `{lib_id, library, name, score, matched_fields: string[], value, description, keywords, footprint, datasheet, lcsc, mpn, manufacturer, category, extends|null}`. Unit sub-symbols are never returned. `warnings[]` (libraries skipped as unreadable, with nickname and reason).
- **Side effects:** none (may fill a revision-keyed cache).
- **Errors:** `invalid_argument` (empty query, bad limit).
- **KiCad versions:** `.kicad_symdir` libraries are searched on every version.
- **Aliases:** none.
- **Notes:** Scoring is global (every candidate is scored before cutting to `limit`) and includes keywords. `fields: name` matches names only. Directory libraries are searched too.
- **Scenarios:** SC-LIB-023, SC-LIB-024, SC-LIB-027.

### `list_library_footprints`
- **Toolset:** libraries · **Access:** read · **Board access class:** n/a
- **Annotations:** readOnlyHint true, destructiveHint false, idempotentHint true, openWorldHint false
- **Purpose:** List the footprints in one footprint library, sorted, optionally filtered, with a cap.
- **Input:**
  | Field | Type | Req | Default | Notes |
  |---|---|---|---|---|
  | `library` | string | yes | — | Nickname or `.pretty` directory path. |
  | `project` | string | no | — | For nickname resolution. |
  | `filter` | string | no | — | Same matching rules as `search_footprints.query`. |
  | `limit` | int ≥1 | no | 100 | Applied after filtering. |
- **Output:** `library` (nickname or null), `path`, `count` (returned), `total` (matches before cap), `truncated`, `footprints: string[]` (names without `.kicad_mod`, sorted case-insensitively, ties by byte order).
- **Side effects:** none.
- **Errors:** `not_found` (unknown nickname; directory missing); `invalid_argument` (path is not a directory or not `.pretty`; `limit` < 1 or not an integer).
- **KiCad versions:** none specific.
- **Aliases:** none.
- **Notes:** Both paths and nicknames are accepted. An unknown library is `not_found`, never an empty success.
- **Scenarios:** SC-LIB-008.

### `list_library_symbols`
- **Toolset:** libraries · **Access:** read · **Board access class:** n/a
- **Purpose:** List the top-level symbols of one symbol library, optionally with their metadata.
- **Annotations:** readOnlyHint true, destructiveHint false, idempotentHint true, openWorldHint false
- **Input:**
  | Field | Type | Req | Default | Notes |
  |---|---|---|---|---|
  | `library` | string | yes | — | Nickname, `.kicad_sym` file or `.kicad_symdir` directory. |
  | `project` | string | no | — | For nickname resolution. |
  | `filter` | string | no | — | Case-insensitive substring of the name; `*` wildcard. |
  | `include_metadata` | bool | no | false | Add the metadata fields below per symbol. |
  | `limit` | int ≥1 | no | 100 | |
- **Output:** `library`, `path`, `layout` (`file`|`directory`), `format_version`, `count`, `total`, `truncated`, `symbols[]`: names (strings) when `include_metadata` is false, else `{name, extends|null, value, description, keywords, footprint, datasheet, lcsc, mpn, manufacturer, unit_count, pin_count, power: bool}`. Sorted case-insensitively. Only direct children of the library root are symbols (structural parse), so names beginning with `_` or written on a line with other content are included and unit sub-symbols are never listed.
- **Side effects:** none.
- **Errors:** `not_found` (unknown nickname, with `available_count` and a hint to call `list_symbol_libraries`; file missing); `invalid_argument` (not a symbol library: root is not `kicad_symbol_lib`; unparseable, with position).
- **KiCad versions:** none specific.
- **Aliases:** `list_symbols_in_library`, `list_library_symbols`.
- **Notes:** An unparseable library is `invalid_argument`, never an empty list.
- **Scenarios:** SC-LIB-025, SC-LIB-050.

### `get_footprint_info`
- **Toolset:** libraries · **Access:** read · **Board access class:** n/a
- **Annotations:** readOnlyHint true, destructiveHint false, idempotentHint true, openWorldHint false
- **Purpose:** Describe one library footprint: metadata, attributes, pads, layers, courtyard extents, 3D models, and optionally its graphics.
- **Input:**
  | Field | Type | Req | Default | Notes |
  |---|---|---|---|---|
  | `footprint` | string | yes | — | `.kicad_mod` path, or `Lib:Name`, or a bare name together with `library`. |
  | `library` | string | no | — | Nickname or `.pretty` path. If `footprint` is a lib id with a different nickname → `invalid_argument`. |
  | `project` | string | no | — | Adds the project table. |
  | `include_pads` | bool | no | false | |
  | `include_graphics` | bool | no | false | |
  | `graphics_layer` | string | no | — | Canonical KiCad layer name; implies `include_graphics` and filters to that layer. |
- **Output:** `name` (from the file), `library`, `lib_id`, `path`, `format_version`, `description`, `tags: string[]`, `attributes: {type: smd|through_hole|unspecified, board_only, exclude_from_pos_files, exclude_from_bom, allow_missing_courtyard, dnp}`, `net_tie_pad_groups: string[]`, `pad_count`, `pad_numbers: string[]` (distinct, file order), `layers: string[]` (sorted set of every layer named), `has_courtyard` (any F.CrtYd or B.CrtYd item), `courtyard: {front: {min_x,min_y,max_x,max_y,width,height}|null, back: …|null}` (bounding box of all courtyard primitives of each side, arcs and circles by their true extents), `models[]: {path, offset{x,y,z}, scale{x,y,z}, rotate{x,y,z}, hidden}`, `has_3d_model`, `coordinate_space: "footprint_local"`. With pads: `pads[]: {number, type: smd|thru_hole|np_thru_hole|connect, shape, x, y, rotation, size{w,h}, drill: null|{shape: circle|oval, w, h, offset{x,y}}, layers[], roundrect_rratio|null, zone_connect: inherited|solid|thermal|none, uuid|null}`. With graphics: `graphic_count`, `graphics[]` in the same vocabulary as `set_footprint_graphics` items plus `layer` and `item_id` (UUID, or `index:<n>` when the item has none); Bezier curves appear as `type: "curve"` with `points` (read-only type).
- **Side effects:** none.
- **Errors:** `not_found` (file missing; nickname unknown, listing up to 20 known nicknames and the directories tried; footprint not in the library); `invalid_argument` (not a footprint file; unknown `graphics_layer`; lib id / `library` mismatch; a pad without a readable position).
- **KiCad versions:** reads 9 and 10 footprint formats; unknown tokens are ignored for reporting.
- **Aliases:** none.
- **Notes:** A parse failure is `invalid_argument`, never a success with minimal info. Courtyard covers both sides and all primitive kinds.
- **Scenarios:** SC-LIB-009.

### `get_symbol_info`
- **Toolset:** libraries · **Access:** read · **Board access class:** n/a
- **Annotations:** readOnlyHint true, destructiveHint false, idempotentHint true, openWorldHint false
- **Purpose:** Return one symbol's properties, units and pins, with derived (`extends`) symbols flattened.
- **Input:**
  | Field | Type | Req | Default | Notes |
  |---|---|---|---|---|
  | `symbol` | string | yes | — | `Lib:Name`, or a bare `Name` (every library searched in effective table order, then stock libraries; first exact, case-sensitive match wins). |
  | `library` | string | no | — | Path or nickname, to look up `Name` in one library (needed for libraries not in any table). |
  | `project` | string | no | — | |
  | `include_pins` | bool | no | true | |
- **Output:** `lib_id`, `name`, `library`, `path` (file holding the symbol, a shard for directory libraries), `extends_chain: string[]` (parent first), `properties: {name: value}` (all, child overriding parent), `property_details[]: {name, value, x, y, angle, hidden}`, the record fields `value, description, keywords, footprint, footprint_filters[], datasheet, lcsc, mpn, manufacturer`, `reference_prefix`, `unit_count`, `body_styles` (1 or 2 when a De Morgan alternate exists), `power: bool`, `in_bom`, `on_board`, `pin_count`, `pins[]` (same shape as `list_symbol_pins`), `coordinate_space: "symbol_local_y_up"`, `also_found_in: string[]` (other libraries holding the same bare name, when a bare name was used).
- **Side effects:** none.
- **Errors:** `invalid_argument` (malformed lib id); `not_found` (library not found anywhere; symbol not in library, with `suggestions` of up to 5 nearest names, A-LIB-04). A cyclic or missing parent is not an error: the chain stops and a warning `extends_unresolved` names the missing parent.
- **KiCad versions:** none specific.
- **Aliases:** none.
- **Notes:** Bare names are allowed, with `also_found_in` to expose ambiguity. Pins and properties are returned together.
- **Scenarios:** SC-LIB-026.

### `list_symbol_pins`
- **Toolset:** libraries · **Access:** read · **Board access class:** n/a
- **Annotations:** readOnlyHint true, destructiveHint false, idempotentHint true, openWorldHint false
- **Purpose:** Read the pins (number, name, electrical type, style, unit, position) of one or many library symbols, with each symbol's pin envelope and body box. Used before placing and wiring.
- **Input:**
  | Field | Type | Req | Default | Notes |
  |---|---|---|---|---|
  | `symbol` | string | one of | — | `Lib:Name`. A bare name is `invalid_argument`. |
  | `symbols` | string[] (1..200) | one of | — | Many symbols; per-item results. |
  | `project` | string | no | — | `.kicad_pro`, its directory, or any file inside the project (nearest `.kicad_pro` ancestor is used). |
  | `compact` | bool | no | false | For two-pin symbols whose pins are both `passive`, drop positions and keep only `{number, name, type}` per pin. Pin identity is never dropped. |
- **Output:** single form: `{lib_id, pin_count, pins[], pin_envelope, body_bbox, coordinate_space: "symbol_local_y_up"}`. Batch form: `results: {lib_id: {…same…} | {error: {kind, message, suggestions[]}}}`, `outcome` (`complete` | `partial` | `failed`). `pins[]`: `{number, name, type, style, unit (0 = common to all units), body_style (1|2), x, y, angle, length, hidden, alternates: [{name, type, style}]}`, ordered per A-LIB-10. `pin_envelope`: bounding box of connection points padded by 1.27 mm `{x_min,y_min,x_max,y_max,width,height}` or null. `body_bbox`: bounding box of the drawn body graphics of all units (null when none).
- **Side effects:** none.
- **Errors:** single form: `invalid_argument` (bare name), `not_found` (library or symbol, with `suggestions`: nearest symbol names in that library, or nearest nicknames). Batch form: `isError: true` with kind `not_found` only when every item failed; the per-item errors are kept in the error details.
- **KiCad versions:** alternates (pin alternate functions) reported on any version.
- **Aliases:** `batch_list_symbol_pins`.
- **Notes:** Batch reads are part of this tool. Compact mode never drops pin numbers or names, so polarised parts (LEDs, diodes, polarised capacitors) keep their pin identity. Per-symbol errors and suggestions are kept even when every item fails. One resolver serves all tools (A-LIB-03), so pin lookup sees exactly what search sees.
- **Scenarios:** SC-LIB-028, SC-LIB-029.

### `find_duplicate_symbols`
- **Toolset:** libraries · **Access:** read · **Board access class:** n/a
- **Annotations:** readOnlyHint true, destructiveHint false, idempotentHint true, openWorldHint false
- **Purpose:** Find groups of symbols in one library that are probably the same part under different names, count their placements in given schematics, and suggest which to keep.
- **Input:**
  | Field | Type | Req | Default | Notes |
  |---|---|---|---|---|
  | `library` | string | yes | — | `.kicad_sym`, `.kicad_symdir` or nickname. |
  | `match_by` | enum[] of `mpn`,`supplier`,`value_footprint`,`graphics`,`name` | no | `["mpn","value_footprint"]` | |
  | `schematics` | string[] | no | — | `.kicad_sch` files or directories (recursive; autosave files, dot-directories and `*-backups` directories skipped unless named explicitly). |
  | `library_nicknames` | string[] | no | derived | Nicknames whose `lib_id`s count as this library; replaces the derived set (file stem plus every nickname in a `sym-lib-table` beside a scanned sheet that resolves to this library). |
  | `min_group_size` | int | no | 2 | Values below 2 become 2. |
  | `ignore_case` | bool | no | true | Not applied to `graphics`. |
- **Output:** `library`, `symbol_count`, `sheets_scanned[]`, `missing_paths[]`, `library_nicknames[]`, `nicknames_seen[]`, `sheet_instances: {sheet: count}` (only sheets used more than once), `match_by`, `group_count`, `duplicate_symbol_count` (Σ(size−1)), `groups[]` (size desc, then first member name): `{size, matched_by[], evidence[]: {strategy, key, members[]}, suggested_keep, keep_reason: only_one_in_use|most_used|none_used_most_complete, unused_members[], members[]: {name, value, footprint, datasheet, description, mpn, mpn_property, extends, pin_count, usage_count, used_in[]}}`. `warnings[]` include `missing_paths` ("do not retire symbols on the strength of this report") and nickname mismatches.
- **Side effects:** none.
- **Errors:** `invalid_argument` (unknown `match_by` value, listing valid ones; non-integer `min_group_size`; root not `kicad_symbol_lib`); `not_found` (library). An empty library is success with 0 symbols.
- **KiCad versions:** none specific.
- **Aliases:** none.
- **Algorithm:** A-LIB-12.
- **Scenarios:** SC-LIB-036, SC-LIB-037, SC-LIB-038.

---

## Toolset `library_authoring` (write)

### `register_footprint_library`
- **Toolset:** library_authoring · **Access:** write-file · **Board access class:** n/a
- **Annotations:** readOnlyHint false, destructiveHint false, idempotentHint true, openWorldHint false
- **Purpose:** Add (or update) a row for a `.pretty` directory in the project or global `fp-lib-table`.
- **Input:**
  | Field | Type | Req | Default | Notes |
  |---|---|---|---|---|
  | `library_path` | string | yes | — | Must end `.pretty` (no silent renaming). May not exist yet (warning `library_missing`). |
  | `nickname` | string | no | directory stem | Name validity rules apply. |
  | `scope` | enum `project`\|`global` | no | `project` | |
  | `project` | string | cond. | — | Required for project scope (no default to the library's parent). |
  | `description` | string | no | `""` | |
  | `replace_existing` | bool | no | false | Rewrite the URI of an existing row with this nickname. |
  | `expected_revision` | string | no | — | Of the table file. |
- **Output:** `nickname`, `scope`, `table` (path), `uri` (as written), `requested_path`, `state`: `inserted`|`unchanged`|`updated`, `existing_uri` (when a row was already present), `repaired_table_root` (bool), `created_table` (bool), `revision`, `changed`, `warnings[]`.
- **Side effects:** project scope: creates the project `fp-lib-table` if absent (KiCad table version 7) or edits it; global scope: edits the existing global table only. URI chosen per A-LIB-05. Row written: `name`, `type "KiCad"`, `uri`, `options ""`, `descr`. Nothing written when the result would be byte-identical.
- **Errors:** `invalid_argument` (bad suffix; project scope without `project`; `project` neither a directory nor a `.kicad_pro`; nickname appears more than once in the table; invalid nickname; existing row has no `uri` when replacing); `not_found` (global scope and no user global table exists: message says to start KiCad once so it creates its table, or use project scope); `path_not_allowed` (global table outside allowed roots); `conflict` (revision mismatch, lock file).
- **KiCad versions:** table version 7 on 9 and 10.
- **Aliases:** none.
- **Notes:** A missing global table is refused, because creating it would make KiCad skip its first-run setup. "Already registered" is decided by parsing rows (nickname match), not by a text search. Existing nickname with a different URI and no `replace_existing` → `unchanged` plus `existing_uri` and warning `nickname_points_elsewhere`.
- **Scenarios:** SC-LIB-004, SC-LIB-017, SC-LIB-018, SC-LIB-020, SC-LIB-021, SC-LIB-022.

### `register_symbol_library`
- **Toolset:** library_authoring · **Access:** write-file · **Board access class:** n/a
- **Annotations:** readOnlyHint false, destructiveHint false, idempotentHint true, openWorldHint false
- **Purpose:** Add (or update) a row for a `.kicad_sym` file or `.kicad_symdir` directory in the project or global `sym-lib-table`.
- **Input:** as `register_footprint_library`, with `library_path` ending `.kicad_sym` or `.kicad_symdir`; nickname default is the stem.
- **Output / side effects / errors:** as `register_footprint_library`, on `sym-lib-table`. A table whose root names the other kind (`fp_lib_table` in a `sym-lib-table`) is repaired to the correct root (`repaired_table_root: true`), because KiCad ignores such a table.
- **KiCad versions:** `.kicad_symdir` rows on KiCad 9 produce warning `symdir_requires_kicad_10` when the project is KiCad 9 format.
- **Aliases:** none.
- **Notes:** As for footprints. Revision-keyed caches make the row visible immediately.
- **Scenarios:** SC-LIB-019, SC-LIB-027.

### `remove_library_table_entry`
- **Toolset:** library_authoring · **Access:** write-file · **Board access class:** n/a
- **Annotations:** readOnlyHint false, destructiveHint true, idempotentHint false, openWorldHint false
- **Purpose:** Delete one or more rows from a library table by nickname.
- **Input:** table addressing (`table_type` required, `scope`, `project`, `table_path`, as `list_library_table`) plus:
  | Field | Type | Req | Default | Notes |
  |---|---|---|---|---|
  | `nicknames` | string[] (≥1) | yes | — | Exact, case-sensitive. |
  | `dry_run` | bool | no | false | Validate and report without writing. |
  | `expected_revision` | string | no | — | |
- **Output:** `table_path`, `table_type`, `dry_run`, `removed[]` (rows as in `list_library_table`), `not_found[]`, `table_references_removed[]`, `referenced_library_count`, `remaining_count`, `revision`, `changed`, `warnings[]` (`table_reference_removed`: "N libraries in the referenced table become unregistered").
- **Side effects:** removes each row; a row on its own line(s) is removed with its whole line(s); line endings kept. Dry run runs the same post-edit parse check.
- **Errors:** `not_found` (none of the nicknames exist; lists present nicknames); `invalid_argument` (empty list; edited text would not parse, nothing written); table addressing errors; `conflict`.
- **KiCad versions:** none specific.
- **Aliases:** none.
- **Notes:** No backup folder (owner question). Partial match succeeds with `not_found` listing the rest.
- **Scenarios:** SC-LIB-012, SC-LIB-013, SC-LIB-014.

### `set_library_table_uri`
- **Toolset:** library_authoring · **Access:** write-file · **Board access class:** n/a
- **Annotations:** readOnlyHint false, destructiveHint false, idempotentHint true, openWorldHint false
- **Purpose:** Point an existing table row at a different location, keeping nickname, type, options and description.
- **Input:** table addressing plus `nickname` (string, req), `uri` (string, req; written verbatim including `${VAR}`; backslashes and quotes escaped for S-expressions), `dry_run` (bool, default false), `expected_revision`.
- **Output:** `table_path`, `table_type`, `dry_run`, `nickname`, `previous_uri`, `uri`, `resolved_path|null`, `exists`, `revision`, `changed`, `warnings[]` (`target_missing` when nothing exists at the resolved path).
- **Side effects:** replaces only the `uri` child of that row.
- **Errors:** `not_found` (nickname absent, lists present ones); `invalid_argument` (empty uri; row has no `uri`; edit would not parse; nickname occurs twice); addressing errors; `conflict`.
- **KiCad versions:** none specific.
- **Aliases:** none.
- **Scenarios:** SC-LIB-015.

### `create_symbol`
- **Toolset:** library_authoring · **Access:** write-file · **Board access class:** n/a
- **Annotations:** readOnlyHint false, destructiveHint false (true when `overwrite`), idempotentHint false, openWorldHint false
- **Purpose:** Generate a schematic symbol (auto-sized rectangle, standard logic/op-amp glyph, or caller-drawn body; single or multi-unit, with an optional shared power unit) and add it to a symbol library, creating the library if needed.
- **Input:**
  | Field | Type | Req | Default | Notes |
  |---|---|---|---|---|
  | `library` | string | yes | — | `.kicad_sym` file (created with parents if missing) or existing `.kicad_symdir` (a new shard `<name>.kicad_sym` is created). Other suffixes: `invalid_argument`. |
  | `name` | string | yes | — | Name validity rules. |
  | `reference_prefix` | string | no | `U` | |
  | `value` | string | no | `name` | |
  | `footprint` | string | no | `""` | Default footprint lib id. |
  | `datasheet` | string | no | `""` | `~` stored as empty. |
  | `description` | string | no | `""` | |
  | `keywords` | string | no | — | Written as `ki_keywords` when given. |
  | `footprint_filters` | string[] | no | — | Written as `ki_fp_filters` (space-joined). |
  | `properties` | object {name: string} | no | — | Extra hidden properties (e.g. `MPN`, `Manufacturer`, `LCSC`); reserved names (`Reference`, `Value`, `Footprint`, `Datasheet`, `Description`) refused here. |
  | `in_bom`, `on_board` | bool | no | true | |
  | `exclude_from_sim` | bool | no | false | |
  | `power` | bool | no | false | Marks a power symbol (global net label symbol). |
  | `show_pin_names`, `show_pin_numbers` | bool | no | true | |
  | `pin_name_offset` | number | no | 1.016 | mm. |
  | `glyph` | enum `rectangle`\|`opamp`\|`buffer`\|`inverter`\|`schmitt`\|`schmitt_inverter`\|`and`\|`nand`\|`or`\|`nor`\|`xor`\|`xnor` | no | `rectangle` | Single-unit body. |
  | `graphics` | Graphic[] | no | — | Custom body; disables the automatic body. Not allowed together with `units`. |
  | `pins` | Pin[] | one of | — | Single-unit symbol. |
  | `units` | Unit[] | one of | — | Multi-unit symbol; replaces `pins`. |
  | `power_pins` | Pin[] | no | — | With `units` (or with a triangular glyph): placed in one extra final unit. |
  | `overwrite` | bool | no | false | Replace an existing symbol of the same name (structural replacement in place). |
  | `expected_revision` | string | no | — | Of the library (or symdir). |

  **Pin:** `number` (string; numbers converted), `name` (string; `~` or empty = unnamed, written empty), `type` (pin type token, required), `style` (style token, default `line`), `x`, `y` (number, optional together; connection point), `angle` (0|90|180|270, default by auto layout or 0), `length` (mm, default 2.54), `hidden` (bool, default false), `alternates` (optional `[{name, type, style}]`).
  **Unit:** `pins` (Pin[], required), `glyph` (optional, as above), `graphics` (optional Graphic[]).
  **Graphic:** `{type: "line", start{x,y}, end{x,y}, stroke_width, fill?}` | `{type: "arc", start, mid, end, stroke_width, fill?}` | `{type: "rect", start, end, stroke_width, fill}` | `{type: "circle", center, radius>0, stroke_width, fill}` | `{type: "poly", points[≥2], stroke_width, fill}`. `fill` ∈ `none` | `outline` | `background` (default `background` for rect, `none` otherwise). `stroke_width` default 0.254. Unknown properties rejected.
- **Output:** `symbol`, `library`, `path` (file written), `format_version`, `unit_count`, `power_pin_count`, `units[]: {unit, glyph_used, pins[]: {number, name, type, style, x, y, angle, length, requested?: {x, y}}}` (`requested` present when the final position differs from the supplied one), `body: {min_x,min_y,max_x,max_y}` per unit, `replaced` (bool), `revision`, `changed`, `warnings[]` (`glyph_fallback` with reason, `unknown_glyph`, `pins_displaced`, `style_alias`, `power_unit_split`, `kicad9_format`, `field_dropped_for_format`).
- **Side effects:** library created (KiCad 10 format; KiCad 9 when inside a KiCad 9 project, A-LIB-15) or edited by inserting the symbol as the last child of the library root. Symbol written with in_bom/on_board as given, Reference and Value visible (Reference 2.54 mm above the body top, Value 2.54 mm below the body bottom), other properties hidden; 1.27 mm text. Units named `<name>_<unit>_<body_style>`: a single-unit symbol's body graphics in `<name>_0_1` and pins in `<name>_1_1`; multi-unit symbols use `<name>_<n>_1` for each unit. Existing library format version is kept (never bumped).
- **Errors:** `invalid_argument` (bad pin type, with hint `no_connect` when `not_connected`/`nc` was given; bad style; malformed nested items, indexed like `units[1].pins[0].type`; neither `pins` nor `units`; both; top-level `graphics` with `units`; `graphics` with pins lacking `x`/`y`; two different pin numbers resolving to the same point in one unit; `power_pins` without `units` or a triangular glyph; bad suffix; invalid name). All raised before any I/O. `conflict` (symbol name exists and `overwrite` false, `reason: exists`; revision mismatch; lock file).
- **KiCad versions:** 10 baseline format; 9 format for KiCad 9 projects or existing 9 libraries.
- **Aliases:** none.
- **Notes:** Duplicate names are refused unless `overwrite`. The existing file version is kept (DECISIONS). A `falling_edge_clock` style is written as `edge_clock_high` with a warning, because the literal token breaks libraries. Algorithms: A-LIB-07, A-LIB-08, A-LIB-15.
- **Scenarios:** SC-LIB-041 … SC-LIB-049.

### `delete_symbol`
- **Toolset:** library_authoring · **Access:** write-file · **Board access class:** n/a
- **Annotations:** readOnlyHint false, destructiveHint true, idempotentHint false, openWorldHint false
- **Purpose:** Remove a top-level symbol (with all its units) from a library.
- **Input:** `library` (string, req; file, symdir or nickname), `name` (string, req), `cascade` (bool, default false: also delete symbols that `extends` it, transitively), `expected_revision`.
- **Output:** `library`, `deleted[]` (names), `revision`, `changed`.
- **Side effects:** removes the symbol block structurally (whatever its indentation or line layout) plus the whitespace line it occupied; for a symdir, deletes the shard file.
- **Errors:** `not_found` (library; symbol); `plan_blocked` (other symbols extend it and `cascade` is false; `reasons` lists them); `conflict`.
- **KiCad versions:** none specific.
- **Aliases:** none.
- **Notes:** Matching is structural, so it works whatever the file's indentation. Dependent derived symbols are never left dangling silently.
- **Scenarios:** SC-LIB-050.

### `rename_symbol`
- **Toolset:** library_authoring · **Access:** write-file · **Board access class:** n/a
- **Annotations:** readOnlyHint false, destructiveHint false, idempotentHint false, openWorldHint false
- **Purpose:** Rename a symbol inside its library: the top-level name, its unit names, and `extends` references from other symbols in the same library.
- **Input:** `library` (req), `old_name` (req), `new_name` (req), `update_value` (bool, default true: when the Value property equals `old_name`, set it to `new_name`), `expected_revision`.
- **Output:** `library`, `old_name`, `new_name`, `units_renamed`, `extends_updated`, `value_updated` (bool), `revision`, `changed`, `warnings[]` (`schematics_not_updated`: placed `lib_id`s are not changed; use `remap_symbol_lib_ids`).
- **Side effects:** rewrites only the affected name tokens; for a symdir, renames the shard file too (atomic stage then rename).
- **Errors:** `not_found` (library, old name); `conflict` (`new_name` already exists, `reason: exists`); `invalid_argument` (invalid new name).
- **KiCad versions:** none specific.
- **Aliases:** none.
- **Scenarios:** SC-LIB-052.

### `copy_symbol`
- **Toolset:** library_authoring · **Access:** write-file · **Board access class:** n/a
- **Annotations:** readOnlyHint false, destructiveHint false (true with `overwrite`), idempotentHint false, openWorldHint false
- **Purpose:** Copy one symbol from a source library into a target library (created if missing), optionally renaming it.
- **Input:**
  | Field | Type | Req | Default | Notes |
  |---|---|---|---|---|
  | `source_library` | string | yes | — | File, symdir or nickname. |
  | `symbol` | string | yes | — | Top-level name. |
  | `target_library` | string | yes | — | `.kicad_sym` (created if missing) or existing `.kicad_symdir`. |
  | `new_name` | string | no | — | Renames name, units and (if equal to the old name) Value. |
  | `include_parents` | enum `copy`\|`flatten`\|`none` | no | `copy` | For derived symbols: `copy` copies missing ancestors too; `flatten` writes a standalone symbol with the parent body and pins merged in; `none` copies as is and fails if the parent is missing in the target. |
  | `overwrite` | bool | no | false | |
  | `expected_revision` | string | no | — | Of the target. |
- **Output:** `symbol`, `copied[]` (names written, ancestors included), `source_library`, `target_library`, `created_library` (bool), `revision`, `changed`.
- **Side effects:** target created in KiCad 10 format (A-LIB-15) or edited; the copied block keeps source tokens; if the source format is newer than the target's, `invalid_argument` (`reason: source_newer_than_target`).
- **Errors:** `not_found` (source, symbol); `conflict` (name exists in target and not `overwrite`); `plan_blocked` (`include_parents: none` and parent missing in target); `invalid_argument`.
- **KiCad versions:** copying a KiCad 10 symbol into a KiCad 9 library is refused (see above).
- **Aliases:** `import_symbol`.
- **Notes:** The name avoids confusion with importing foreign formats.
- **Scenarios:** SC-LIB-053.

### `export_symbol`
- **Toolset:** library_authoring · **Access:** write-file · **Board access class:** n/a
- **Annotations:** readOnlyHint false, destructiveHint false (true with `overwrite`), idempotentHint true, openWorldHint false
- **Purpose:** Write one symbol out as a new standalone single-symbol `.kicad_sym` file (for sharing).
- **Input:** `library` (req), `symbol` (req), `output` (req, `.kicad_sym` path), `overwrite` (bool, default false), `flatten_derived` (bool, default true: merge parents so the file is self-contained).
- **Output:** `symbol`, `output`, `format_version` (the source library's), `flattened` (bool), `revision`, `changed`.
- **Side effects:** creates (or with `overwrite` replaces) `output`, using the source library's format version, LF line endings.
- **Errors:** `not_found`; `conflict` (`output` exists and not `overwrite`); `invalid_argument` (bad suffix).
- **KiCad versions:** none specific.
- **Aliases:** none.
- **Scenarios:** SC-LIB-054.

### `set_symbol_property`
- **Toolset:** library_authoring · **Access:** write-file · **Board access class:** n/a
- **Annotations:** readOnlyHint false, destructiveHint false, idempotentHint true, openWorldHint false
- **Purpose:** Add, update or remove a property on a library symbol (for example Manufacturer, MPN, LCSC), on the top-level symbol only.
- **Input:**
  | Field | Type | Req | Default | Notes |
  |---|---|---|---|---|
  | `library` | string | yes | — | File, symdir or nickname. |
  | `symbol` | string | yes | — | Top-level name (unit names refused). |
  | `name` | string | yes | — | Property key. |
  | `value` | string | cond. | — | Required unless `remove`. |
  | `x`, `y` | number | no | new: 0,0; existing: unchanged | mm, symbol-local. Setting a position resets the property's angle to 0. |
  | `hidden` | bool | no | new: true for non-mandatory properties; existing: unchanged | |
  | `remove` | bool | no | false | Delete the property. Mandatory properties (`Reference`, `Value`, `Footprint`, `Datasheet`, `Description`) cannot be removed. |
  | `expected_revision` | string | no | — | |
- **Output:** `library`, `symbol`, `property`, `action`: `added`|`updated`|`removed`|`unchanged`, `value` (read back), `hidden`, `revision`, `changed`.
- **Side effects:** a new property is inserted after the symbol's last existing property (before its first unit), copying the file's indentation; an existing property keeps every child (font, justification) verbatim except those changed. All hide markers of that property (legacy bare `hide`, `(hide yes)` in effects, property-level) are normalised to the form the file's format version uses. A default 1.27 mm effects block is added only when the property has none.
- **Errors:** `not_found` (library, symbol, property for `remove`); `invalid_argument` (missing `value`; removing a mandatory property; edit would change the file's structure outside the property, checked by re-parsing); `conflict`.
- **KiCad versions:** hide marker form follows the file version.
- **Aliases:** `add_symbol_property`.
- **Notes:** Renamed to `set_` because it updates as well as adds; `remove` added.
- **Scenarios:** SC-LIB-051.

### `set_symbol_pin_type`
- **Toolset:** library_authoring · **Access:** write-file · **Board access class:** n/a
- **Annotations:** readOnlyHint false, destructiveHint false, idempotentHint true, openWorldHint false
- **Purpose:** Change the electrical type and/or graphic style of selected pins across a symbol library, e.g. fixing imported symbols whose pins are all `unspecified`.
- **Input:**
  | Field | Type | Req | Default | Notes |
  |---|---|---|---|---|
  | `library` | string | yes | — | `.kicad_sym`, `.kicad_symdir` or nickname. |
  | `type` | pin type | one of type/style | — | |
  | `style` | pin style | one of type/style | — | |
  | `symbols` | string[] | no | all | Top-level names; unit names refused. |
  | `pin_numbers` | string[] | no | — | |
  | `pin_names` | string[] | no | — | Exact match. |
  | `from_type` | pin type | no | — | Only pins currently of this type. |
  | `dry_run` | bool | no | true | Plan/apply. |
  | `expected_plan_revision` | string | cond. | — | Required when `dry_run: false`. |
- **Output:** `library`, `dry_run`, `plan_revision`, `change_count` (true total), `already_correct`, `symbols_changed[]`, `changes[]` (at most 200: `{symbol, unit, number, name, from_type, to_type, from_style, to_style}`), `changes_truncated`, `missing_symbols[]`, `symbols_without_own_pins[]` (with `parent` for derived ones: edit the parent instead), `missing_pin_numbers[]`, `missing_pin_names[]`, `message` explaining a zero-change result (checked in order: missing symbols; pinless/derived symbols; already correct; no such numbers/names; no filter matched), `revision`, `changed`.
- **Side effects:** on apply, only the type/style tokens of matching pins change; every other byte (names, descriptions, `alternate` definitions) is untouched (A-LIB-11). For a symdir, only shards with changes are rewritten.
- **Errors:** `invalid_argument` (neither type nor style; invalid token, with `valid_types` / `valid_styles`; root not `kicad_symbol_lib`; a pin form with unbalanced parentheses); `not_found` (library); `stale_target` (plan revision mismatch); `internal_error` (post-edit check finds the (symbol, unit) sequence of pins changed; nothing written); `conflict`.
- **KiCad versions:** none specific.
- **Aliases:** none.
- **Notes:** Bulk library rewrite uses plan/apply (default dry run); no backup folder; `.kicad_symdir` supported.
- **Scenarios:** SC-LIB-030 … SC-LIB-035.

### `repair_flat_symbols`
- **Toolset:** library_authoring · **Access:** write-file · **Board access class:** n/a
- **Annotations:** readOnlyHint false, destructiveHint false, idempotentHint true, openWorldHint false
- **Purpose:** Find "flat" symbols (pins and graphics directly under the top-level symbol, no unit sub-symbol, typical of some vendor downloads) and, on apply, move their drawable children into a `<base>_1_1` unit so every parser accepts them. Works on a `.kicad_sym` library or on the embedded `lib_symbols` block of a `.kicad_sch`.
- **Input:** `path` (string, req; `.kicad_sym` or `.kicad_sch`), `dry_run` (bool, default true), `expected_plan_revision` (required when applying).
- **Output:** `path`, `dry_run`, `plan_revision`, `flat_symbols[]`, `repaired[]`, `skipped[]: {name, reason: has_units|derived|no_drawables}`, `revision`, `changed`.
- **Side effects:** for each flat symbol, its drawable children (`pin`, `rectangle`, `polyline`, `circle`, `arc`, `text`, `bezier`, `text_box`) are moved, in their original order, into a new child `(symbol "<base>_1_1" …)` placed after the symbol's last non-drawable child; properties and other non-drawable children stay direct children. `<base>` is the symbol name after any `Lib:` prefix. Bytes outside the moved spans are unchanged. Rendering in KiCad is identical before and after.
- **Errors:** `invalid_argument` (suffix; `.kicad_sym` without `kicad_symbol_lib` root; unbalanced S-expression); `not_found`; `not_permitted` (for `.kicad_sch`: KiCad lock file present, `reason: file_open_in_kicad`); `conflict` (revision mismatch); `stale_target`. A `.kicad_sch` with no `lib_symbols` is success with nothing to do.
- **KiCad versions:** none specific.
- **Aliases:** none.
- **Notes:** Properties are kept outside the new unit. Algorithm A-LIB-13.
- **Scenarios:** SC-LIB-039, SC-LIB-040.

### `create_footprint`
- **Toolset:** library_authoring · **Access:** write-file · **Board access class:** n/a
- **Annotations:** readOnlyHint false, destructiveHint false (true with `overwrite`), idempotentHint false, openWorldHint false
- **Purpose:** Write a new `.kicad_mod` from a pad list, generating courtyard, silkscreen and fabrication outlines, reference/value text and a pin-1 marker (each generated element can be replaced by an explicit rectangle or turned off).
- **Input:**
  | Field | Type | Req | Default | Notes |
  |---|---|---|---|---|
  | `library` | string | yes | — | `.pretty` directory (created with parents if missing). Other suffixes: `invalid_argument`. |
  | `name` | string | yes | — | File `<name>.kicad_mod`; Value text. Name validity rules. |
  | `pads` | Pad[] | yes | — | May be empty (then no outlines are generated). |
  | `description` | string | no | `""` | |
  | `tags` | string[] | no | — | Written space-joined. |
  | `attributes` | string[] | no | derived | Same set as `set_footprint_metadata`; default `smd` if any pad is SMD, else `through_hole` (empty pad list: none). |
  | `body_width`, `body_height` | number | no | — | Both or neither; fab outline and courtyard auto-detect. |
  | `courtyard_clearance` | number ≥0 | no | — | Overrides all clearance rules. |
  | `package_type` | enum `smd`\|`through_hole`\|`small`\|`bga` | no | — | Clearance class. |
  | `courtyard` | `"auto"` \| `"none"` \| Rect | no | `auto` | Rect drawn on F.CrtYd (stroke default 0.05). |
  | `silkscreen` | `"auto"` \| `"none"` \| Rect | no | `auto` | Rect on F.SilkS (stroke default 0.12). |
  | `fab` | `"auto"` \| `"none"` \| Rect | no | `auto` | Rect on F.Fab (stroke default 0.10). |
  | `pin1_marker` | bool | no | true | Silk dot beside pin 1 and fab chamfer (auto outlines only). |
  | `reference_position`, `value_position` | {x,y} | no | auto | Auto: 1 mm outside courtyard top/bottom. |
  | `models` | Model[] | no | — | 3D models; each `{path, offset{x,y,z}=0, scale{x,y,z}=1, rotate{x,y,z}=0}` (finite numbers; path non-empty, no NUL). |
  | `overwrite` | bool | no | false | Replace an existing file. |
  | `expected_revision` | string | no | — | Of the existing file, when overwriting. |

  **Pad:** `number` (string, req), `type` (`smd`|`thru_hole`|`np_thru_hole`, req), `shape` (`rect`|`oval`|`circle`|`roundrect`; default `rect` for SMD, `circle` for holes), `x`, `y` (req), `width`, `height` (req, >0), `rotation` (deg, default 0, normalised to [0,360)), `drill` (number >0, or `{w,h}` oval slot; required and >0 for `thru_hole`/`np_thru_hole`, refused for `smd`), `roundrect_rratio` (0..0.5, default 0.25, only for roundrect), `layers` (non-empty array from `F.Cu`, `B.Cu`, `*.Cu`, `F.Paste`, `B.Paste`, `F.Mask`, `B.Mask`, `*.Mask`; written in KiCad layer order; default SMD `F.Cu F.Paste F.Mask`, holes `*.Cu *.Mask`).
  **Rect:** `{x1, y1, x2, y2, stroke_width?}` (all four required).
- **Output:** `footprint`, `path`, `format_version`, `pad_count`, `attributes[]`, `courtyard: {clearance, rule: explicit|package_type|thru_hole|small_body|default, bbox}|null`, `silkscreen_bbox|null`, `fab_bbox|null`, `pin1_marked`, `pin1_pad`, `model_count`, `revision`, `changed`.
- **Side effects:** writes `<library>/<name>.kicad_mod` in KiCad 10 footprint format (create-new atomic write; replace only with `overwrite`). Every element gets a fresh UUID. Reference `REF**` on F.SilkS, Value on F.Fab, hidden Datasheet/Description properties, 1 mm text, 0.15 mm stroke. Pads written in input order. Geometry per A-LIB-09 (rotated pads included in the envelope).
- **Errors:** `invalid_argument` (per-field, indexed like `pads[2].width`; invalid layer; empty layers; rratio out of range; hole pad without drill; body size given singly; bad suffix; invalid name) before any I/O; `conflict` (file exists and not `overwrite`, `reason: exists`; revision mismatch).
- **KiCad versions:** written in 10 format; when `library` already contains footprints all in KiCad 9 format, write 9 format with warning `kicad9_format` (keeps a KiCad 9 library loadable).
- **Aliases:** none.
- **Notes:** Existing files are refused unless `overwrite`. Rotated pads count in the envelope. The footprint attribute is derived from the pads. Pad shape defaults to `rect` for SMD and `circle` for holes.
- **Scenarios:** SC-LIB-055 … SC-LIB-060, SC-LIB-072.

### `create_footprint_from_image`
- **Toolset:** library_authoring · **Access:** write-file · **Board access class:** n/a
- **Annotations:** readOnlyHint false, destructiveHint false (true with `overwrite`), idempotentHint true, openWorldHint false
- **Purpose:** Trace a PNG or JPEG (e.g. a logo) into a board-only silkscreen footprint of filled polygons.
- **Input:**
  | Field | Type | Req | Default | Notes |
  |---|---|---|---|---|
  | `image` | string | yes | — | PNG or JPEG (by content, not extension). |
  | `library` | string | yes | — | `.pretty` directory, created if missing. |
  | `name` | string | yes | — | Name validity rules. |
  | `width` | number (0, 2000] | yes | — | Width of the inked area in mm; height follows aspect ratio. |
  | `threshold` | int 0..255 | no | 128 | Grey level below which a pixel is ink. |
  | `invert` | bool | no | false | Light pixels become ink; transparent pixels never do. |
  | `layer` | `F.SilkS`\|`B.SilkS` | no | `F.SilkS` | `B.SilkS` mirrors horizontally. |
  | `overwrite` | bool | no | false | |
- **Output:** `footprint`, `path`, `width`, `height` (mm), `layer`, `polygon_count`, `vertex_count`, `revision`, `changed`.
- **Side effects:** writes `<library>/<name>.kicad_mod`: attributes `board_only`, `exclude_from_pos_files`, `exclude_from_bom`; hidden Reference `G***` and hidden Value; one filled polygon (stroke 0) per traced outline, centred on the origin. Tracing per A-LIB-14.
- **Errors:** `invalid_argument` (unsupported format; >16 megapixels; no ink pixels, hint to adjust `threshold`/`invert`; >100 000 horizontal runs (too complex); pixel pitch below 2 nm; resulting height >2000 mm; parameter ranges; invalid name); `not_found` (image); `conflict` (exists, not `overwrite`).
- **KiCad versions:** none specific.
- **Aliases:** none.
- **Scenarios:** SC-LIB-071.

### `edit_footprint_pad`
- **Toolset:** library_authoring · **Access:** write-file · **Board access class:** n/a
- **Annotations:** readOnlyHint false, destructiveHint false, idempotentHint true, openWorldHint false
- **Purpose:** Change one pad, or every pad, with a given number in a library `.kicad_mod`.
- **Input:**
  | Field | Type | Req | Default | Notes |
  |---|---|---|---|---|
  | `footprint` | string | yes | — | `.kicad_mod` path or `Lib:Name` (resolved to its file). |
  | `pad` | string | yes | — | Pad number (numbers converted to string). |
  | `match_all` | bool | no | false | Edit every top-level pad with that number; else the first in file order. |
  | `new_number` | string | no | — | Renumber (duplicates allowed). |
  | `shape` | `rect`\|`oval`\|`circle`\|`roundrect` | no | — | To `roundrect`: adds rratio 0.25 if none. From `roundrect`/chamfered: removes shape-specific children. |
  | `width`, `height` | number >0 | no | — | Independent; the other keeps its value. |
  | `x`, `y` | number | no | — | Independent. |
  | `rotation` | number | no | — | Only changed when given. |
  | `drill` | number >0 \| {w,h} | no | — | Replaces or adds. |
  | `roundrect_rratio` | 0..0.5 | no | — | Only for roundrect pads (after any shape change). |
  | `zone_connect` | `inherited`\|`solid`\|`thermal`\|`none` | no | — | `inherited` removes the pad-level override. |
  | `expected_revision` | string | no | — | |
- **Output:** `footprint`, `pad`, `matched_count`, `updated_count`, `pads[]` (read back, same shape as `get_footprint_info` pads), `zone_connect` (read back; a list when edited pads disagree; `unrecognized` for an unknown code), `revision`, `changed`.
- **Side effects:** guarded atomic write; only the edited pad children change. Numbers in any valid S-expression form (exponents, negative positions) are recognised.
- **Errors:** `invalid_argument` (no edit field given; bad shape / zone_connect; `roundrect_rratio` on a non-roundrect pad; root not `footprint`); `not_found` (file; pad number, `field: pad`); `conflict`.
- **KiCad versions:** zone-connection override written in the token form of the file's version.
- **Aliases:** none.
- **Notes:** Supports `match_all`, renumbering, `zone_connect`, rratio defaulting and rotation. Rotation is never reset implicitly.
- **Scenarios:** SC-LIB-061 … SC-LIB-064.

### `set_footprint_graphics`
- **Toolset:** library_authoring · **Access:** write-file · **Board access class:** n/a
- **Annotations:** readOnlyHint false, destructiveHint true, idempotentHint false, openWorldHint false
- **Purpose:** Append, replace or delete drawing primitives on one layer of a library `.kicad_mod`.
- **Input:**
  | Field | Type | Req | Default | Notes |
  |---|---|---|---|---|
  | `footprint` | string | yes | — | Existing `.kicad_mod` path or `Lib:Name`. |
  | `layer` | string | yes | — | Canonical KiCad layer name. |
  | `mode` | `append`\|`replace`\|`delete` | yes | — | `replace`/`delete` act on all supported top-level primitives on that layer. |
  | `graphics` | Graphic[] | cond. | — | Required non-empty for append/replace; absent or empty for delete. |
  | `expected_revision` | string | no | — | |

  **Graphic:** `{type: "line", start{x,y}, end{x,y}, stroke_width}` | `{type: "arc", start, mid, end, stroke_width}` (three-point; written in KiCad's arc form) | `{type: "rect", start, end, stroke_width, fill}` | `{type: "circle", center, radius>0, stroke_width, fill}` | `{type: "poly", points[≥3], stroke_width, fill}`; `fill` ∈ `none`|`solid`; coordinates rounded to whole nanometres. Unknown properties rejected.
- **Output:** `footprint`, `layer`, `mode`, `matched_count` (removed), `added_count`, `item_ids[]` (UUIDs of added items), `revision`, `changed`.
- **Side effects:** never touches text, pads, models, or other layers.
- **Errors:** `not_found` (file); `invalid_argument` (wrong extension; invalid layer/mode/graphic, naming the field); `conflict` (a primitive to remove is a member of a footprint group, `reason: grouped_item`; revision mismatch).
- **KiCad versions:** none specific.
- **Aliases:** none.
- **Scenarios:** SC-LIB-065, SC-LIB-066, SC-LIB-067.

### `set_footprint_metadata`
- **Toolset:** library_authoring · **Access:** write-file · **Board access class:** n/a
- **Annotations:** readOnlyHint false, destructiveHint false, idempotentHint true, openWorldHint false
- **Purpose:** Replace a library footprint's description, tags, attributes and/or net-tie pad groups, leaving everything else unchanged.
- **Input:** `footprint` (req, `.kicad_mod` or `Lib:Name`), at least one of: `description` (string), `tags` (string[] of non-empty strings; `[]` removes the tags block), `attributes` (full set from `smd`, `through_hole`, `board_only`, `exclude_from_pos_files`, `exclude_from_bom`, `allow_missing_courtyard`, `dnp`; at most one of `smd`/`through_hole`; `[]` removes the block), `net_tie_pad_groups` (string[], each a comma-separated list of ≥2 pad numbers; `[]` removes the block); `expected_revision`.
- **Output:** `footprint`, `changed_fields[]` (fields whose content actually changed), `revision`, `changed`.
- **Side effects:** guarded atomic write of the affected top-level blocks only.
- **Errors:** `invalid_argument` (no field; unknown attribute; both smd and through_hole; empty tag; net-tie group with <2 pads; duplicate top-level metadata blocks in the source); `not_found`; `conflict`.
- **KiCad versions:** `dnp` and `allow_missing_courtyard` attributes need a format that has them; writing them into an older file is `unsupported_capability`.
- **Aliases:** none.
- **Scenarios:** SC-LIB-068.

### `set_footprint_models`
- **Toolset:** library_authoring · **Access:** write-file · **Board access class:** n/a
- **Annotations:** readOnlyHint false, destructiveHint true, idempotentHint false, openWorldHint false
- **Purpose:** Manage the 3D model entries of a library `.kicad_mod`.
- **Input:**
  | Field | Type | Req | Default | Notes |
  |---|---|---|---|---|
  | `footprint` | string | yes | — | `.kicad_mod` path or `Lib:Name`. |
  | `mode` | `append`\|`replace`\|`delete`\|`upsert` | yes | — | `replace`: remove all, write list. `delete`: remove all. `append`: add after existing. `upsert`: for each given model, replace existing entries whose path is textually equal, else append. |
  | `models` | Model[] | cond. | — | Required non-empty except for `delete` (must be absent or empty). Model: `{path (non-empty, no NUL, written verbatim, `${VAR}` allowed), offset{x,y,z}=0, scale{x,y,z}=1, rotate{x,y,z}=0, hidden=false, opacity=1}`; numbers finite. |
  | `expected_revision` | string | no | — | |
- **Output:** `footprint`, `mode`, `matched_count`, `added_count`, `replaced_count`, `model_count` (after), `models[]` (read back), `warnings[]` (`model_file_missing` when a path resolves to no existing file; not an error), `revision`, `changed`.
- **Side effects:** non-model children byte-identical; new models written as the last children.
- **Errors:** `invalid_argument` (mode/model list rules; non-finite numbers; root not `footprint`); `not_found`; `conflict`.
- **KiCad versions:** `opacity` written only where the file format supports it, else warning.
- **Aliases:** `add_footprint_3d_model`.
- **Notes:** Placed board footprints are not handled here (see `set_placed_footprint_models`, pcb domain).
- **Scenarios:** SC-LIB-060, SC-LIB-069.

### `import_3d_model`
- **Toolset:** library_authoring · **Access:** write-file · **Board access class:** n/a
- **Annotations:** readOnlyHint false, destructiveHint false (true with `overwrite`), idempotentHint true, openWorldHint false
- **Purpose:** Copy a 3D model file into the project (default `<project>/<project name>.3dshapes/`) and return a portable `${KIPRJMOD}` path to use in `set_footprint_models`.
- **Input:** `model` (string, req; extension, case-insensitive, one of `.step`, `.stp`, `.stpz`, `.wrl`, `.wrz`, `.igs`, `.iges`, `.x3d`), `project` (req), `dest_dir` (string, optional; absolute or project-relative; created if missing), `new_name` (optional; source extension added if it has none; name validity rules), `overwrite` (bool, default false).
- **Output:** `source`, `destination`, `dest_dir`, `model_path` (`${KIPRJMOD}/<relative>` inside the project, else absolute with forward slashes), `copied` (false when source and destination are the same file), `bytes`.
- **Side effects:** copies the file (timestamps preserved) via a temporary sibling and rename.
- **Errors:** `not_found` (source missing or not a regular file; project); `invalid_argument` (extension not allowed, listing the allowed ones; `project` neither `.kicad_pro` nor directory); `conflict` (destination exists, not `overwrite`); `path_not_allowed`.
- **KiCad versions:** none specific.
- **Aliases:** none.
- **Notes:** `.wings` is not accepted (not a KiCad model format); `.wrz` and `.stpz` are.
- **Scenarios:** SC-LIB-070.


---

## Inventory-derived additions

SPDX-License-Identifier: Apache-2.0

These tools and parameters close the gaps found when the catalogue was compared with the KiCad feature inventory (`docs/kicad-feature-inventory.md`; full map in `docs/coverage.md`). Every entry is verified against this spec and KiCad oracles.

| Toolset | New tools | Count | Phases |
|---|---|---|---|
| `library_authoring` (write) | `edit_library_symbol_pins`, `edit_library_symbol_graphics`, `set_library_symbol_metadata`, `derive_library_symbol`, `manage_library_footprint`, `export_footprints_to_library`, `generate_footprint`, `convert_image`, `register_design_block_library`, `initialize_library_tables`, `set_external_library` | 11 | M11, M12 |
| `libraries` (read) | `compare_with_library`, `check_library_item` | 2 | M11, M12 |
| `pcm` (new; network tools opt-in, default off) | `search_pcm_packages`, `manage_pcm_package` | 2 | M13 |

New total for this file: 45 tools (`libraries` 13, `library_authoring` 30, `pcm` 2). Ten existing tools gain parameters (end of this section).

**Rules that apply to every addition** (on top of the domain conventions above):
- **Files KiCad has open (owner ruling).** No tool writes a library file, footprint file, library table or KiCad settings file that KiCad currently holds (lock file present, or IPC reports it open). The call fails with `not_permitted` (`reason: file_open_in_kicad`, `path`, hint "Close <file> in KiCad and retry") and writes nothing. KiCad's IPC API offers no library editing on 9 or 10, so there is no live path. There is no override. This replaces the older `conflict` / `document_open_in_kicad` wording for these tools.
- **No network by default (owner ruling).** Only the `pcm` tools, and the HTTP parts of `set_external_library` and `search_symbols`, reach the network. Each is off until enabled by configuration. A disabled call fails with `not_permitted` (`reason: provider_disabled`, `config_key`).
- **KiCad 10-only library constructs** (jumper pin groups, named body styles, unit display names, stacked-pin notation, `.kicad_symdir` writing, nested table rows, inner-layer footprint items, footprint barcodes, pad post-machining and backdrill). Writing one into a file whose format version is KiCad 9 fails with `unsupported_capability` (`capability: fmt_<feature>`, `required_version: "10"`), and nothing is written. Reading one from any file just reports it.

---

### `edit_library_symbol_pins`
- **Toolset:** `library_authoring` · **Mode class:** write · **Access:** write-file · **Board access class:** n/a
- **Annotations:** readOnlyHint false, destructiveHint true (for `delete`, `import_csv` with `replace`), idempotentHint false, openWorldHint false
- **Purpose:** Add, change, move, renumber or delete the pins of a library symbol, or of the copy embedded in a schematic, as a pin table, including CSV import and export.
- **Input:**
  | Field | Type | Req | Default | Notes |
  |---|---|---|---|---|
  | `library` | string | cond. | — | `.kicad_sym`, `.kicad_symdir` or nickname. Give exactly one of `library` or `schematic`. |
  | `schematic` | string | cond. | — | `.kicad_sch`: edit the embedded definition in its `lib_symbols` cache (KiCad's "edit schematic copy"). |
  | `symbol` | string | yes | — | Top-level symbol name (library) or full `lib_id` (schematic). Derived (`extends`) symbols have no pins of their own: `invalid_argument` (`reason: derived_symbol`, hint `derive_library_symbol action: flatten`). |
  | `action` | enum `add`\|`update`\|`delete`\|`move`\|`renumber`\|`push_properties`\|`import_csv`\|`export_csv` | yes | — | |
  | `pins` | Pin[] | cond. | — | Required for `add`, `update`, `delete`, `move`. |
  | `match` | object `{number?, name?, unit?, body_style?}` | no | — | Selects pins for `update`/`delete`/`move` when `pins[].number` is absent. |
  | `renumber` | object `{start: int, step: int, order: "position_ccw"\|"current_number"\|"name", prefix: string}` | cond. | — | For `renumber`. |
  | `push` | object `{from_pin: string, properties: ["length","name_size","number_size","type","style"], to: "all"\|"same_side"\|"same_unit"}` | cond. | — | For `push_properties` (KiCad's "push pin length / name size / number size"). |
  | `sync_units` | bool | no | false | Synchronised pin edit: an edit applies to the pin with the same number in every unit and body style where the symbol's units are interchangeable. |
  | `csv` | string | cond. | — | Path for `import_csv` (read) and `export_csv` (written). Format per A-INV-LIB-05. |
  | `csv_mode` | enum `merge`\|`replace` | no | `merge` | `replace` deletes pins absent from the CSV. |
  | `delimiter` | enum `comma`\|`tab` | no | by extension (`.tsv` → tab) | |
  | `grid` | number | no | 1.27 | mm. Connection points off this grid give warning `pin_off_grid` (not an error). |
  | `dry_run` | bool | no | false | Report the resulting pin table without writing. |
  | `expected_revision` | string | no | — | Of the library file, shard or schematic. |

  **Pin:** `{number: string, name: string ("~" = empty), type (12 tokens), style (9 tokens), length: number ≥ 0 (mm, default 2.54), angle: 0|90|180|270 (domain convention), x, y (mm, symbol-local, +Y up), unit: int ≥ 0 (0 = all units), body_style: int ≥ 0 (0 = all; 1 normal, 2 De Morgan, 3.. named styles in KiCad 10), name_size, number_size (mm, default 1.27), hidden: bool, alternates: [{name, type, style}], new_number?: string, new_name?: string, dx?, dy?: number (for move)}`. `number` may use stacked notation `[1-3]` or `[1,4,7]` (KiCad 10, A-INV-LIB-06).
- **Output:** `library`|`schematic`, `symbol`, `action`, `pins[]` (read back in pin-table form: number, name, type, style, length, angle, x, y, unit, body_style, hidden, alternates), `added`, `updated`, `deleted`, `warnings[]` (`pin_off_grid`, `duplicate_pin_number`, `stacked_pins_collapsed`), `csv` (path for `export_csv`), `coordinate_space: "symbol_local_y_up"`, `revision`, `changed`.
- **Side effects:** one guarded atomic write of the library file (or the affected `.kicad_symdir` shard), or of the schematic for an embedded copy. Every untouched byte is kept (A-LIB-06). `export_csv` writes only the CSV, and its mode class is still write; use `list_symbol_pins` to read pins without writing.
- **Errors:** `invalid_argument` (bad tokens; `add` of a number that already exists in the same unit and body style without `allow_duplicate_number: true`; `unit` or `body_style` beyond the symbol's count; CSV header unknown, with the expected header; malformed stacked notation); `not_found` (library, symbol, pin selected by `match`); `unsupported_capability` (stacked notation, or `body_style` > 2, on a KiCad 9 file: `capability: fmt_stacked_pins` / `fmt_body_styles`, `required_version: "10"`); `not_permitted` (`reason: file_open_in_kicad`); `conflict`.
- **KiCad versions:** 10 baseline, file route only (the IPC API has no symbol editor on 9 or 10). On 9 the same pin model is written in 9 syntax, without stacked pins or named body styles. On 11, a symbol-editor IPC route is not assumed; unknown pin tokens are preserved.
- **Phase:** M11
- **Covers:** F-SYM-PIN-001, F-SYM-PIN-002, F-SYM-PIN-003, F-SYM-PIN-004, F-SYM-PIN-005, F-SYM-PIN-006, F-SYM-PIN-007, F-SCH-SYM-015
- **Aliases:** none.
- **Scenarios:** SC-INV-LIB-001, SC-INV-LIB-002, SC-INV-LIB-003, SC-INV-LIB-004

### `edit_library_symbol_graphics`
- **Toolset:** `library_authoring` · **Mode class:** write · **Access:** write-file · **Board access class:** n/a
- **Annotations:** readOnlyHint false, destructiveHint true (`replace`, `delete`), idempotentHint false, openWorldHint false
- **Purpose:** Add, replace or delete body graphics of a library symbol (or its embedded schematic copy) per unit and body style, and move the symbol's anchor.
- **Input:**
  | Field | Type | Req | Default | Notes |
  |---|---|---|---|---|
  | `library` / `schematic` | string | cond. | — | Exactly one, as `edit_library_symbol_pins`. |
  | `symbol` | string | yes | — | |
  | `action` | enum `add`\|`replace`\|`delete`\|`move_anchor` | yes | — | `replace`/`delete` act on all graphics of the selected unit and body style (or the `uuids` given). |
  | `unit` | int ≥ 0 | no | 0 | 0 = common to all units. |
  | `body_style` | int ≥ 0 | no | 0 | 0 = common to all body styles. |
  | `private` | bool | no | false | Mark added items as private (visible only in the symbol editor). |
  | `shapes` | Shape[] | cond. | — | Required for `add`/`replace`. |
  | `uuids` | string[] | no | — | Restrict `delete`/`replace` to these items. |
  | `anchor` | object `{dx, dy}` | cond. | — | For `move_anchor`, mm: every pin, graphic and field moves by (−dx, −dy) so the anchor ends at the old (dx, dy). |
  | `expected_revision` | string | no | — | |

  **Shape:** `{kind: "polyline", points[≥2]}` | `{kind: "rectangle", start, end, radius? (10)}` | `{kind: "circle", center, radius>0}` | `{kind: "arc", start, mid, end}` | `{kind: "bezier", points[4]}` | `{kind: "text", text, x, y, angle, size, bold, italic, justify}` | `{kind: "textbox", start, end, text, size, margins, border}`; each with `stroke {width ≥ 0, style: default|solid|dash|dot|dash_dot|dash_dot_dot, color?}` and (closed shapes) `fill: none|outline|background|color` (+`fill_color`). Coordinates mm, symbol-local, +Y up.
- **Output:** `symbol`, `action`, `unit`, `body_style`, `removed`, `added`, `uuids[]`, `anchor_moved_by {dx, dy}`, `coordinate_space`, `revision`, `changed`, `warnings[]` (`rounded_rectangle_dropped_kicad9`).
- **Side effects:** one guarded atomic write; pins untouched except by `move_anchor`.
- **Errors:** `invalid_argument` (bad shape; bezier with ≠ 4 points; unit or body style out of range); `not_found`; `unsupported_capability` (`body_style` > 2 on a KiCad 9 file: `fmt_body_styles`, `required_version: "10"`); `not_permitted` (`file_open_in_kicad`); `conflict`.
- **KiCad versions:** file route on 9, 10, 11. A rounded-rectangle radius is written only on KiCad 10 files (on 9: a plain rectangle and a warning). Bezier curves exist in both.
- **Phase:** M11
- **Covers:** F-SYM-GFX-001, F-SYM-GFX-002, F-SYM-GFX-003, F-SCH-SYM-015
- **Aliases:** none.
- **Scenarios:** SC-INV-LIB-005, SC-INV-LIB-006

### `set_library_symbol_metadata`
- **Toolset:** `library_authoring` · **Mode class:** write · **Access:** write-file · **Board access class:** n/a
- **Annotations:** readOnlyHint false, destructiveHint false, idempotentHint true, openWorldHint false
- **Purpose:** Set a library symbol's symbol-level properties (KiCad's Symbol Properties dialog): keywords, description, pin display, exclusions, unit and body-style names, footprint filters, jumper pin groups and power-symbol kind.
- **Input:**
  | Field | Type | Req | Default | Notes |
  |---|---|---|---|---|
  | `library` | string | yes | — | File, symdir or nickname. |
  | `symbol` | string | yes | — | Top-level name. |
  | `keywords` | string | no | — | |
  | `description` | string | no | — | Written to the `Description` property. |
  | `show_pin_names`, `show_pin_numbers` | bool | no | — | |
  | `pin_name_offset` | number ≥ 0 | no | — | mm; 0 places names outside the body. |
  | `exclusions` | object `{exclude_from_sim?, in_bom?, on_board?, in_pos_files?}` | no | — | `in_pos_files` is KiCad 10. |
  | `units_interchangeable` | bool | no | — | Writes KiCad's "units are not interchangeable" flag inversely. |
  | `unit_names` | object `{"<n>": string}` | no | — | KiCad 10 unit display names. |
  | `body_style_names` | string[] | no | — | KiCad 10 named alternate body styles; the list length sets the style count (≥ 1). Removing a style that still has pins or graphics fails unless `delete_orphaned_items: true`. |
  | `footprint_filters` | string[] | no | — | Replaces `ki_fp_filters`; `[]` removes it. |
  | `jumper_pin_groups` | string[][] | no | — | Each group lists ≥ 2 pin numbers that are internally connected (KiCad 10). |
  | `duplicate_pin_numbers_are_jumpers` | bool | no | — | KiCad 10. |
  | `power` | enum `none`\|`global`\|`local` | no | — | `local` (power symbol that does not connect across sheets) is KiCad 10. |
  | `delete_orphaned_items` | bool | no | false | |
  | `expected_revision` | string | no | — | |
- **Output:** `symbol`, `changed_fields[]`, read-back of every field above, `revision`, `changed`, `warnings[]` (`jumper_pin_not_found` for numbers no pin carries, which is not an error because KiCad allows it).
- **Side effects:** one guarded atomic write of the symbol's top-level block.
- **Errors:** `invalid_argument` (empty patch; jumper group with < 2 pins; a pin in two groups; unit name key beyond the unit count); `not_found`; `unsupported_capability` (any of `unit_names`, `body_style_names` with > 2 entries, `jumper_pin_groups`, `duplicate_pin_numbers_are_jumpers`, `power: local`, `in_pos_files` on a KiCad 9 file: `capability` one of `fmt_unit_names`, `fmt_body_styles`, `fmt_jumper_pins`, `fmt_local_power`, `fmt_in_pos_files`, `required_version: "10"`); `not_permitted` (`file_open_in_kicad`); `conflict`.
- **KiCad versions:** file route. 10 baseline. On 9 only the 9-era fields are accepted (others refused as above). 11: unknown symbol-level tokens are preserved.
- **Phase:** M11
- **Covers:** F-SYM-PROP-001, F-SYM-PROP-002, F-SYM-PROP-003, F-SYM-PROP-004, F-SYM-PROP-005, F-SYM-PROP-007, F-SCH-FPA-005, F-SCH-SYM-016, F-SCH-SYM-003
- **Aliases:** none.
- **Scenarios:** SC-INV-LIB-007, SC-INV-LIB-008, SC-INV-LIB-009

### `derive_library_symbol`
- **Toolset:** `library_authoring` · **Mode class:** write · **Access:** write-file · **Board access class:** n/a
- **Annotations:** readOnlyHint false, destructiveHint false, idempotentHint false, openWorldHint false
- **Purpose:** Create a symbol derived from another (KiCad `extends`), or flatten a derived symbol into a stand-alone one.
- **Input:**
  | Field | Type | Req | Default | Notes |
  |---|---|---|---|---|
  | `library` | string | yes | — | |
  | `action` | enum `derive`\|`flatten` | yes | — | |
  | `symbol` | string | yes | — | `derive`: the base (root) symbol. `flatten`: the derived symbol. |
  | `new_name` | string | cond. | — | Required for `derive`. Name validity rules. |
  | `fields` | object `{name: value}` | no | — | `derive`: overrides written on the derived symbol (Value defaults to `new_name`). |
  | `target_library` | string | no | same | `derive` into another library is refused (KiCad requires the parent in the same library). `flatten` may write the flattened copy into another library. |
  | `keep_derived` | bool | no | false | `flatten` into the same library replaces the derived symbol unless this is true and `new_name` is given. |
  | `expected_revision` | string | no | — | |
- **Output:** `symbol`, `new_symbol`, `extends|null`, `inheritance_depth`, `revision`, `changed`.
- **Side effects:** one atomic write per library touched (two for cross-library flatten, run as one journal transaction).
- **Errors:** `invalid_argument` (derive from a derived symbol: KiCad allows only one level, `reason: base_is_derived`; cross-library derive); `not_found`; `conflict` (name exists); `not_permitted` (`file_open_in_kicad`).
- **KiCad versions:** file route, 9 and 10 identical.
- **Phase:** M11
- **Covers:** F-SYM-NEW-002
- **Aliases:** none.
- **Scenarios:** SC-INV-LIB-010

### `manage_library_footprint`
- **Toolset:** `library_authoring` · **Mode class:** write · **Access:** write-file · **Board access class:** n/a
- **Annotations:** readOnlyHint false, destructiveHint true (`delete`, `overwrite`), idempotentHint false, openWorldHint false
- **Purpose:** Copy, rename, delete, export or import a footprint in a `.pretty` library, or move a footprint's anchor.
- **Input:**
  | Field | Type | Req | Default | Notes |
  |---|---|---|---|---|
  | `action` | enum `copy`\|`rename`\|`delete`\|`export`\|`import`\|`move_anchor` | yes | — | |
  | `footprint` | string | cond. | — | `Lib:Name` or `.kicad_mod` path; all actions except `import`. |
  | `library` | string | cond. | — | Target `.pretty` (nickname or path) for `copy`/`import`; created if missing for `copy`/`import`. |
  | `new_name` | string | cond. | — | Required for `rename`; optional for `copy`/`import`. |
  | `file` | string | cond. | — | `export`: output `.kicad_mod` path; `import`: source `.kicad_mod`. |
  | `anchor` | object `{dx, dy}` | cond. | — | `move_anchor`, mm: everything moves by (−dx, −dy). |
  | `overwrite` | bool | no | false | |
  | `expected_revision` | string | no | — | Of the source footprint file. |
- **Output:** `action`, `source`, `destination`, `name`, `path`, `anchor_moved_by`, `revision`, `changed`, `warnings[]` (`footprint_referenced_by_project` when a renamed or deleted footprint is still used by the given `project`'s schematic or board).
- **Side effects:** `copy`/`import`/`export` write one file; `rename` writes the new file, rewrites the internal `footprint "<name>"` token, then removes the old file (journal transaction); `delete` removes one file.
- **Errors:** `invalid_argument` (name rules; `import` of a file whose root is not `footprint`); `not_found`; `conflict` (target exists without `overwrite`); `not_permitted` (`file_open_in_kicad`).
- **KiCad versions:** file route; files keep their version.
- **Phase:** M11
- **Covers:** F-FPE-LIB-002, F-FPE-ANCH-001
- **Aliases:** none.
- **Scenarios:** SC-INV-LIB-011, SC-INV-LIB-012

### `export_footprints_to_library`
- **Toolset:** `library_authoring` · **Mode class:** write · **Access:** write-file · **Board access class:** n/a (reads the board; `board_source` applies)
- **Annotations:** readOnlyHint false, destructiveHint false (true with `overwrite`), idempotentHint true, openWorldHint false
- **Purpose:** Save footprints placed on a board into a footprint library (KiCad's "Export Footprints to Library" and the footprint editor's "Load from board").
- **Input:**
  | Field | Type | Req | Default | Notes |
  |---|---|---|---|---|
  | `board` | string | yes | — | |
  | `board_source` | enum `auto`\|`live`\|`saved` | no | `auto` | Live reads use the board serialisation over IPC. |
  | `references` | string[] | no | all | |
  | `library` | string | yes | — | `.pretty` path (created if missing) or nickname. |
  | `name_from` | enum `lib_id`\|`value`\|`reference` | no | `lib_id` | Item name in the library. Duplicate names among selected footprints: see `duplicate_names`. |
  | `duplicate_names` | enum `first`\|`suffix` | no | `first` | `first`: the first wins, the rest are reported in `skipped` (`duplicate_name`). `suffix`: each is saved, later ones as `<name>_2`, `<name>_3`, … (warning `duplicate_name_renamed`). |
  | `normalise` | bool | no | true | Reset to library form: unflip to front, rotation 0, position at origin, drop nets, reference text `REF**`, value text from the item name, remove board-only instance data (path, sheet name). |
  | `overwrite` | bool | no | false | |
- **Output:** `library`, `written[] {reference, uuid, name, path}`, `skipped[] {reference, uuid, reason, message}`, `revision` (of the library), `changed`. `reference` and `uuid` are those of the board footprint each entry came from, so footprints that share a name or reference can be matched back to their places on the board. Both lists are in board order, which also decides which footprint is "first" for `duplicate_names`.
- **Side effects:** one `.kicad_mod` per footprint, written in the board's format version.
- **Errors:** `not_found` (board, references); `conflict` (exists without `overwrite`); `not_permitted` (`file_open_in_kicad` for an existing library file); `kicad_unavailable` (`board_source: live`).
- **KiCad versions:** 9 and 10 (file route; live read via IPC document serialisation where probed, `ipc_save_document_string`).
- **Phase:** M11
- **Covers:** F-PCB-FP-016, F-PCB-FP-012, F-FPE-LIB-003
- **Aliases:** none.
- **Scenarios:** SC-INV-LIB-013

### `generate_footprint`
- **Toolset:** `library_authoring` · **Mode class:** write · **Access:** write-file · **Board access class:** n/a
- **Annotations:** readOnlyHint false, destructiveHint false (true with `overwrite`), idempotentHint true, openWorldHint false
- **Purpose:** Generate a complete footprint (pads, courtyard, fabrication and silkscreen outlines, text, optional placeholder 3D body) from package dimensions, using IPC-7351B land-pattern rules: a headless equivalent of KiCad's footprint wizards.
- **Input:**
  | Field | Type | Req | Default | Notes |
  |---|---|---|---|---|
  | `library` | string | yes | — | `.pretty` (created if missing). |
  | `kind` | enum `chip`\|`molded`\|`sot`\|`soic`\|`ssop`\|`tssop`\|`qfp`\|`qfn`\|`dfn`\|`bga`\|`dip`\|`pin_header`\|`fpc`\|`qr_code` | yes | — | |
  | `package` | object | yes | — | Per kind, all mm (A-INV-LIB-01): `body {length, width, height}`; `pins` (total, or `{rows, columns}` for BGA/headers); `pitch`; `lead_span {min, max}` (toe-to-toe); `lead_width {min, max}`; `lead_length {min, max}` (terminal length); `exposed_pad {length, width, paste_ratio, vias {rows, cols, drill}}`; `ball_diameter`, `depopulated` (list of positions) for BGA; `drill`, `pad_diameter`, `row_spacing` for DIP/headers; `pin1` corner; `qr {text, module_size, error_correction L|M|Q|H, layer}` for `qr_code`. |
  | `density` | enum `least`\|`nominal`\|`most` | no | `nominal` | IPC-7351B density levels (A/B/C). |
  | `fabrication_tolerance`, `placement_tolerance` | number | no | 0.05, 0.025 | mm (F, P in the IPC-7351B fillet equation). |
  | `courtyard_excess` | number | no | by density (0.1/0.25/0.5) | mm. |
  | `pad_shape` | enum `rect`\|`roundrect`\|`oval`\|`circle` | no | `roundrect` | |
  | `name` | string | no | IPC-7351B-style name (A-INV-LIB-01) | |
  | `model` | object `{kind: "none"|"placeholder_box"|"path", path?}` | no | `none` | `placeholder_box` writes a VRML box of the body size next to the library (`<lib>.3dshapes/<name>.wrl`) and links it. |
  | `overwrite` | bool | no | false | |
- **Output:** `footprint` (lib id), `path`, `name`, `pads[] {number, x, y, width, height, shape, drill?}`, `courtyard {x1,y1,x2,y2}`, `land_pattern {Zmax, Gmin, Xmax, toe, heel, side}` (computed values), `model_path|null`, `revision`, `changed`, `warnings[]` (`pad_gap_below_min`: the computed heel gap was clamped).
- **Side effects:** one `.kicad_mod` (KiCad 10 format, or 9 when the library is all-9, as `create_footprint`), plus the optional VRML file. Pure-Python implementation; no KiCad needed.
- **Errors:** `invalid_argument` (missing or inconsistent dimensions, e.g. `lead_span.min` < body width; pitch × pins inconsistent with body; QR text over capacity, with the capacity); `conflict` (exists); `not_permitted` (`file_open_in_kicad`).
- **KiCad versions:** independent of KiCad; written format per the target library. KiCad 11's footprint wizards over IPC (unconfirmed) are not used.
- **Phase:** M12
- **Covers:** F-FPE-WIZ-001, F-FPE-WIZ-002, F-FPE-WIZ-003
- **Aliases:** none.
- **Notes:** IPC-7351B formulas are public; the per-kind fillet goal tables (J_T, J_H, J_S per density) are owner-authored data transcribed from IPC-7351B (open question).
- **Scenarios:** SC-INV-LIB-014, SC-INV-LIB-015, SC-INV-LIB-016

### `convert_image`
- **Toolset:** `library_authoring` · **Mode class:** write · **Access:** write-file · **Board access class:** n/a
- **Annotations:** readOnlyHint false, destructiveHint false (true with `overwrite`), idempotentHint true, openWorldHint false
- **Purpose:** Convert a raster image into a KiCad symbol, footprint, drawing-sheet logo or PostScript file, as KiCad's Image Converter does.
- **Input:**
  | Field | Type | Req | Default | Notes |
  |---|---|---|---|---|
  | `image` | string | yes | — | PNG, JPEG, BMP, GIF (first frame) or TIFF, detected by content. |
  | `output_kind` | enum `symbol`\|`footprint`\|`drawing_sheet`\|`postscript` | yes | — | |
  | `target` | string | yes | — | `symbol`: `.kicad_sym` (created if missing); `footprint`: `.pretty`; `drawing_sheet`: `.kicad_wks` (created, or appended to with `append: true`); `postscript`: `.ps` output path. |
  | `name` | string | cond. | — | Symbol or footprint name. |
  | `size` | object `{width?, height?, dpi?}` | yes | — | mm, or `dpi` to use the image's pixel size at that resolution. With `lock_aspect`, give one of width/height. |
  | `lock_aspect` | bool | no | true | |
  | `threshold` | int 0..255 | no | 128 | |
  | `negative` | bool | no | false | |
  | `layer` | string | no | `F.SilkS` | Footprint only: any front/back technical, copper or user layer (`F.SilkS`, `B.SilkS`, `F.Mask`, `B.Mask`, `F.Cu`, `B.Cu`, `F.Fab`, `B.Fab`, `User.*`). Back layers mirror horizontally. |
  | `position` | object `{x, y, corner}` | no | `{0,0,"lt"}` | Drawing sheet only: anchor and reference corner (`lt`\|`lb`\|`rt`\|`rb`). |
  | `append` | bool | no | false | Drawing sheet only. |
  | `overwrite` | bool | no | false | |
- **Output:** `output_kind`, `path`, `name`, `width`, `height` (mm), `polygon_count`, `vertex_count`, `revision`, `changed`.
- **Side effects:** symbol: a symbol with reference `#LOGO`, hidden value, excluded from BOM and board, body drawn as filled polygons (`fill: outline`). Footprint: as `create_footprint_from_image` on the chosen layer (copper layers produce unconnected copper polygons; attributes `board_only`, excluded from position files and BOM). Drawing sheet: one `polygon` item per outline in the drawing-sheet poly-polygon form. PostScript: filled paths, one page sized to the image. Tracing per A-LIB-14, output per A-INV-LIB-07. Pure-Python (Pillow, HPND licence); no KiCad needed.
- **Errors:** as `create_footprint_from_image`, plus `invalid_argument` (`layer` for a non-footprint output; both width and height with `lock_aspect`); `not_permitted` (`file_open_in_kicad`).
- **KiCad versions:** independent of KiCad; written formats follow the target file's version or 10 for new files.
- **Phase:** M12
- **Covers:** F-IMG-IN-001, F-IMG-OPT-001, F-IMG-OUT-001, F-IMG-OUT-002, F-IMG-OUT-003, F-IMG-OUT-004
- **Aliases:** none.
- **Notes:** `create_footprint_from_image` remains as the silkscreen shortcut; both share A-LIB-14.
- **Scenarios:** SC-INV-LIB-017, SC-INV-LIB-018

### `register_design_block_library`
- **Toolset:** `library_authoring` · **Mode class:** write · **Access:** write-file · **Board access class:** n/a
- **Annotations:** readOnlyHint false, destructiveHint false, idempotentHint true, openWorldHint false
- **Purpose:** Add (or update) a row for a design-block library (`.kicad_blocks` directory) in the project or global `design-block-lib-table`.
- **Input:** as `register_footprint_library`, with `library_path` ending `.kicad_blocks` (may not exist yet: warning `library_missing`; with `create: true` the empty directory is created).
- **Output / side effects:** as `register_footprint_library`, on `design-block-lib-table` (root `design_block_lib_table`). Project scope creates the table if absent.
- **Errors:** as `register_footprint_library`; `not_permitted` (`file_open_in_kicad` when KiCad holds the project and the table).
- **KiCad versions:** design-block tables exist in 9 and 10 (file route). 11: unknown row options preserved.
- **Phase:** M12
- **Covers:** F-LIB-TBL-003, F-SCH-DB-001
- **Aliases:** none.
- **Scenarios:** SC-INV-LIB-019

### `initialize_library_tables`
- **Toolset:** `library_authoring` · **Mode class:** write · **Access:** write-file · **Board access class:** n/a
- **Annotations:** readOnlyHint false, destructiveHint true (with `replace`), idempotentHint false, openWorldHint false
- **Purpose:** Set up the global library tables as KiCad's first-run dialog does: from KiCad's default tables, copied from a previous KiCad version, or empty.
- **Input:**
  | Field | Type | Req | Default | Notes |
  |---|---|---|---|---|
  | `kind` | enum `symbol`\|`footprint`\|`design_block`\|`all` | no | `all` | |
  | `mode` | enum `defaults`\|`copy_previous_version`\|`empty` | yes | — | `defaults` copies KiCad's shipped template tables (found under the installation's shared template directory, A-LIB-01). `copy_previous_version` copies the table from the newest older versioned config directory and rewrites `${KICAD<n>_*}` variables to the current version. |
  | `kicad_version` | string | no | detected | Which versioned config directory to set up. |
  | `replace` | bool | no | false | An existing global table is refused unless true; then it is first copied to `<table>.okm-backup-<timestamp>` beside it. |
- **Output:** `tables[] {kind, path, source, rows, replaced, backup_path|null}`, `changed`, `warnings[]` (`kicad_running`: not written, see errors).
- **Side effects:** writes each selected global table.
- **Errors:** `path_not_allowed` (config dir outside allowed roots); `not_found` (no default template found; no previous version); `conflict` (table exists without `replace`); `not_permitted` (`reason: file_open_in_kicad`, when a KiCad of that version (or of an unknown version) is running with the same config folder, because it rewrites its tables on exit; a KiCad that uses another config folder does not block it).
- **KiCad versions:** 9 and 10 config layouts; version directory chosen per A-LIB-01.
- **Phase:** M11
- **Covers:** F-PRJ-MISC-001, F-LIB-TBL-005
- **Aliases:** none.
- **Notes:** This is the only tool that may create a missing global table, and only by explicit call (the domain rule "a missing global table is never created" still holds for every other tool).
- **Scenarios:** SC-INV-LIB-020

### `set_external_library`
- **Toolset:** `library_authoring` · **Mode class:** write · **Access:** write-file (network only for `test` of HTTP; opt-in) · **Board access class:** n/a
- **Annotations:** readOnlyHint false, destructiveHint false, idempotentHint true, openWorldHint false (true when `test` targets HTTP)
- **Purpose:** Create or update a database library (`.kicad_dbl`) or HTTP library (`.kicad_httplib`) definition, optionally register it, and optionally test it.
- **Input:**
  | Field | Type | Req | Default | Notes |
  |---|---|---|---|---|
  | `kind` | enum `database`\|`http` | yes | — | |
  | `path` | string | yes | — | `.kicad_dbl` or `.kicad_httplib`. |
  | `action` | enum `create`\|`update` | yes | — | `update` merges the given keys. |
  | `config` | object | yes | — | Database (A-INV-LIB-09): `{name, description, source: {type: "odbc", dsn?, connection_string?, username_env?, password_env?, timeout_seconds}, cache: {max_size, max_age}, libraries: [{name, table, key, symbols, footprints, fields: [{column, name, visible_on_add, visible_in_chooser, show_name, inherit_properties}], properties: {description, keywords, exclude_from_bom, exclude_from_board, exclude_from_sim}}]}`. HTTP: `{name, description, source: {type: "REST_API", root_url, api_version, token_env, timeout_parts_seconds, timeout_categories_seconds}}`. Credentials are never accepted as values: only environment-variable *names* (the file stores what KiCad expects; a literal token or password in input is `invalid_argument`, `reason: credential_value`). |
  | `register` | object `{nickname, scope, project}` | no | — | Adds a `sym-lib-table` row of type `Database` or `HTTP`. |
  | `test` | bool | no | false | Database: connect through an optional ODBC driver (pyodbc, MIT; or a SQLite file path in the connection string) and count rows per table. HTTP: GET the categories endpoint. HTTP test is opt-in, default off (`OKM_ENABLE_HTTP_LIBRARIES=1`). |
  | `expected_revision` | string | no | — | |
- **Output:** `path`, `kind`, `config` (read back, secrets never present), `registered {nickname, table}|null`, `test {ok, libraries[{name, rows}]|categories[], error}|null`, `revision`, `changed`.
- **Side effects:** writes the JSON definition file; optional table row.
- **Errors:** `invalid_argument` (schema; credential values; unknown field keys); `not_permitted` (`provider_disabled` for an HTTP test when not enabled; `file_open_in_kicad`); `external_tool_failed` (`reason: odbc_driver_missing`); `network_error`.
- **KiCad versions:** both formats exist in 9 and 10 (file route). KiCad 11 direct SQLite/Access libraries are on the watchlist, not here.
- **Phase:** M12
- **Covers:** F-LIB-DB-001, F-LIB-HTTP-001, F-LIB-FMT-001
- **Aliases:** none.
- **Scenarios:** SC-INV-LIB-021, SC-INV-LIB-022

### `compare_with_library`
- **Toolset:** `libraries` · **Mode class:** read · **Access:** read · **Board access class:** n/a (board reads honour `board_source`)
- **Annotations:** readOnlyHint true, destructiveHint false, idempotentHint true, openWorldHint false
- **Purpose:** Compare a placed symbol's embedded definition, or a placed footprint, with the current library version, as KiCad's "Compare with Library" does.
- **Input:**
  | Field | Type | Req | Default | Notes |
  |---|---|---|---|---|
  | `kind` | enum `symbol`\|`footprint` | yes | — | |
  | `schematic` | string | cond. | — | For `symbol`. |
  | `board` | string | cond. | — | For `footprint`. |
  | `board_source` | enum `auto`\|`live`\|`saved` | no | `auto` | |
  | `reference` | string | yes | — | |
  | `library_item` | string | no | the item's own lib id | Compare against another library item. |
  | `project` | string | no | from the file | |
  | `visual` | object `{output_dir}` | no | — | Writes `placed.svg`, `library.svg` and `diff.svg` (A-INV-LIB-10). |
- **Output:** `reference`, `lib_id`, `library_found`, `identical`, `differences[] {category: "pin"|"graphic"|"field"|"pad"|"layer"|"attribute"|"model"|"property", id, change: "added"|"removed"|"changed", placed, library}`, `summary {by category}`, `visual {paths}|null`, `coordinate_space`.
- **Side effects:** none, except the optional SVGs in `output_dir`.
- **Errors:** `not_found` (reference; library or item: `library_found: false` is returned as success with `identical: false` and a single `library_missing` difference); `invalid_argument`.
- **KiCad versions:** file route on 9 and 10. Placed-footprint normalisation removes board placement (position, rotation, side), nets and instance fields before comparing (A-INV-LIB-10).
- **Phase:** M11
- **Covers:** F-SCH-SYM-012, F-PCB-FP-011
- **Aliases:** none.
- **Scenarios:** SC-INV-LIB-023, SC-INV-LIB-024

### `check_library_item`
- **Toolset:** `libraries` · **Mode class:** read · **Access:** read · **Board access class:** n/a
- **Annotations:** readOnlyHint true, destructiveHint false, idempotentHint true, openWorldHint false
- **Purpose:** Run KiCad-style symbol or footprint checker rules on a library item, a whole library, or an item placed in a schematic or board.
- **Input:**
  | Field | Type | Req | Default | Notes |
  |---|---|---|---|---|
  | `kind` | enum `symbol`\|`footprint` | yes | — | |
  | `library` | string | cond. | — | With `name`, or alone to check every item. |
  | `name` | string | no | — | |
  | `schematic` / `board` + `reference` | string | cond. | — | Check the placed copy. |
  | `checks` | string[] | no | all for the kind | Rule ids from A-INV-LIB-03. |
  | `grid` | number | no | 1.27 | mm; symbol pin grid. |
  | `limit` | int | no | 500 | Findings cap; `truncated` set. |
- **Output:** `items_checked`, `findings[] {item, rule, severity: "error"|"warning", message, location {x, y}|null, pins|pads[]}`, `counts {by rule}`, `truncated`, `coordinate_space`.
- **Side effects:** none.
- **Errors:** `not_found`; `invalid_argument` (unknown check id, listing valid ones).
- **KiCad versions:** independent; reads 9 and 10 formats. Rules on KiCad-10-only constructs (jumper groups, stacked pins) run only where the item has them. Pure-Python.
- **Phase:** M12
- **Covers:** F-SYM-CHK-001, F-SCH-INSP-005, F-FPE-CHK-001, F-PCB-INSP-007
- **Aliases:** none.
- **Scenarios:** SC-INV-LIB-025, SC-INV-LIB-026

---

## Toolset `pcm` (new)

KiCad's Plugin and Content Manager, driven headlessly. **Opt-in, default off:** both tools are hidden from `tools/list` and refuse with `not_permitted` (`reason: provider_disabled`, `config_key: OKM_ENABLE_PCM`) until `OKM_ENABLE_PCM=1` (or config `providers.pcm.enabled: true`). The server never executes package code; it downloads, verifies, extracts and registers only.

### `search_pcm_packages`
- **Toolset:** `pcm` · **Mode class:** read · **Access:** external · **Board access class:** n/a
- **Annotations:** readOnlyHint true, destructiveHint false, idempotentHint true, openWorldHint true
- **Purpose:** Browse PCM repositories: list or search packages (plugins, fabrication plugins, libraries, colour themes) with versions and KiCad compatibility.
- **Input:**
  | Field | Type | Req | Default | Notes |
  |---|---|---|---|---|
  | `repository` | string | no | the repositories configured in KiCad's `pcm.json`, else KiCad's official repository URL | Repository id (from `pcm.json`) or URL. |
  | `query` | string | no | — | Matches name, identifier, description, tags, author. |
  | `type` | enum `plugin`\|`library`\|`colortheme`\|`fab` | no | — | |
  | `kicad_version` | string | no | detected | Filters by each version's `kicad_version` / `kicad_version_max`. |
  | `include_installed` | bool | no | true | Marks packages present in KiCad's installed-packages file. |
  | `refresh` | bool | no | false | Bypass the cache (A-INV-LIB-08). |
  | `limit` | int 1..500 | no | 50 | |
- **Output:** `repository {name, url, updated}`, `packages[] {identifier, name, type, description, author, license, tags, versions[{version, status, kicad_version, kicad_version_max, download_size, install_size, compatible}], installed_version|null, pinned}`, `count`, `cached`, `fetched_at`.
- **Side effects:** caches repository JSON under OKM's cache directory (not KiCad's).
- **Errors:** `not_permitted` (`provider_disabled`); `network_error`; `invalid_argument` (repository JSON fails validation, with the failing path).
- **KiCad versions:** repository schema as used by KiCad 9 and 10 (A-INV-LIB-08); unknown keys ignored.
- **Phase:** M13
- **Covers:** F-LIB-PCM-001
- **Aliases:** none.
- **Scenarios:** SC-INV-LIB-027

### `manage_pcm_package`
- **Toolset:** `pcm` · **Mode class:** write · **Access:** external · **Board access class:** n/a
- **Annotations:** readOnlyHint false, destructiveHint true (`uninstall`, `remove_repository`), idempotentHint false, openWorldHint true
- **Purpose:** Install, update, uninstall, pin or download PCM packages, install from a local package file, and manage the repository list, as KiCad's PCM does.
- **Input:**
  | Field | Type | Req | Default | Notes |
  |---|---|---|---|---|
  | `action` | enum `install`\|`update`\|`uninstall`\|`pin`\|`unpin`\|`download`\|`install_from_file`\|`add_repository`\|`remove_repository` | yes | — | |
  | `package` | string | cond. | — | Package identifier. |
  | `version` | string | no | newest compatible stable | |
  | `repository` | string | no | as `search_pcm_packages` | |
  | `file` | string | cond. | — | `install_from_file`: local `.zip`; `download`: output path. |
  | `repository_url`, `repository_name` | string | cond. | — | For `add_repository`/`remove_repository`. |
  | `auto_add_to_tables` | bool | no | KiCad's own setting | Library packages: add their libraries to the global tables. |
  | `library_prefix` | string | no | KiCad's setting (`PCM_`) | Nickname prefix. |
  | `kicad_version` | string | no | detected | Which versioned install tree. |
  | `dry_run` | bool | no | true | Report what would be downloaded, written and registered. |
- **Output:** `action`, `package`, `version`, `sha256 {expected, actual}`, `installed_paths[]`, `registered_libraries[] {nickname, table}`, `removed_paths[]`, `repositories[]` (after repository actions), `restart_required` (true for plugins), `changed`.
- **Side effects:** download to a temporary file; sha256 check against the repository metadata (mismatch aborts); safe extraction (no absolute paths, no `..`, no links, size caps) into KiCad's per-version third-party directory; update of KiCad's installed-packages file and, for libraries, of the global tables (A-INV-LIB-08). All targets must lie inside allowed roots. `uninstall` removes only files recorded for that package. `pin` sets the pinned flag so `update` skips it.
- **Errors:** `not_permitted` (`provider_disabled`; `file_open_in_kicad` when a KiCad of that version is running with the same config folder, since it rewrites the PCM state and tables on exit); `path_not_allowed`; `network_error`; `invalid_argument` (no compatible version; checksum mismatch, `reason: checksum_mismatch`; unsafe archive member); `not_found`; `conflict` (already installed at that version, for `install`).
- **KiCad versions:** 9 and 10 PCM layout (file route). On 11 the layout is probed; unknown metadata preserved.
- **Phase:** M13
- **Covers:** F-LIB-PCM-002, F-LIB-PCM-003, F-LIB-PCM-004, F-LIB-PCM-005, F-API-IPC-009
- **Aliases:** none.
- **Scenarios:** SC-INV-LIB-028, SC-INV-LIB-029

---

### Parameter extensions to existing tools

Each extension ships in M11 unless noted. Existing behaviour is unchanged when the new fields are absent. Existing tools in this file now refuse writes to files KiCad holds with `not_permitted` (`reason: file_open_in_kicad`), replacing `conflict` / `document_open_in_kicad` (owner ruling).

#### `edit_footprint_pad` (extended)
New input rows:
  | Field | Type | Req | Default | Notes |
  |---|---|---|---|---|
  | `action` | enum `update`\|`add`\|`delete`\|`renumber`\|`push_properties` | no | `update` | `update` is the existing behaviour. `add` creates a pad (`pad` is its number; `x`, `y`, `shape`, `width`, `height`, `pad_type` required). `delete` removes the matched pad(s). `renumber` renumbers all pads by `renumber`. `push_properties` copies the matched pad's properties to `push_to` pads. |
  | `pad_type` | enum `smd`\|`thru_hole`\|`np_thru_hole`\|`connect`\|`aperture` | no | — | `aperture` is a paste/mask-only pad. |
  | `layers` | string[] | no | from `pad_type` | |
  | `chamfer` | object `{ratio, corners: ["top_left",…]}` | no | — | Shape `chamfered_rect`. |
  | `trapezoid_delta` | object `{x, y}` | no | — | Shape `trapezoid`. |
  | `custom_shape` | object `{anchor: "rect"|"circle", primitives: Graphic[]}` | no | — | Shape `custom` (graphics as `set_footprint_graphics`). |
  | `padstack` | object `{mode: "normal"|"front_inner_back"|"custom", layers: {"<layer or inner>": {shape, width, height, roundrect_rratio, offset}}}` | no | — | |
  | `hole` | object `{shape: "circle"|"oval", width, height, offset {x,y}, plated: bool}` | no | — | Replaces `drill` when given. |
  | `fabrication_property` | enum `none`\|`bga`\|`fiducial_local`\|`fiducial_global`\|`testpoint`\|`heatsink`\|`castellated`\|`mechanical`\|`pressfit` | no | — | `pressfit` is KiCad 10. |
  | `die_length` | number | no | — | mm. |
  | `die_delay` | number | no | — | ps; KiCad 10. |
  | `overrides` | object `{clearance, solder_mask_margin, paste_margin, paste_ratio, thermal_gap, thermal_spoke_width, thermal_spoke_angle}` | no | — | mm / ratio / degrees; `null` removes an override. |
  | `post_machining` | object `{front?, back?: {mode: "counterbore"|"countersink", diameter, depth?, angle?}}` | no | — | KiCad 10 (`fmt_pad_post_machining`). |
  | `backdrill` | object `{side: "top"|"bottom"|"both", diameter, must_cut_layer}` | no | — | KiCad 10 (`fmt_backdrill`). |
  | `renumber` | object `{start, step, order: "position_rows"|"position_columns"|"current_number", prefix, skip: []}` | cond. | — | For `renumber`. |
  | `array` | object `{count, pitch {x, y}, rows?, columns?, numbering: "sequential"|"bga"|"rows_then_columns", start, skip_letters: ["I","O","Q","S","X","Z"]}` | no | — | With `add`: create an array of pads from the given one. |
  | `push_to` | enum `all`\|`same_shape`\|`same_type` or string[] | cond. | — | For `push_properties`. |

Output additions: `added[]`, `deleted[]`, `renumbered {old: new}`. Errors: `unsupported_capability` (`post_machining`, `backdrill`, `die_delay`, `pressfit` on a KiCad 9 file; `required_version: "10"`). **Covers:** F-PCB-PAD-001…007 (library side), F-FPE-PAD-001, F-FPE-PAD-003, F-FPE-PAD-004, F-FPE-PAD-005. **Phase:** M11. **Scenarios:** SC-INV-LIB-030, SC-INV-LIB-031.

#### `set_footprint_graphics` (extended)
New Graphic kinds: `{type: "text", text, x, y, angle, size, thickness, bold, italic, justify, knockout, hidden}` | `{type: "textbox", start, end, text, size, border, margins}` | `{type: "table", origin, column_widths[], row_heights[], cells[][], border}` | `{type: "dimension", kind: aligned|orthogonal|radial|leader|center, points, height, format}` | `{type: "barcode", kind: code39|code128|datamatrix|qr|micro_qr, text, x, y, size, knockout}` (KiCad 10, `fmt_barcode`) | `{type: "rule_area", outline[], keep_out: {tracks, vias, pads, zones, footprints}, layers[]}` (footprint keepout) | `{type: "image", path, x, y, scale}` (footprint reference image, editor only).
New input rows:
  | Field | Type | Req | Default | Notes |
  |---|---|---|---|---|
  | `mode` | adds `cleanup` | — | — | Cleanup on `layer`: merge four lines that form a rectangle into a rectangle, delete duplicate and zero-length items, optionally merge closed shapes on copper into the pad they overlap (`merge_into_pads: true`). |
  | `merge_into_pads` | bool | no | false | |
  | `uuids` | string[] | no | — | Restrict `replace`/`delete` to these items. |

`layer` may now be an inner copper or inner user layer for KiCad 10 files (`fmt_fp_inner_layers`). Errors: `unsupported_capability` (barcode or inner-layer item on a KiCad 9 file, `required_version: "10"`). **Covers:** F-FPE-GFX-001, F-FPE-GFX-002, F-FPE-PROP-004, F-FPE-PROP-009, F-PCB-KEEP-004. **Phase:** M11 (tables and dimensions M12). **Scenarios:** SC-INV-LIB-032, SC-INV-LIB-033.

#### `set_footprint_metadata` (extended)
New input rows:
  | Field | Type | Req | Default | Notes |
  |---|---|---|---|---|
  | `fields` | object `{name: {value, layer?, x?, y?, hidden?} \| null}` | no | — | Default and custom footprint fields; `null` removes a custom field. Reference and Value cannot be removed. |
  | `layers` | object `{copper_mode: "board"|"two"|"four"|"custom", user_layers: [], private_layers: []}` | no | — | Footprint layer setup. |
  | `overrides` | object `{clearance, solder_mask_margin, paste_margin, paste_ratio, zone_connection: "inherited"|"solid"|"thermal"|"none"}` | no | — | `null` removes. |
  | `jumper_pad_groups` | string[][] | no | — | KiCad 10 (`fmt_jumper_pins`). |
  | `duplicate_pad_numbers_are_jumpers` | bool | no | — | KiCad 10. |
  | `type` | enum `smd`\|`through_hole`\|`unspecified` | no | — | Shortcut for the mounting attribute. |

Errors: `unsupported_capability` for jumper fields and custom copper layer modes on KiCad 9 files. **Covers:** F-FPE-PROP-001, F-FPE-PROP-002, F-FPE-PROP-003, F-FPE-PROP-005, F-FPE-PROP-007. **Phase:** M11. **Scenarios:** SC-INV-LIB-034.

#### `set_symbol_property` (extended)
  | Field | Type | Req | Default | Notes |
  |---|---|---|---|---|
  | `symbols` | string[] \| `"*"` | no | — | Replaces `symbol` for bulk edits: every listed (or every top-level) symbol in the library, in one atomic write. With `"*"`, derived symbols are included only when `include_derived: true`. |
  | `include_derived` | bool | no | false | |
  | `only_if_missing` | bool | no | false | Skip symbols that already have the property. |

Output gains `results[] {symbol, action}`. **Covers:** F-SYM-FLD-001. **Phase:** M11. **Scenarios:** SC-INV-LIB-035.

#### `create_symbol` (extended)
  | Field | Type | Req | Default | Notes |
  |---|---|---|---|---|
  | `library_layout` | enum `file`\|`symdir` | no | by suffix | Create a new library as a `.kicad_symdir` directory (KiCad 10, `fmt_symdir`). In a KiCad 9 project: `unsupported_capability`. |
  | `power` | adds enum `global`\|`local` beside `true`/`false` | no | — | `local` is KiCad 10 (`fmt_local_power`). |
  | `body_style_names` | string[] | no | — | KiCad 10. |

**Covers:** F-SYM-LIB-002, F-SYM-PROP-007, F-SYM-NEW-001. **Phase:** M11. **Scenarios:** SC-INV-LIB-036.

#### `set_library_table_uri` (extended)
  | Field | Type | Req | Default | Notes |
  |---|---|---|---|---|
  | `uri` | string | no (was yes) | — | At least one of `uri`, `enabled`, `hidden`, `position`, `description`, `options`. |
  | `enabled` | bool | no | — | Writes or removes `(disabled)`. |
  | `hidden` | bool | no | — | KiCad 10 `(hidden)` flag; on a table read from a KiCad 9 installation: `unsupported_capability` (`fmt_lib_table_hidden`). |
  | `position` | int ≥ 0 \| `"first"` \| `"last"` | no | — | Move the row. |
  | `description`, `options` | string | no | — | |
  | `table_type` | adds `design_block` | — | — | |

**Covers:** F-LIB-TBL-005. **Phase:** M11. **Scenarios:** SC-INV-LIB-037.

#### `list_library_table` (extended)
`table_type` adds `design_block` (`design-block-lib-table`). **Covers:** F-LIB-TBL-003. **Phase:** M12. **Scenarios:** SC-INV-LIB-019.

#### `register_symbol_library` and `register_footprint_library` (extended)
  | Field | Type | Req | Default | Notes |
  |---|---|---|---|---|
  | `row_type` | enum `library`\|`table` | no | `library` | `table` registers another library table file as a nested `Table` row (KiCad 10, `fmt_nested_lib_tables`); `library_path` is then a table file. Cycles are refused (`invalid_argument`, `reason: table_cycle`). On a KiCad 9 installation: `unsupported_capability`. |
  | `library_type` | enum `KiCad`\|`Legacy`\|`Altium`\|`Eagle`\|`CADSTAR`\|`EasyEDA`\|`EasyEDAPro`\|`Database`\|`HTTP`\|`GEDA` | no | `KiCad` | Plug-in type written in the row, so third-party libraries can be used in place (symbol and footprint sets per KiCad's table docs). |

**Covers:** F-LIB-TBL-004, F-LIB-FMT-001, F-LIB-FMT-002. **Phase:** M11. **Scenarios:** SC-INV-LIB-038.

#### `search_symbols` (extended)
  | Field | Type | Req | Default | Notes |
  |---|---|---|---|---|
  | `include_external` | bool | no | false | Also search rows of type `Database` (query through the configured ODBC source, read-only `SELECT` built from the `.kicad_dbl` field map) and `HTTP` (parts endpoint). HTTP search is opt-in, default off (`OKM_ENABLE_HTTP_LIBRARIES=1`); without it HTTP rows are skipped with warning `provider_disabled`. |

Results from external libraries carry `source: "database"|"http"`. **Covers:** F-LIB-DB-001, F-LIB-HTTP-001. **Phase:** M12. **Scenarios:** SC-INV-LIB-022.
