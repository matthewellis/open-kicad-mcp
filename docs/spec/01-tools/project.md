# Project, KiCad status, editor navigation, import

SPDX-License-Identifier: Apache-2.0

> **Inventory-derived additions:** 11 more tools from the KiCad feature inventory (`project` +7, `import` +1, `vcs` +2, `editor` +1), plus new parameters on existing tools, are specified in the section "Inventory-derived additions" at the end of this file. Counts in the tables below cover the core tools only.

## Domain intro

**Purpose.** These tools cover the project as a set of files: creating it, describing it, renaming it and checkpointing it. They also save a board that KiCad has open, report and start the local KiCad, observe and select objects in KiCad's editors, and convert foreign designs into KiCad projects.

**Toolsets in this file**

| Toolset | Loaded at start | Active tools | Pending owner decision | Tools |
|---|---|---|---|---|
| `project` | yes (starter kit) | 10 | 0 | create_project, open_project, get_project_info, save_board, save_board_as, rename_project, snapshot_project, get_kicad_status, launch_kicad, open_schematic_viewer |
| `editor` | no | 5 | 0 | get_editor_state, get_editor_selection, set_editor_selection, resolve_navigation_target, resolve_cross_probe_target |
| `import` | no | 2 | 0 | import_eagle_project, import_board |
| `gui_driver` | no (excluded by owner ruling, DECISIONS.md 2026-12-16) | 0 | 10 | gui_install_driver, gui_uninstall_driver, gui_get_tree, gui_click, gui_run_action_plugin, gui_wait_for, gui_screenshot, gui_board_snapshot, gui_reload_and_open_plugin, gui_run_drc |

Session-style operations (`reload_board`, `discard_or_reload`, `close_project`, `is_dirty`) have stateless equivalents. See "Merged session tools" at the end of this file.

### Domain conventions

#### P1. No open-project state
- The server never holds a "current" project or board. `open_project` returns a **project descriptor**; it does not load anything.
- Every other tool takes explicit paths. A client that wants to detect changes keeps the `revision` values from the descriptor and passes them back as `expected_revision`.

#### P2. Project file set
For a project named `<n>` in directory `D`, the project file set is:

| Role | Path | Required |
|---|---|---|
| project file | `D/<n>.kicad_pro` | yes |
| root schematic | `D/<n>.kicad_sch` | no |
| board | `D/<n>.kicad_pcb` | no |
| local settings | `D/<n>.kicad_prl` | no |
| custom design rules | `D/<n>.kicad_dru` | no |
| project symbol library table | `D/sym-lib-table` | no |
| project footprint library table | `D/fp-lib-table` | no |
| KiCad backup folder | `D/<n>-backups/` | no |
| OKM project state | `D/.okm/` | no |

- Child sheets are the schematic files reachable from the root through hierarchical sheet references. The search is breadth-first, each file is visited once, and paths are resolved relative to the referring file's directory.
- The `project` input accepts any of the following, resolved by A-PRJ-01:
  - a `.kicad_pro`;
  - the project directory, which must contain exactly one `.kicad_pro`;
  - a `.kicad_sch` or `.kicad_pcb` whose stem matches a sibling `.kicad_pro`.

#### P3. Live KiCad
- Live operations go through KiCad's IPC API at the endpoint the server resolved at startup (02-behaviours). If nothing was found at startup, discovery is retried on each call.
- **Board identity rule:**
  - Any tool that acts on a board KiCad has open first matches the requested canonical `.kicad_pcb` path against KiCad's open-document list. It proceeds only on an exact match.
  - If the list is complete and the board is not in it, the result is `wrong_document`. If the list is incomplete or ambiguous, the result is `ambiguous_target`.
  - A request naming board A must never act on board B.
- `ipc_failure` objects use the kinds `not_configured`, `no_listener`, `access_denied`, `handshake_failed`, `transport_error` and `request_failed` (A-PRJ-05).

#### P4. KiCad lock files
- KiCad writes `~<file>.lck` beside a document it has open. A present lock means "KiCad may own this file".
- Tools in this domain that write design files refuse with `not_permitted` (`reason: file_open_in_kicad`, `paths`, hint to close the files in KiCad) if a lock exists for any file they would change, or IPC reports one open (owner ruling, DECISIONS.md "Owner rulings", 2026-12-16). No override. Locks are never removed by the server.

#### P5. Format versions
- New files are written in KiCad 10 format.
- Existing files keep the format version they were read in.
- A live save through KiCad would silently upgrade an older-format board. `save_board` and `save_board_as` therefore refuse when the running KiCad's format is newer than the file's, unless `allow_format_upgrade: true` is given (A-PRJ-07).

#### P6. Tests and the user's KiCad
- No test, harness scenario or CI job may call `save_board`, `save_board_as`, `set_editor_selection` or `launch_kicad` against a KiCad it did not start itself.
- Live scenarios use a harness-launched KiCad with its own configuration directory and its own IPC socket. The harness refuses to run if the resolved endpoint belongs to a KiCad it did not launch (DECISIONS: "Never reach the user's live KiCad").

---

## Toolset: `project`

### `create_project`
- **Toolset:** project · **Access:** write-file · **Mode class:** write · **Board access class:** n/a
- **Annotations:** readOnlyHint false, destructiveHint false, idempotentHint false, openWorldHint false
- **Purpose:** Create a new, empty KiCad project: `.kicad_pro`, root `.kicad_sch` and `.kicad_pcb`, optionally inheriting board setup from a template board.
- **Input:**
  | Field | Type | Req | Default | Notes |
  |---|---|---|---|---|
  | `directory` | string | yes | — | Target directory. Created, with parents, if missing (must lie inside allowed roots). |
  | `name` | string | yes | — | File stem, 1–100 chars. A trailing `.kicad_pro` is stripped. Refused if it contains a path separator, a NUL or a control character, is `.`/`..`, or uses one of `<>:"\|?*`. |
  | `paper` | string | no | `A4` | Schematic paper size, case-insensitive: `A5`, `A4`, `A3`, `A2`, `A1`, `A0`, `A`, `B`, `C`, `D`, `E`, `USLetter`, `USLegal`, `USLedger`. |
  | `portrait` | bool | no | `false` | Portrait schematic sheet. |
  | `title` | string | no | `name` | Title-block title written to the schematic and the board. |
  | `template_board` | string | no | — | Existing `.kicad_pcb` whose board setup is copied (A-PRJ-02). Missing file → `not_found`. |
  | `include_template_rules` | bool | no | `true` | With `template_board`: also copy the template project's custom rules file (`.kicad_dru`) if present. |
- **Output:**
  - `project`: `{name, directory, project_file, schematic, board}`, as absolute canonical paths in native OS form.
  - `files`: array of `{path, role, revision, format_version}`.
  - `template`: `{board, project_file|null, copied: [copper_layer_count, enabled_layers, layer_names, layer_types, stackup, design_settings, net_classes, custom_rules]}`, or null.
  - `changed: true`, `warnings`.
- **Side effects:**
  - Writes the three files, plus `.kicad_dru` when it was copied from a template, as one multi-file transaction (02-behaviours, multi-file writes). Either all files appear or none do.
  - Files are created with no-replace semantics.
  - The schematic has a fresh root UUID, an empty `lib_symbols`, the chosen paper and a title block with `title` and today's date. The board has a default 2-layer stack-up, or the template's, and the same title block. The `.kicad_pro` lists the root sheet UUID in `sheets` and has `meta.filename` set.
  - No library tables are created.
- **Errors:**
  - `conflict` (`paths`: every target that already exists). Nothing is written.
  - `invalid_argument`: bad `name` or `paper`.
  - `not_found`: `template_board` or its directory missing.
  - `path_not_allowed`.
  - `unsupported_capability`: the template board's format is newer than this server can read.
  - `outcome_uncertain`: the transaction could not prove completion (the journal remains for recovery).
- **KiCad versions:**
  - New files are always written in KiCad 10 format, including under KiCad 9. That KiCad 9 cannot open them is reported in `warnings` (`created_in_kicad10_format`) when the probed KiCad is 9.
  - A KiCad 9 template is read and its settings are re-expressed in 10 format.
- **Aliases:** none.
- **Notes:**
  - The tool refuses to overwrite, fails on a missing template and holds no state.
  - Template copying uses OKM's own file editor, not pcbnew (A-PRJ-02).
  - No-replace creation also covers a schematic that is open in KiCad.
  - The title block gets a title and date. The harness ignores the date.
- **Scenarios:** SC-PRJ-001, SC-PRJ-002, SC-PRJ-003, SC-PRJ-004, SC-PRJ-005.

### `open_project`
- **Toolset:** project · **Access:** read · **Mode class:** read · **Board access class:** n/a
- **Annotations:** readOnlyHint true, destructiveHint false, idempotentHint true, openWorldHint false
- **Purpose:** Return a **project descriptor**: the resolved file set, each file's format version, generator version and revision, and whether KiCad currently has the project's documents open. It loads nothing and keeps no state.
- **Input:**
  | Field | Type | Req | Default | Notes |
  |---|---|---|---|---|
  | `project` | string | yes | — | `.kicad_pro`, project directory, or a `.kicad_sch`/`.kicad_pcb` of the project (P2). |
  | `check_live` | bool | no | `true` | Query KiCad over IPC for open documents. |
  | `include_sheets` | bool | no | `true` | Walk the schematic hierarchy and describe every child sheet file. |
  | `timeout_seconds` | int | no | `5` | 1–60, bound for the IPC query. |
- **Output:**
  - `project`: `{name, directory, project_file}`.
  - `files`: object keyed by role (`project_file`, `root_schematic`, `board`, `local_settings`, `custom_rules`, `sym_lib_table`, `fp_lib_table`). Each value is:
    - `path`, `exists`;
    - `revision`: content revision per 00-architecture §6, or null when the file is absent;
    - `size_bytes`, `modified_ms`;
    - `format_version`: the S-expression `version` token, or for `.kicad_pro`/`.kicad_prl` the `meta.version` number;
    - `generator`, `generator_version`: null for JSON files and when absent;
    - `kicad_major`: 9, 10 or 11, derived from the format-version table; null when unknown;
    - `lock_present` (bool).
  - `sheets`: present with `include_sheets`. Array of `{path, exists, revision, format_version, generator_version, sheet_instance_count, lock_present}`. Missing child files are listed with `exists: false`. A file reached twice is listed once. A cycle adds the warning `sheet_cycle`.
  - `kicad_version_family`:
    - `{min_major, max_major, mixed (bool)}` across all design files;
    - `newer_than_supported` (bool), when any file is newer than the KiCad 11 best-effort table.
  - `live`: present with `check_live`.
    - `{kicad_reachable, ipc_failure|null, kicad_version|null}`;
    - `board_open`: bool, or null when unknown;
    - `schematic_open`: bool or null. It comes from IPC if the schematic editor is addressable, else from lock evidence with `schematic_open_evidence: lock_file`;
    - `open_documents`: `[{type: pcb|schematic|project, path}]`;
    - `message`.
  - `warnings`: for example `mixed_format_versions`, `file_newer_than_supported`, `name_mismatch` (the `.kicad_pro` `meta.filename` differs from the file name).
- **Side effects:** none. It reads files and sends read-only IPC requests (Ping, GetVersion, GetOpenDocuments).
- **Errors:**
  - `not_found`: no `.kicad_pro` could be resolved. For a directory with none, `what: project_file`.
  - `ambiguous_target`: a directory with several `.kicad_pro` (`candidates`).
  - `invalid_argument`: an unsupported extension.
  - `path_not_allowed`.
  - IPC failures never make this tool fail. They are reported in `live.ipc_failure`.
