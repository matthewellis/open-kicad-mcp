# Design preferences and design guidelines

SPDX-License-Identifier: Apache-2.0

> **Inventory-derived additions:** 2 more tools from the KiCad feature inventory (`kicad_settings` +2), plus new parameters on existing tools, are specified in the section "Inventory-derived additions" at the end of this file. Counts in the tables below cover the core tools only.

## Domain intro

**Purpose.** These tools store the designer's preferences: fabrication constraints, preferred manufacturers and distributors, default passive parts, naming conventions, sourcing rules and free-text **design guidelines**. Other tools can apply them and an AI client can follow them. There is one user-level preference file and one optional project-level file. Project values override user values.

Preferences are **not** the server's startup configuration (`OKM_*` variables and the server config file, 02-behaviours). They are also **not** KiCad design rules: clearances and constraints stored in `.kicad_pro` or `.kicad_dru` are handled by the verification tools (`set_design_rules`, `get_design_rules`, `set_layer_constraints`). This is why the free-text rules are called **design guidelines** here.

**Toolset in this file:** `config` (8 tools, loaded at start as part of the starter kit).

| Tool | Access | Mode class |
|---|---|---|
| `get_user_config` | read | read |
| `set_user_config` | write-file | write |
| `get_project_config` | read | read |
| `set_project_config` | write-file | write |
| `get_effective_config` | read | read |
| `add_design_guideline` | write-file | write |
| `remove_design_guideline` | write-file | write |
| `list_design_guidelines` | read | read |

### Domain conventions

#### C1. File locations
- **User preferences:** `<user data dir>/open-kicad-mcp/config.json`. The user data dir is the platform's per-user application data directory: macOS `~/Library/Application Support`, Windows `%APPDATA%`, Linux `$XDG_DATA_HOME` or `~/.local/share`. `OKM_DATA_DIR` overrides the whole `<user data dir>/open-kicad-mcp` folder.
- **Project preferences:** `<project dir>/.okm/project.json`. The `project` input accepts a `.kicad_pro`, a project directory, or any file of the project (project.md P2).
- The project directory and the user data directory must both lie inside the allowed roots. The user data directory is always allowed for these tools.

#### C2. Robustness rules
- An **absent** file is never an error. Reads return the built-in defaults with `source: defaults`, and **no read tool ever writes a file**.
- An **unusable** file is never replaced, defaulted or overwritten. It fails with `invalid_configuration` (`path`, `reason`). The reason prefixes are:
  - `unreadable:` (I/O or permission error);
  - `malformed_json:` (parse error, with line and column);
  - `not_an_object:` (the root is not a JSON object);
  - `unsupported_schema_version:` (`schema_version` is newer than this server understands);
  - `schema_violation:` (a known key has the wrong type or range, with `field` set to the dotted key path).
- Set tools may repair a `schema_violation`. If the file parses as a JSON object, the write is allowed when the resulting document passes validation. JSON-level failures (`unreadable`, `malformed_json`, `not_an_object`) block writes too, so the user must fix those by hand.
- Unknown keys are preserved on every write and reported as warnings (`unknown_key`). This keeps the files forward-compatible.
- Writes are atomic (temporary sibling, fsync, rename). Every write returns the new `revision` (a content hash) and accepts `expected_revision`. A mismatch fails with `conflict` and writes nothing. If a write may have half-happened, the result is `outcome_uncertain`, and the caller should re-read before retrying.
- Files are written as UTF-8 JSON, pretty-printed with 2-space indentation and sorted keys, ending in a newline.

#### C3. Preference schema (version 1)
Both files use the same schema. Every key is optional in a file. Built-in defaults fill in user-level values. Project files have no defaults of their own: a key absent in the project inherits from the user level.

