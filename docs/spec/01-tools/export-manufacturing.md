# Export and manufacturing tools

SPDX-License-Identifier: Apache-2.0

> **Inventory-derived additions:** 10 more tools from the KiCad feature inventory (`export` +4, `jobsets` +2, `gerber` +4), plus new parameters on existing tools, are specified in the section "Inventory-derived additions" at the end of this file. Counts in the tables below cover the core tools only.

## Purpose

These tools turn KiCad designs (saved schematics, and boards as KiCad has them open) into fabrication and documentation outputs. They cover plots, Gerbers, drill files, 3D models, BOMs, netlists and the exchange formats (IPC-D-356, GenCAD, IPC-2581, ODB++). They also assemble a fab-ready package, give a manufacturing readiness verdict and produce a rough cost estimate. Every output is produced by `kicad-cli`. OKM never uses pcbnew SWIG plotting. One exception is the JLCPCB assembly package, which takes its board geometry from a live KiCad over IPC (see `export_manufacturing_package`).

| Toolset | Active | Pending | Tools |
|---|---|---|---|
| `export` | 18 | 0 | `export_gerbers`, `export_drill`, `export_pcb_pdf`, `export_pcb_svg`, `export_pcb_dxf`, `export_3d`, `export_bom`, `export_netlist`, `export_ipcd356`, `export_position_file`, `export_gencad`, `export_ipc2581`, `export_odb`, `export_schematic_pdf`, `export_schematic_svg`, `export_schematic_dxf`, `export_schematic_ps`, `export_schematic_hpgl` |
| `manufacturing` | 3 | 0 | `export_manufacturing_package`, `validate_for_manufacturing`, `estimate_cost` |

## Domain conventions

General rules (paths, allowed roots, error model, revisions) are in `README.md`, `../02-behaviours.md` and `../00-architecture.md`. This section covers only what is specific to exports.

### E1. Source state: live copies of boards, saved schematics

- **Boards.** When KiCad's PCB editor holds the board, every tool here that reads a `.kicad_pcb` (the board exports, `source: board` BOMs, board reports, the board jobs of `run_jobset`, and `export_manufacturing_package` outside JLCPCB assembly) reads a copy of the open board, unsaved changes included, made as in verification.md convention 8 (`SaveCopyOfDocument` into a private temporary folder, the project's other inputs linked beside it, the folder removed when the call ends). The result reports `checked_source: live_copy` (E6). Otherwise, and in every fallback that convention 8 lists, the saved file is read and `checked_source` is `saved_file`.
- Paths of the copy never appear in results, errors or outputs: kicad-cli is given the copy, whose file name is the user's, and any output, message, `argv` or log that names the copy's folder names the user's folder instead (GenCAD, for example, writes the board's full path).
- **Schematics** are read from the files **on disk**: the schematic editor has no copy command. Unsaved schematic edits are not included.
- The warning `open_in_kicad` says that unsaved editor changes may be missing, so the caller should save first (`save_board` for boards). For a board it is given only when the saved file was read and KiCad may hold more: KiCad's board differs from the file (convention 8 says why in the message), or KiCad's lock file (`~<name>.lck`) is present. For a schematic, a project or a jobset it is given when the lock file is present. The export still runs.
- No export modifies an input design file.
- The only tool that reads live state is `export_manufacturing_package` with `fab_house: jlcpcb` and assembly enabled. It captures a stable live snapshot (A-EXP-11).

### E2. Output staging and publication (A-EXP-02)

- `kicad-cli` always writes into a fresh staging directory created next to the final destination, on the same filesystem.
- After `kicad-cli` exits, the expected outputs are verified: each must exist and be non-empty, and directory outputs must contain the expected set. Only then are they moved into place, file by file, with an atomic rename.
- If anything fails, nothing at the destination changes. Files that already exist are left untouched, and the staging directory is always removed.
- `files` in the result lists **only the files this call produced**. It is never a directory listing, so stale files from earlier runs never appear in it.
- Missing parent directories of `output` are created.
- An `output` that is a symlink, or that resolves to a KiCad design or library file, is refused with `invalid_argument` (`reason: output_is_design_file`). This covers `.kicad_pcb`, `.kicad_sch`, `.kicad_pro`, `.kicad_prl`, `.kicad_dru`, `.kicad_sym`, `.kicad_mod`, `fp-lib-table`, `sym-lib-table`, and also the input file itself.
- `overwrite` (bool, default `true`). When `false`, the call fails with `conflict` (`reason: output_exists`) if any file it would publish already exists, and writes nothing.

### E3. Running kicad-cli and judging success (A-EXP-01)

- **Invocation.** The tool runs the configured `kicad-cli` (02-behaviours, KiCad discovery) with an argument vector, never through a shell. Stdin is closed, and no console window opens on Windows.
- **Option mapping.**
  - A boolean option adds its flag only when it is `true`.
  - A valued option is passed only when the caller gave it, or when this spec states an explicit default. Otherwise `kicad-cli`'s own default applies, and the tool entry names that default.
  - An empty string that the caller gives explicitly is passed through. Example: `ref_range_delimiter: ""` disables ranges.
  - Each `define_vars` entry becomes a separate `--define-var KEY=VALUE`.
- **Timeouts.**
  - The default is 300 s per invocation; 3D exports use 600 s.
  - The configured `OKM_KICAD_CLI_TIMEOUT_S` raises both defaults.
  - On timeout the process is killed: `external_tool_failed` (`reason: timeout`).
- **Success is judged by the outputs, not the exit code alone.**
  - Exit 0 and every expected output verified (E2): success.
  - Non-zero exit but every expected output verified: success. The result carries the warning `kicad_cli_nonzero_exit` with the exit code and the stderr tail, because some `kicad-cli` builds exit non-zero on deprecation or migration warnings.
  - Any expected output missing or empty: `external_tool_failed` (`tool: "kicad-cli"`, `exit_code`, `stderr_tail`, the last 4 KiB; `reason: no_output` when the exit code was 0).
- **Older kicad-cli.** If `kicad-cli` reports that the input file is in a newer format than it supports (for example kicad-cli 9 reading a KiCad 10 file), the call fails with `unsupported_capability` (`capability: file_format`, `required_version`).
- **kicad-cli not found.** `external_tool_failed` with `reason: kicad_cli_not_found` and the locations searched.

### E4. Version-dependent subcommands and flags (A-EXP-03)

- The adapter layer probes which subcommands and options the configured `kicad-cli` supports, by parsing `--help` output. The result is cached per binary path and modification time.
- A request that needs a missing subcommand or option fails **before running** with `unsupported_capability` (`capability`: e.g. `kicad-cli sch export bom --variant`; `required_version`).
- Options the tool does not need are never passed speculatively.

### E5. Layers

- Layer names are KiCad's canonical names (`F.Cu`, `In1.Cu`, `B.Cu`, `F.SilkS`, `F.Mask`, `F.Paste`, `Edge.Cuts`, `User.1`, …), matched case-sensitively.
- Every requested layer is checked against the board's layer table, read from the saved file. An unknown name, or a layer the board does not enable, fails with `invalid_argument` (`field: layers`, naming the offending entries). Unknown names are never skipped silently.
- Layer lists keep the board's layer-table order, not the order the caller gave.

### E6. Common result fields

Every export result includes:
- `output`: absolute path of the file or directory written.
- `files`: array of `{path (absolute), bytes}` for every file published by this call, sorted by path.
- `source`: `{path, revision}`, the input file that was read and its revision (00-architecture §6). `path` is always the user's file; with a live copy, `revision` is the copy's.
- `checked_source`: `live_copy` | `saved_file` for a board input (E1); null for other inputs.
- `kicad_cli`: `{path, version, argv (array, input path included), exit_code, duration_ms}`. When a tool runs several invocations (for example Gerbers plus drill), this is an array.
- `warnings`: array of `{code, message}`.

### E7. Common errors

| kind | trigger |
|---|---|
| `invalid_argument` | schema violation; option combination kicad-cli would reject (checked up front where listed per tool); unknown/disabled layer; output is a design file or symlink |
| `not_found` | input board/schematic/project or `drawing_sheet` missing |
| `path_not_allowed` | input or output outside the allowed roots |
| `conflict` | `overwrite: false` and an output exists |
| `unsupported_capability` | kicad-cli lacks the subcommand or flag; input file newer than kicad-cli |
| `external_tool_failed` | kicad-cli not found, timed out, or produced no/empty output |

### E8. Annotations

- All `export` tools use: readOnlyHint false, destructiveHint false, idempotentHint true, openWorldHint false.
- Outputs are derived artefacts that can be regenerated, and design files are never written (E2), so overwriting a previous export is not treated as destructive.

### E9. Shared plot options

These options belong to the board plot tools (Gerber, PCB PDF/SVG/DXF), each of which lists the subset it accepts.

| Field | Type | Default | kicad-cli flag |
|---|---|---|---|
| `common_layers` | string[] | none | `--common-layers` (drawn into every plotted layer) |
| `drawing_sheet` | string (path) | none | `--drawing-sheet` |
| `define_vars` | object string→string | none | repeated `--define-var` |
| `exclude_refdes` | bool | false | `--exclude-refdes` |
| `exclude_value` | bool | false | `--exclude-value` |
| `include_border_title` | bool | false | `--include-border-title` |
| `subtract_soldermask` | bool | false | `--subtract-soldermask` (removes silkscreen from areas without solder mask) |
| `sketch_pads_on_fab_layers` | bool | false | `--sketch-pads-on-fab-layers` |
| `hide_dnp_on_fab_layers` | bool | false | `--hide-DNP-footprints-on-fab-layers` |
| `sketch_dnp_on_fab_layers` | bool | false | `--sketch-DNP-footprints-on-fab-layers` |
| `crossout_dnp_on_fab_layers` | bool | false | `--crossout-DNP-footprints-on-fab-layers` |
| `drill_shape` | enum `none`\|`small`\|`actual` | kicad-cli default (`actual`) | `--drill-shape-opt 0\|1\|2` (PDF, SVG, DXF only) |

---

## Toolset: `export`

### `export_gerbers`
- **Toolset:** export · **Access:** write-file · **Board access class:** n/a (a live copy when KiCad holds the board, E1; the saved file otherwise)
- **Annotations:** readOnlyHint false, destructiveHint false, idempotentHint true, openWorldHint false
- **Purpose:** Plot Gerber files for a board, by default one file per layer of the standard fabrication set plus Excellon drill files. It can instead merge chosen layers into a single Gerber file.
- **Input:**

  | Field | Type | Req | Default | Notes |
  |---|---|---|---|---|
  | `board` | string | yes | | `.kicad_pcb` |
  | `output` | string | yes | | Directory in `per_layer` mode. File path in `single_file` mode. |
  | `mode` | enum `per_layer`\|`single_file` | no | `per_layer` | `single_file` writes exactly one Gerber containing every requested layer (A-EXP-05). |
  | `layers` | string[] | no | see `layer_selection` | Explicit layers. Replaces the default set completely. Required (min 1) in `single_file` mode. |
  | `layer_selection` | enum `fabrication`\|`all_enabled`\|`board_plot_settings` | no | `fabrication` | Used only when `layers` is omitted. `fabrication`: the default set (A-EXP-04). `all_enabled`: every enabled layer. `board_plot_settings`: the layers and options saved in the board's plot settings (`--board-plot-params`). With `board_plot_settings`, the per-call plot options below must not be given (`invalid_argument`). |
  | `include_drill` | bool | no | true | Also run the drill export into the same directory. It uses Excellon, mm, absolute origin and separate PTH/NPTH files, so unplated holes cannot be plated by mistake. `per_layer` mode only. |
  | `protel_extensions` | bool | no | true | `false` adds `--no-protel-ext` (`.gbr` names). |
  | `x2` | bool | no | true | `false` adds `--no-x2`. |
  | `netlist_attributes` | bool | no | true | `false` adds `--no-netlist`. |
  | `aperture_macros` | bool | no | true | `false` adds `--disable-aperture-macros`. |
  | `use_drill_file_origin` | bool | no | false | `--use-drill-file-origin` |
  | `precision` | integer 5\|6 | no | kicad-cli default (6) | `--precision` |
  | plot options (E9) | | no | | `common_layers`, `drawing_sheet`, `define_vars`, `exclude_refdes`, `exclude_value`, `include_border_title`, `subtract_soldermask`, `sketch_pads_on_fab_layers`, the three `*_dnp_on_fab_layers` options |
  | `overwrite` | bool | no | true | E2 |