- **KiCad versions:** The format-version → major table lives in the version adapter. Unknown newer versions map to `kicad_major: null` with `newer_than_supported: true`.
- **Aliases:** `open_board` (when given a `.kicad_pcb`).
- **Notes:**
  - Under the stateless model nothing is loaded as server state. The descriptor combines what KiCad has open with the file facts a client needs for later `expected_revision` checks.
  - A `.kicad_sch` or directory input is resolved to its project, not passed to a board loader.
- **Scenarios:** SC-PRJ-006, SC-PRJ-007, SC-PRJ-008, SC-PRJ-009.

### `get_project_info`
- **Toolset:** project · **Access:** read · **Mode class:** read · **Board access class:** n/a
- **Annotations:** readOnlyHint true, destructiveHint false, idempotentHint true, openWorldHint false
- **Purpose:** Read descriptive project metadata from the saved files: title blocks, text variables, sheet and item counts, and KiCad generator versions. It does not use KiCad or IPC.
- **Input:**
  | Field | Type | Req | Default | Notes |
  |---|---|---|---|---|
  | `project` | string | yes | — | As P2. |
- **Output:**
  - `name`, `project_file`, `schematic`, `board`, `schematic_exists`, `board_exists`, `modified_ms` (of the `.kicad_pro`).
  - `project_file_version` (`meta.version`).
  - `schematic_generator_version`, `board_generator_version`.
  - `kicad_version`: the common generator version when both design files agree, else null.
  - `title_block`: `{schematic: {title, date, revision, company, comments: [c1..c9]}|null, board: {...}|null}`. Empty fields are `""`.
  - `text_variables`: object from the `.kicad_pro`.
  - `counts`: `{sheet_files, sheet_instances, symbols, footprints|null, nets_in_board|null}`, from the saved files. `footprints` and `nets_in_board` are null when there is no board.
  - `revisions`: `{project_file, schematic, board}`.
  - `warnings`.
- **Side effects:** none.
- **Errors:**
  - `not_found` (`what: project_file`, `path`).
  - `invalid_argument`: the `.kicad_pro` is not valid JSON, with reason `malformed_project_file:`.
  - A design file that fails to parse is reported in `warnings` with its fields set to null. The tool still succeeds.
  - `path_not_allowed`.
- **KiCad versions:** Reads 9, 10 and 11-format files. Comment count: 9 comments in 10, 4 in older formats as present.
- **Aliases:** none.
- **Notes:**
  - The project file, generator versions and title block are all read from files, with no session.
  - The tool does not contact KiCad. Live status belongs to `open_project` and `get_kicad_status`.
- **Scenarios:** SC-PRJ-010, SC-PRJ-011.

### `save_board`
- **Toolset:** project · **Access:** write-live · **Mode class:** write · **Board access class:** live_only
- **Annotations:** readOnlyHint false, destructiveHint true, idempotentHint true, openWorldHint false
- **Purpose:** Ask the running KiCad to save **one named board** that it has open. Before saving, the server checks that the board KiCad holds is that exact board.
- **Input:**
  | Field | Type | Req | Default | Notes |
  |---|---|---|---|---|
  | `board` | string | yes | — | Canonical `.kicad_pcb` path that KiCad must have open. |
  | `expected_revision` | string | no | — | Live-board revision (commit id) from a previous live read or write. If KiCad's current live revision differs, the call fails with `conflict`. |
  | `allow_format_upgrade` | bool | no | `false` | Permit the save when the file on disk has an older format version than the running KiCad writes (P5). |
  | `timeout_seconds` | int | no | `30` | 1–300. |
- **Output:**
  - `board`, `saved: true`.
  - `revision`: the new file content revision, read back from disk.
  - `live_revision`.
  - `format_version_before`, `format_version_after`, `format_upgraded` (bool).
  - `changed`: true if the file bytes changed.
  - `warnings`.
- **Side effects:** KiCad writes its in-memory board to `board` through the IPC save command. This is the only effect: no other document is saved and no file is written by the server.
- **Errors:**
  - `kicad_unavailable` (`ipc_failure`): KiCad is not reachable.
  - `wrong_document` (`requested`, `open_documents`): KiCad answers, but its complete open-document list does not contain `board`.
  - `ambiguous_target`: the open-document list is incomplete, or several entries canonicalise to the same path.
  - `conflict` (`reason: revision_mismatch`): `expected_revision` differs.
  - `plan_blocked` (`reasons: [format_upgrade_required]`): the on-disk format is older and `allow_format_upgrade` is false.
  - `outcome_uncertain` (`board_state: unknown`, `retry_safe: false`): the save request was delivered but the reply was lost or undecodable.
  - `readback_mismatch`: KiCad reported success but the file cannot be read back or is unchanged while KiCad still reports unsaved changes.
  - `path_not_allowed`.
- **KiCad versions:** 9 and 10 support the IPC save command. On 11, availability is taken from the capability probe.
- **Aliases:** `save_project`.
- **Notes:**
  - Explicit `board` plus the identity check is mandatory. Saving whatever board KiCad has open could save a user's unrelated board.
  - OKM keeps no in-memory board. The external-change guard is `expected_revision`.
  - Save-As is a separate tool, `save_board_as`.
- **Scenarios:** SC-PRJ-012, SC-PRJ-013, SC-PRJ-014, SC-PRJ-015.

### `save_board_as`
- **Toolset:** project · **Access:** write-live (live) / write-file (closed board) · **Mode class:** write · **Board access class:** live_preferred
- **Annotations:** readOnlyHint false, destructiveHint false, idempotentHint false, openWorldHint false
- **Purpose:** Write a copy of a board to a new `.kicad_pcb` path. If KiCad has the board open, the copy is of KiCad's in-memory board. Otherwise it is a byte copy of the saved file.
- **Input:**
  | Field | Type | Req | Default | Notes |
  |---|---|---|---|---|
  | `board` | string | yes | — | Source `.kicad_pcb`. |
  | `output` | string | yes | — | Destination `.kicad_pcb`. Must not canonicalise to `board` (use `save_board`). |
  | `overwrite` | bool | no | `false` | Allow replacing an existing different file at `output`. |
  | `include_project` | bool | no | `false` | Also write a sibling `.kicad_pro` (and `.kicad_dru`, if the source has one) named after `output`'s stem, with `meta.filename` adjusted. |
  | `board_source` | string | no | `auto` | `auto` (live if KiCad has `board` open, else saved file) \| `live` \| `saved`. |
  | `allow_format_upgrade` | bool | no | `false` | Live copies only: as for `save_board`. |
  | `expected_revision` | string | no | — | Revision of the source (live or file, depending on the source used). |
- **Output:**
  - `board`, `output`.
  - `source`: `live|saved`.
  - `files_written`: `[{path, revision}]`.
  - `format_version`, `format_upgraded`, `changed: true`, `warnings`.
- **Side effects:**
  - Live: KiCad's save-a-copy IPC command writes `output`. KiCad's open document stays `board`, so the editor does not switch files.
  - Saved: the server copies `board` byte for byte, keeping its format version, using atomic writes.
  - With `include_project`, the project files are written by the server. All targets are written as one multi-file transaction.
- **Errors:**
  - `conflict` (`reason: target_exists`, `paths`): without `overwrite`.
  - `not_permitted` (`reason: file_open_in_kicad`): `output` or a sibling target is open in KiCad.
  - `invalid_argument`: `output` equals `board`, or a wrong extension.
  - `not_found`: the source is missing.
  - `kicad_unavailable`: `board_source: live` and KiCad is unreachable.
  - `wrong_document`: `board_source: live` and the board is not open.
  - `unsafe_file_fallback`: `auto` resolution cannot prove that KiCad does not hold the board. Examples are a lock file present while IPC is unreachable, or the board having been seen live earlier in this process.
  - `plan_blocked` (`format_upgrade_required`).
  - `outcome_uncertain`, `path_not_allowed`, `unsupported_capability`: the KiCad build lacks save-a-copy.
- **KiCad versions:** The save-a-copy IPC command is used if the capability probe reports it; otherwise live mode is `unsupported_capability`. Saved mode works for any version.
- **Aliases:** `save_as`.
- **Notes:**
  - There is no session, and KiCad's editor keeps the original. A client that wants to continue on the copy passes `output` as `board` in later calls.
- **Scenarios:** SC-PRJ-016, SC-PRJ-017.

### `rename_project`
- **Toolset:** project · **Access:** write-file · **Mode class:** write · **Board access class:** n/a
- **Annotations:** readOnlyHint false, destructiveHint true, idempotentHint false, openWorldHint false
- **Purpose:** Rename a project consistently: the file set and every place the project name is embedded inside files. This matches KiCad's "rename project", so that annotation survives (KiCad keys each symbol instance on the project name).
- **Input:**
  | Field | Type | Req | Default | Notes |
  |---|---|---|---|---|
  | `project` | string | yes | — | As P2. |
  | `new_name` | string | yes | — | New stem. Same validation as `create_project.name`. |
  | `rename_directory` | bool | no | `false` | Also rename the containing directory. Only allowed when its name equals the old project name and the target directory does not exist; otherwise reported as skipped. |
  | `dry_run` | bool | no | `true` | Plan only. |
  | `expected_plan_revision` | string | when `dry_run: false` | — | `plan_revision` from a dry run of the same request. |
- **Output:**
  - `dry_run`, `old_name`, `new_name`.
  - `renamed`: false when `new_name` equals the old name. That case is a success with `changed: false`.
  - `files`: `[{from, to, role}]`. Covers `.kicad_pro`, root `.kicad_sch`, `.kicad_pcb`, `.kicad_prl` and `.kicad_dru`, for those that exist.
  - `content_rewrites`: `[{file, kind, count}]`. `kind` is one of `project_meta_filename`, `local_settings_meta_filename`, `symbol_instance_project` or `sheet_instance_project`. Child sheets are reported under their unchanged names.
  - `backups_folder`: `{from, to}`, `{from, skipped_reason}`, or null.
  - `directory`: `{from, to}`, `{from, skipped_reason}`, or null.
  - `plan_revision`.
  - `revisions`: new revision per written file (apply only).
  - `changed`, `warnings`.
- **Side effects (apply):**
  - Renames the file set and rewrites the content as one journalled multi-file transaction (A-PRJ-03). Either everything ends renamed and rewritten, or nothing changes.
  - Then renames `<old>-backups` and, if requested, the directory.
  - Child sheet files keep their names.
  - Nothing outside the project directory is touched. User-level library tables that mention the project path are not edited; a warning says so if one is found.
- **Errors:**
  - `not_found`: the project is missing.
  - `invalid_argument`: bad `new_name`.
  - `conflict` (`reason: target_exists`, `paths`): any target file already exists.
  - `not_permitted` (`reason: file_open_in_kicad`, `paths`): KiCad has any file of the set open (lock file), or IPC reports any project document open.
  - `stale_target`: `expected_plan_revision` does not match a fresh plan.
  - `outcome_uncertain`: rollback could not be proven. The journal is kept and the result lists per-file state.
  - `path_not_allowed`.
- **KiCad versions:** Instance blocks exist in 9 and 10 formats. Files keep their format version. Sheet instance project names are rewritten in sheet `instances` blocks where present.
- **Aliases:** none.
- **Notes:**
  - The rename covers `.kicad_dru`, every sheet and the sheet-instance project names, and is all-or-nothing.
  - The dry-run default is `true`, per the plan/apply convention.
- **Scenarios:** SC-PRJ-018, SC-PRJ-019, SC-PRJ-020, SC-PRJ-021, SC-PRJ-022, SC-PRJ-023, SC-PRJ-024.