| Key | Type | Default (user level) | Meaning |
|---|---|---|---|
| `schema_version` | int | `1` | Written on every save. |
| `fab_constraints.fab_house` | string \| null | `null` | Preferred fabricator id, lower-case (e.g. `jlcpcb`, `pcbway`, `oshpark`, or any string). `null` means no preference: consuming tools use their own documented fallback. |
| `fab_constraints.layer_count` | int (1–64) | `2` | Default copper layer count. |
| `fab_constraints.board_thickness_mm` | number (> 0) | `1.6` | |
| `fab_constraints.min_track_width_mm` | number (> 0) | `0.15` | |
| `fab_constraints.min_clearance_mm` | number (> 0) | `0.15` | Copper-to-copper. |
| `fab_constraints.min_via_drill_mm` | number (> 0) | `0.3` | |
| `fab_constraints.min_via_diameter_mm` | number (> 0) | `0.6` | Must exceed `min_via_drill_mm`. |
| `fab_constraints.min_annular_ring_mm` | number (≥ 0) | `0.13` | |
| `fab_constraints.min_hole_to_hole_mm` | number (≥ 0) | `0.5` | |
| `fab_constraints.copper_weight_oz` | number (> 0) | `1` | Outer layers. |
| `fab_constraints.surface_finish` | string \| null | `null` | e.g. `hasl`, `enig`. |
| `preferred_manufacturers` | string[] | `[]` | Component manufacturers, in order of preference. |
| `preferred_distributors` | string[] | `[]` | Distributors, in order of preference. |
| `default_passives.<role>` | object `{value, package, rating?, notes?}` | see below | Default part for a role. All fields are strings. |
| `naming_conventions.ground_net` | string | `GND` | |
| `naming_conventions.power_net_prefix` | string | `""` | Prefix suggested for new supply nets (e.g. `VCC_`, `+`). |
| `sourcing.approved_vendor_list` | array of `{manufacturer, part_number?, notes?}` | `[]` | Parts approved for use. |
| `sourcing.derating` | object: part class → parameter → factor (0 < f ≤ 1) | see below | Maximum fraction of a rated value a design may use. |
| `design_guidelines` | array of guideline objects (C4) | `[]` | Free-text guidelines. |

- Default `default_passives` roles:
  - `decoupling_capacitor`: `{value: "100nF", package: "0402", rating: "16V X7R"}`;
  - `bulk_capacitor`: `{value: "10uF", package: "0805", rating: "16V X5R"}`;
  - `pull_up_resistor`: `{value: "10k", package: "0402"}`;
  - `pull_down_resistor`: `{value: "10k", package: "0402"}`.
  Additional roles are free-form names.
- Default `sourcing.derating`:
  - `capacitor.voltage` 0.8;
  - `resistor.power` 0.6;
  - `diode.forward_current` 0.8, `diode.reverse_voltage` 0.8;
  - `inductor.current` 0.8;
  - `led.forward_current` 0.8;
  - `mosfet.drain_current` 0.8, `mosfet.drain_source_voltage` 0.8;
  - `regulator.output_current` 0.8, `regulator.power` 0.7;
  - `connector.current` 0.8.
  Additional classes and parameters are allowed.

#### C4. Design guideline object
- Fields:
  - `id`: string, assigned by the server, `g-` followed by 8 lower-case hex digits. It is unique within one file.
  - `text`: string, 1–2000 chars, trimmed.
  - `tags`: string[], optional, each 1–40 chars.
  - `added_at`: ISO-8601 UTC.
- On read, a bare string entry in `design_guidelines` is accepted as `{text}` with a derived id. On the next write it is rewritten as an object.

#### C5. Merge rule (A-CFG-02)
- Effective = user (or defaults) deep-merged with the project file. Objects merge key by key, recursively. Scalars, `null` and arrays from the project replace the user value.
- Exception: `design_guidelines` is **concatenated**, user entries first, then project entries, each tagged with its `scope`. Guidelines are additive by nature.

---

### `get_user_config`
- **Toolset:** config · **Access:** read · **Mode class:** read · **Board access class:** n/a
- **Annotations:** readOnlyHint true, destructiveHint false, idempotentHint true, openWorldHint false
- **Purpose:** Read the user-level preference file, or the defaults if it does not exist.
- **Input:** none (an empty object).
- **Output:**
  - `config`: the whole object. Missing keys are filled from defaults, and `filled_from_defaults` lists the dotted paths that were filled.
  - `path`, `source` (`file|defaults`), `revision` (null when `defaults`), `warnings`.