- **Output:**
  - The common fields (E6).
  - `mode`.
  - `layers`: the layers actually plotted, in board order.
  - `gerber_files`, `drill_files` and `job_file`: absolute paths, or null when not produced.
  - `emulated_single_file` (bool, `single_file` mode only).
  - `drill`: `{format: "excellon", units: "mm", separate_plated: true}` or null.
- **Side effects:**
  - Writes the files into `output`, staged and published as in E2.
  - In `per_layer` mode, kicad-cli also writes a `.gbrjob` job file, which is reported in `job_file`.
  - The Gerber and drill files are published together or not at all.
- **Errors:**
  - E7.
  - `invalid_argument` in these cases:
    - `single_file` without `layers`;
    - `include_drill: true` in `single_file` mode;
    - the `fabrication` default set is empty because the board enables no copper layers and none of the standard non-copper fabrication layers;
    - plot options given together with `board_plot_settings`.
  - `external_tool_failed` if the drill run fails. The Gerbers are then not published either.
  - In emulated `single_file` mode, `external_tool_failed` (`reason: unexpected_file_count`) unless exactly one non-job file results.
- **KiCad versions:**
  - 10: `pcb export gerbers` is used. `single_file` is emulated, because the singular `pcb export gerber` subcommand was removed.
  - 9: `single_file` uses the singular `pcb export gerber` when the capability probe finds it, and emulates otherwise.
  - 11: probe-driven.
- **Aliases:** `export_gerber`, `export_gerber_single`.
- **Notes:**
  - The default layer set is copper, mask, silk and outline, with no documentation layers. `layer_selection: all_enabled` plots every enabled layer.
  - Unknown layer names are refused, never skipped.
  - A failed drill run fails the whole call.
  - Only the files this call produced are listed, not every file in the directory.
  - There is no separate job-file option: kicad-cli always writes the job file in `per_layer` mode.
- **Scenarios:** SC-EXP-001, SC-EXP-002, SC-EXP-003, SC-EXP-004, SC-EXP-005, SC-EXP-006, SC-EXP-007, SC-EXP-040

### `export_drill`
- **Toolset:** export · **Access:** write-file · **Board access class:** n/a (a live copy when KiCad holds the board, E1; the saved file otherwise)
- **Annotations:** E8
- **Purpose:** Write drill files, and optionally drill maps, using `kicad-cli pcb export drill`.
- **Input:**

  | Field | Type | Req | Default | Notes |
  |---|---|---|---|---|
  | `board` | string | yes | | |
  | `output` | string | yes | | Directory. OKM adds the trailing separator that kicad-cli needs. |
  | `format` | enum `excellon`\|`gerber` | no | `excellon` | `--format` |
  | `origin` | enum `absolute`\|`plot` | no | `absolute` | `--drill-origin` |
  | `separate_plated` | bool | no | true | `--excellon-separate-th`. Excellon only. |
  | `excellon_units` | enum `mm`\|`in` | no | `mm` | `--excellon-units` |
  | `excellon_zeros` | enum `decimal`\|`suppress_leading`\|`suppress_trailing`\|`keep` | no | kicad-cli default (`decimal`) | `--excellon-zeros-format` |
  | `excellon_oval_format` | enum `route`\|`alternate` | no | kicad-cli default | `--excellon-oval-format` |
  | `excellon_mirror_y` | bool | no | false | `--excellon-mirror-y` |
  | `excellon_minimal_header` | bool | no | false | `--excellon-min-header` |
  | `generate_map` | bool | no | false | `--generate-map` |
  | `map_format` | enum `pdf`\|`gerberx2`\|`ps`\|`dxf`\|`svg` | no | kicad-cli default | `--map-format`. Requires `generate_map`. |
  | `gerber_precision` | integer 5\|6 | no | kicad-cli default | `--gerber-precision`. `format: gerber` only. |
  | `overwrite` | bool | no | true | |

- **Output:** E6, plus `drill_files` and `map_files` (absolute paths), `format`, `units`, `separate_plated`.
- **Side effects:** Writes the drill and map files (E2).
- **Errors:**
  - E7.
  - `invalid_argument` when an option is used with the wrong format: an `excellon_*` option with `format: gerber`, `gerber_precision` with `excellon`, or `map_format` without `generate_map`.
- **KiCad versions:** 9 and 10 alike.
- **Aliases:** none.
- **Notes:** OKM defaults to separate PTH/NPTH files, mm units and absolute origin, the setting fab houses expect. These defaults differ from kicad-cli's own.
- **Scenarios:** SC-EXP-008

### `export_pcb_pdf`
- **Toolset:** export · **Access:** write-file · **Board access class:** n/a (a live copy when KiCad holds the board, E1; the saved file otherwise)
- **Annotations:** E8
- **Purpose:** Plot board layers to PDF.
- **Input:**

  | Field | Type | Req | Default | Notes |
  |---|---|---|---|---|
  | `board` | string | yes | | |
  | `output` | string | yes | | File path for `single` and `multipage`. Directory for `separate`. |
  | `layers` | string[] | no | every enabled layer, in board order | |
  | `mode` | enum `single`\|`separate`\|`multipage` | no | `single` | `single`: all layers drawn on one page. `separate`: one PDF per layer. `multipage`: one PDF with a page per layer. |
  | `black_and_white` | bool | no | false | |
  | `theme` | string | no | kicad-cli default | Colour theme name |
  | `mirror` | bool | no | false | |
  | `negative` | bool | no | false | |
  | plot options (E9) | | no | | all of them, including `drill_shape` |
  | `overwrite` | bool | no | true | |

- **Output:** E6, plus `mode`, `layers`, `black_and_white`.
- **Side effects:** Writes the PDF files. In `single` mode, the file is published at exactly `output`, whatever name kicad-cli chose inside the staging directory.
- **Errors:** E7. `separate` mode with a file-like `output` (ending in `.pdf`) is `invalid_argument`.
- **KiCad versions:** `multipage` needs a kicad-cli that offers `--mode-multipage` (E4). 9 and 10 support `single` and `separate`.
- **Aliases:** `export_pdf`.
- **Notes:**
  - There is no page-size option.
  - The modes are a single enum, so contradictory mode flags cannot be expressed.
  - The output path is honoured exactly. The board name is never prefixed.
- **Scenarios:** SC-EXP-009, SC-EXP-010

### `export_pcb_svg`
- **Toolset:** export · **Access:** write-file · **Board access class:** n/a (a live copy when KiCad holds the board, E1; the saved file otherwise)
- **Annotations:** E8
- **Purpose:** Plot board layers to SVG.
- **Input:**

  | Field | Type | Req | Default | Notes |
  |---|---|---|---|---|
  | `board` | string | yes | | |
  | `output` | string | yes | | File for `single`. Directory for `multi`. |
  | `layers` | string[] | no | every enabled layer | |
  | `mode` | enum `single`\|`multi` | no | `single` | `multi`: one SVG per layer |
  | `page_size` | enum `page_with_frame`\|`page`\|`board_only` | no | kicad-cli default (`page_with_frame`) | `--page-size-mode 0\|1\|2` |
  | `fit_page_to_board` | bool | no | false | `--fit-page-to-board` |
  | `exclude_drawing_sheet` | bool | no | false | |
  | `black_and_white` | bool | no | false | |
  | `theme` | string | no | | |
  | `mirror`, `negative` | bool | no | false | |
  | plot options (E9) | | no | | `common_layers`, `drawing_sheet`, `define_vars`, `subtract_soldermask`, the fab-layer options, `drill_shape`. The plot options `exclude_refdes`/`exclude_value` are not offered (kicad-cli has no such flags for SVG). |
  | `overwrite` | bool | no | true | |

- **Output:** E6, plus `mode`, `layers`, `black_and_white`.
- **Side effects:** Writes the SVG files. A single SVG is published at exactly `output`.
- **Errors:** E7.
- **KiCad versions:** 9 and 10. `page_size` and `fit_page_to_board` are checked by the capability probe (E4).
- **Aliases:** `export_svg`.
- **Notes:** Hiding reference and value text is not offered, because kicad-cli's SVG exporter has no equivalent. This is recorded as an open question.
- **Scenarios:** SC-EXP-009, SC-EXP-011

### `export_pcb_dxf`
- **Toolset:** export · **Access:** write-file · **Board access class:** n/a (a live copy when KiCad holds the board, E1; the saved file otherwise)
- **Annotations:** E8
- **Purpose:** Plot board layers to DXF, for mechanical CAD.
- **Input:**

  | Field | Type | Req | Default | Notes |
  |---|---|---|---|---|
  | `board` | string | yes | | |
  | `layers` | string[] | yes | | min 1 |
  | `output` | string | yes | | Directory for `multi`. File for `single`. |
  | `mode` | enum `multi`\|`single` | no | `multi` | `multi`: one DXF per layer |
  | `output_units` | enum `mm`\|`in` | no | `mm` | `--output-units`. kicad-cli's own default is inches; OKM always passes this explicitly. |
  | `use_contours` | bool | no | false | `--use-contours` |
  | `use_drill_origin` | bool | no | false | `--use-drill-origin` |
  | plot options (E9) | | no | | all except `sketch_pads_on_fab_layers` |
  | `overwrite` | bool | no | true | |

- **Output:** E6, plus `mode`, `layers`, `output_units`.
- **Side effects:** Writes the DXF files.
- **Errors:** E7.
- **KiCad versions:** 9 and 10.
- **Aliases:** `export_dxf`.
- **Notes:** mm is the default unit, in line with the project-wide unit rule. Units are always passed explicitly, so results do not depend on the kicad-cli version.
- **Scenarios:** SC-EXP-012

### `export_3d`
- **Toolset:** export · **Access:** write-file · **Board access class:** n/a (a live copy when KiCad holds the board, E1; the saved file otherwise)
- **Annotations:** E8
- **Purpose:** Export a 3D model of the board in any format kicad-cli offers.
- **Input:**

  | Field | Type | Req | Default | Applies to | Notes |
  |---|---|---|---|---|---|
  | `board` | string | yes | | all | |
  | `output` | string | yes | | all | Model file |
  | `format` | enum `step`\|`stpz`\|`brep`\|`xao`\|`glb`\|`stl`\|`ply`\|`vrml`\|`u3d`\|`pdf3d` | no | `step` | | Selects the `pcb export <format>` subcommand. `pdf3d` is kicad-cli's 3D PDF. |
  | `include_unspecified` | bool | no | true | all | `false` adds `--no-unspecified` (leaves out footprints whose type is neither SMD nor through-hole). |
  | `include_dnp` | bool | no | true | all | `false` adds `--no-dnp`. |
  | `user_origin` | object `{x, y}` (mm) | no | | all | `--user-origin <x>x<y>mm` |
  | `origin` | enum `page`\|`grid`\|`drill` | no | `page` | non-VRML | `--grid-origin` / `--drill-origin` |
  | `substitute_models` | bool | no | false | non-VRML | `--subst-models` (uses a STEP/IGES file in place of a same-named VRML model) |
  | `board_only` | bool | no | false | non-VRML | |
  | `include_board_body` | bool | no | true | non-VRML | `false` adds `--no-board-body`. |
  | `include_components` | bool | no | true | non-VRML | `false` adds `--no-components`. |
  | `component_filter` | string | no | | non-VRML | `--component-filter` (references, wildcards allowed) |
  | `include_tracks`, `include_pads`, `include_zones`, `include_inner_copper`, `include_silkscreen`, `include_soldermask` | bool | no | false | non-VRML | `--include-*` |
  | `fuse_shapes` | bool | no | false | non-VRML | |
  | `cut_vias_in_body` | bool | no | false | non-VRML | |
  | `fill_all_vias` | bool | no | false | non-VRML | |
  | `min_distance_mm` | number | no | kicad-cli default | non-VRML | `--min-distance <n>mm` |
  | `net_filter` | string | no | | non-VRML | `--net-filter` |
  | `optimize_step` | bool | no | true | `step`, `stpz` | `false` adds `--no-optimize-step`. |
  | `vrml_units` | enum `mm`\|`m`\|`in`\|`tenths` | no | `mm` | `vrml` | `--units`. Always passed. |
  | `vrml_models_dir` | string | no | | `vrml` | `--models-dir`. Omitted means the models are embedded. |
  | `vrml_models_relative` | bool | no | false | `vrml` | |
  | `overwrite` | bool | no | true | all | OKM always passes `--force` to kicad-cli, because overwriting is decided by E2. |