### `snapshot_project`
- **Toolset:** project · **Access:** write-file (output only) · **Mode class:** export · **Board access class:** n/a
- **Annotations:** readOnlyHint false, destructiveHint false, idempotentHint false, openWorldHint false
- **Purpose:** Checkpoint a project before risky edits. Writes PDF renders of the schematic and board, and/or a copy of the design files with a manifest of their revisions, into a new snapshot folder.
- **Input:**
  | Field | Type | Req | Default | Notes |
  |---|---|---|---|---|
  | `project` | string | yes | — | As P2. |
  | `output_dir` | string | no | `<project dir>/.okm/snapshots` | Parent folder. Each call creates a new sub-folder in it (see Side effects). Must be inside allowed roots. |
  | `label` | string | no | — | 1–64 chars. Characters outside `[A-Za-z0-9._-]` become `_` in folder and file names; the original is kept in the manifest. |
  | `include` | string[] | no | `["pdf","design_files"]` | Any of `pdf` (schematic PDF, all sheets, plus board PDF) and `design_files` (copies of the P2 file set, all child sheets and project-local `.kicad_sym` / `.pretty` libraries referenced through project library tables with `${KIPRJMOD}`). |
  | `board_layers` | string[] | no | KiCad's default PDF layer set | Layers for the board PDF. |
- **Output:**
  - `snapshot_dir`: absolute path of the new folder.
  - `files`: `[{path, kind: schematic_pdf|board_pdf|design_file|manifest, source|null}]`.
  - `manifest`: path of `snapshot.json`. It records the label, the UTC timestamp, the project and, for each copied or rendered source, its path and revision at snapshot time.
  - `timestamp` (ISO-8601 UTC), `label`, `warnings`.
- **Side effects:**
  - Creates `<output_dir>/<project name>_<YYYYMMDDTHHMMSSZ>[_<label>]/`. If the name exists, a `-2`, `-3`, … suffix is added.
  - Runs `kicad-cli sch export pdf` and, when a board exists, `kicad-cli pcb export pdf` (A-PRJ-04).
  - Copies design files byte for byte.
  - Never changes design files.
  - The default location is inside the project, in `.okm/`. A snapshot is an explicit user action, not an automatic backup.
- **Errors:**
  - `not_found`: the project or root schematic is missing.
  - `invalid_argument`: empty `include`, unknown `include` value, bad `label`.
  - `external_tool_failed` (`tool: kicad-cli`, `exit_code`, `stderr_tail`). The partially written snapshot folder is removed.
  - `unsupported_capability`: kicad-cli not found when `pdf` was requested.
  - `path_not_allowed`.
- **KiCad versions:** kicad-cli 9 and 10 both provide the PDF exporters. Option names come from the CLI adapter.
- **Aliases:** none.
- **Notes:**
  - PDFs and a folder copy are both offered, selected with `include`. The output location is always named and a revision manifest is written.
  - Prompt text and client logs are not captured. That would depend on one specific desktop client's log file.
- **Scenarios:** SC-PRJ-025, SC-PRJ-026, SC-PRJ-027.

### `get_kicad_status`
- **Toolset:** project · **Access:** read · **Mode class:** read · **Board access class:** n/a
- **Annotations:** readOnlyHint true, destructiveHint false, idempotentHint true, openWorldHint false
- **Purpose:** Health check of the local KiCad. Reports whether a KiCad process is running, whether its IPC API answers and why not, and which documents it has open. It also reports whether board tools would act live or on files for a given board.
- **Input:**
  | Field | Type | Req | Default | Notes |
  |---|---|---|---|---|
  | `timeout_seconds` | int | no | `5` | 1–300. Own deadline for the IPC check. A `handshake_failed` diagnosis needs a value above about 10 s. |
  | `board` | string | no | — | A `.kicad_pcb` to check. |
  | `include_processes` | bool | no | `true` | List detected KiCad processes. |
- **Output:**
  - `running`: a process was detected, or IPC answered.
  - `process_detected`.
  - `processes`: `[{pid, name, executable|null}]`. Only KiCad binaries are listed (A-PRJ-05). The server's own processes are never listed, and command lines are not returned.
  - `ipc`:
    - `{endpoint (redacted), origin, responsive (bool), ipc_failure: {kind, message}|null, timed_out (bool), elapsed_ms}`;
    - `kicad_version` (when responsive).
  - `open_documents`: `[{type: pcb|schematic|project, path}]`. Empty when not responsive. Editors that do not answer document queries are listed in `unaddressable_editors`.
  - `board_check`: present with `board`.
    - `{board, open_in_kicad: bool|null, lock_present, write_route: live|file|refused, read_route: live|saved, reason}`;
    - `write_route` follows the board-access rules in 00-architecture §5.4.
  - `capabilities`: the same map as `get_server_info.capabilities.features`.
  - `message`: one-sentence summary.
- **Side effects:** none. It lists processes and sends Ping, GetVersion and GetOpenDocuments.
- **Errors:** `invalid_argument` (timeout out of range), `path_not_allowed`. Unreachable KiCad is a normal result, not an error.
- **KiCad versions:**
  - Ping and GetOpenDocuments exist in 9 and 10.
  - On KiCad 10, schematic-editor document queries may be unhandled. Such an editor is listed in `unaddressable_editors`.
- **Aliases:** `check_kicad_ui`, `get_backend_state`.
- **Notes:**
  - UI detection and backend state are one tool. There is no session, so the "which backend" question is answered by the per-board `board_check`.
  - No dirty flags are reported, because KiCad's API offers no reliable dirty query and OKM holds no in-memory board.
- **Scenarios:** SC-PRJ-028, SC-PRJ-029, SC-PRJ-030, SC-PRJ-031.

### `launch_kicad`
- **Toolset:** project · **Access:** external (starts a process) · **Mode class:** write · **Board access class:** n/a
- **Annotations:** readOnlyHint false, destructiveHint false, idempotentHint false, openWorldHint true
- **Purpose:** Start the KiCad desktop application, optionally on a project or document, and optionally wait until its IPC API answers.
- **Input:**
  | Field | Type | Req | Default | Notes |
  |---|---|---|---|---|
  | `project` | string | no | — | `.kicad_pro`, `.kicad_sch` or `.kicad_pcb` to open. |
  | `wait_ready` | bool | no | `true` | Poll IPC until it answers or the timeout expires. |
  | `timeout_seconds` | int | no | `30` | 1–300. |
  | `if_running` | string | no | `report` | `report`: when KiCad is already running, do not start another instance and return `launched: false`. `launch`: start a new instance anyway. |
- **Output:**
  - `launched` (bool).
  - `already_running` (bool).
  - `pid`: the started process, or null.
  - `executable`, `executable_source` (`config|beside_kicad_cli|path|platform_default`).
  - `project`.
  - `ipc_ready`: true, false, or null when not waiting.
  - `endpoint` (redacted).
  - `elapsed_ms`, `note`, `warnings`.
  - `ipc_never_answered`: if the process started but IPC never answered, `ipc_ready` is false and this warning says that KiCad's API may be disabled in its preferences.
- **Side effects:**
  - Spawns KiCad detached from the server: its own session or process group, with no console on Windows. It inherits the server's environment.
  - The server does not adopt or manage the process afterwards, and does not stop it on exit.
- **Errors:**
  - `not_found` (`what: kicad_executable`): the GUI binary cannot be located (A-PRJ-06).
  - `external_tool_failed`: the spawn failed, or the process exited within the wait window. Includes `exit_code` and `stderr_tail` when available.
  - `not_found`: the `project` file is missing.
  - `path_not_allowed`.
- **KiCad versions:** Any. On 9 and 10 the API must be enabled in KiCad's preferences for `ipc_ready` to become true.
- **Safety:**
  - This tool must **never** be used by OKM's tests, CI or the test harness against a user's KiCad.
  - Harness-launched KiCad instances are started by the harness itself, with a private configuration directory and private IPC socket, not through this tool.
  - When `OKM_TEST_SANDBOX=1` is set, `launch_kicad` refuses with `not_permitted`, to catch accidental use in tests.
- **Aliases:** `launch_kicad_ui`.
- **Notes:**
  - The tool launches when asked and reports the observed process and IPC state. It never reports a launch when no process appears.
  - The mode class `write` hides the tool in `readonly` and `manufacturing`.
- **Scenarios:** SC-PRJ-032, SC-PRJ-033.

### `open_schematic_viewer`
- **Toolset:** project · **Access:** external · **Mode class:** read · **Roadmap:** phase M9 (see 06-roadmap.md).
- **Annotations:** readOnlyHint true, destructiveHint false, idempotentHint false, openWorldHint false.
- **Purpose:** Show a schematic hierarchy to the human user in a viewer that refreshes when the files change.
- **Input:**
  | Field | Type | Req | Default | Notes |
  |---|---|---|---|---|
  | `schematic` | string | yes | | Root `.kicad_sch`. |
  | `viewer` | `auto` \| `configured` \| `system` | no | `auto` | `configured` runs the command in `OKM_SCHEMATIC_VIEWER` (argument: the root path). `system` renders every sheet to SVG with kicad-cli into a per-call temp directory and opens the first page with the OS default handler. `auto` = `configured` when set, else `system`. |
  | `watch` | bool | no | true | `system` mode only: re-render changed sheets while the server runs, ignoring KiCad lock and autosave files. Rendering always works from a temporary copy so KiCad saves are never blocked. |
- **Output:** `viewer` (resolved mode), `pid` (when a process was started), `render_dir` (system mode), `pages[]` (`{sheet_path, svg_path}`), `watching` (bool).
- **Side effects:** Starts an external process. Writes only into a temp directory outside the project.
- **Errors:** `not_found` (schematic), `external_tool_failed` (kicad-cli or viewer command failed), `unsupported_capability` (no desktop session, e.g. headless server; refused when `OKM_TEST_SANDBOX=1`).
- **KiCad versions:** any kicad-cli with `sch export svg`.
- **Notes:** OKM delegates display to a user-configured command or the OS default SVG handler, so no GUI framework is bundled. A bundled viewer is an owner question (05-open-questions).
- **Scenarios:** SC-PRJ-047.

---

## Toolset: `editor`

Observe KiCad's running editors and select exact objects in them.

### Shared rules
- Identity is always explicit: editor kind, project name and project path, then the document path (board) or the sheet-instance path (schematic). Nothing is inferred from "the active window".
- All tools need a reachable KiCad. Selection and cross-probe need the capability probe to report `ipc_selection`, which is KiCad 10 or newer in practice.

**Common identity inputs**

| Field | Type | Notes |
|---|---|---|
| `editor` | `schematic` \| `pcb` | |
| `project_name` | string | Non-empty. Exactly as reported by `get_editor_state`. |
| `project_path` | string | Non-empty. Exactly as reported by `get_editor_state`. |
| `document_path` | string | Saved `.kicad_pcb` for `pcb`, or saved `.kicad_sch` for `schematic`, where a tool requires it. |
| `sheet_instance_path` | string[] | Schematic only. Sheet UUIDs from root to leaf, each non-empty. The root sheet is `[<root uuid>]`. |
| `sheet_path_display` | string | Optional display string. Never used for identity. |

**Identity validation and errors**
- Schematic-only inputs given with `editor: pcb`, or a `.kicad_pcb` given for `editor: schematic`, fail with `invalid_argument` before any IPC.
- Live mismatches return `wrong_document` with a `reason`:
  - `project_not_open`, with `open_projects`;
  - `document_not_open`, with `open_documents`;
  - `sheet_instance_not_open`, with `open_sheet_instances`.
- KiCad unreachable → `kicad_unavailable` (`ipc_failure`).