- **Side effects:** none. It never writes defaults to disk.
- **Errors:** `invalid_configuration` (C2).
- **KiCad versions:** independent.
- **Aliases:** `load_user_config`.
- **Notes:**
  - A read-only tool must not write, so the defaults are returned without persisting. The first `set_user_config` creates the file.
  - The schema uses role-keyed passive objects, guideline objects, and a `null` fab-house default with no vendor bias.
- **Scenarios:** SC-CFG-001, SC-CFG-002.

### `set_user_config`
- **Toolset:** config · **Access:** write-file · **Mode class:** write · **Board access class:** n/a
- **Annotations:** readOnlyHint false, destructiveHint false, idempotentHint true, openWorldHint false
- **Purpose:** Set or remove one key of the user-level preferences, by dotted path, keeping every other key.
- **Input:**
  | Field | Type | Req | Default | Notes |
  |---|---|---|---|---|
  | `key_path` | string | yes | — | Dot-separated, e.g. `fab_constraints.fab_house`. Segments are 1–64 chars of `[A-Za-z0-9_-]`. Max depth 8. |
  | `value` | any JSON | when `unset` is false | — | New value. Validated against C3 for known keys. |
  | `unset` | bool | no | `false` | Remove the key instead. Removing an absent key is a no-op. |
  | `expected_revision` | string | no | — | Revision from a previous read or write. |
- **Output:**
  - `config`: the file as read back after writing.
  - `path`, `key_path`, `value` (read back; null when unset), `created` (the file did not exist before), `changed`, `revision`, `warnings`.
- **Side effects:**
  - Creates the data directory and the file if needed. A new file starts from an empty object plus `schema_version`; defaults are not copied in.
  - Missing intermediate objects are created.
  - An existing intermediate that is not an object fails with `invalid_argument` (`reason: path_through_non_object`), rather than being replaced.
- **Errors:**
  - `invalid_argument`: bad `key_path`, `value` missing without `unset`, a type or range failure for a known key (`field`), or setting `design_guidelines` to a non-array.
  - `invalid_configuration`: a JSON-level problem in the existing file.
  - `conflict` (`revision_mismatch`), `outcome_uncertain`.
- **KiCad versions:** independent.
- **Aliases:** `save_user_config`.
- **Notes:**
  - A non-object intermediate is refused rather than replaced, so no data is lost.
  - Only what the user set is written, so defaults can evolve between versions.
- **Scenarios:** SC-CFG-003, SC-CFG-004, SC-CFG-005.

### `get_project_config`
- **Toolset:** config · **Access:** read · **Mode class:** read · **Board access class:** n/a
- **Annotations:** readOnlyHint true, destructiveHint false, idempotentHint true, openWorldHint false
- **Purpose:** Read a project's preference overrides as stored, without merging.
- **Input:**
  | Field | Type | Req | Default | Notes |
  |---|---|---|---|---|
  | `project` | string | yes | — | Project file or directory (C1). |
- **Output:**
  - `config`: the stored object, or `{}` when absent.
  - `path`, `project_dir`, `source` (`file|absent`), `revision|null`, `warnings`.
- **Side effects:** none. It never creates `.okm/`.
- **Errors:** `invalid_configuration`, `not_found` (the project cannot be resolved), `ambiguous_target`, `path_not_allowed`.
- **KiCad versions:** independent.
- **Aliases:** `load_project_config`.
- **Notes:**
  - Under the stateless rule, `project` is required. There is no fallback to a server-configured project directory.
- **Scenarios:** SC-CFG-006, SC-CFG-007.