- **Output:**
  - E6.
  - `format`.
  - `complete` (bool).
  - `skipped_models`: an array of `{reference, model}` for footprints whose 3D model could not go into this format. Examples: a VRML-only model in an OpenCASCADE format without substitution, or a model file that is missing.
  - When `skipped_models` is non-empty, `complete` is false and the warning `models_skipped` is added. The call still succeeds.
- **Side effects:** Writes the model file.
- **Errors:**
  - E7.
  - `invalid_argument` when an option is used with a format it does not apply to, for example `include_tracks` with `vrml` or `vrml_units` with `step`. The error lists the formats the option applies to.
  - `unsupported_capability` when the format's subcommand is missing.
- **KiCad versions:**
  - 9: `step`, `brep`, `xao`, `glb`, `stl`, `ply` and `vrml`.
  - 10: adds `stpz`, `u3d` and `pdf3d`.
  - The exact set is taken from the capability probe (E4).
- **Aliases:** `export_3d_cli`, `export_vrml`.
- **Notes:**
  - Options that do not apply to the chosen format are refused, so callers learn that the option had no effect.
  - OBJ is not offered.
  - `include_unspecified` keeps kicad-cli's default (include). Callers who want to leave those footprints out pass `false`.
  - VRML units default to mm and are always passed.
  - Footprints whose model could not be exported are reported in `skipped_models`.
- **Scenarios:** SC-EXP-013, SC-EXP-014, SC-EXP-015, SC-EXP-016

### `export_bom`
- **Toolset:** export · **Access:** write-file · **Board access class:** n/a (saved files; `source: board` reads a live copy when KiCad holds the board, E1)
- **Annotations:** E8
- **Purpose:** Write a bill of materials. The default builds it from the schematic using `kicad-cli sch export bom`, optionally for one KiCad 10 design variant. For a board with no schematic, it can be built from the board's footprints instead.
- **Input:**

  | Field | Type | Req | Default | Notes |
  |---|---|---|---|---|
  | `source` | enum `schematic`\|`board` | no | `schematic` | |
  | `schematic` | string | when `source: schematic` | | Root `.kicad_sch`. When `variant` is set and `project` is omitted, the project is located next to it. |
  | `project` | string | no | sibling `.kicad_pro` | Needed for `variant` validation |
  | `board` | string | when `source: board` | | `.kicad_pcb` |
  | `output` | string | yes | | File |
  | `variant` | string | no | none (base design) | KiCad 10 variant name. `source: schematic` only. |
  | `fields` | string[] | no | kicad-cli default columns | Ordered field names. KiCad text variables such as `${QUANTITY}` and `${DNP}` are allowed. |
  | `labels` | string[] | no | | Column headings, the same length as `fields`. |
  | `group_by` | string[] | no | kicad-cli default | |
  | `sort_field` | string | no | kicad-cli default (`Reference`) | |
  | `sort_ascending` | bool | no | true | |
  | `filter` | string | no | | kicad-cli BOM filter expression |
  | `exclude_dnp` | bool | no | true | Leaves out parts marked do-not-populate, as resolved for `variant` when one is given. |
  | `include_excluded_from_bom` | bool | no | false | |
  | `preset` | string | no | | Named BOM preset stored in the project (`--preset`) |
  | `format_preset` | string | no | | `--format-preset` |
  | `field_delimiter` | string | no | kicad-cli default (`,`) | |
  | `string_delimiter` | string | no | kicad-cli default (`"`) | |
  | `ref_delimiter` | string | no | kicad-cli default (`,`) | |
  | `ref_range_delimiter` | string | no | kicad-cli default (`-`) | `""` lists every designator individually. |
  | `keep_tabs`, `keep_line_breaks` | bool | no | false | |
  | `format` | enum `csv`\|`json` | no | `csv` | `json` only with `source: board`. The schematic source always writes delimited text. |
  | `group_by_value` | bool | no | true | `source: board` only (A-EXP-06) |
  | `overwrite` | bool | no | true | |

- **Output:**
  - E6.
  - `source`, `variant` (or null), `format`.
  - `columns`: the header row as written.
  - `row_count`: data rows, counted by parsing the written file.
  - `designator_count`: individual references, with ranges expanded.
  - `excluded_from_bom`: references left out because they are marked exclude-from-BOM; `source: board` only.
- **Side effects:** Writes `output`.
- **Errors:**
  - E7.
  - `invalid_argument` when `variant` is used with `source: board`, when `labels` and `fields` differ in length, when `format: json` is used with `source: schematic`, or when `variant` is not registered in the project (the error lists the registered names), is the reserved base-design name, or starts with `-`.
  - `plan_blocked` (`reasons`) when the schematic-domain variant reader finds that the variant data cannot be trusted, for example an unrecognised clause token or units of one symbol that disagree. This is checked before kicad-cli runs.
  - `unsupported_capability` when kicad-cli lacks `--variant`.
- **KiCad versions:** `variant` needs KiCad 10, both the schematic format and kicad-cli. The base BOM works on 9 and 10.
- **Aliases:** `export_sch_bom`, `export_variant_bom`.
- **Notes:**
  - The schematic BOM through kicad-cli is the main path.
  - `source: board` builds a BOM from the footprints of the board (a live copy when KiCad holds it, E1; the result then has `checked_source`), for boards that have no schematic. It writes CSV and JSON only.
  - An empty `ref_range_delimiter` can be passed.
  - Variants are validated before running.
- **Scenarios:** SC-EXP-017, SC-EXP-018, SC-EXP-019, SC-EXP-020, SC-EXP-021

### `export_netlist`
- **Toolset:** export · **Access:** write-file (read when `output` is omitted) · **Board access class:** n/a
- **Annotations:** readOnlyHint false, destructiveHint false, idempotentHint true, openWorldHint false
- **Purpose:** Export the schematic netlist in one of kicad-cli's netlist formats. When `output` is omitted, the parsed netlist is returned inline instead. A `.kicad_pcb` input gives the IPC-D-356 board netlist, exactly as `export_ipcd356` does.
- **Input:**

  | Field | Type | Req | Default | Notes |
  |---|---|---|---|---|
  | `schematic` | string | one of `schematic`/`board` | | Root `.kicad_sch` (the whole hierarchy is included). |
  | `board` | string | one of | | `.kicad_pcb`. Only `format: ipcd356` is allowed with it. |
  | `output` | string | no | | File. Omitted means inline mode. |
  | `format` | enum `kicadsexpr`\|`kicadxml`\|`cadstar`\|`orcadpcb2`\|`spice`\|`spicemodel`\|`pads`\|`allegro`\|`python_bom`\|`ipcd356` | no | `kicadsexpr` (file), `kicadxml` (inline) | `python_bom` runs `sch export python-bom`, the intermediate XML that BOM scripts consume. `ipcd356` is for boards only. |
  | `overwrite` | bool | no | true | |

- **Output:**
  - File mode: E6, plus `format`. With `board`, the board is read as E1 says (`checked_source`).
  - Inline mode, from a temporary `kicadxml` export (A-EXP-07):
    - `components[]`: `{reference, value, footprint, lib_id, sheet_path, dnp, exclude_from_bom}`;
    - `nets[]`: `{name, code, nodes[]: {reference, pin, pin_name, pin_type}}`;
    - `component_count`, `net_count`;
    - `source`.
  - Net names appear exactly as KiCad produces them, including sheet-path prefixes and auto-generated `Net-(…)` names.
- **Side effects:** Writes `output` in file mode. Inline mode writes only a temporary file, which is deleted.
- **Errors:**
  - E7.
  - `invalid_argument` in these cases:
    - both inputs or neither are given;
    - a `.kicad_pcb` is given with a schematic format, or a schematic with `ipcd356`;
    - inline mode is requested with a format other than `kicadxml`/`kicadsexpr`;
    - the input has the wrong extension;
    - `output` equals the input.
  - `unsupported_capability` when the format is missing from kicad-cli. Examples: `python_bom` on a build that dropped it; `spicemodel`, `pads` or `allegro` on older builds.
- **KiCad versions:** The format set is probed (E4). `python_bom` is legacy and may be absent in KiCad 10+ builds.
- **Aliases:** `generate_netlist`, `export_sch_python_bom`.
- **Notes:**
  - `ipcd356` goes to `pcb export ipcd356`. Every other format goes to the schematic exporter.
  - An unknown format is refused, never replaced by a fallback.
  - Inline output is a mode of this tool.
  - The intermediate python-BOM XML becomes a format value instead of a separate tool.
- **Scenarios:** SC-EXP-022, SC-EXP-023, SC-EXP-024, SC-EXP-025

### `export_ipcd356`
- **Toolset:** export · **Access:** write-file · **Board access class:** n/a (a live copy when KiCad holds the board, E1; the saved file otherwise)
- **Annotations:** E8
- **Purpose:** Write the IPC-D-356 netlist that a fab uses for the bare-board electrical test, with `kicad-cli pcb export ipcd356`.
- **Input:** `board` (string, required), `output` (string, required, file), `overwrite` (bool, default true).
- **Output:** E6.
- **Side effects:** Writes `output`.
- **Errors:** E7.
- **KiCad versions:** 9 and 10.
- **Aliases:** none.
- **Scenarios:** SC-EXP-025

### `export_position_file`
- **Toolset:** export · **Access:** write-file · **Board access class:** n/a (a live copy when KiCad holds the board, E1; the saved file otherwise)
- **Annotations:** E8
- **Purpose:** Write KiCad's pick-and-place file, with footprint anchor positions, using `kicad-cli pcb export pos`. For JLCPCB's pad-centroid CPL, use `export_manufacturing_package` instead.
- **Input:**

  | Field | Type | Req | Default | Notes |
  |---|---|---|---|---|
  | `board` | string | yes | | |
  | `output` | string | yes | | File |
  | `format` | enum `csv`\|`ascii`\|`gerber` | no | `csv` | |
  | `side` | enum `front`\|`back`\|`both` | no | `both` | `gerber` needs `front` or `back`. |
  | `units` | enum `mm`\|`in` | no | `mm` | Ignored for `gerber`. |
  | `bottom_negate_x` | bool | no | false | |
  | `use_drill_file_origin` | bool | no | false | |
  | `smd_only` | bool | no | false | |
  | `exclude_through_hole` | bool | no | false | `--exclude-fp-th` |
  | `exclude_dnp` | bool | no | false | |
  | `gerber_board_edge` | bool | no | false | `gerber` only |
  | `overwrite` | bool | no | true | |

- **Output:** E6, plus `format`, `side`, `units` (null for gerber), `row_count` (csv/ascii, parsed from the file).
- **Side effects:**
  - Writes `output`.
  - Footprints marked to be left out of position files are omitted by KiCad.
- **Errors:**
  - E7.
  - `invalid_argument` for `format: gerber` with `side: both`, or `gerber_board_edge` without `gerber`.
  - `units` given with `gerber` is ignored, with the warning `units_ignored`.
- **KiCad versions:** 9 and 10.
- **Aliases:** `export_pos`.
- **Notes:** Option checks are done up front, not left to kicad-cli.
- **Scenarios:** SC-EXP-026, SC-EXP-027

### `export_gencad`
- **Toolset:** export · **Access:** write-file · **Board access class:** n/a (a live copy when KiCad holds the board, E1; the saved file otherwise)
- **Annotations:** E8
- **Purpose:** Write a GenCAD file with `kicad-cli pcb export gencad`.
- **Input:**

  | Field | Type | Req | Default | Notes |
  |---|---|---|---|---|
  | `board` | string | yes | | |
  | `output` | string | yes | | `.cad` file |
  | `flip_bottom_pads` | bool | no | false | |
  | `unique_pins` | bool | no | false | |
  | `unique_footprints` | bool | no | false | |
  | `use_drill_origin` | bool | no | false | |
  | `store_origin_coord` | bool | no | false | |
  | `define_vars` | object | no | | |
  | `overwrite` | bool | no | true | |

- **Output:** E6.
- **Side effects:** Writes `output`.
- **Errors:** E7.
- **KiCad versions:** 9 and 10.
- **Aliases:** none.
- **Scenarios:** SC-EXP-028