**Two kinds of evidence (A-PRJ-08)**
- Live IPC proves that a context is open.
- The saved file proves the object's identity and kind.
- Results report both.

### `get_editor_state`
- **Toolset:** editor · **Access:** read · **Mode class:** read · **Board access class:** n/a
- **Annotations:** readOnlyHint true, destructiveHint false, idempotentHint true, openWorldHint false
- **Purpose:** Snapshot of what KiCad exposes at the configured endpoint: version, editors, open documents and the capabilities available for each editor.
- **Input:** `timeout_seconds` (int, optional, default 5, 1–60).
- **Output:**
  - `kicad_version` (`{full, major, minor, patch}`), `evidence_source: kicad_ipc`.
  - `editors`: one entry per editor kind, `{editor, addressable, unavailable_reason|null, documents: [{project_name, project_path, document_path, sheet_instances?}], capabilities}`.
  - `capabilities`: a map over `observe_documents`, `observe_active_context`, `read_selection`, `mutate_selection`, `cross_probe`, `activate_document`, `activate_sheet`, `reveal_object`, `center_object` and `fit_view`. Each value is `{available: bool, evidence_source, reason?}`.
  - `active_editor`, `active_document`, `active_sheet_instance`: always null, with `active_context_note`. KiCad offers no stable typed query for the foreground context, and document order must never be read as "active".
  - Activation, reveal, centring and fit are reported unavailable until KiCad offers typed commands for them.
- **Side effects:** none.
- **Errors:** `kicad_unavailable`. An editor that answers a document query as unhandled is marked `addressable: false`; this does not fail the call.
- **KiCad versions:** 10 baseline. On 9 the PCB editor is observable but selection capabilities follow the probe. Schematic-editor document queries may be unhandled on 10.0.x.
- **Aliases:** none.
- **Scenarios:** SC-PRJ-034, SC-PRJ-035.

### `get_editor_selection`
- **Toolset:** editor · **Access:** read · **Mode class:** read · **Board access class:** n/a
- **Annotations:** readOnlyHint true, destructiveHint false, idempotentHint true, openWorldHint false
- **Purpose:** Read the selection of one exactly identified editor, document and sheet instance.
- **Input:** the common identity fields:
  - `editor`, `project_name`, `project_path` (all required);
  - `document_path` (required for `pcb`);
  - `sheet_instance_path` (required for `schematic`);
  - `sheet_path_display`.
- **Output:**
  - `document`: the matched identity.
  - `items`: `[{kiid, kind, reference|null, sheet_instance_path|null}]`, with `kind` decoded from KiCad's typed item.
  - `count`.
  - `freshness`: `{open_documents_before, open_documents_after, consistent: true}`. KiCad's selection reply carries no document header, so the document list is read before and after the selection query and must agree.
- **Side effects:** none.
- **Errors:**
  - Identity errors as above.
  - `ambiguous_target`: several open documents match.
  - `unsupported_capability`: a selected item's type cannot be decoded. The whole read fails; items are never silently dropped. Also returned when the endpoint lacks the selection command.
  - `stale_target`: the document list changed during the read, or an item is malformed.
- **KiCad versions:** Requires `read_selection`.
- **Aliases:** none.
- **Scenarios:** SC-PRJ-036.

### `set_editor_selection`
- **Toolset:** editor · **Access:** write-live (editor UI state only; no design change) · **Mode class:** write · **Board access class:** n/a
- **Annotations:** readOnlyHint false, destructiveHint false, idempotentHint true, openWorldHint false
- **Purpose:** Clear one exact editor's selection, or add or remove objects, after validating every object against the saved document.
- **Input:** the common identity fields, with `document_path` required for both editors, plus:
  | Field | Type | Req | Default | Notes |
  |---|---|---|---|---|
  | `operation` | `clear` \| `add` \| `remove` \| `replace` | yes | — | `replace` = clear then add, verified as one transition. |
  | `object_kiids` | string[] | yes | — | Must be empty for `clear`. Otherwise 1–500 unique non-empty KIIDs. |
- **Output:**
  - `resolved_targets`: `[{kiid, kind, reference|null}]`, resolved against the saved file.
  - `mutation`: `{operation, before: [kiid], after: [kiid], verified: true}`.
  - `changed`.
- **Side effects:** Changes only KiCad's selection, using the typed clear, add-to-selection and remove-from-selection commands. No design data changes.
- **Errors:**
  - `invalid_argument` before any IPC: duplicate or empty KIIDs, or KIIDs given with `clear`.
  - `stale_target`: a KIID is not present in the saved document.
  - Identity errors.
  - `readback_mismatch` (`requested_kiids`, `before_kiids`, `after_kiids`): a fresh selection read after the change does not show exactly the expected before-to-after transition.
  - `unsupported_capability`: no `mutate_selection` capability.
- **KiCad versions:** Requires `mutate_selection`. Unsaved objects that exist only in the editor are not addressable; the saved file is the identity source.
- **Aliases:** `mutate_editor_selection`.
- **Scenarios:** SC-PRJ-037, SC-PRJ-038.

### `resolve_navigation_target`
- **Toolset:** editor · **Access:** read · **Mode class:** read · **Board access class:** n/a
- **Annotations:** readOnlyHint true, destructiveHint false, idempotentHint true, openWorldHint false
- **Purpose:** Resolve one saved object in an explicitly open project, document and sheet to a stable identity, without changing the editor.
- **Input:** the common identity fields, with `document_path` required, plus `object_kiid` (preferred) and/or `reference` (a designator such as `C10`). At least one of the two is required. If both are given they must agree.
- **Output:**
  - `target`: `{kiid, kind, reference|null, document_path, sheet_instance_path|null}`.
  - `matched_by` (`kiid|reference`).
  - `live_context_evidence`: `{source: kicad_ipc_open_documents, document}`.
  - `saved_evidence`: `{source: saved_file, path, revision}`.
- **Side effects:** none.
- **Errors:**
  - `ambiguous_target` (`candidates`): the reference matches more than one object in that document and sheet instance.
  - `not_found`: nothing matches.
  - `stale_target`: the KIID and reference disagree, or instance ownership is inconsistent.
  - Identity errors, `invalid_argument`.
- **KiCad versions:** Needs `observe_documents`.
- **Aliases:** none.
- **Notes:** A clean miss is `not_found`. `stale_target` is kept for inconsistent saved data.
- **Scenarios:** SC-PRJ-039.

### `resolve_cross_probe_target`
- **Toolset:** editor · **Access:** read · **Mode class:** read · **Board access class:** n/a
- **Annotations:** readOnlyHint true, destructiveHint false, idempotentHint true, openWorldHint false
- **Purpose:** Map a schematic symbol to its board footprint, or the reverse, using the saved symbol-path link. Both documents must be open live. It does not activate windows or change the selection.
- **Input:**
  | Field | Type | Req | Notes |
  |---|---|---|---|
  | `source_editor` | `schematic` \| `pcb` | yes | |
  | `project_name`, `project_path` | string | yes | |
  | `schematic_document_path` | string | yes | `.kicad_sch` containing the symbol. |
  | `pcb_document_path` | string | yes | `.kicad_pcb`. |
  | `schematic_sheet_instance_path` | string[] | yes | Sheet instance of the symbol. |
  | `source_object_kiid` | string | yes | Symbol UUID (schematic source) or footprint KIID (pcb source). |
  | `sheet_path_display` | string | no | Display only. |
- **Output:**
  - `resolution`: `{source: {kiid, kind, reference}, destination: {kiid, kind, reference}, symbol_path: [uuid…]}`.
  - `live_context_evidence`: `{source_document, destination_document}`, both observed open.
  - `destination_navigation`: `{attempted: false, status: not_attempted, reason}`.
- **Side effects:** none.
- **Errors:**
  - `not_found` (`what: cross_probe_destination`, `source_kiid`, `reason`: `missing_link`, `malformed_link`, `instance_mismatch` or `reference_mismatch`).
  - `ambiguous_target` (`candidates`): several footprints carry the same symbol path.
  - Identity errors for either document.
  - `unsupported_capability`: KiCad lacks `cross_probe` (before 10).
  - Pin, pad and net cross-probing is not supported and is rejected by the schema.
- **KiCad versions:** 10 or newer by capability.
- **Aliases:** none.
- **Notes:** Failures use `not_found` or `ambiguous_target` with a `reason`, to keep the shared error table small.
- **Scenarios:** SC-PRJ-040, SC-PRJ-041.

---

## Toolset: `import`