### `set_project_config`
- **Toolset:** config · **Access:** write-file · **Mode class:** write · **Board access class:** n/a
- **Annotations:** readOnlyHint false, destructiveHint false, idempotentHint true, openWorldHint false
- **Purpose:** Set or remove one project-level override by dotted path.
- **Input:** `project` (required), plus `key_path`, `value`, `unset` and `expected_revision`, as for `set_user_config`.
- **Output:** `config` (read back), `path`, `project_dir`, `key_path`, `value`, `created`, `changed`, `revision`, `warnings`.
- **Side effects:** Creates `<project dir>/.okm/` and `project.json` if needed. Nothing else in the project is touched.
- **Errors:** As for `set_user_config`, plus `not_found`, `ambiguous_target` and `path_not_allowed` for the project.
- **KiCad versions:** independent.
- **Aliases:** `save_project_config`.
- **Scenarios:** SC-CFG-006, SC-CFG-008.

### `get_effective_config`
- **Toolset:** config · **Access:** read · **Mode class:** read · **Board access class:** n/a
- **Annotations:** readOnlyHint true, destructiveHint false, idempotentHint true, openWorldHint false
- **Purpose:** The preferences that apply to a project: defaults, then the user file, then the project file (C5).
- **Input:**
  | Field | Type | Req | Default | Notes |
  |---|---|---|---|---|
  | `project` | string | no | — | Without it only defaults and the user level are merged. |
- **Output:**
  - `effective_config`.
  - `sources`: `{user: file|defaults, project: file|absent|not_requested}`.
  - `origins`: a map from each dotted leaf path to `default|user|project`, so the caller can see where every value came from.
  - `paths`: `{user, project|null}`, `revisions`: `{user|null, project|null}`.
  - `warnings`.
- **Side effects:** none.
- **Errors:**
  - `invalid_configuration` when **either** file is unusable, naming the file in `path`. Never a silent fall-back to defaults for that level.
  - `not_found` or `ambiguous_target` for `project`, and `path_not_allowed`.
- **KiCad versions:** independent.
- **Aliases:** none.
- **Notes:**
  - When both levels have guidelines, `design_guidelines` is concatenated rather than replaced (C5).
- **Scenarios:** SC-CFG-008, SC-CFG-009, SC-CFG-010.

### `add_design_guideline`
- **Toolset:** config · **Access:** write-file · **Mode class:** write · **Board access class:** n/a
- **Annotations:** readOnlyHint false, destructiveHint false, idempotentHint true, openWorldHint false
- **Purpose:** Append a free-text design guideline to the user or project preferences. Examples: "keep crystal traces under 10 mm", "prefer 0603 for hand-assembled boards".
- **Input:**
  | Field | Type | Req | Default | Notes |
  |---|---|---|---|---|
  | `text` | string | yes | — | 1–2000 chars after trimming. |
  | `scope` | `project` \| `user` | no | `project` | |
  | `project` | string | when `scope` is `project` | — | Project file or directory. |
  | `tags` | string[] | no | `[]` | Max 10. |
  | `expected_revision` | string | no | — | Of the target file. |
- **Output:** `guideline` (the stored object), `scope`, `path`, `created` (the file was new), `changed`, `revision`.
- **Side effects:**
  - Appends to `design_guidelines` in the chosen file, creating the file and folder if needed.
  - If a guideline with identical text (after trimming and whitespace collapsing, case-sensitive) already exists in that file, nothing is written. The result then has `changed: false` and returns the existing guideline.
- **Errors:**
  - `invalid_argument`: empty or over-long text, bad tags, `scope: project` without `project`.
  - `invalid_configuration`, `conflict`, `outcome_uncertain`, `path_not_allowed`.
- **KiCad versions:** independent.
- **Aliases:** `add_design_rule`.
- **Notes:**
  - The name avoids confusion with KiCad DRC design rules (verification domain).
  - The add is idempotent: a repeated add of the same text writes nothing.
- **Scenarios:** SC-CFG-011, SC-CFG-012.

### `remove_design_guideline`
- **Toolset:** config · **Access:** write-file · **Mode class:** write · **Board access class:** n/a
- **Annotations:** readOnlyHint false, destructiveHint true, idempotentHint false, openWorldHint false
- **Purpose:** Remove one design guideline from the user or project preferences.
- **Input:**
  | Field | Type | Req | Default | Notes |
  |---|---|---|---|---|
  | `id` | string | one of `id`, `text` | — | The `g-…` id from `list_design_guidelines`. |
  | `text` | string | one of `id`, `text` | — | The whole text. Whitespace is collapsed, case counts. |
  | `scope` | `project` \| `user` | no | `project` | Only this file is searched. |
  | `project` | string | when `scope` is `project` | — | Project file or directory. |
  | `expected_revision` | string | no | — | Of the target file. |