### `export_ipc2581`
- **Toolset:** export · **Access:** write-file · **Board access class:** n/a (a live copy when KiCad holds the board, E1; the saved file otherwise)
- **Annotations:** E8
- **Purpose:** Write an IPC-2581 XML file with `kicad-cli pcb export ipc2581`.
- **Input:**

  | Field | Type | Req | Default | Notes |
  |---|---|---|---|---|
  | `board` | string | yes | | |
  | `output` | string | yes | | `.xml`, or `.zip` when compressed |
  | `version` | enum `B`\|`C` | no | kicad-cli default (`C`) | IPC-2581 revision |
  | `units` | enum `mm`\|`in` | no | `mm` | |
  | `precision` | integer | no | kicad-cli default (6) | |
  | `compress` | bool | no | false | |
  | `bom_internal_id_field` | string | no | | `--bom-col-int-id` (a schematic field name) |
  | `bom_mfg_pn_field` | string | no | | `--bom-col-mfg-pn` |
  | `bom_mfg_field` | string | no | | `--bom-col-mfg` |
  | `bom_dist_pn_field` | string | no | | `--bom-col-dist-pn` |
  | `bom_dist_value` | string | no | | `--bom-col-dist` (a literal distributor name) |
  | `drawing_sheet`, `define_vars` | | no | | |
  | `overwrite` | bool | no | true | |

- **Output:** E6, plus `units`, `compressed`.
- **Side effects:** Writes `output`.
- **Errors:** E7.
- **KiCad versions:** 9 and 10. The BOM column options are probed.
- **Aliases:** none.
- **Scenarios:** SC-EXP-028, SC-EXP-029

### `export_odb`
- **Toolset:** export · **Access:** write-file · **Board access class:** n/a (a live copy when KiCad holds the board, E1; the saved file otherwise)
- **Annotations:** E8
- **Purpose:** Write an ODB++ job with `kicad-cli pcb export odb`.
- **Input:**

  | Field | Type | Req | Default | Notes |
  |---|---|---|---|---|
  | `board` | string | yes | | |
  | `output` | string | yes | | An archive file (`zip`/`tgz`), or a directory when `compression: none` |
  | `compression` | enum `zip`\|`tgz`\|`none` | no | `zip` | |
  | `units` | enum `mm`\|`in` | no | `mm` | |
  | `precision` | integer | no | kicad-cli default | |
  | `drawing_sheet`, `define_vars` | | no | | |
  | `overwrite` | bool | no | true | |

- **Output:** E6, plus `compression`, `units`. For `none`, `files` lists every file in the produced tree.
- **Side effects:** Writes the archive or the directory tree.
- **Errors:** E7.
- **KiCad versions:** 9 and 10.
- **Aliases:** none.
- **Scenarios:** SC-EXP-028, SC-EXP-030

### `export_schematic_pdf`
- **Toolset:** export · **Access:** write-file · **Board access class:** n/a
- **Annotations:** E8
- **Purpose:** Plot a schematic hierarchy to one multi-page PDF.
- **Input:**

  | Field | Type | Req | Default | Notes |
  |---|---|---|---|---|
  | `schematic` | string | yes | | Root `.kicad_sch` |
  | `output` | string | yes | | File |
  | `pages` | string[] | no | all pages | Page numbers as KiCad shows them (`--pages`). |
  | `root_only` | bool | no | false | Shorthand for `pages` = the root sheet's page number. Cannot be combined with `pages`. |
  | `black_and_white` | bool | no | false | |
  | `theme` | string | no | | |
  | `default_font` | string | no | | |
  | `exclude_drawing_sheet` | bool | no | false | |
  | `no_background_color` | bool | no | false | |
  | `exclude_property_popups` | bool | no | false | `--exclude-pdf-property-popups` |
  | `exclude_hierarchical_links` | bool | no | false | `--exclude-pdf-hierarchical-links` |
  | `exclude_metadata` | bool | no | false | `--exclude-pdf-metadata` |
  | `drawing_sheet`, `define_vars` | | no | | |
  | `overwrite` | bool | no | true | |

- **Output:** E6, plus `pages` (the page numbers plotted), `black_and_white`.
- **Side effects:** Writes `output`, published at exactly that path.
- **Errors:** E7. `pages` combined with `root_only` → `invalid_argument`. A page number that does not exist → `invalid_argument`, listing the valid page numbers.
- **KiCad versions:** 9 and 10.
- **Aliases:** `export_sch_pdf`.
- **Scenarios:** SC-EXP-031, SC-EXP-032

### `export_schematic_svg`
- **Toolset:** export · **Access:** write-file · **Board access class:** n/a
- **Annotations:** E8
- **Purpose:** Plot schematic pages to SVG. A file `output` gets one page; a directory `output` gets one SVG per page.
- **Input:**

  | Field | Type | Req | Default | Notes |
  |---|---|---|---|---|
  | `schematic` | string | yes | | Root `.kicad_sch` |
  | `output` | string | yes | | A path ending in `.svg` means single-page mode: the root page, or the one page named in `pages`, is published at exactly that path. Any other path is a directory that receives one file per page, named by kicad-cli after the sheet. |
  | `pages` | string[] | no | all pages (directory mode); root page (single-page mode) | In single-page mode, at most one entry. |
  | `black_and_white`, `theme`, `default_font`, `exclude_drawing_sheet`, `no_background_color`, `drawing_sheet`, `define_vars` | | no | | as in `export_schematic_pdf` |
  | `overwrite` | bool | no | true | |

- **Output:** E6, plus `mode` (`single_page`|`all_pages`) and `pages[]` (`{page, sheet_path, file}`).
- **Side effects:** Writes the SVG files. In single-page mode the other pages are produced only in staging and are discarded.
- **Errors:** E7. In single-page mode, more than one `pages` entry → `invalid_argument`. In single-page mode, `external_tool_failed` (`reason: page_not_identified`) if the requested page cannot be identified among kicad-cli's outputs.
- **KiCad versions:** 9 and 10.
- **Aliases:** `export_sch_svg`.
- **Notes:** The output path the caller asks for is always honoured, not replaced by kicad-cli's own file name.
- **Scenarios:** SC-EXP-033, SC-EXP-034

### `export_schematic_dxf`
- **Toolset:** export · **Access:** write-file · **Board access class:** n/a
- **Annotations:** E8
- **Purpose:** Plot schematic pages to DXF, one file per page, into a directory.
- **Input:** `schematic` (required), `output` (required; directory), `pages` (string[], optional), `black_and_white`, `theme`, `default_font`, `exclude_drawing_sheet`, `drawing_sheet`, `define_vars`, `overwrite` (default true).
- **Output:** E6, plus `pages[]` (`{page, sheet_path, file}`).
- **Side effects:** Writes the DXF files.
- **Errors:** E7.
- **KiCad versions:** 9 and 10.
- **Aliases:** none.
- **Scenarios:** SC-EXP-035

### `export_schematic_ps`
- **Toolset:** export · **Access:** write-file · **Board access class:** n/a
- **Annotations:** E8
- **Purpose:** Plot schematic pages to PostScript, one file per page, into a directory.
- **Input:** `schematic` (required), `output` (required; directory), `pages`, `black_and_white`, `theme`, `default_font`, `exclude_drawing_sheet`, `no_background_color`, `drawing_sheet`, `define_vars`, `overwrite` (default true).
- **Output:** E6, plus `pages[]`.
- **Side effects:** Writes the PostScript files.
- **Errors:** E7. `unsupported_capability` if the subcommand is missing.
- **KiCad versions:** 9 and 10, probed.
- **Aliases:** none.
- **Scenarios:** SC-EXP-035

### `export_schematic_hpgl`
- **Toolset:** export · **Access:** write-file.
- **Annotations:** readOnlyHint false, destructiveHint false, idempotentHint true, openWorldHint false.
- **Purpose:** Plot every schematic sheet to HPGL pen-plotter files, where the installed kicad-cli still offers HPGL.
- **Input:** as `export_schematic_dxf`, plus `pen_size_mm` (number, default 0.5) and `origin` (`bottom_left` | `centre` | `page_fit` | `content_fit`, default `bottom_left`).
- **Output:** as `export_schematic_dxf` (`files[]` of this run only).
- **Side effects:** Writes HPGL files into `output`.
- **Errors:** E7. `unsupported_capability` (`capability: sch_export_hpgl`) when the capability probe finds no HPGL subcommand; this is expected on recent kicad-cli builds.
- **KiCad versions:** capability-gated by probe, never by version number. Absent in some KiCad 10 builds.
- **Scenarios:** SC-EXP-035.

---

## Toolset: `manufacturing`

### Fab house resolution (shared by the three tools)

- `fab_house` values: `jlcpcb`, `pcbway`, `oshpark`, `generic`, matched case-insensitively.
- The value is resolved in this order (A-EXP-09):
  1. the tool argument;
  2. the project design preference `fab_constraints.fab_house`;
  3. the user design preference of the same key (config.md);
  4. `jlcpcb`.
- An unrecognised value from any source fails with `invalid_argument` (`field: fab_house`, plus the source it came from). OKM never quietly falls back to a generic profile.
- Results report `fab_house` and `fab_house_source` (`argument`|`project_config`|`user_config`|`default`).
- Fab capability numbers live in one table (A-EXP-09).

### `export_manufacturing_package`
- **Toolset:** manufacturing · **Access:** write-file · **Board access class:** n/a (a live copy when KiCad holds the board, E1; the saved file otherwise or with `expected_revision`). `live_only` for the board geometry when `fab_house` is `jlcpcb` and `include_assembly` is true.
- **Annotations:** readOnlyHint false, destructiveHint false, idempotentHint true, openWorldHint false
- **Purpose:** Produce a complete, internally consistent package to upload to a fab house: Gerbers, drill files and, for assembly, a BOM plus a placement file. For JLCPCB assembly the placement file is a CPL with pad-centroid positions and rotation corrections.
- **Input:**

  | Field | Type | Req | Default | Notes |
  |---|---|---|---|---|
  | `board` | string | yes | | `.kicad_pcb` |
  | `output_dir` | string | yes | | Created if missing |
  | `fab_house` | enum (see above) | no | resolved | |
  | `schematic` | string | no | the project's root schematic (`<board stem>.kicad_sch` beside the board), if it exists | Needed for assembly |
  | `include_assembly` | bool | no | true | BOM + placement file |
  | `variant` | string | no | | KiCad 10 design variant, applied to the BOM and to DNP filtering of the placement file |
  | `gerber_layers` | string[] | no | default fabrication set (A-EXP-04) | |
  | `bom_fields`, `bom_labels`, `bom_group_by` | string[] | no | per fab (A-EXP-10) | |
  | `position_side` | enum `front`\|`back`\|`both` | no | `both` | |
  | `position_units` | enum `mm`\|`in` | no | `mm` | Must be `mm` for JLCPCB assembly |
  | `cpl_corrections` | string (path) | no | `<project dir>/.okm/cpl-corrections.json` if that file exists, else none | Project CPL correction policy (A-EXP-12). JLCPCB assembly only. |
  | `expected_revision` | string | no | | When given, the saved board's revision must match, or `conflict`, and the saved board is exported even when KiCad holds unsaved changes. |
  | `overwrite` | bool | no | true | |

- **Output:**
  - `complete` (bool, always true on success; failures are errors).
  - `fab_house`, `fab_house_source`.
  - `output_dir`.
  - `files`: sorted paths relative to `output_dir`, each verified to exist and be non-empty.
  - `parts[]`: `{kind: gerbers|drill|bom|placement, paths[], details}`. Gerber details: `layers`. Drill details: `separate_plated: true`. BOM details: `columns`, `row_count`, `designator_count`, `variant`. Placement details: `format` (`jlcpcb_cpl`|`kicad_csv`), `units`, `side`, `row_count`.
  - `board_source`: `live_snapshot`, `live_copy` or `saved_file`. The live snapshot is used for JLCPCB assembly; otherwise a live copy when KiCad holds the board (E1).
  - `board_revision`: the revision of the snapshot, the copy or the saved file.
  - `schematic_source`: `{path, revision}` or null.
  - `designator_check`: `{bom_only: [], placement_only_excluded_from_bom: [], matched: n}`.
  - `placement_evidence`: null unless JLCPCB assembly. Otherwise:
    - `status: "PREVIEW_REQUIRED"`;
    - `physical_validation: false`;
    - `policies[]`: `{id, origin: built_in|project, path?, precedence}`;
    - `applied_corrections[]`: `{designator, footprint, match: designator_override|project_footprint_rule|built_in_footprint_rule, rule_id, rotation_before, rotation_after, x_before, y_before, x_after, y_after}`;
    - `unmatched_footprints[]`;
    - `geometry[]`: `{designator, anchor {x, y}, centroid {x, y}, method: pad_bbox_union|anchor_no_pads}`.
  - `warnings`.
  - `next_steps`: fixed guidance. It always says to check part placement in the fab's own preview before ordering.