### `import_eagle_project`
- **Toolset:** import · **Access:** write-file · **Mode class:** write · **Board access class:** n/a
- **Annotations:** readOnlyHint false, destructiveHint false, idempotentHint false, openWorldHint false
- **Purpose:** Convert an Autodesk Eagle design (XML `.brd`, and `.sch` when present) into a new KiCad project folder.
- **Input:**
  | Field | Type | Req | Default | Notes |
  |---|---|---|---|---|
  | `board_file` | string | yes | — | Eagle `.brd` (XML format; binary pre-6 files are refused). |
  | `schematic_file` | string | no | `<board stem>.sch` beside it, if present | Eagle `.sch`. |
  | `output_dir` | string | no | `<board dir>/<project_name>` | Created if missing. |
  | `project_name` | string | no | board stem | Spaces and `<>:"/\|?*` become `_`. |
  | `overwrite` | bool | no | `false` | Allow replacing existing output files. |
  | `run_erc` | bool | no | `true` | Run kicad-cli ERC on the converted schematic and report totals. |
  | `schematic_converter` | string | no | `auto` | `auto` (kicad-cli schematic import if the capability probe reports one, else OKM's converter) \| `kicad_cli` \| `builtin`. |
- **Output:**
  - `project`: `{name, directory, project_file}`.
  - `board`: `{path|null, status: ok|failed, message}`.
  - `schematic`: `{path|null, status: ok|failed|skipped, converter: kicad_cli|builtin|null, message, counts: {symbols, placements, sheets, nets, labels, junctions, dangling_wires}}`.
  - `symbol_library`: `{path, nickname: eagle_import}|null`.
  - `library_table`: `{path, action: created|entry_added|unchanged}`.
  - `erc`: `{ran, errors, warnings, by_type: {…}}|{ran: false, reason}`.
  - `outcome`: shared envelope, with `status: complete|partial`.
  - `revisions`, `warnings`.
- **Side effects:**
  - Writes `<name>.kicad_pcb` (from kicad-cli), `<name>.kicad_sch` plus child sheets (one per Eagle sheet), `<name>_eagle.kicad_sym` and `<name>.kicad_pro`.
  - Adds an `eagle_import` entry to the project `sym-lib-table`, creating the table if absent. Other entries are never removed.
  - The `.kicad_pro` is written only if at least one half succeeded.
  - All outputs of a successful half are written atomically. ERC report files go to a temporary directory that is deleted afterwards.
- **Errors:**
  - `not_found`: `board_file`, or an explicitly given `schematic_file`.
  - `invalid_argument`: not Eagle XML.
  - `conflict` (`reason: target_exists`, `paths`): without `overwrite`.
  - `conflict` (`reason: library_table_entry_exists`): a different `eagle_import` entry is already present.
  - `not_permitted` (`reason: file_open_in_kicad`).
  - `external_tool_failed`: both halves failed. Nothing is left behind.
  - `unsupported_capability`: kicad-cli without Eagle board import.
  - `path_not_allowed`.
  - If only one half fails, the call succeeds with `outcome.status: partial` and `failed_items` naming the half.
- **KiCad versions:** The board half needs kicad-cli `pcb import` (KiCad 10). On KiCad 9 the board half fails with `unsupported_capability` in `failed_items`, and the schematic half may still succeed. Output files are written in KiCad 10 format.
- **Long-running:** Up to 600 s for board import plus 120 s for ERC. Progress notifications are sent per phase.
- **Aliases:** none.
- **Notes:**
  - An existing `sym-lib-table` is merged, not replaced. The project is written only when some half succeeded, and a one-sided result is `partial`.
  - Eagle sheets map to KiCad hierarchical sheets, with global labels for cross-sheet nets (A-PRJ-10).
- **Scenarios:** SC-PRJ-042, SC-PRJ-043, SC-PRJ-044.

### `import_board`
- **Toolset:** import · **Access:** write-file · **Mode class:** write · **Board access class:** n/a
- **Annotations:** readOnlyHint false, destructiveHint false, idempotentHint false, openWorldHint false
- **Purpose:** Convert a third-party PCB layout file to `.kicad_pcb` with `kicad-cli pcb import`. Layout only; no schematic.
- **Input:**
  | Field | Type | Req | Default | Notes |
  |---|---|---|---|---|
  | `input_file` | string | yes | — | Vendor board file. |
  | `output` | string | no | `<input dir>/<input stem>.kicad_pcb` | Destination. |
  | `format` | string | no | `auto` | `auto` \| `altium` \| `cadstar` \| `eagle` \| `fabmaster` \| `pads` \| `pcad` \| `solidworks`. Values outside the set the installed kicad-cli accepts (from its help output, A-PRJ-11) → `unsupported_capability`. Binary Allegro `.brd` must use `auto`. |
  | `report` | string | no | `none` | `none` \| `json` \| `text`. Ask kicad-cli for an import report and return it inline. |
  | `overwrite` | bool | no | `false` | Allow replacing an existing `output`. |
- **Output:**
  - `output`.
  - `format`: as detected by kicad-cli, else as requested.
  - `report`: a parsed object for `json`, a string for `text`, absent for `none`. On a parse failure it is a string with the warning `report_unparsed`.
  - `revision`, `format_version`, `footprint_count`, `changed: true`, `warnings`.
- **Side effects:**
  - Runs kicad-cli with a 600 s budget. kicad-cli writes to a temporary sibling, which is then renamed onto `output`.
  - The report file goes to a temporary directory that is removed afterwards.
- **Errors:**
  - `not_found`: input missing.
  - `invalid_argument`: an unknown `format` or `report` value.
  - `conflict` (`target_exists`); `not_permitted` (`reason: file_open_in_kicad` on `output`).
  - `unsupported_capability`: kicad-cli lacks `pcb import`, as on KiCad 9.
  - `external_tool_failed`: non-zero exit or no output file.
  - `path_not_allowed`.
- **KiCad versions:** Requires KiCad 10's kicad-cli. On 11, the format list is probed.
- **Aliases:** `import_pcb`.
- **Notes:** An existing output is replaced only with `overwrite`.
- **Scenarios:** SC-PRJ-045, SC-PRJ-046.

---

## Toolset: `gui_driver` (excluded)

**Status:** **Excluded by owner ruling** (DECISIONS.md "Owner rulings", 2026-12-16): none of the ten tools is built. KiCad 11's IPC API is the intended replacement for UI-level automation. They are recorded as `excluded` in docs/coverage.md. The summary below is kept as a record of what was considered.

**What it is.** The reference drives KiCad's application UI rather than its design data: menu clicks, toolbar clicks, action plugins, window waits, screenshots and a scripted DRC dialog run. It does this over a second channel. A helper plugin installed into KiCad's per-version user plugin folder listens on a loopback TCP port protected by a token file. On Linux there is an alternative through the accessibility bus.

**Why excluded.**
1. It needs code running inside KiCad. That means a plugin OKM would have to write, package, version and install into the user's KiCad configuration. This is a distribution and support commitment beyond an MCP server.
2. It clicks UI elements by English label, with no confirmation, including destructive menu items. Localised KiCad builds break it, and an agent could discard work.
3. It overlaps with safer typed paths: kicad-cli DRC/ERC, IPC refill and IPC selection.
4. Its install and uninstall tools write into KiCad's user data folders, which conflicts with the "never reach the user's live KiCad" test rule unless heavily sandboxed.

**Owner question:** Is UI automation in scope for OKM at all? If yes: as a separate optional package, with its own plugin, licence review and a file-based enable flag instead of an environment variable in KiCad's process?

| Tool (if kept) | One-line intent |
|---|---|
| `gui_install_driver` | Deploy the helper plugin into each KiCad version's user plugin folder, with a version marker. |
| `gui_uninstall_driver` | Remove only helper folders that carry the marker. |
| `gui_get_tree` | Menus and toolbars of a KiCad frame, with advisory destructive flags. |
| `gui_click` | Activate a menu item or toolbar tool by label or id. |
| `gui_run_action_plugin` | Trigger an action plugin's menu entry asynchronously. |
| `gui_wait_for` | Wait for a window whose title contains a string. |
| `gui_screenshot` | PNG of a KiCad frame's on-screen area. |
| `gui_board_snapshot` | Zoom-to-fit then screenshot. |
| `gui_reload_and_open_plugin` | Refresh plugins then run one. |
| `gui_run_drc` | Open the DRC dialog, press Run and scrape the results. Use `run_drc` (verification) instead. |

None of these tools is built.

---

## Merged session tools

The stateless model has no server-side "loaded board". Session-style operations map onto stateless tools. Their names are informational aliases, like those in tool entries.

| Alias | Stateless equivalent | Notes |
|---|---|---|
| `reload_board`, `discard_or_reload` | `open_project` | Re-reading is implicit: every OKM read goes to the saved file or the live board. `open_project` returns fresh revisions. |
| `close_project` | `save_board` | To save before closing, call `save_board` with the explicit board path. Otherwise there is nothing to close. |
| `is_dirty` | `open_project` + `get_kicad_status` | File change detection: compare `revision` values. Live presence: `get_kicad_status`. KiCad's API gives no reliable dirty flag for the live editor, so none is reported. |


---

## Inventory-derived additions

These tools and parameters close the gaps found when the KiCad feature inventory (`docs/kicad-feature-inventory.md`) was mapped to this catalogue. Every one is verified in the harness against this spec and kicad-cli oracles.

| Toolset | New tools | Phase | Tools |
|---|---|---|---|
| `project` | 7 | M11 | `save_project_as_template`, `archive_project`, `import_project_settings`, `manage_embedded_files`, `expand_text`, `get_kicad_project_settings`, `set_kicad_project_settings` |
| `import` | 1 | M11 | `upgrade_kicad_files` |
| `vcs` (new) | 2 | M13 | `project_vcs`, `diff_design_files` |
| `editor` | 1 | M13 | `run_editor_action` |

Parameter extensions to `create_project`, `open_project`, `launch_kicad`, `get_editor_state` and `set_editor_selection` follow the new entries.

**Rules that apply to every entry below (owner rulings, DECISIONS.md):**
- **Files KiCad has open.** No tool writes a file on disk while KiCad holds it (lock file present, or IPC lists it open). The call fails with `not_permitted` (`reason: file_open_in_kicad`, `path`, hint "Close <file> in KiCad and retry"). `.kicad_pro` / `.kicad_prl` writers refuse the same way when KiCad has the project open. There is no override.
- **No network by default.** Actions that contact a network (git clone/pull/push) are opt-in and refuse with `not_permitted` (`reason: provider_disabled`, `config_key`) unless enabled.

The new toolset `vcs` is listed after `import` in the README toolset table. It is not part of the starter kit.

---

### `save_project_as_template`
- **Toolset:** project · **Access:** write-file · **Mode class:** write · **Board access class:** n/a
- **Annotations:** readOnlyHint false, destructiveHint false, idempotentHint false, openWorldHint false
- **Purpose:** Save an existing project as a KiCad project template (KiCad's "Save as Template"), so `create_project` and KiCad's own New Project from Template dialog can use it.
- **Input:**
  | Field | Type | Req | Default | Notes |
  |---|---|---|---|---|
  | `project` | string | yes | — | Source project (`.kicad_pro`, its directory, or any file of it). |
  | `name` | string | yes | — | Template name; becomes the template folder name. Same character rules as `create_project.name`. |
  | `template_dir` | string | no | user template dir | Parent folder for the template. Default: `KICAD_USER_TEMPLATE_DIR` as KiCad resolves it (path variables in `kicad_common.json`, then the per-version default under the KiCad documents folder). Must lie inside the allowed roots. |
  | `title` | string | no | `name` | Title written into `meta/info.html`. |
  | `description_html` | string | no | — | Body of `meta/info.html` (HTML fragment, ≤ 64 KiB). Script elements and event-handler attributes are stripped. |
  | `icon` | string | no | — | PNG to copy as `meta/icon.png` (KiCad shows 64×64 px; other sizes are accepted with warning `icon_not_64px`). |
  | `include` | string[] | no | design set | Globs relative to the project directory. Default: project file, all schematic sheets reachable from the root(s), board, `.kicad_dru`, project library tables, project-local libraries referenced through `${KIPRJMOD}`, drawing sheet, jobsets. |
  | `exclude_outputs` | bool | no | `true` | Leave out fabrication outputs, backups, `.history`, `.okm/`, lock files and `*-backups/`. |
  | `overwrite` | bool | no | `false` | Replace an existing template of the same name. |
- **Output:** `template {name, path, meta_dir, files: [{path, role}]}`, `skipped [{path, reason}]`, `changed: true`, `warnings`.
- **Side effects:** Creates `<template_dir>/<name>/` with copies of the selected files, keeping the project's file stem (KiCad renames files to the new project name when instantiating), plus `meta/info.html` and optionally `meta/icon.png`. Written as one multi-file transaction (A-INV-PRJ-03). The source project is not modified.
- **Errors:** `not_found` (project, icon); `conflict` (template exists and `overwrite` false); `invalid_argument` (bad name, icon not PNG, `description_html` too large); `path_not_allowed`; `outcome_uncertain`.
- **KiCad versions:** File route on 9, 10 and 11 (template layout unchanged since KiCad 5). Files are copied byte for byte, so their format version is kept. No capability needed.
- **Aliases:** none.
- **Phase:** M11
- **Covers:** F-PRJ-CORE-003
- **Scenarios:** SC-INV-PRJ-001, SC-INV-PRJ-002

### `archive_project`
- **Toolset:** project · **Access:** write-file · **Mode class:** write · **Board access class:** n/a
- **Annotations:** readOnlyHint false, destructiveHint false, idempotentHint false, openWorldHint false
- **Purpose:** Archive a project into a zip (KiCad's "Archive Project"), or unarchive such a zip into a directory.
- **Input:**
  | Field | Type | Req | Default | Notes |
  |---|---|---|---|---|
  | `action` | `archive` \| `unarchive` | yes | — | |
  | `project` | string | archive: yes | — | Source project. |
  | `output` | string | archive: no | `<project dir>/<name>-<YYYYMMDD-HHMMSS>.zip` | Zip path. Must not be inside a folder that the archive itself includes (refused, `reason: output_inside_archive`). |
  | `include` | string[] | no | `[design, libraries, fabrication, models, documents]` | Categories (A-INV-PRJ-01 table). `design` is always included. |
  | `extra_globs` | string[] | no | — | Further files, relative to the project directory. |
  | `archive` | string | unarchive: yes | — | Zip to extract. |
  | `extract_to` | string | unarchive: yes | — | Target directory (created if missing). |
  | `overwrite` | bool | no | `false` | archive: replace an existing zip. unarchive: replace existing files (a file KiCad holds is still refused). |
  | `expected_revision` | string | no | — | unarchive into an existing project: revision of its `.kicad_pro`. |
- **Output:** archive: `archive {path, size_bytes, sha256}`, `entries [{name, size, category}]`, `missing_references [{path, referenced_by}]` (3D models or libraries referenced but absent). unarchive: `extracted [{path, size}]`, `project` (descriptor of the extracted `.kicad_pro`, or null), `replaced [path]`. Both: `changed`, `warnings`.
- **Side effects:** archive writes one zip atomically (temp then rename). unarchive writes the extracted files as one multi-file transaction; it never follows symlinks in the archive and never writes outside `extract_to`.
- **Errors:** `not_found`; `conflict` (zip or target files exist and `overwrite` false; `reason: file_exists`, `paths`); `invalid_argument` (`reason: unsafe_entry` for absolute paths, `..` components, drive letters, symlinks or device entries; `zip_bomb_suspected` when the expanded size exceeds 50× the archive or 4 GiB; `not_a_zip`); `not_permitted` (`file_open_in_kicad`: unarchive would replace a file KiCad holds); `path_not_allowed`; `outcome_uncertain`.
- **KiCad versions:** Pure file and zip work; any version. Archives made on 9 and 10 are interchangeable because the files inside keep their format versions.
- **Aliases:** none.
- **Phase:** M11
- **Covers:** F-PRJ-ARCH-001, F-PRJ-ARCH-002
- **Scenarios:** SC-INV-PRJ-003, SC-INV-PRJ-004

### `import_project_settings`
- **Toolset:** project · **Access:** write-project-file · **Mode class:** write · **Board access class:** project_file (and file_only for board-stored categories)
- **Annotations:** readOnlyHint false, destructiveHint false, idempotentHint true, openWorldHint false
- **Purpose:** Copy chosen categories of settings from another project or board into this one (KiCad's "Import Settings from Another Project" and "Import Settings from Another Board").
- **Input:**
  | Field | Type | Req | Default | Notes |
  |---|---|---|---|---|
  | `source` | string | yes | — | `.kicad_pro`, project directory or `.kicad_pcb`. |
  | `target` | string | yes | — | Target project or board. |
  | `categories` | string[] | yes | — | Any of `board_layers`, `stackup`, `design_rules`, `predefined_sizes`, `net_classes`, `text_variables`, `severities`, `formatting`, `bom_presets`, `field_templates`, `mask_paste`, `text_defaults`, `teardrops`, `tuning_profiles` (10), `component_classes` (10), `custom_rules`. |
  | `net_class_mode` | `merge` \| `replace` | no | `replace` | `merge` keeps target classes not present in the source. |
  | `dry_run` | bool | no | `true` | Return the plan only. |
  | `expected_plan_revision` | string | apply: yes | — | |
- **Output:** `plan [{category, file, path (JSON pointer or board setup token), action: set|replace|unchanged, before_summary, after_summary}]`, `plan_revision`; on apply also `files [{path, revision}]`, `changed`, `warnings` (`category_absent_in_source`, `layer_count_differs`).
- **Side effects:** Rewrites only the listed sections of the target `.kicad_pro`, `.kicad_dru` and, for `board_layers`, `stackup`, `mask_paste`, `text_defaults`, `teardrops`, the target board's `setup`/`layers`/`general` blocks, as one multi-file transaction (A-INV-PRJ-04). Items on the board are never touched.
- **Errors:** `not_found`; `invalid_argument` (unknown category; `board_layers` would disable a layer that holds items, `reason: layer_in_use`, `layers`); `unsupported_capability` (`capability: fmt_tuning_profile` or `fmt_component_classes_pcb`, `required_version: "10"`, when the target is a KiCad 9 file and the category needs 10); `not_permitted` (`file_open_in_kicad`: the target project or board is open in KiCad); `stale_target`; `conflict`.
- **KiCad versions:** File route on 9, 10, 11. Values are re-expressed in the target file's version (A-INV-PRJ-04). 10-only categories into 9 files are refused as above. Live board change is not offered: KiCad 9/10 IPC has no setter for most of these sections, so an open board is refused.
- **Aliases:** none.
- **Phase:** M11
- **Covers:** F-PRJ-PROJ-002, F-PCB-SETUP-006
- **Scenarios:** SC-INV-PRJ-005, SC-INV-PRJ-006

### `manage_embedded_files`
- **Toolset:** project · **Access:** write-file (board: write-live when KiCad holds it) · **Mode class:** write · **Board access class:** live_preferred (boards only)
- **Annotations:** readOnlyHint false, destructiveHint true (remove), idempotentHint false, openWorldHint false
- **Purpose:** List, add, extract or remove files embedded in a schematic, board, symbol or footprint (fonts, datasheets, 3D models, drawing sheets), or embed everything a design references.
- **Input:**
  | Field | Type | Req | Default | Notes |
  |---|---|---|---|---|
  | `file` | string | yes | — | `.kicad_sch`, `.kicad_pcb`, `.kicad_sym` (with `symbol`) or `.kicad_mod`. |
  | `symbol` | string | `.kicad_sym`: yes | — | Symbol name inside the library. |
  | `action` | `list` \| `add` \| `extract` \| `remove` \| `embed_referenced` | yes | — | |
  | `path` | string | add: yes | — | File to embed (allowed roots apply; ≤ 64 MiB). |
  | `name` | string | add/extract/remove | file name of `path` | Embedded name; referenced as `kicad-embed://<name>`. |
  | `kind` | `font` \| `datasheet` \| `model` \| `worksheet` \| `other` | no | from extension | |
  | `output` | string | extract: yes | — | Destination file or directory. |
  | `referenced_kinds` | string[] | no | `[model, font, worksheet]` | `embed_referenced`: which referenced files to embed. |
  | `rewrite_references` | bool | no | `true` | `embed_referenced`: point the references at `kicad-embed://` names. |
  | `expected_revision` | string | no | — | |
- **Output:** `files [{name, kind, size_bytes, sha256, compressed: bool}]` (all actions); add/remove/embed_referenced also `added`/`removed`/`rewritten_references [{item, old, new}]`, `unresolved [{reference, reason}]`, `revision`, `changed`; extract: `written [{path, size}]`.
- **Side effects:** (A-INV-PRJ-05) add/remove/embed_referenced rewrite the `embedded_files` block (and references when asked) in one atomic write, or, for an open board on KiCad 10, one IPC commit through the embedded-files commands. extract writes only to `output`. `list` changes nothing (it is offered here for convenience; `get_project_info` does not report embedded files).
- **Errors:** `not_found` (file, symbol, embedded name, `path`); `conflict` (name exists on add; `expected_revision`); `invalid_argument` (wrong `symbol` use; file too large); `unsupported_capability` (`capability: fmt_embedded_files`, `required_version: "9"` for older files); `not_permitted` (`file_open_in_kicad` for an open schematic, symbol or footprint file, or an open board when `ipc_embedded_files` is absent, i.e. KiCad 9); `path_not_allowed`.
- **KiCad versions:** Embedded files exist in KiCad 9 and 10 formats (`fmt_embedded_files`). Closed files: file route on 9/10/11. Open boards: KiCad 10 IPC Get/Add/SetEmbeddedFiles (`ipc_embedded_files`); on 9 an open board is refused. KiCad 11: same, capability-probed.
- **Aliases:** none.
- **Phase:** M11
- **Covers:** F-PRJ-PROJ-003, F-SCH-SETUP-004, F-PCB-SETUP-009, F-SYM-PROP-006, F-FPE-PROP-008, F-SCH-SYM-014
- **Scenarios:** SC-INV-PRJ-007, SC-INV-PRJ-008

### `expand_text`
- **Toolset:** project · **Access:** read · **Mode class:** read · **Board access class:** n/a
- **Annotations:** readOnlyHint true, destructiveHint false, idempotentHint true, openWorldHint false
- **Purpose:** Expand KiCad text variables (`${VAR}`, `${REF:FIELD}`, system variables) and, on KiCad 10, text expressions (`@{…}`) the way KiCad would display them in a given context.
- **Input:**
  | Field | Type | Req | Default | Notes |
  |---|---|---|---|---|
  | `project` | string | yes | — | |
  | `text` | string | one of | — | Single text to expand (≤ 16 KiB). |
  | `items` | `[{text, context?}]` | one of | — | Up to 500 texts. |
  | `context` | object | no | project | `{schematic, sheet_instance_path?, reference?}` for schematic context (sheet, symbol fields), or `{board, reference?}` for board context. |
  | `variant` | string | no | — | Sets `${VARIANT}` / `${VARIANT_DESC}` (KiCad 10). |
  | `overrides` | `{name: value}` | no | — | Like kicad-cli `-D`; applied after project variables. |
  | `evaluate_expressions` | bool | no | `true` | Evaluate `@{…}` where supported. |
- **Output:** `results [{input, expanded, unresolved: [name], expression_errors: [{expression, message}], sources: [{name, source: system|project|sheet|symbol|override|variant}]}]`, `warnings` (`expressions_not_supported_in_kicad9`).
- **Side effects:** none.
- **Errors:** `not_found` (project, schematic, reference); `invalid_argument` (both or neither of `text`/`items`; text too long; recursion depth exceeded is reported per item, not as an error).
- **KiCad versions:** Pure-Python evaluator (A-INV-PRJ-02); no KiCad needed. Variables: 9, 10, 11. VCS variables (`${VCSHASH}` and friends, 10) are computed with local `git` when available, else unresolved. `@{…}` expressions are a KiCad 10 feature: for a project whose files are KiCad 9 format, they are left verbatim with warning `expressions_not_supported_in_kicad9`. When KiCad is live, the board-context result may be cross-checked with IPC ExpandTextVariables (`ipc_expand_text_variables`) and a mismatch is reported as warning `kicad_disagrees`.
- **Aliases:** none.
- **Phase:** M11
- **Covers:** F-PRJ-PROJ-001, F-SCH-ADV-001, F-SCH-ADV-002, F-SCH-FLD-006, F-PCB-SETUP-005
- **Scenarios:** SC-INV-PRJ-009, SC-INV-PRJ-010

### `get_kicad_project_settings`
- **Toolset:** project · **Access:** read · **Mode class:** read · **Board access class:** n/a
- **Annotations:** readOnlyHint true, destructiveHint false, idempotentHint true, openWorldHint false
- **Purpose:** Read KiCad's own project settings from `.kicad_pro` by section, as a typed view plus the raw JSON (not OKM preferences; those are `get_project_config`).
- **Input:**
  | Field | Type | Req | Default | Notes |
  |---|---|---|---|---|
  | `project` | string | yes | — | |
  | `sections` | string[] | no | all | `text_variables`, `bus_aliases`, `schematic_formatting`, `field_name_templates`, `bom_presets`, `bom_format_presets`, `annotation`, `pin_swap`, `component_classes`, `net_class_colors`. |
  | `include_raw` | bool | no | `false` | Also return each section's JSON subtree as stored. |
- **Output:** `project_file`, `revision`, `format_version`, one key per requested section with its typed value (schemas as in `set_kicad_project_settings`), `raw {section: json}` when asked, `absent [section]` (sections the file does not have; defaults are not invented).
- **Side effects:** none.
- **Errors:** `not_found`; `invalid_argument` (unknown section; `reason: parse_failed` for unreadable JSON).
- **KiCad versions:** File route; 9, 10, 11. KiCad 10-only keys (hop-over size, annotation reuse, unconstrained pin swap, component classes) appear in `absent` on 9 projects. Key paths per version live in the adapter's settings table (A-INV-PRJ-04).
- **Aliases:** none.
- **Phase:** M11
- **Covers:** F-SCH-SETUP-001, F-SCH-BUS-004, F-PRJ-PROJ-001
- **Scenarios:** SC-INV-PRJ-011

### `set_kicad_project_settings`
- **Toolset:** project · **Access:** write-project-file · **Mode class:** write · **Board access class:** project_file
- **Annotations:** readOnlyHint false, destructiveHint false, idempotentHint true, openWorldHint false
- **Purpose:** Change one section of KiCad's project settings in `.kicad_pro`: text variables, bus aliases, schematic formatting, field-name templates, BOM presets, annotation options, pin-swap option or net-class colours.
- **Input:**
  | Field | Type | Req | Default | Notes |
  |---|---|---|---|---|
  | `project` | string | yes | — | |
  | `section` | enum | yes | — | As in `get_kicad_project_settings`, except `component_classes` (use `set_component_classes`). |
  | `values` | object | yes | — | Typed per section (below). |
  | `mode` | `merge` \| `replace` | no | `merge` | `merge` updates the given keys; `replace` replaces the whole section. A key set to `null` in merge mode removes it. |
  | `expected_revision` | string | no | — | Revision of `.kicad_pro`. |

  Section value schemas:
  - `text_variables`: `{name: string}`. Names match `[A-Za-z_][A-Za-z0-9_]*`; system variable names (`PROJECTNAME`, `SHEETNAME`, `CURRENT_DATE`, …) are refused.
  - `bus_aliases`: `{alias: [member names]}`; members may themselves be vector buses (`D[0..7]`).
  - `schematic_formatting`: `{default_text_size, default_line_width, pin_symbol_size, label_offset_ratio, global_label_margin_ratio, junction_size: smallest|small|default|large|largest, hop_over_size (10): same enum, operating_point_overlay {voltage_precision, voltage_range, current_precision, current_range}, intersheet_refs {show, own_page, format_short, prefix, suffix}, dashed_line_ratios {dash, gap}}`; lengths in mm.
  - `field_name_templates`: `[{name, visible, url}]` (project level; global templates are `set_kicad_settings`).
  - `bom_presets` / `bom_format_presets`: `[{name, …KiCad preset keys}]`; preset names must be unique.
  - `annotation` (10): `{allow_reference_reuse: bool, unit_notation: alpha|dot_alpha|dot_number|underscore_alpha|underscore_number}`.
  - `pin_swap` (10): `{allow_unconstrained: bool}`.
  - `net_class_colors`: `{net_class: "#RRGGBB" | null}` (schematic wire colour override).
- **Output:** `section`, `before`, `after` (typed), `revision`, `changed`, `warnings`.
- **Side effects:** Atomic rewrite of `.kicad_pro`; every other key preserved byte-for-byte where the JSON writer allows (KiCad's own 2-space formatting). No other file touched.
- **Errors:** `invalid_argument` (schema violation with `field`; reserved variable name; duplicate preset); `unsupported_capability` (`capability: fmt_project_settings_10`, `required_version: "10"` for `annotation`, `pin_swap` or `hop_over_size` on a KiCad 9 project); `not_permitted` (`file_open_in_kicad`: KiCad has the project open; hint to close the project in KiCad); `conflict`; `not_found`.
- **KiCad versions:** File route on 9, 10, 11. KiCad 9/10 have no IPC setter for these sections (text variables are settable over IPC on the PCB side, but that writes the same `.kicad_pro` through KiCad, which OKM does not rely on). KiCad 11: if the capability probe finds project-settings commands, a future revision may route through them.
- **Aliases:** none.
- **Phase:** M11
- **Covers:** F-PRJ-PROJ-001, F-SCH-SETUP-001, F-SCH-SETUP-002, F-SCH-SETUP-005, F-SCH-BUS-004, F-SCH-LBL-005, F-SCH-WIRE-003, F-SCH-WIRE-005, F-SCH-FLD-005, F-SCH-ANN-005, F-PCB-SETUP-005
- **Scenarios:** SC-INV-PRJ-011, SC-INV-PRJ-012, SC-INV-PRJ-013

### `upgrade_kicad_files`
- **Toolset:** import · **Access:** write-file · **Mode class:** write · **Board access class:** file_only (boards)
- **Annotations:** readOnlyHint false, destructiveHint true (in place), idempotentHint true, openWorldHint false
- **Purpose:** Upgrade a schematic, board, symbol library or footprint library to the installed KiCad's current format, or convert a legacy or third-party library to KiCad format, using kicad-cli. This is the only OKM tool allowed to raise a file's format version, and only on explicit request.
- **Input:**
  | Field | Type | Req | Default | Notes |
  |---|---|---|---|---|
  | `kind` | `sch` \| `pcb` \| `sym` \| `fp` | yes | — | |
  | `input` | string | yes | — | File (`.kicad_sch`, `.sch`, `.kicad_pcb`, `.kicad_sym`, `.lib`, Altium `.SchLib`/`.IntLib`, Eagle `.lbr`, …) or footprint library directory. |
  | `output` | string | no | sibling `<stem>.upgraded.<ext>` | New path. Must not exist unless `overwrite`. |
  | `in_place` | bool | no | `false` | Replace `input` itself. Requires `confirm_in_place: true`. |
  | `confirm_in_place` | bool | no | `false` | |
  | `force` | bool | no | `false` | kicad-cli `--force` (rewrite even when already current). |
  | `dry_run` | bool | no | `true` | Report current and target versions and the command that would run; write nothing. |
  | `overwrite` | bool | no | `false` | |
- **Output:** `input {path, format_version, generator_version}`, `target_version`, `needs_upgrade`, `command` (argv without paths outside roots), on apply `output {path, format_version, revision}`, `kicad_cli_version`, `stderr_tail`, `changed`, `warnings` (`kicad9_cannot_open_result` when the probed KiCad is 10 and the project's other files are 9 format).
- **Side effects:** Runs kicad-cli on a private copy and publishes the result atomically (A-INV-PRJ-08). In-place upgrades keep no backup unless `OKM_BACKUP_DIR` is set (OQ-19).
- **Errors:** `not_found`; `conflict` (output exists); `invalid_argument` (`in_place` without `confirm_in_place`; kind/input mismatch); `unsupported_capability` (`capability: cli_sch_upgrade` or `cli_pcb_upgrade`, `required_version: "10"`, on a KiCad 9 kicad-cli; `cli_sym_upgrade`/`cli_fp_upgrade` exist on 9 and 10); `not_permitted` (`file_open_in_kicad`); `external_tool_failed`; `path_not_allowed`.
- **KiCad versions:** kicad-cli route only. `sym upgrade` and `fp upgrade`: 9 and 10. `sch upgrade` and `pcb upgrade`: 10 (`cli_sch_upgrade`, `cli_pcb_upgrade`). Third-party library formats accepted are whatever the probed kicad-cli accepts. KiCad 11: format list and flags probed.
- **Aliases:** none.
- **Notes:** DECISIONS forbids silent upgrades. This tool upgrades only when asked, defaults to a dry run and to a new output path, and needs a second confirmation for in-place upgrades.
- **Phase:** M11
- **Covers:** F-SCH-ADV-003, F-SCH-ADV-004, F-PCB-IMP-006, F-SYM-LIB-005, F-FPE-LIB-005, F-LIB-TBL-006, F-SCH-SYM-013, F-LIB-FMT-001, F-LIB-FMT-002
- **Scenarios:** SC-INV-PRJ-014, SC-INV-PRJ-015

### `project_vcs`
- **Toolset:** vcs · **Access:** write-file (local actions); external (remote actions) · **Mode class:** write · **Board access class:** n/a
- **Annotations:** readOnlyHint false, destructiveHint true (restore, switch), idempotentHint false, openWorldHint true (remote actions only)
- **Purpose:** Git operations on a project, or on KiCad 10's Local History repository: status, log, diff, init, commit, branch, switch, restore and, when enabled, clone, pull and push.
- **Input:**
  | Field | Type | Req | Default | Notes |
  |---|---|---|---|---|
  | `project` | string | yes (except clone) | — | |
  | `repository` | `project` \| `local_history` | no | `project` | `local_history` = the hidden `.history` repository KiCad 10 keeps in the project folder. |
  | `action` | `status` \| `log` \| `diff` \| `init` \| `commit` \| `branch` \| `switch` \| `restore` \| `clone` \| `pull` \| `push` | yes | — | `init`, `branch`, `switch`, `clone`, `pull`, `push` apply to `project` only. |
  | `files` | string[] | no | all project files | `commit`: paths to stage (project-relative); `diff`/`log`: limit to these. |
  | `message` | string | commit: yes | — | ≤ 8 KiB. |
  | `author` | `{name, email}` | no | git config, then KiCad's commit author settings | |
  | `branch` | string | branch/switch | — | `branch` creates; `switch` checks out (refuses with uncommitted changes unless `discard_changes`). |
  | `commit` | string | restore | — | Commit to restore from (`log` returns ids). |
  | `restore_scope` | `project` \| `files` | no | `project` | With `files`: only those paths. |
  | `remote` | string | no | `origin` | |
  | `url` | string | clone: yes | — | `https://` or `ssh://` only; credentials in the URL are refused. |
  | `clone_to` | string | clone: yes | — | New directory inside allowed roots. |
  | `confirm` | bool | remote, switch, restore | `false` | Must be `true` for clone, pull, push, switch and restore apply. |
  | `discard_changes` | bool | no | `false` | |
  | `dry_run` | bool | restore | `true` | Plan restore: files that would change. |
  | `expected_plan_revision` | string | restore apply | — | |
  | `limit` | int | no | 50 | log entries, 1–1000. |
- **Output:** status: `branch`, `ahead`, `behind`, `files [{path, state: modified|added|deleted|untracked|conflicted}]`, `kicad_files_modified`. log: `commits [{id, author, date, message, files_changed}]`. diff: `files [{path, status, semantic_summary}]` (summaries from `diff_design_files` for KiCad files). commit/branch/switch/init: `commit_id`/`branch`, `changed`. restore: `plan [{path, action}]`, `plan_revision`, on apply `restored [path]`, `revisions`. Remote: `remote`, `transferred_refs`, `stderr_tail`.
- **Side effects:** Runs the `git` executable with a fixed argument list (no shell). Commits, switch and restore change the working tree; restore writes files through a multi-file transaction (A-INV-PRJ-06). Remote actions contact the network.
- **Errors:** `not_found` (project, commit, branch); `invalid_argument` (action not valid for repository; URL with embedded credentials; missing required field); `conflict` (uncommitted changes on switch; merge conflicts on pull, with files); `not_permitted` (`reason: provider_disabled`, `config_key: OKM_ENABLE_GIT_REMOTE` for clone/pull/push; `file_open_in_kicad` for switch/restore/pull that would change a file KiCad holds; `confirm_required`); `unsupported_capability` (`capability: fmt_local_history`, `required_version: "10"` when `local_history` is requested and no `.history` repository exists for a project last saved by KiCad 9); `external_tool_failed` (git missing or failed, `stderr_tail` with credentials redacted); `network_error`; `stale_target`.
- **KiCad versions:** Independent of KiCad for `project` (plain git, X route). `local_history`: KiCad 10 creates the `.history` repository; OKM only reads it and restores from it and never commits into it (KiCad owns it). KiCad's per-project "disable git integration" and remote-update-interval settings are written with `set_kicad_settings`.
- **Opt-in, default off:** clone, pull and push (`OKM_ENABLE_GIT_REMOTE=1`). Local actions need no configuration.
- **Aliases:** none.
- **Phase:** M13
- **Covers:** F-PRJ-VCS-001, F-PRJ-VCS-002, F-PRJ-HIST-001
- **Scenarios:** SC-INV-PRJ-016, SC-INV-PRJ-017, SC-INV-PRJ-018

### `diff_design_files`
- **Toolset:** vcs · **Access:** read · **Mode class:** read · **Board access class:** n/a
- **Annotations:** readOnlyHint true, destructiveHint false, idempotentHint true, openWorldHint false
- **Purpose:** Semantic difference between two versions of a KiCad file (schematic, board, symbol library, footprint, project): what objects were added, removed or changed, ignoring UUID churn, ordering and float formatting. No merge.
- **Input:**
  | Field | Type | Req | Default | Notes |
  |---|---|---|---|---|
  | `a` | string | yes | — | Path, or `git:<rev>:<project-relative path>` (read with `git show`). |
  | `b` | string | yes | — | Same forms. |
  | `kind` | `auto` \| `sch` \| `pcb` \| `sym` \| `fp` \| `pro` | no | `auto` | From root token or extension. |
  | `tolerance` | number | no | 0.001 | Position tolerance, mm. |
  | `include_netlist` | bool | no | `false` | Schematics: also compare kicad-cli netlists (net membership as sets of (reference, pin)). |
  | `limit` | int | no | 500 | Changes returned; counts always complete. |
- **Output:** `kind`, `a {source, format_version}`, `b {…}`, `summary {added, removed, changed} per object type` (symbols, wires, labels, junctions, sheets, footprints, tracks, vias, zones, graphics, fields, pins, pads, settings keys), `changes [{type, identity (reference, uuid or key path), change: added|removed|changed, fields [{name, a, b}]}]`, `netlist_delta {nets_added, nets_removed, connection_changes [{net, added_pins, removed_pins}]}` when asked, `truncated`.
- **Side effects:** Temporary files for git blobs and netlists, deleted afterwards.
- **Errors:** `not_found`; `invalid_argument` (kinds differ; unparseable file, `reason: parse_failed`); `external_tool_failed` (git or kicad-cli).
- **KiCad versions:** Pure-Python S-expression/JSON comparison (A-INV-PRJ-07); 9, 10, 11 files, including a 9-vs-10 pair (format-only differences reported once as `format_upgrade`). Netlist part uses kicad-cli 9+.
- **Aliases:** none.
- **Phase:** M13
- **Covers:** F-PRJ-MISC-004 (diff part; merge is on the KiCad 11 watchlist)
- **Scenarios:** SC-INV-PRJ-019

### `run_editor_action`
- **Toolset:** editor · **Access:** write-live · **Mode class:** write · **Board access class:** live_only
- **Annotations:** readOnlyHint false, destructiveHint false, idempotentHint false, openWorldHint false
- **Purpose:** Ask the running PCB editor to perform one named KiCad tool action through the IPC RunAction command, limited to an allowlist of non-destructive view and display actions.
- **Input:**
  | Field | Type | Req | Default | Notes |
  |---|---|---|---|---|
  | `board` | string | yes | — | Board that KiCad must hold (exact identity, pcb.md P2). |
  | `action` | string | yes | — | KiCad action name (for example `common.Control.zoomFitScreen`). |
  | `timeout_seconds` | number | no | 10 | 1–60. |
- **Output:** `action`, `kicad_response` (status as reported), `outcome {status: complete|uncertain}` — KiCad acknowledges the request but does not confirm the effect, so the status is `uncertain` unless the action is in the verified list of the adapter, `warnings`.
- **Side effects:** Whatever the action does in the editor. Only allowlisted actions run. The default allowlist holds view-only actions (zoom fit/in/out, refresh, show/hide ratsnest, highlight net under the current selection, clear highlight, flip view). `OKM_RUN_ACTION_ALLOWLIST` (comma-separated names or prefixes) replaces it; entries matching the built-in denylist (delete, cleanup, fill, route, save, revert, undo, import, plugin, quit) are refused even when configured.
- **Errors:** `not_permitted` (`reason: action_not_allowlisted` or `action_denied`); `unsupported_capability` (`capability: ipc_run_action`); `kicad_unavailable`; `wrong_document`; `outcome_uncertain` (transport broke after sending).
- **KiCad versions:** IPC only. RunAction exists in the 9 and 10 APIs but its behaviour is not guaranteed and action names change between versions; names are validated against a per-version table and unknown names give `invalid_argument` (`reason: unknown_action`) unless `OKM_RUN_ACTION_ALLOWLIST` names them explicitly. KiCad 11: capability-probed.
- **Aliases:** none.
- **Notes:** RunAction is a fallback route the inventory marks unverified. Exposing it only behind an allowlist keeps it from becoming a back door around the typed, verified tools and around the GUI-driver exclusion.
- **Phase:** M13
- **Covers:** F-API-IPC-006
- **Scenarios:** SC-INV-PRJ-020

### `undo_last_edit`
- **Toolset:** project · **Access:** write · **Mode class:** write · **Board access class:** file_only
- **Annotations:** readOnlyHint false, destructiveHint true, idempotentHint false, openWorldHint false
- **Purpose:** Revert the most recent open-kicad-mcp edit(s) to a project, using the edit journal and the pre-write backups. Added by owner ruling (DECISIONS.md, "Undo: add a tool") as the undo route for an AI client.
- **Input:**
  | Field | Type | Req | Default | Notes |
  |---|---|---|---|---|
  | `project` | string | yes | — | Project path (`.kicad_pro` or its folder). |
  | `steps` | int | no | 1 | Number of most-recent journal entries to revert, newest first. 1–50. |
  | `dry_run` | bool | no | `true` | Plan only: list the files that would be restored and the edits being reverted. |
  | `journal_id` | string | no | — | Instead of `steps`, revert back to just before this journal entry. Mutually exclusive with `steps`. |
- **Output:** `reverted [{journal_id, tool, timestamp, files [path]}]`, `restored_files [{path, from_backup, sha256_before, sha256_after}]`, `remaining_undo_depth`, `dry_run`, `warnings`.
- **Side effects:** Restores each file's pre-edit content atomically from the backup store, in reverse journal order. Writes a new journal entry of kind `undo`, so an undo can itself be undone. Never touches files the reverted entries did not write.
- **Errors:**
  - `not_found` (`reason: no_journal_entries` or `unknown_journal_id`).
  - `conflict` (`reason: modified_outside_okm`): a file's current hash does not match the post-edit hash the journal recorded. Nothing is restored, and the conflicting paths are listed.
  - `not_permitted` (`reason: file_open_in_kicad`): KiCad holds one of the files.
  - `not_found` (`reason: backup_missing`): the backup was pruned or backups are disabled. The error names the setting.
  - The tool is all-or-nothing: on any error, no file is changed.
- **KiCad versions:** Format-agnostic (byte-level restore). Works for 9, 10 and 11 files.
- **Aliases:** none.
- **Phase:** M11 (needs the M0 journal and backup store; tests from M2 once write tools exist)
- **Covers:** substitute for the excluded interactive undo/redo features
- **Scenarios:**
  - Undo after one write restores byte-identical content.
  - `steps: 2` reverts two edits in order.
  - An external modification gives `conflict` with no changes.
  - A file open in KiCad gives `not_permitted`.
  - Undoing an undo re-applies the edit.
  - A dry run changes nothing.

---

### Parameter extensions to existing tools

#### `create_project` (+template, +create_subdirectory)
  | Field | Type | Req | Default | Notes |
  |---|---|---|---|---|
  | `template` | string | no | — | Template name (searched in the system template dir, then the user template dir) or a template directory path. Its files are copied and renamed from the template's stem to `name` (KiCad's rule: files whose stem equals the template project's stem are renamed; others keep their names); `meta/` is not copied. Mutually exclusive with `template_board`. |
  | `create_subdirectory` | bool | no | `false` | `true` writes the project into a new `<directory>/<name>/` folder, as KiCad's New Project dialog does by default. `false` (the base behaviour) writes directly into `directory`, which is KiCad's "do not create a new folder" option. |
- **Output additions:** `template.source` (resolved template path), `template.renamed [{from, to}]`.
- **Errors additions:** `not_found` (`what: template`); `invalid_argument` (`template` with `template_board`).
- **KiCad versions:** Template files keep their own format version (a KiCad 9 template yields a 9-format project, reported as warning `template_kicad9_format`).
- **Phase:** M11 · **Covers:** F-PRJ-CORE-001, F-PRJ-CORE-002 · **Scenarios:** SC-INV-PRJ-002

#### `open_project` (+list_files)
  | Field | Type | Req | Default | Notes |
  |---|---|---|---|---|
  | `list_files` | bool | no | `false` | Also return the whole project folder tree (KiCad's project file tree). |
  | `max_files` | int | no | 2000 | Cap for `files_tree`. |
- **Output additions:** `files_tree [{path, kind: project|schematic|board|symbol_lib|footprint_lib|design_block_lib|jobset|drawing_sheet|gerber|drill|model|document|other, size, modified}]`, `files_tree_truncated`. Hidden folders (`.history`, `.okm`, `.git`) are omitted.
- **Phase:** M11 · **Covers:** F-PRJ-CORE-005 · **Scenarios:** SC-INV-PRJ-021

#### `launch_kicad` (+app, +documents)
  | Field | Type | Req | Default | Notes |
  |---|---|---|---|---|
  | `app` | `kicad` \| `eeschema` \| `pcbnew` \| `gerbview` \| `bitmap2component` \| `pcb_calculator` \| `pl_editor` | no | `kicad` | Which KiCad program to start (located next to the detected KiCad install). |
  | `documents` | string[] | no | — | Files to open in that program (allowed roots apply). |
- **Errors additions:** `not_found` (`what: kicad_program`, the program is not installed); `not_permitted` under `OKM_TEST_SANDBOX` as for the base tool.
- **KiCad versions:** Program names per platform are in the adapter (macOS app bundle paths differ). `wait_ready` applies only to programs with an IPC server (`kicad`, `pcbnew`, `eeschema`).
- **Phase:** M11 · **Covers:** F-PRJ-CORE-004, F-PRJ-CORE-006 · **Scenarios:** SC-INV-PRJ-022

#### `get_editor_state` (+include_board_view)
  | Field | Type | Req | Default | Notes |
  |---|---|---|---|---|
  | `include_board_view` | bool | no | `false` | For an open PCB editor: visible layers, active layer, flipped view, layer presets and the current variant. |
- **Output additions:** `board_view {visible_layers, active_layer, flipped|null, presets|null, current_variant|null, source: ipc|prl}`; values KiCad does not expose are `null`.
- **KiCad versions:** `ipc_visible_layers` and active layer on 9 and 10; current variant needs `ipc_current_variant` (10). Missing capabilities give `null` with the capability name in `unavailable`.
- **Phase:** M12 · **Covers:** F-PCB-UI-001 (read side) · **Scenarios:** SC-INV-PRJ-023

#### `set_editor_selection` (+interactive_move)
  | Field | Type | Req | Default | Notes |
  |---|---|---|---|---|
  | `interactive_move` | bool | no | `false` | After a verified `add`/`replace` of footprints or board items, hand them to KiCad's interactive move tool so the user places them with the mouse. |
- **Output additions:** `interactive_move {requested, started: bool|null}`; KiCad returns before the user finishes, so OKM reports only that the request was accepted.
- **Errors additions:** `unsupported_capability` (`capability: ipc_interactive_move`); `invalid_argument` (`interactive_move` with `clear`/`remove`, or with schematic documents).
- **KiCad versions:** PCB editor only; InteractiveMoveItems on 9 and 10, probed.
- **Phase:** M12 · **Covers:** F-PCB-FP-003 · **Scenarios:** SC-INV-PRJ-023