- **Output:** `removed` (the stored object), `remaining` (count in that file), `scope`, `path`, `changed`, `revision`.
- **Side effects:** rewrites the chosen file without the guideline. The key `design_guidelines` goes when the last one does; the file stays.
- **Errors:**
  - `invalid_argument`: neither or both of `id` and `text`, or `scope: project` without `project`.
  - `not_found` with the ids that exist; `ambiguous_target` when a hand-edited file holds the text more than once.
  - `invalid_configuration`, `conflict`, `outcome_uncertain`, `path_not_allowed`.
- **KiCad versions:** independent.
- **Aliases:** none.
- **Scenarios:** SC-CFG-013.

### `list_design_guidelines`
- **Toolset:** config · **Access:** read · **Mode class:** read · **Board access class:** n/a
- **Annotations:** readOnlyHint true, destructiveHint false, idempotentHint true, openWorldHint false
- **Purpose:** List the user-level and project-level design guidelines.
- **Input:**
  | Field | Type | Req | Default | Notes |
  |---|---|---|---|---|
  | `project` | string | no | — | Without it, only user guidelines are listed. |
  | `tag` | string | no | — | Filter by tag. |
- **Output:**
  - `user_guidelines`, `project_guidelines`: arrays of guideline objects, in file order.
  - `total`.
  - `sources`: `{user: file|defaults, project: file|absent|not_requested}`.
  - `paths`.
- **Side effects:** none.
- **Errors:** `invalid_configuration`, `not_found`, `ambiguous_target`, `path_not_allowed`.
- **KiCad versions:** independent.
- **Aliases:** `list_design_rules`.
- **Scenarios:** SC-CFG-011, SC-CFG-012.


---

## Inventory-derived additions

KiCad keeps its application preferences (paths, editor options, grids, hotkeys, backups, Git settings, PCM options, advanced flags) in per-version settings files. The `config` tools above deal only with OKM's own design preferences, so every KiCad preference feature was uncovered. A new toolset, `kicad_settings`, reads and writes those KiCad files. Harness scenarios check them against this spec and KiCad-written fixture files.

| Toolset | New tools | Phase | Tools |
|---|---|---|---|
| `kicad_settings` (new; not in the starter kit) | 2 | M11 | `get_kicad_settings`, `set_kicad_settings` |

### Conventions for `kicad_settings`

#### K1. Which files
| `file` value | KiCad file | Format |
|---|---|---|
| `common` | `kicad_common.json` | JSON (path variables under `environment.vars`, backups, Git, API enable and Python path, appearance, session, 3D cache, PCM auto-add settings) |
| `eeschema` | `eeschema.json` | JSON (schematic editor: grids, display options, field-name templates (global), simulator options) |
| `pcbnew` | `pcbnew.json` | JSON (PCB editor: grids, magnetic items, router settings, display) |
| `symbol_editor` | `symbol_editor.json` | JSON |
| `footprint_editor` | `footprint_editor.json` | JSON |
| `gerbview` | `gerbview.json` | JSON |
| `pl_editor` | `pl_editor.json` | JSON |
| `pcm` | `pcm.json` | JSON (repositories and package-manager state) |
| `hotkeys` | `user.hotkeys` | text: one `action<TAB>key` per line |
| `advanced` | `kicad_advanced` | text: `Key=Value` per line |
| `project_local` | `<project>.kicad_prl` | JSON (per-project local state: layer presets, viewports, last-used options); needs `project` |

The exact file names per KiCad version live in the adapter's settings table and are checked against what exists in the resolved config directory; a name KiCad does not have in the detected version is `invalid_argument` (`reason: file_not_in_this_version`).