- **Side effects:**
  - Writes into `output_dir`:
    - `gerbers/`: the Gerbers, the job file and separate PTH/NPTH Excellon files.
    - For JLCPCB: `BOM-<board stem>.csv` and `CPL-<board stem>.csv`.
    - For the other fabs: `bom.csv` and `positions.csv`.
  - The whole package is assembled in staging and published only if every part succeeds and every consistency check passes. Otherwise nothing is published (E2).
  - JLCPCB assembly reads the live board over IPC and never saves it. The BOM and the project settings come from the saved files.
  - Otherwise a live copy (E1) may make KiCad rewrite the project's `.kicad_prl` (and a `.kicad_pro` not yet in KiCad's form); the owner accepted this.
- **Errors:**
  - Common errors (E7).
  - `invalid_argument` in these cases:
    - JLCPCB assembly with `position_units: in`;
    - `cpl_corrections` given without JLCPCB assembly;
    - an invalid correction policy, with `reason` naming the first violation (validated before anything is exported);
    - `include_assembly` with no schematic given or found;
    - `variant` not registered.
  - `kicad_unavailable` when JLCPCB assembly is requested but KiCad is unreachable. Nothing is exported.
  - `wrong_document` when KiCad has a different board open.
  - `stale_target` (`reason: board_changed_during_capture`) when the live board changed while it was being captured.
  - `plan_blocked` (`reasons`), with nothing published, in these cases:
    - BOM and placement designators disagree (A-EXP-13);
    - duplicate designators exist on included parts;
    - the BOM uses ranges or contains empty designators;
    - the KiCad position data disagrees with the snapshot anchors.
  - `external_tool_failed` when any kicad-cli step fails. The details include the step name.
  - `conflict` when `expected_revision` does not match.
- **KiCad versions:**
  - JLCPCB assembly needs a KiCad with the IPC API (9 or 10) that can serialise the open board to text and report pad bounding boxes. If it cannot, the call fails with `unsupported_capability`.
  - `variant` needs KiCad 10.
- **Aliases:** none (`jlcpcb_cpl_corrections_path` is accepted as an input alias of `cpl_corrections` when `OKM_COMPAT_ALIASES=1`).
- **Notes:**
  - **All-or-nothing.** A partial package is never published, because a user could upload an inconsistent set.
  - **Unknown fab house.** Refused, not treated as generic.
  - **Designator check.** Applied to all fab houses, not only JLCPCB. A part on the placement file that is marked exclude-from-BOM, such as a fiducial or a mounting hole, is allowed.
  - **Correction policy format.** OKM's own (A-EXP-12).
  - **Physical validation.** Never claimed.
- **Scenarios:** SC-EXP-041 to SC-EXP-052

### `validate_for_manufacturing`
- **Toolset:** manufacturing · **Access:** read · **Board access class:** n/a (saved file, or a live copy when KiCad holds the board)
- **Annotations:** readOnlyHint true, destructiveHint false, idempotentHint true, openWorldHint false
- **Purpose:** Give an evidence-gated readiness verdict for sending the board to a fab: outline, footprints, routing evidence, track widths against the fab's capability, and a full DRC.
- **Input:**

  | Field | Type | Req | Default | Notes |
  |---|---|---|---|---|
  | `board` | string | yes | | |
  | `fab_house` | enum | no | resolved | |
  | `refill_zones` | bool | no | false | Passed to the DRC run (kicad-cli refill on a copy; the saved board is never changed) |

- **Output:**
  - `verdict`: `READY` | `NEEDS_REVIEW` | `NOT_READY` | `INCOMPLETE`.
  - `gate`: `pass` | `fail` | `blocked`.
  - `fab_house`, `fab_house_source`.
  - `fab_capability`: `{min_track_width_mm}`.
  - `board_info`: `{footprint_count, copper_layers, net_count, track_count, outline_present, board_size_mm {width, height} | null}`.
  - `drc`: `{ran: bool, errors, warnings, unconnected_items, schematic_parity, categories_not_reported[]} | null`.
  - `issues[]`: `{severity: error|warning|info, code, message, fix}`.
  - `summary`.
  - `checked_source`: `saved_file` | `live_copy`. With KiCad holding the board, the board audit and the DRC read a copy of the open board, unsaved changes included (verification.md, convention 8: how the copy is made, linked, removed, and when the saved file is used instead).
  - `warnings`: `open_in_kicad` only when KiCad holds the board and the saved file was checked (no copy could be made), with the reason.
- **Side effects:** none on the board. DRC runs on a temporary copy when `refill_zones` is set. A live copy can make KiCad rewrite the project's `.kicad_prl` (and a `.kicad_pro` not yet in KiCad's form); the owner accepted this.
- **Errors:**
  - `not_found` and `path_not_allowed`.
  - DRC failing to run is **not** an error. It produces the issue `drc_not_run` and verdict `INCOMPLETE`.
- **KiCad versions:** 9 and 10. DRC goes through the verification domain's DRC engine (verification.md, `run_drc`).
- **Aliases:** none.
- **Notes:**
  - The verdict follows the global evidence rule: blocked outranks fail, which outranks pass (A-EXP-14). "The check could not run" therefore becomes `INCOMPLETE`, not NOT READY. Either way the board is never passed.
  - The minimum-track check uses the actual track and arc widths on the board, plus the project's minimum-track-width rule. It does not rely on a board-setup token that modern boards often lack.
- **Scenarios:** SC-EXP-053, SC-EXP-054, SC-EXP-055, SC-EXP-056

### `estimate_cost`
- **Toolset:** manufacturing · **Access:** read · **Board access class:** n/a (saved file)
- **Annotations:** readOnlyHint true, destructiveHint false, idempotentHint true, openWorldHint false
- **Purpose:** A rough, offline cost estimate for bare boards and assembly, from board size, layer count, footprint count and quantity. It uses no network and gives no quote.
- **Input:**

  | Field | Type | Req | Default | Notes |
  |---|---|---|---|---|
  | `board` | string | yes | | |
  | `fab_house` | enum | no | resolved | |
  | `quantity` | integer ≥ 1 | no | 5 | |
  | `layers` | integer (1, or an even number from 2 to 32) | no | the board's copper layer count | |

- **Output:**
  - `fab_house`, `fab_house_source`, `quantity`.
  - `board`: `{width_mm, height_mm, area_mm2, outline_closed (bool), copper_layers (as used), board_copper_layers, footprint_count}`.
  - `cost`: `{currency: "USD", pcb_fabrication, smt_assembly, components, total, per_board}`. These are numbers rounded to 2 decimals.
  - `model_version` (integer, 1).
  - `warnings`: `layers_differ_from_board`, `no_outline` (size 0×0), `outline_not_closed` (bounding box used for the area), `unsupported_layer_count`.
  - `notes[]`.
  - `disclaimer`: a fixed statement that the figures are indicative and not a quote.
- **Side effects:** none.
- **Errors:** `not_found`, `path_not_allowed`, `invalid_argument` (bad `quantity` or `layers`).
- **KiCad versions:** File reader. 9 and 10.
- **Aliases:** none.
- **Notes:**
  - **Board size.** Taken from all Edge.Cuts geometry: lines, arcs including their extreme points, circles, rectangles, polygons, curves, and Edge.Cuts graphics inside footprints.
  - **Extra-boards term.** Floored at zero in every branch, so it never goes negative at small quantities.
  - **OSH Park.** Priced by board area with no assembly.
  - **Model.** Fully defined in A-EXP-15. Values are numbers, not formatted strings.
- **Scenarios:** SC-EXP-057, SC-EXP-058, SC-EXP-059


---

## Inventory-derived additions

These tools and parameters come from the KiCad feature inventory (`docs/kicad-feature-inventory.md`). Every entry is verified against this spec and kicad-cli or pure-Python oracles. Each entry lists the inventory feature IDs it covers (**Covers**).

| Toolset | New tools | Tools |
|---|---|---|
| `export` | 4 | `export_library_svg`, `export_pcb_ps`, `export_board_report`, `run_netlist_generator` |
| `jobsets` (new) | 2 | `manage_jobset`, `run_jobset` |
| `gerber` (new) | 4 | `inspect_gerbers`, `compare_gerbers`, `render_gerbers`, `import_gerbers_to_board` |

Ten new tools; with the 21 existing tools this file now specifies 31 active tools. Parameter extensions to existing export tools follow the new entries.

Domain conventions E1–E9 apply to every new `export`-class tool here. Additional rules for the new toolsets:

- **E10. Pure-Python readers.** The `gerber` toolset never runs kicad-cli or KiCad. It parses fabrication files itself (A-GBR-01 to A-GBR-07) and works identically whatever KiCad version is installed, or with none. Results are in mm whatever the file units; the original units are reported.
- **E11. Owner ruling on open files.** No tool in this domain writes a design file that KiCad holds open. `manage_jobset` writes `.kicad_jobset` files and `import_gerbers_to_board` writes only a new board file; both refuse with `not_permitted` (`reason: file_open_in_kicad`, `path`, hint "Close <file> in KiCad and retry") when KiCad holds the target (lock file present, or IPC reports the document open). There is no override.
- **E12. Executing external programs.** `run_jobset` (which can contain "Execute Command" jobs) and `run_netlist_generator` only run commands that the server configuration allowlists (`netlist_generators` and `jobset_commands` in the server config file; 02-behaviours §configuration). Tool arguments can never add a command to the allowlist. Commands run with an argument vector (never a shell), the project directory as working directory, a scrubbed environment (no `OKM_*` secrets, no credentials), stdin closed, and the E3 timeout. Under `OKM_TEST_SANDBOX` any process launch other than kicad-cli fails with `not_permitted`.

---

### `export_library_svg`
- **Toolset:** export · **Mode class:** export · **Access:** write-file · **Board access class:** n/a
- **Annotations:** E8
- **Purpose:** Render library symbols or footprints to SVG (or PNG) files for documentation and review, using `kicad-cli sym export svg` / `kicad-cli fp export svg`.
- **Input:**

  | Field | Type | Req | Default | Notes |
  |---|---|---|---|---|
  | `kind` | enum `symbol`\|`footprint` | yes | | |
  | `library` | string | yes | | `.kicad_sym` file or `.kicad_symdir` directory (symbol); `.pretty` directory (footprint); or a library nickname resolved through the tables (A-LIB-02) with `project` |
  | `project` | string | no | | Needed only for nickname resolution |
  | `items` | string[] | no | all items | Symbol or footprint names. One kicad-cli run per item (`--symbol` / `--footprint`). Unknown names fail before any run. |
  | `output` | string | yes | | Directory. One file per item (per unit and body style for symbols, as kicad-cli names them). |
  | `format` | enum `svg`\|`png` | no | `svg` | `png` rasterises each SVG with OKM's SVG→PNG renderer (the one `render_schematic` uses; OQ-29). |
  | `png_width_px` | integer 64–8192 | no | 1024 | `png` only; height keeps aspect ratio |
  | `theme` | string | no | kicad-cli default | `--theme` |
  | `black_and_white` | bool | no | false | `--black-and-white` |
  | `include_hidden_pins` | bool | no | false | symbol only; `--include-hidden-pins` |
  | `include_hidden_fields` | bool | no | false | symbol only; `--include-hidden-fields` |
  | `layers` | string[] | no | kicad-cli default | footprint only; `--layers`; checked against KiCad's canonical layer names |
  | `overwrite` | bool | no | true | E2 |