#### K2. Config directory resolution
Order: `KICAD_CONFIG_HOME` (as KiCad documents it) → platform default (`~/Library/Preferences/kicad/<major>.0` on macOS, `%APPDATA%\kicad\<major>.0` on Windows, `$XDG_CONFIG_HOME/kicad/<major>.0` or `~/.config/kicad/<major>.0` on Linux). `<major>` comes from `kicad_version` when given, else from the detected KiCad (00-architecture §4.6). The resolved directory must lie inside the allowed roots for writes (the OQ-27 rule for global library tables applies to all KiCad settings files); reads are allowed whenever the directory is readable.

#### K3. KiCad running
KiCad loads these files at start and rewrites several of them on exit, so an external write while that KiCad version is running is lost or overwritten. Owner ruling: `set_kicad_settings` refuses with `not_permitted` (`reason: file_open_in_kicad`, `path`, hint "Quit KiCad <major> and retry") whenever a KiCad process of the same major version (or of an unknown version) is running with the same config folder, or IPC answers for that version. A process's config folder is read from its environment (`KICAD_CONFIG_HOME`, else the platform default), and is taken to be the current user's default when that cannot be read. A KiCad that uses another config folder does not block it. For `project_local` the rule is narrower: refused while KiCad has that project open. No override.

#### K4. Curated keys
A table in the adapter documents common keys with types, ranges and the KiCad versions that have them (for example `common.backup.enabled`, `common.backup.format` (`zip` | `incremental`, 10), `common.api.enable_server`, `common.api.interpreter_path`, `common.git.enable_integration`, `eeschema.appearance.show_hidden_pins`, `eeschema.window.grid.sizes`, `pcbnew.pcb_display.magnetic_pads`, `pcbnew.tools.router.mode`). A write to a key outside the table needs `allow_unlisted_key: true` and is type-checked only against the existing value's JSON type. Unknown keys found in files are preserved.

---

### `get_kicad_settings`
- **Toolset:** kicad_settings · **Access:** read · **Mode class:** read · **Board access class:** n/a
- **Annotations:** readOnlyHint true, destructiveHint false, idempotentHint true, openWorldHint false
- **Purpose:** Read KiCad's own application or project-local settings: one key, one subtree, a whole file, the path variables or the hotkey table, with the config directory KiCad would use.
- **Input:**
  | Field | Type | Req | Default | Notes |
  |---|---|---|---|---|
  | `file` | enum (K1) | yes | — | |
  | `key_path` | string | no | — | Dotted path into a JSON file, or a key name in `advanced`, or an action name in `hotkeys`. Absent = whole file. |
  | `kicad_version` | `9` \| `10` \| `11` | no | detected | Selects the versioned config directory. |
  | `project` | string | `project_local`: yes | — | |
  | `view` | `raw` \| `path_variables` | no | `raw` | `path_variables`: the effective path variables (user-defined from `kicad_common.json`, environment overrides, KiCad built-ins such as `KIPRJMOD`, and versioned fallbacks). |
- **Output:** `config_dir {path, source: env|default, version}`, `file {path, exists, revision}`, `value` (JSON value, text lines for `hotkeys`/`advanced`), `curated {type, versions, description}` when the key is in the table. With `view: path_variables`: `variables [{name, value, source: user|environment|builtin|fallback, fallback_from (e.g. KICAD9_SYMBOL_DIR → KICAD10_SYMBOL_DIR), exists}]`.
- **Side effects:** none. An absent file returns `exists: false` and `value: null`; nothing is created.
- **Errors:** `not_found` (`key_path` absent in an existing file; `project`); `invalid_argument` (`reason: parse_failed`; `file_not_in_this_version`); `path_not_allowed` (config dir unreadable outside roots).
- **KiCad versions:** File route for 9, 10 and 11 config directories. Versioned path-variable fallback (`KICAD9_*` → `KICAD10_*`) is reported as KiCad 10 resolves it (F-PRJ-PATH-002). `KICAD_CONFIG_HOME`, `KICAD_DOCUMENTS_HOME` and `KICAD_STOCK_DATA_HOME` are honoured as KiCad does and reported in `config_dir.source`.
- **Aliases:** none.
- **Phase:** M11
- **Covers:** F-PRJ-PREF-001, F-PRJ-PATH-001, F-PRJ-PATH-002, F-PRJ-PATH-003
- **Scenarios:** SC-INV-CFG-001, SC-INV-CFG-004