- **Output:** E6, plus `kind`, `format`, `items[]` (`{name, files[]}`), `skipped[]` (`{name, reason}`; e.g. a derived symbol that kicad-cli refuses).
- **Side effects:** Writes SVG (and PNG) files into `output`, staged and published per E2. The library is never modified.
- **Errors:** E7. `not_found` (`what: symbol`/`footprint`, with suggestions) for unknown items; `invalid_argument` for `layers` with `kind: symbol`, or `include_hidden_*` with `kind: footprint`; `unsupported_capability` (`capability: cli_sym_export_svg` / `cli_fp_export_svg`) when the subcommand is missing.
- **KiCad versions:** 9 and 10: kicad-cli (`sym export svg`, `fp export svg`; capabilities `cli_sym_export_svg`, `cli_fp_export_svg`). `.kicad_symdir` libraries (KiCad 10) are exported by first assembling a temporary single-file library copy when the probed kicad-cli cannot read a symdir. 11: probe-driven.
- **Covers:** F-SYM-LIB-006, F-SYM-LIB-007, F-FPE-LIB-006
- **Aliases:** none
- **Algorithm:** A-INV-EXP-07
- **Scenarios:** SC-INV-EXP-001, SC-INV-EXP-002

### `export_pcb_ps`
- **Toolset:** export · **Mode class:** export · **Access:** write-file · **Board access class:** n/a (a live copy when KiCad holds the board, E1; the saved file otherwise)
- **Annotations:** E8
- **Purpose:** Plot board layers to PostScript with `kicad-cli pcb export ps` (KiCad 10), including the scale-adjust and track-width-correction options used for photoplotter calibration.
- **Input:**

  | Field | Type | Req | Default | Notes |
  |---|---|---|---|---|
  | `board` | string | yes | | |
  | `output` | string | yes | | Directory for `separate`; file for `single` |
  | `layers` | string[] | yes | | min 1; E5 |
  | `mode` | enum `single`\|`separate` | no | `separate` | one file per layer, or all layers in one file |
  | `x_scale` | number 0.5–2.0 | no | 1.0 | fine scale adjust in X |
  | `y_scale` | number 0.5–2.0 | no | 1.0 | fine scale adjust in Y |
  | `track_width_correction` | number | no | 0 | mm; added to every track and pad edge (may be negative) |
  | `force_a4` | bool | no | false | |
  | `black_and_white`, `theme`, `mirror`, `negative` | | no | | as `export_pcb_pdf` |
  | plot options (E9) | | no | | all of them |
  | `variant` | string | no | | E-EXT-V (see extensions) |
  | `overwrite` | bool | no | true | |

- **Output:** E6, plus `mode`, `layers`, `scale {x, y}`, `track_width_correction`.
- **Side effects:** Writes the PostScript files (E2).
- **Errors:** E7. `invalid_argument` for scales outside 0.5–2.0. On KiCad 9: `unsupported_capability` (`capability: cli_pcb_export_ps`, `required_version: "10"`); KiCad 9 offers board PostScript only in the GUI.
- **KiCad versions:** 10: kicad-cli `pcb export ps` (`cli_pcb_export_ps`); the exact flag names for scale, width correction and A4 are taken from the probe (E4). 9: refused as above. 11: probe-driven.
- **Covers:** F-FAB-PLOT-004
- **Aliases:** none
- **Scenarios:** SC-INV-EXP-003, SC-INV-EXP-004

### `export_board_report`
- **Toolset:** export · **Mode class:** export · **Access:** write-file · **Board access class:** n/a (a live copy when KiCad holds the board, E1; the saved file otherwise)
- **Annotations:** E8
- **Purpose:** Write the board reports KiCad produces only from its GUI: the footprint report (`.rpt`), the footprint association file (`.cmp`), and a HyperLynx (`.hyp`) signal-integrity export. OKM writes them itself from the board (E1).
- **Input:**

  | Field | Type | Req | Default | Notes |
  |---|---|---|---|---|
  | `board` | string | yes | | |
  | `format` | enum `footprint_rpt`\|`cmp`\|`hyperlynx` | yes | | |
  | `output` | string | yes | | File |
  | `units` | enum `mm`\|`in` | no | `mm` | `footprint_rpt` only |
  | `hyperlynx_options` | object | no | | `{include_zones: bool (default true), arc_segments: integer (default 16), unrouted_nets: bool (default false)}` |
  | `overwrite` | bool | no | true | |

- **Output:** E6 (with `kicad_cli: null`), plus `format`, `footprint_count`, `net_count` (hyperlynx), `experimental` (true for `hyperlynx`), `omitted[]` (`{kind, count, reason}` for objects the format cannot express, e.g. custom pad shapes approximated in HYP).
- **Side effects:** Writes `output` (E2). The board is read as E1 says: a live copy when KiCad holds it, else the saved file (with the E1 warning `open_in_kicad` when it applies).
- **Errors:** E7 (no kicad-cli errors). `invalid_argument` (`reason: parse_failed`) for an unreadable board; `invalid_argument` for `units` with a format other than `footprint_rpt`.
- **KiCad versions:** Pure-Python writer from the board file; no KiCad needed. Reads 9 and 10 boards (11 best effort; unknown tokens ignored and reported in `omitted`). KiCad 10 board features with no counterpart in the target format (backdrill, via protection, barcodes) are listed in `omitted`.
- **Covers:** F-FAB-RPT-001, F-FAB-CMP-001, F-FAB-HYP-001, F-PCB-INSP-005
- **Aliases:** none
- **Notes:** HyperLynx output is marked `experimental`: it is written from the publicly available description of the HYP format (A-INV-EXP-03) and validated only structurally (round-trip parse) until an owner-approved reader is available (OQ-EXP-INV-02).
- **Algorithm:** A-INV-EXP-01, A-INV-EXP-03
- **Scenarios:** SC-INV-EXP-005, SC-INV-EXP-006, SC-INV-EXP-007

### `run_netlist_generator`
- **Toolset:** export · **Mode class:** export · **Access:** external · **Board access class:** n/a
- **Annotations:** readOnlyHint false, destructiveHint false, idempotentHint true, openWorldHint false
- **Purpose:** Run a configured custom BOM or netlist generator (XSLT stylesheet, Python script or command) on KiCad's intermediate XML netlist, the way Eeschema's "Generate BOM" and custom-netlist dialogs do.
- **Input:**

  | Field | Type | Req | Default | Notes |
  |---|---|---|---|---|
  | `schematic` | string | yes | | Root `.kicad_sch` |
  | `generator` | string | yes | | Name of an entry in the server config `netlist_generators` allowlist. Each entry is `{name, kind: xslt\|python\|command, path, args[]}` with KiCad's placeholders `%I` (intermediate XML), `%O` (output base path), `%B` (output base name), `%P` (project directory). |
  | `output` | string | yes | | Output file (the `%O` base is this path without extension) |
  | `variant` | string | no | | Passed to the intermediate netlist export (`--variant`, KiCad 10) |
  | `timeout_seconds` | integer 1–3600 | no | 120 | |
  | `overwrite` | bool | no | true | |

- **Output:** E6, plus `generator {name, kind}`, `intermediate_xml` (path of the kept copy in the staging area, deleted on publish unless `keep_intermediate` in config), `process {argv, exit_code, duration_ms, stdout_tail, stderr_tail}`.
- **Side effects:** Runs `kicad-cli sch export netlist --format kicadxml` into staging, then the generator (E12): XSLT in-process with lxml (BSD); Python generators in a separate interpreter process (`sys.executable -I`); commands as argument vectors. Publishes the generator's outputs (any file whose name starts with `%B` in staging) per E2.
- **Errors:** E7. `not_permitted` (`reason: generator_not_allowlisted`, listing configured names) for an unknown generator; `not_permitted` under `OKM_TEST_SANDBOX` for `python`/`command`; `external_tool_failed` (`tool: generator name`, `exit_code`, `stderr_tail`) for a failing or output-less generator; `external_tool_failed` (`reason: timeout`).
- **KiCad versions:** 9 and 10 (kicadxml netlist; `variant` needs KiCad 10 and the probed `cli_sch_netlist_variant` flag, else `unsupported_capability` `required_version: "10"`). 11: probe-driven.
- **Covers:** F-SCH-BOM-003, F-SCH-NET-002
- **Aliases:** none
- **Algorithm:** A-INV-EXP-06
- **Scenarios:** SC-INV-EXP-008, SC-INV-EXP-009

---

## Toolset: `jobsets` (inventory-derived)

KiCad jobsets (`.kicad_jobset`, JSON) store an ordered list of output jobs plus destinations (folders or archives) and are run by `kicad-cli jobset run`. These two tools let a client build and run them, so a project's full output recipe lives in the project itself.

### `manage_jobset`
- **Toolset:** jobsets · **Mode class:** write · **Access:** write-project-file · **Board access class:** n/a
- **Annotations:** readOnlyHint false, destructiveHint true (remove actions), idempotentHint false, openWorldHint false
- **Purpose:** Create, read and edit a `.kicad_jobset` file: its jobs (type, description, settings, order) and its destinations (folder or archive, output path, which jobs each one collects).
- **Input:**

  | Field | Type | Req | Default | Notes |
  |---|---|---|---|---|
  | `path` | string | yes | | `.kicad_jobset`; relative to `project` when given |
  | `project` | string | no | | |
  | `action` | enum `create`\|`get`\|`add_job`\|`update_job`\|`remove_job`\|`move_job`\|`add_destination`\|`update_destination`\|`remove_destination` | yes | | `get` returns the parsed jobset and writes nothing |
  | `job` | object | for job actions | | `{id (update/remove/move), type, description, settings {}}`. `type` is one of the job types the probed KiCad supports (A-INV-EXP-04): board outputs (gerbers, drill, dxf, gencad, ipc2581, odb, pdf, position, svg, step and other 3D formats, drc, render; plus ps, stats, stpz, u3d, 3dpdf on 10), schematic outputs (pdf, svg, dxf, ps, bom, netlist, erc; hpgl on 9), and special `copy_files`, `execute_command`. `settings` keys use OKM's snake_case names of the matching export tool's inputs where one exists (e.g. `gerbers` takes `export_gerbers` fields) and are translated to KiCad's keys by the adapter; unknown keys fail with `invalid_argument`. `copy_files`: `{source, destination, overwrite, generate_error_if_missing}`. `execute_command`: `{command, ignore_exit_code, record_output, output_path}`. |
  | `position` | integer ≥ 0 | for `move_job` | | new 0-based index |
  | `destination` | object | for destination actions | | `{id (update/remove), type: folder\|archive, description, output_path (may use `${JOBSET_OUTPUT_WORK_PATH}` on 10, `${VARIANT}` and project text variables), archive_format: zip, jobs: [job ids] (empty = all)}` |
  | `expected_revision` | string | no | | |

- **Output:** `path`, `revision`, `changed`, `jobset {jobs[{id, type, description, settings}], destinations[{id, type, output_path, jobs[]}]}`, `warnings` (e.g. `execute_command_not_allowlisted`: such jobs can be written but `run_jobset` will refuse them).
- **Side effects:** Writes the jobset file atomically (A-X-02), preserving unknown keys and job types it does not understand (A-INV-EXP-04). New ids are fresh UUIDs. `create` refuses an existing file (`conflict`, `reason: target_exists`).
- **Errors:** `not_found` (file, job id, destination id); `invalid_argument` (unknown job type for this KiCad, unknown settings key, destination job id that does not exist, `position` out of range, `parse_failed`); `conflict` (revision, target exists); `not_permitted` (`reason: file_open_in_kicad`) when KiCad holds the jobset or its project open (E11); `unsupported_capability` (`capability: fmt_jobset_job_<type>`, `required_version`) for a job type the target KiCad lacks (e.g. `pcb_export_stats` for a project opened by KiCad 9).
- **KiCad versions:** Jobsets exist in 9 and 10 (file route). The available job types are taken from the version table plus the `kicad-cli jobset` probe; 10-only types on a KiCad 9 project fail as above. 11: unknown job types and keys are kept on round trip.
- **Covers:** F-PRJ-JOB-001, F-PRJ-JOB-002, F-PRJ-JOB-003, F-PRJ-JOB-005, F-PRJ-JOB-006, F-PRJ-JOB-007
- **Aliases:** none
- **Algorithm:** A-INV-EXP-04
- **Scenarios:** SC-INV-EXP-010, SC-INV-EXP-011, SC-INV-EXP-012

### `run_jobset`
- **Toolset:** jobsets · **Mode class:** export · **Access:** external · **Board access class:** n/a
- **Annotations:** readOnlyHint false, destructiveHint false, idempotentHint true, openWorldHint false
- **Purpose:** Run a jobset (or one destination of it) with `kicad-cli jobset run` and report per-job status.
- **Input:**

  | Field | Type | Req | Default | Notes |
  |---|---|---|---|---|
  | `project` | string | yes | | `.kicad_pro` |
  | `jobset` | string | yes | | `.kicad_jobset` |
  | `destination` | string | no | all destinations | destination id (`--output`) |
  | `stop_on_error` | bool | no | false | `--stop-on-error` |
  | `define_vars` | object string→string | no | | repeated `--define-var` |
  | `timeout_seconds` | integer | no | 1800 | whole run |

- **Output:** `project`, `jobset {path, revision}`, `destinations[{id, type, output_path (resolved), status: ok\|failed\|skipped, files[{path, bytes}]}]`, `jobs[{id, type, description, status: ok\|failed\|skipped\|not_run, message}]`, `run_log` (path of KiCad's run log when present, 10), `kicad_cli` (E6), `checked_source` (`live_copy` | `saved_file` when a board job ran, else null), `warnings`.
- **Side effects:** kicad-cli writes the destinations' outputs (folders or archives) where the jobset says. OKM checks before running that every resolved destination path lies within the allowed roots (`path_not_allowed` otherwise) and is not a design file (E2 rule). Outputs are staged: kicad-cli writes into a private copy of the jobset whose destinations lead to a staging folder, and each destination whose jobs succeeded is published as in E2 (kicad-cli still owns the layout inside it). A failed destination gets nothing; with `stop_on_error`, or when no destination succeeded, nothing is published at all. `files` lists the files published to each destination. When the run includes a board job (`pcb_*`) and KiCad holds the board, kicad-cli runs the jobset on a live copy of the board and of its project (E1); the destinations still resolve against the user's project folder, and paths of the copy are taken out of the outputs (archive members included) and of every message. Schematic jobs in such a run read the saved schematic, linked beside the copy. A jobset with an `execute_command` job reads the saved board, because a command may rely on the project's folder.
- **Errors:** E7; `not_found` (project, jobset, destination id); `not_permitted` (`reason: command_not_allowlisted`, naming the job) when the jobset contains an `execute_command` job whose command is not on the `jobset_commands` allowlist (E12), checked before running; `external_tool_failed` when kicad-cli fails or a job fails with `stop_on_error` (partial results reported in `outcome`: `status: partial`, `failed_items` = failed jobs); `unsupported_capability` (`capability: cli_jobset_run`) when the subcommand is missing.
- **KiCad versions:** 9 and 10: `kicad-cli jobset run` (`cli_jobset_run`). 10 adds `${JOBSET_OUTPUT_WORK_PATH}` and the per-job run log (`fmt_jobset_run_log`); on 9 per-job status is derived from kicad-cli's output lines and the presence of each job's outputs, and is marked `status_source: inferred`. 11: probe-driven.
- **Covers:** F-PRJ-JOB-004, F-PRJ-JOB-005, F-PRJ-JOB-006, F-PRJ-JOB-007, F-PRJ-JOB-008
- **Aliases:** none
- **Algorithm:** A-INV-EXP-05
- **Scenarios:** SC-INV-EXP-013, SC-INV-EXP-014, SC-INV-EXP-015

---

## Toolset: `gerber` (inventory-derived)

A headless replacement for KiCad's Gerber viewer (GerbView): read, inspect, compare and render Gerber RS-274X (X1/X2), Excellon drill and Gerber job files, and convert a Gerber set into a KiCad board. Pure Python (E10). Typical uses: check what was actually sent to a fab, compare a re-export with the released set, inspect a third-party board's fabrication data.

Shared input: a **Gerber set** is one of: `files` (array of paths), `directory` (every recognised file in it, non-recursive), `job_file` (`.gbrjob`; its file list and layer functions), or `archive` (`.zip`; extracted to a private temp dir with path-traversal and size limits, A-GBR-01). Exactly one must be given. All paths obey the allowed roots.

### `inspect_gerbers`
- **Toolset:** gerber · **Mode class:** read · **Access:** read · **Board access class:** n/a
- **Annotations:** readOnlyHint true, destructiveHint false, idempotentHint true, openWorldHint false
- **Purpose:** Parse a Gerber set and report each file's type, layer function, units, extents, apertures, object counts, X2 attributes and drill statistics; optionally show source lines, the objects near a point, or a distance.
- **Input:**

  | Field | Type | Req | Default | Notes |
  |---|---|---|---|---|
  | `files` \| `directory` \| `job_file` \| `archive` | | one | | Gerber set (above) |
  | `detail` | enum `summary`\|`apertures`\|`attributes`\|`full` | no | `summary` | `apertures` adds the D-code table; `attributes` adds X2 component/net/aperture attribute summaries; `full` adds both |
  | `compute_area` | bool | no | false | Dark (copper) area per layer, mm² (A-GBR-04); can be slow on large files |
  | `source` | object | no | | `{file, from_line, to_line}` (max 500 lines): return raw source text |
  | `query_point` | object | no | | `{file or layer, x, y, radius (mm, default 0.1)}`: objects whose geometry lies within `radius` of the point, with aperture, attributes (net, component, pin) and source line |
  | `distance` | object | no | | `{from {x,y}, to {x,y}}` or `{from_object, to_object}` (object ids from `query_point`): centre and edge-to-edge distance (Gerber viewer measure tool) |
  | `max_items` | integer | no | 200 | cap on lists (apertures, attributes, query hits); totals are exact |

- **Output:**
  - `set {source_kind, file_count, job_file (parsed summary: board size, layer count, thickness, materials, design rules, or null)}`.
  - `files[]`: `{path, type: gerber_x2\|gerber_x1\|excellon\|gerber_job\|unknown, layer {function (X2 `.FileFunction` value or inferred), side: top\|bottom\|inner\|n/a, polarity: positive\|negative, kicad_layer_guess, source: x2\|job_file\|filename\|content}, units: mm\|in, format {integer_digits, decimal_digits, zero_suppression}, bbox {min_x, min_y, max_x, max_y} (mm), counts {flashes, draws, arcs, regions, step_repeats, block_apertures}, apertures[] ({dcode, template C\|R\|O\|P\|macro name\|block, params (mm), uses})?, attributes {file{}, components[{refdes, footprint?, rotation?, x?, y?}], nets[{name, objects}], aperture_functions{}}?, drill {tools[{tool, diameter_mm, plated: bool\|null, hits, slots}], total_hits, total_slots, min_diameter_mm, max_diameter_mm}?, area_mm2?, warnings[] (deprecated commands, unknown attributes, unclosed regions)}`.
  - `source_text?`, `query_hits[]?` (`{object_id, kind flash\|draw\|arc\|region\|drill_hit, file, aperture, x, y, net?, component?, pin?, line}`), `distance?` (`{centre_mm, edge_mm}`).
  - `parse_errors[]` (`{file, line, message}`); files with fatal errors are reported, others still inspected.
- **Side effects:** None. Archives are extracted to a private temp dir that is deleted before returning.
- **Errors:** `not_found`; `path_not_allowed`; `invalid_argument` (not exactly one set source; `archive_unsafe` for traversal, symlinks or over-limit size; `no_recognised_files`; `query_point` file not in the set).
- **KiCad versions:** Pure-Python implementation; no KiCad needed (A-GBR-01..04). Independent of KiCad version. KiCad 11's `kicad-cli gerber info` (unconfirmed) is not used; if confirmed later it may serve as an extra oracle in tests only.
- **Covers:** F-GBR-LOAD-001, F-GBR-LOAD-002, F-GBR-LOAD-003, F-GBR-LAY-001, F-GBR-ATTR-001, F-GBR-ATTR-002, F-GBR-ATTR-003, F-GBR-MEAS-001, F-GBR-CLI-001
- **Aliases:** none
- **Algorithm:** A-GBR-01, A-GBR-02, A-GBR-03, A-GBR-04
- **Scenarios:** SC-INV-GBR-001, SC-INV-GBR-002, SC-INV-GBR-003, SC-INV-GBR-004, SC-INV-GBR-005

### `compare_gerbers`
- **Toolset:** gerber · **Mode class:** read · **Access:** read · **Board access class:** n/a
- **Annotations:** readOnlyHint true, destructiveHint false, idempotentHint true, openWorldHint false
- **Purpose:** Compare two Gerber sets layer by layer (geometric XOR) and drill by drill, and say whether they would produce the same board.
- **Input:**

  | Field | Type | Req | Default | Notes |
  |---|---|---|---|---|
  | `set_a`, `set_b` | object | yes | | each a Gerber set `{files \| directory \| job_file \| archive}` |
  | `pairing` | enum `auto`\|`explicit` | no | `auto` | `auto`: by layer function (X2 / job file), then by normalised file name (A-GBR-05) |
  | `pairs` | array `{a, b}` | when `explicit` | | file paths |
  | `align` | enum `none`\|`origin`\|`bbox` | no | `none` | `bbox`: translate B so its board-outline (or union) bbox min corner matches A's |
  | `tolerance` | number ≥ 0 | no | 0.005 | mm; geometric differences narrower than this are ignored (erosion of the XOR by tolerance/2); also the drill-hit match radius |
  | `ignore_attributes` | bool | no | true | `false` also compares X2 attributes (nets, components) |
  | `diff_images` | string | no | | directory: write one PNG per differing layer (A in one colour, B in another, XOR highlighted); export-like output but allowed in a read tool because it is an explicit `output` path (meta §M4) |
  | `dpi` | integer 100–2400 | no | 600 | for `diff_images` |

- **Output:** `identical` (bool, after tolerance), `layers[]` (`{a_file, b_file, function, status: identical\|different\|only_in_a\|only_in_b, xor_area_mm2, a_area_mm2, b_area_mm2, diff_bbox, diff_regions (count), attribute_changes?}`), `drills[]` (`{a_file, b_file, added[{x,y,d}], removed[], moved[{from,to,d}], diameter_changed[]}` with counts and capped lists), `alignment {offset_x, offset_y}`, `images[]?`, `warnings`.
- **Side effects:** Only `diff_images` files when requested.
- **Errors:** as `inspect_gerbers`; `invalid_argument` (`pairs` missing for `explicit`; a pair file not in its set).
- **KiCad versions:** Pure-Python implementation; no KiCad needed (A-GBR-05).
- **Covers:** F-GBR-DISP-002, F-GBR-CLI-001
- **Aliases:** none
- **Algorithm:** A-GBR-05
- **Scenarios:** SC-INV-GBR-006, SC-INV-GBR-007, SC-INV-GBR-008

### `render_gerbers`
- **Toolset:** gerber · **Mode class:** export · **Access:** write-file · **Board access class:** n/a
- **Annotations:** E8
- **Purpose:** Draw a Gerber set (or chosen layers) to PNG, SVG or PDF with GerbView's display options: layer colours and order, sketch mode, mirror, dimmed layers and highlighting by component, net or aperture attribute. Also the headless "print".
- **Input:**

  | Field | Type | Req | Default | Notes |
  |---|---|---|---|---|
  | Gerber set | | one | | as above |
  | `layers` | array `{file, color?, visible? (true), opacity? (0–1)}` | no | all files, stack order by function (A-GBR-06) | order = drawing order, last on top |
  | `output` | string | yes | | file (`format` decides) or, with `one_file_per_layer`, a directory |
  | `format` | enum `png`\|`svg`\|`pdf` | no | `png` | |
  | `one_file_per_layer` | bool | no | false | |
  | `dpi` | integer 50–2400 | no | 600 | png |
  | `sketch_mode` | object | no | all false | `{flashes, draws, regions}`: outlines instead of fills |
  | `mirror` | bool | no | false | mirror about the vertical axis (view from bottom) |
  | `dim_inactive` | object | no | | `{active: file, factor: 0–1}` |
  | `highlight` | object | no | | `{component?: refdes, net?: name, aperture_attribute?: value}`; matching objects drawn in the highlight colour, others dimmed |
  | `background` | string | no | `#000000` | CSS colour; `transparent` for png/svg |
  | `negative_objects` | enum `background`\|`ghost` | no | `background` | `ghost` draws clear-polarity objects in a ghost colour (GerbView option) |
  | `region` | object | no | whole set bbox | `{x1, y1, x2, y2}` mm crop |
  | `overwrite` | bool | no | true | |

- **Output:** E6 (with `kicad_cli: null`), plus `format`, `size_px` (png), `bbox_mm`, `layers_drawn[]`, `highlighted_objects` (count).
- **Side effects:** Writes the image files (E2).
- **Errors:** as `inspect_gerbers`; `invalid_argument` for a `layers[].file` not in the set, `highlight` with no X2 attributes in any file (`reason: no_attributes`), or a png larger than 100 megapixels (`reason: image_too_large`).
- **KiCad versions:** Pure-Python implementation; no KiCad needed (A-GBR-06). PNG uses OKM's SVG→PNG renderer (OQ-29).
- **Covers:** F-GBR-LAY-001, F-GBR-DISP-001, F-GBR-DISP-002, F-GBR-DISP-003, F-GBR-ATTR-001, F-GBR-PRN-001, F-GBR-CLI-001
- **Aliases:** none
- **Algorithm:** A-GBR-06
- **Scenarios:** SC-INV-GBR-009, SC-INV-GBR-010

### `import_gerbers_to_board`
- **Toolset:** gerber · **Mode class:** write · **Access:** write-file · **Board access class:** file_only (new file only)
- **Annotations:** readOnlyHint false, destructiveHint false, idempotentHint false, openWorldHint false
- **Purpose:** Convert a Gerber/drill set into a new `.kicad_pcb` (GerbView's "Export to PCB editor"): flashes become vias, pads or graphics, draws become tracks or graphic lines, regions become polygons, Edge.Cuts comes from the profile layer.
- **Input:**

  | Field | Type | Req | Default | Notes |
  |---|---|---|---|---|
  | Gerber set | | one | | |
  | `output` | string | yes | | New `.kicad_pcb`; must not exist (`conflict`) |
  | `layer_map` | object file→KiCad layer | no | auto from layer function (A-GBR-07) | Files not mapped and not auto-mapped are skipped and listed |
  | `copper_layers` | integer 2–32 | no | from job file or mapped copper files | |
  | `flashes_as` | enum `vias`\|`pads`\|`graphics` | no | `vias` | `vias`: round copper flashes that coincide with a drill hit on every mapped copper layer become through vias with that drill; others become graphics. `pads`: one single-pad footprint per flash. |
  | `draws_as` | enum `tracks`\|`graphics` | no | `tracks` | copper layers only; non-copper draws are always graphics |
  | `regions_as` | enum `graphics`\|`zones` | no | `graphics` | `zones`: copper regions become filled zones with `fill` kept as-is (no refill) |
  | `use_net_attributes` | bool | no | true | X2 `.N` attributes become net names on created copper |
  | `drill_unmatched` | enum `npth`\|`via`\|`skip` | no | `npth` | drill hits with no coinciding flash |
  | `target_version` | enum `10`\|`9` | no | `10` | file format written (new files default to 10; `9` for KiCad 9 users) |

- **Output:** `output`, `revision`, `changed: true`, `layer_map_used`, `created {tracks, arcs, vias, footprints, graphics, zones, holes}`, `skipped[{file, reason}]`, `approximations[{kind, count, reason}]` (e.g. aperture macros flattened to polygons, arcs with tolerance), `warnings`.
- **Side effects:** Writes one new board file atomically. Never edits an existing board (E11).
- **Errors:** as `inspect_gerbers`; `conflict` (`reason: target_exists`); `invalid_argument` (unknown KiCad layer name in `layer_map`, two files mapped to one copper layer, `copper_layers` smaller than mapped inner layers).
- **KiCad versions:** Pure-Python implementation; writes the KiCad 10 board format by default and the 9 format on request (no 10-only tokens are needed). Result validated with `kicad-cli pcb drc` load when available (warning `not_validated` otherwise).
- **Covers:** F-GBR-EXP-001
- **Aliases:** none
- **Algorithm:** A-GBR-07
- **Scenarios:** SC-INV-GBR-011, SC-INV-GBR-012

---

### Parameter extensions to existing tools

These rows are added to the existing entries' input tables. Version-gated options follow E4: the flag must be present in the probed kicad-cli, otherwise `unsupported_capability` with the `capability` and `required_version` given here, checked before running. No option is passed unless the caller sets it.

#### E-EXT-V. `variant` on board and schematic exports (shared rule)
- **Field:** `variant` · string · optional · default none (base design). Passed as `--variant <name>`. `${VARIANT}` in `output` is expanded by OKM before staging (kicad-cli's own expansion is not relied on because OKM publishes the path).
- **Validation:** the name must be registered in the project (as `export_bom`); `project` is located next to the input when omitted.
- **Applies to:** `export_gerbers`, `export_pcb_pdf`, `export_pcb_svg`, `export_pcb_dxf`, `export_pcb_ps`, `export_position_file`, `export_ipc2581`, `export_odb`, `export_3d` (formats `step`, `brep`, `glb`, `ply`, `stl`, `vrml`, `xao` only; `stpz`, `u3d`, `pdf3d` reject it with `invalid_argument`), `export_netlist` (schematic input), `export_schematic_pdf`, `export_schematic_svg`, `export_schematic_dxf`, `export_schematic_ps`.
- **KiCad versions:** 10 (`cli_variant`; KiCad 10 design variants, `fmt_variants`). On 9: `unsupported_capability` (`capability: cli_variant`, `required_version: "10"`). OQ-65 asked whether 10's plots and position files accept `--variant`; the 10.0.6 `--help` walk in the inventory confirms they do, so OQ-65 can close.
- **Covers:** F-SCH-VAR-005, F-PCB-VAR-002 · **Scenarios:** SC-INV-EXP-016, SC-INV-EXP-017

#### `export_gerbers`
| Field | Type | Req | Default | Notes |
|---|---|---|---|---|
| `check_zones` | bool | no | false | `--check-zones`: refill zones in kicad-cli's in-memory copy before plotting when fills are stale (never saved). 10 only (`cli_check_zones`); 9 → `unsupported_capability` `required_version: "10"`. |
| `plot_invisible_text` | bool | no | false | `--plot-invisible-text`. 9 only (`cli_plot_invisible_text`); KiCad 10 removed the flag → `unsupported_capability` (`capability: cli_plot_invisible_text`, `detected: "10"`, message "removed in KiCad 10"). |
| `variant` | string | no | | E-EXT-V |

Already present and therefore not new (coverage note): subtract mask from silk is `subtract_soldermask` (E9); board plot settings are `layer_selection: board_plot_settings`; fab-layer sketch-pads and DNP hide/sketch/cross-out are the E9 fab-layer options. Output gains `zones_checked` (bool). **Covers:** F-FAB-GBR-003, F-FAB-GBR-004, F-FAB-GBR-006 (existing fields), F-FAB-GBR-007, F-FAB-GBR-008, F-PCB-VAR-002 · **Scenarios:** SC-INV-EXP-018, SC-INV-EXP-019

#### `export_drill`
| Field | Type | Req | Default | Notes |
|---|---|---|---|---|
| `generate_report` | bool | no | false | `--generate-report`: plain-text drill report (tool table, hole counts, plated/non-plated) |
| `report_path` | string | no | `<output>/<board>-drl.rpt` | `--report-path`; must lie inside `output` (staged with the drill files) |
| `generate_tenting` | bool | no | false | `--generate-tenting`: via tenting/protection file for the fab (KiCad 10 via protection) |

All three: KiCad 10 (`cli_drill_report`, `cli_drill_tenting`); 9 → `unsupported_capability` `required_version: "10"`. Output gains `report_file`, `tenting_files[]`. **Covers:** F-FAB-DRL-004, F-FAB-DRL-005 · **Scenarios:** SC-INV-EXP-020

#### `export_pcb_pdf`
| Field | Type | Req | Default | Notes |
|---|---|---|---|---|
| `scale` | number > 0 | no | kicad-cli default (1) | `--scale`; 0 is not accepted (use `fit_page` semantics of kicad-cli only if probed) |
| `background_color` | string | no | | `--bg-color` (`#RRGGBB` or `#RRGGBBAA`) |
| `exclude_property_popups` | bool | no | false | `--no-property-popups` |
| `check_zones` | bool | no | false | `--check-zones` |
| `variant` | string | no | | E-EXT-V |

`scale`, `background_color`, `exclude_property_popups`, `check_zones`: KiCad 10 (`cli_pdf_scale`, `cli_pdf_bg_color`, `cli_pdf_no_property_popups`, `cli_check_zones`); 9 → `unsupported_capability` `required_version: "10"`. **Covers:** F-FAB-PLOT-001, F-PCB-VAR-002 · **Scenarios:** SC-INV-EXP-021

#### `export_pcb_svg`
| Field | Type | Req | Default | Notes |
|---|---|---|---|---|
| `scale` | number > 0 | no | kicad-cli default | `--scale`; 10 only (`cli_svg_scale`) |
| `check_zones` | bool | no | false | `--check-zones`; 10 only |
| `variant` | string | no | | E-EXT-V |

**Covers:** F-FAB-PLOT-002, F-PCB-VAR-002 · **Scenarios:** SC-INV-EXP-021

#### `export_pcb_dxf`
| Field | Type | Req | Default | Notes |
|---|---|---|---|---|
| `scale` | number > 0 | no | kicad-cli default | `--scale`; 10 only (`cli_dxf_scale`) |
| `use_kicad_font` | bool | no | kicad-cli default | Plot text with KiCad's stroke font instead of DXF text entities; flag name from the probe (`cli_dxf_kicad_font`); absent flag → `unsupported_capability` |
| `check_zones` | bool | no | false | `--check-zones`; 10 only |
| `variant` | string | no | | E-EXT-V |

**Covers:** F-FAB-PLOT-003, F-PCB-VAR-002 · **Scenarios:** SC-INV-EXP-021

#### `export_3d`
| Field | Type | Req | Default | Applies to | Notes |
|---|---|---|---|---|---|
| `format` | adds `idf` | no | | | `idf` writes an IDF 3.0 board file (`.emn`) and library file (`.emp`) with OKM's own writer (A-INV-EXP-02); no kicad-cli. `output` is the `.emn` path; the `.emp` is written beside it. |
| `idf_units` | enum `mm`\|`thou` | no | `mm` | `idf` | IDF 3.0 allows MM or THOU |
| `idf_component_height` | number | no | 1.0 | `idf` | default height (mm) for footprints whose height cannot be derived (no 3D model bounding data) |
| `no_extra_pad_thickness` | bool | no | false | `step`, `brep`, `glb`, `ply`, `stl`, `xao` | `--no-extra-pad-thickness`; 10 only (`cli_no_extra_pad_thickness`) |
| `variant` | string | no | | see E-EXT-V | |

`idf` output adds `idf {board_file, library_file, components, holes, outline_points}`; it works for 9 and 10 boards without kicad-cli. **Covers:** F-FAB-3D-004, F-FAB-3D-006, F-PCB-VAR-002 · **Scenarios:** SC-INV-EXP-022, SC-INV-EXP-023

#### `export_ipc2581`
| Field | Type | Req | Default | Notes |
|---|---|---|---|---|
| `bom_revision` | string | no | | `--bom-rev`; 10 only (`cli_ipc2581_bom_rev`) |
| `variant` | string | no | | E-EXT-V |

**Covers:** F-FAB-IPC-002, F-PCB-VAR-002 · **Scenarios:** SC-INV-EXP-024

#### `export_odb`
| Field | Type | Req | Default | Notes |
|---|---|---|---|---|
| `check_zones` | bool | no | false | `--check-zones`; 10 only |
| `variant` | string | no | | E-EXT-V |

**Covers:** F-FAB-ODB-001, F-PCB-VAR-002 · **Scenarios:** SC-INV-EXP-024

#### `export_position_file`
| Field | Type | Req | Default | Notes |
|---|---|---|---|---|
| `variant` | string | no | | E-EXT-V; footprints excluded from position files for that variant are omitted by KiCad |

**Covers:** F-PCB-VAR-002 · **Scenarios:** SC-INV-EXP-016

#### `export_schematic_pdf`, `export_schematic_svg`, `export_schematic_dxf`, `export_schematic_ps`
| Field | Type | Req | Default | Notes |
|---|---|---|---|---|
| `draw_hop_over` | bool | no | false | `--draw-hop-over`: draw wire hop-overs at unconnected crossings, sized by the project's hop-over setting. 10 only (`cli_draw_hop_over`); 9 → `unsupported_capability` `required_version: "10"` |
| `variant` | string | no | | E-EXT-V (`${VARIANT}`/`${VARIANT_DESC}` text variables then resolve in the plot) |

**Covers:** F-SCH-WIRE-005, F-SCH-VAR-005 · **Scenarios:** SC-INV-EXP-017, SC-INV-EXP-025