### `set_kicad_settings`
- **Toolset:** kicad_settings · **Access:** write-file · **Mode class:** write · **Board access class:** n/a
- **Annotations:** readOnlyHint false, destructiveHint false, idempotentHint true, openWorldHint false
- **Purpose:** Change KiCad's own application or project-local settings: one key, the path variables, or hotkeys (including importing a `.hotkeys` file), while KiCad is not running.
- **Input:**
  | Field | Type | Req | Default | Notes |
  |---|---|---|---|---|
  | `file` | enum (K1) | yes | — | |
  | `key_path` | string | one of | — | Key to set or unset. |
  | `value` | any JSON | with `key_path` | — | New value (lengths in KiCad's stored unit for that key; the curated table says which keys are mm, mils or internal units, and mm inputs are converted). |
  | `unset` | bool | no | `false` | Remove `key_path` (KiCad then uses its default). |
  | `path_variables` | `{NAME: path \| null}` | one of | — | `file: common` only. Writes `environment.vars`. Names must be upper-case `[A-Z0-9_]+`; `KIPRJMOD` and KiCad's built-ins are refused. `null` removes. |
  | `hotkeys` | `{action: key \| null}` | one of | — | `file: hotkeys` only. Keys in KiCad's notation (`Ctrl+Shift+D`); `null` removes the user binding. |
  | `import_hotkeys` | string | one of | — | Path to a `.hotkeys` file to merge into `user.hotkeys`. |
  | `kicad_version` | `9` \| `10` \| `11` | no | detected | |
  | `project` | string | `project_local`: yes | — | |
  | `allow_unlisted_key` | bool | no | `false` | K4. |
  | `create_missing` | bool | no | `false` | Create a missing JSON settings file containing only the written key. |
  | `expected_revision` | string | no | — | Revision of the target file. |
- **Output:** `file {path, revision}`, `before`, `after`, `conflicts [{key, actions}]` (hotkeys bound to more than one action), `changed`, `warnings` (`unknown_key_preserved`, `hotkey_conflict`, `path_does_not_exist`).
- **Side effects:** (A-INV-CFG-01) One atomic rewrite of the settings file, preserving every other key, KiCad's JSON layout (2-space indent) and, for text files, line order and comments. A missing JSON file is created (holding only the written key) only when `create_missing: true`; otherwise `not_found`.
- **Errors:** `not_permitted` (`reason: file_open_in_kicad` — KiCad of that version is running with the same config folder, or for `project_local` KiCad has the project open; hint to quit or close it); `invalid_argument` (more than one of `key_path`/`path_variables`/`hotkeys`/`import_hotkeys`; type or range violation with `field`; key outside the curated table without `allow_unlisted_key`; reserved variable name; unknown hotkey action for the version); `not_found`; `conflict`; `path_not_allowed` (config dir outside allowed roots); `invalid_configuration` (existing file unparseable — never overwritten).
- **KiCad versions:** File route only, 9, 10, 11 config dirs. Keys that exist only in one version (curated table) are refused on others with `unsupported_capability` (`capability: settings_key:<key>`, `required_version`). Examples: incremental backups, per-project Git disable and remote update interval, crash-reporting opt-in, customisable toolbars and Windows dark mode are KiCad 10 keys.
- **Aliases:** none.
- **Phase:** M11
- **Covers:** F-PRJ-PREF-001 … F-PRJ-PREF-007, F-PRJ-BAK-001, F-PRJ-VCS-002, F-PRJ-MISC-002, F-PRJ-MISC-003, F-PRJ-PATH-001, F-SCH-UI-005, F-SCH-UI-010, F-PCB-UI-007, F-PCB-RTR-002, F-SCH-FLD-005 (global templates), F-LIB-PCM-005, F-API-ADV-001
- **Scenarios:** SC-INV-CFG-002, SC-INV-CFG-003, SC-INV-CFG-004, SC-INV-CFG-005
