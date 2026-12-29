# KiCad feature coverage

Maps every feature ID in `kicad-feature-inventory.md` to the open-kicad-mcp tool(s) that implement it, or to a recorded exclusion.
`scripts/check_coverage.py` enforces this table in CI. A machine-readable copy with the same columns is `coverage.tsv`.

Tool names are those of the tool catalogue in `spec/01-tools/`. `[new]` marks a tool added from this inventory; `(+name)` marks a new parameter on that tool. A row is counted as *covered by new tools* when it needs any `[new]` tool or `(+…)` parameter. Domain is the 01-tools file of the tool(s); for excluded rows it is the domain the feature would belong to.

| Feature ID | Feature | Tool(s) | Domain | Status | Exclusion reason |
|---|---|---|---|---|---|
| F-PRJ-CORE-001 | Create a new project (blank template), with an option to skip creating a new directory | `create_project` (+create_subdirectory) | project | done |  |
| F-PRJ-CORE-002 | Create a project from a system or user template (files renamed to the project name) | `create_project` (+template) | project | done |  |
| F-PRJ-CORE-003 | Save the current project as a user template (`meta/info.html`, `icon.png`) | `save_project_as_template` [new] | project | done |  |
| F-PRJ-CORE-004 | Open, close and switch projects; open the demo project | `launch_kicad`, `open_project` | project | done |  |
| F-PRJ-CORE-005 | Project file tree: browse files, open in a text editor, refresh | `open_project` (+list_files) | project | done |  |
| F-PRJ-CORE-006 | Launch the editors and tools (schematic, symbol, PCB, footprint, Gerber viewer, image converter, calculator, drawing sheet editor, PCM) | `launch_kicad` (+app) | project | done |  |
| F-PRJ-ARCH-001 | Archive the project to a zip of design, library, fab, model and doc files | `archive_project` [new] | project | done |  |
| F-PRJ-ARCH-002 | Unarchive a project zip (reloads if extracted in place) | `archive_project` [new] | project | done |  |
| F-PRJ-IMP-001 | Import a non-KiCad project: Eagle, CADSTAR, EasyEDA Std/Pro (9); adds Altium, PADS and gEDA/Lepton project paths (10) | `import_eagle_project`, `import_board` | project | in-progress |  |
| F-PRJ-JOB-001 | Jobsets: create, open and save `.kicad_jobset` files | `manage_jobset` [new] | export-manufacturing | done |  |
| F-PRJ-JOB-002 | Jobset job list: add, edit, reorder and describe jobs | `manage_jobset` [new] | export-manufacturing | done |  |
| F-PRJ-JOB-003 | Jobset destinations: Folder or Archive (zip), with per-destination job selection and output path | `manage_jobset` [new] | export-manufacturing | done |  |
| F-PRJ-JOB-004 | Run a jobset, or one destination, with stop-on-error | `run_jobset` [new] | export-manufacturing | done |  |
| F-PRJ-JOB-005 | PCB job types: 3D export, drill, DXF, GenCAD, Gerbers, IPC-2581, ODB++, PDF, position, SVG, DRC, render (9); adds PostScript, Board Statistics, 3D PDF/U3D/STPZ (10) | `manage_jobset` [new], `run_jobset` [new] | export-manufacturing | done |  |
| F-PRJ-JOB-006 | Schematic job types: DXF, netlist, PDF, PS, SVG, BOM, ERC; HPGL (9 only) | `manage_jobset` [new], `run_jobset` [new] | export-manufacturing | done |  |
| F-PRJ-JOB-007 | Special jobs: Copy Files and Execute Command (shell), each with optional failure handling | `manage_jobset` [new], `run_jobset` [new] | export-manufacturing | done |  |
| F-PRJ-JOB-008 | `${JOBSET_OUTPUT_WORK_PATH}` variable and a run log with per-job status | `run_jobset` [new] | export-manufacturing | in-progress |  |
| F-PRJ-VCS-001 | Git integration: add the project to version control, clone, commit (project or file), push, pull, switch branch, status icons | `project_vcs` [new] | project | done |  |
| F-PRJ-VCS-002 | Disable git integration per project; remote update interval; commit author settings | `set_kicad_settings` [new], `project_vcs` [new] | config, project | in-progress |  |
| F-PRJ-HIST-001 | Local History panel: snapshots in a hidden `.history` git repo, restore a commit, restore the project | `project_vcs` [new] | project | done |  |
| F-PRJ-BAK-001 | Automatic project backups (Zip in 9; Incremental or Zip in 10), with location and size limit | `set_kicad_settings` [new] | config | done |  |
| F-PRJ-PREF-001 | Common preferences: rendering, helper apps, icon theme/scale, session restore | `get_kicad_settings` [new], `set_kicad_settings` [new] | config | done |  |
| F-PRJ-PREF-002 | Mouse, touchpad and SpaceMouse preferences | `set_kicad_settings` [new] | config | done |  |
| F-PRJ-PREF-003 | Hotkey customisation, plus import of `.hotkeys` files | `set_kicad_settings` [new] | config | done |  |
| F-PRJ-PREF-004 | "Enable KiCad API" toggle and Python interpreter path | `set_kicad_settings` [new] | config | done |  |
| F-PRJ-PREF-005 | Packages and updates: update checks, auto-add libraries to tables, library prefix | `set_kicad_settings` [new] | config | done |  |
| F-PRJ-PREF-006 | Maintenance: 3D cache duration, clear history, reset dialogs and settings | `set_kicad_settings` [new] | config | in-progress |  |
| F-PRJ-PREF-007 | Crash reporting opt-in (Windows; macOS in nightly) | `set_kicad_settings` [new] | config | in-progress |  |
| F-PRJ-PATH-001 | Configure path variables (`KICAD10_*`, `KICAD_USER_TEMPLATE_DIR`, `SPICE_LIB_DIR`, read-only `KIPRJMOD`) | `get_kicad_settings` [new], `set_kicad_settings` [new] | config | done |  |
| F-PRJ-PATH-002 | Automatic fallback from older versioned path variables (for example `KICAD9_*` to `KICAD10_*`) | `list_library_table`, `get_kicad_settings` [new] | libraries, config | done |  |
| F-PRJ-PATH-003 | Environment overrides: `KICAD_CONFIG_HOME`, `KICAD_DOCUMENTS_HOME`, `KICAD_STOCK_DATA_HOME` | `get_server_info`, `get_kicad_settings` [new] | meta, config | done |  |
| F-PRJ-PROJ-001 | Project text variables, shared by the schematic and the board | `get_project_info`, `set_kicad_project_settings` [new], `expand_text` [new] | project | done |  |
| F-PRJ-PROJ-002 | Import settings from another project or board (selectable categories) | `import_project_settings` [new] | project | done |  |
| F-PRJ-PROJ-003 | Embedded files (fonts, datasheets, 3D models, drawing sheets) in the schematic and board | `manage_embedded_files` [new] | project | done |  |
| F-PRJ-MISC-001 | First-run library table setup: defaults, import previous, migrate, empty | `initialize_library_tables` [new] | libraries | done |  |
| F-PRJ-MISC-002 | Customisable toolbars in all editors | `set_kicad_settings` [new] | config | done |  |
| F-PRJ-MISC-003 | Dark mode on Windows; colour themes | `set_kicad_settings` [new] | config | done |  |
| F-PRJ-MISC-004 | Built-in diff and merge for schematics and boards (usable as a git mergetool) | `diff_design_files` [new] | project | done |  |
| F-PRJ-MISC-005 | Save to older KiCad file formats | — | project | excluded | KiCad 11 watchlist (unconfirmed); OKM's rule is to write the version read, so down-conversion waits for KiCad's own saver |
| F-SCH-UI-001 | Zoom and pan; zoom to page, objects or selection | — | schematic | excluded | Interactive canvas view (zoom/pan); render_schematic with region gives cropped pictures instead |
| F-SCH-UI-002 | Rectangle selection | — | schematic | excluded | Interactive canvas selection; the schematic editor has no selection API on 9/10 |
| F-SCH-UI-003 | Lasso selection | — | schematic | excluded | Interactive canvas selection (lasso); no schematic selection API on 9/10 |
| F-SCH-UI-004 | Selection filter by object type | — | schematic | excluded | Interactive selection filter; tools take explicit item lists and kind filters instead |
| F-SCH-UI-005 | Grids: named grids, unequal X/Y, fast grids, per-object grid overrides | `set_kicad_settings` [new] | config | done |  |
| F-SCH-UI-006 | Align items to grid | `lint_schematic_offgrid` | schematic | done |  |
| F-SCH-UI-007 | Properties Manager panel and properties dialog, with math expressions in numeric fields | `edit_schematic_component`, `batch_edit_schematic_components` | schematic | in-progress |  |
| F-SCH-UI-008 | Hierarchy Navigator panel | `get_sheet_hierarchy` | schematic | done |  |
| F-SCH-UI-009 | Undo and redo, including inside dialogs | — | schematic | excluded | Editor undo stack is interactive state; use snapshot_project or project_vcs restore instead |
| F-SCH-UI-010 | Show or hide hidden pins, hidden fields, ERC markers, directive labels, pin-alternate icons | `set_kicad_settings` [new] | config | done |  |
| F-SCH-UI-011 | Export the drawing to the clipboard | `render_schematic` | schematic | done |  |
| F-SCH-SYM-001 | Place a symbol from the library (Choose Symbol dialog: wildcard, key:value and regex search) | `add_schematic_component`, `search_symbols` | schematic, libraries | done |  |
| F-SCH-SYM-002 | Place a power symbol | `add_power_symbol` | schematic | done |  |
| F-SCH-SYM-003 | Local power symbols (do not connect across sheets) | `add_power_symbol` (+power_scope), `set_library_symbol_metadata` [new] | schematic, libraries | done |  |
| F-SCH-SYM-004 | Move, drag (keeping wires), rotate and mirror symbols | `move_schematic_component`, `rotate_schematic_component` | schematic | done |  |
| F-SCH-SYM-005 | Symbol properties: unit, body style, attributes (exclude from sim, BOM or board; DNP; exclude from position files in 10) | `edit_schematic_component` (+attributes, +body_style) | schematic | done |  |
| F-SCH-SYM-006 | Multi-unit symbols: place the next unit, cycle units | `add_schematic_component` | schematic | done |  |
| F-SCH-SYM-007 | Multiple alternate body styles (more than De Morgan) | `add_schematic_component` (+body_style), `edit_schematic_component` (+body_style) | schematic | done |  |
| F-SCH-SYM-008 | Alternate pin functions: choose per pin; shown as an indicator icon | `edit_schematic_component` (+pin_alternates) | schematic | done |  |
| F-SCH-SYM-009 | Update symbol(s) from library (which fields and attributes to keep) | `update_symbols_from_library` | schematic | done |  |
| F-SCH-SYM-010 | Change symbol(s) to a different library symbol | `replace_schematic_symbol` | schematic | done |  |
| F-SCH-SYM-011 | Edit symbol library links in bulk; map orphans | `remap_symbol_lib_ids` | schematic | done |  |
| F-SCH-SYM-012 | Compare a symbol with its library version (summary and visual diff) | `compare_with_library` [new] | libraries | done |  |
| F-SCH-SYM-013 | Rescue symbols / remap legacy library symbols (5.x and earlier projects) | `upgrade_kicad_files` [new], `remap_symbol_lib_ids` | project, schematic | done |  |
| F-SCH-SYM-014 | Show datasheet (open link or embedded file) | `get_schematic_component`, `manage_embedded_files` [new] | schematic, project | done |  |
| F-SCH-SYM-015 | Edit with Symbol Editor (schematic copy or library copy) | `set_embedded_symbol_property`, `edit_library_symbol_pins` (+schematic target) [new], `edit_library_symbol_graphics` (+schematic target) [new] | schematic, libraries | done |  |
| F-SCH-SYM-016 | Jumpered pins (pins internally connected inside the part) | `set_library_symbol_metadata` [new] | libraries | done |  |
| F-SCH-SYM-017 | Repeat last item with pitch and label auto-increment | `repeat_schematic_item` [new] | schematic | done |  |
| F-SCH-SYM-018 | Pin-to-pad mapping (symbol pin numbers can differ from footprint pad numbers) | — | schematic | excluded | KiCad 11 watchlist (unconfirmed pin-to-pad map types) |
| F-SCH-WIRE-001 | Draw wires (free, 90° or 45° line modes; segment posture switch) | `add_schematic_wire` | schematic | done |  |
| F-SCH-WIRE-002 | Wire properties (width, colour, style) | `restyle_schematic_items` [new] | schematic | done |  |
| F-SCH-WIRE-003 | Junctions: automatic and manual, with size setting | `add_junction`, `set_kicad_project_settings` [new] | schematic, project | in-progress |  |
| F-SCH-WIRE-004 | Live junction updates while dragging; warning when a drag would short wires | `move_schematic_component` | schematic | done |  |
| F-SCH-WIRE-005 | Wire hop-overs at unconnected crossings, with configurable size | `set_kicad_project_settings` [new], `export_schematic_pdf` (+draw_hop_over) | project, export-manufacturing | done |  |
| F-SCH-WIRE-006 | Slice and break wires | `split_schematic_wire` | schematic | done |  |
| F-SCH-WIRE-007 | Select connection / expand to the whole net | `get_net_connectivity`, `trace_from_point` | schematic | done |  |
| F-SCH-WIRE-008 | No-connect flags | `add_no_connect`, `batch_add_no_connects` | schematic | done |  |
| F-SCH-WIRE-009 | Pin helpers: add a wire, no-connect, or net/hierarchical/global label on selected pins | `connect_to_net`, `add_no_connect`, `add_schematic_net_label` | schematic | done |  |
| F-SCH-WIRE-010 | Net name assignment rules (label priority, power symbols, auto names) | `list_schematic_nets`, `get_net_connections` | schematic | done |  |
| F-SCH-WIRE-011 | Net chains (one signal across multiple parts; usable in net classes, DRC and tuning) | — | schematic | excluded | KiCad 11 watchlist (net chains; file and API form unconfirmed) |
| F-SCH-BUS-001 | Draw buses; vector buses (`D[0..7]`) and group buses (`{SDA SCL}`) | `add_schematic_bus` | schematic | done |  |
| F-SCH-BUS-002 | Wire-to-bus and bus-to-bus entries | `add_bus_entry` | schematic | done |  |
| F-SCH-BUS-003 | Unfold a member from a bus (creates an entry, wire and label) | `connect_pins_to_bus` | schematic | done |  |
| F-SCH-BUS-004 | Bus aliases (Schematic Setup) | `get_kicad_project_settings` [new], `set_kicad_project_settings` [new] | project | done |  |
| F-SCH-BUS-005 | Migrate legacy buses dialog | — | schematic | excluded | Interactive migration dialog for KiCad 5-era bus syntax; 9/10 files written by KiCad already use the current syntax |
| F-SCH-LBL-001 | Local net labels | `add_schematic_net_label` | schematic | done |  |
| F-SCH-LBL-002 | Global labels with shapes (input, output, bidi, tri-state, passive) | `add_schematic_net_label` | schematic | done |  |
| F-SCH-LBL-003 | Hierarchical labels | `add_schematic_net_label` | schematic | done |  |
| F-SCH-LBL-004 | Directive (net-class) labels with Net Class / Component Class fields | `add_schematic_net_label` (+directive) | schematic | done |  |
| F-SCH-LBL-005 | Inter-sheet references on global labels | `set_kicad_project_settings` [new] | project | done |  |
| F-SCH-LBL-006 | Label fields (user fields on labels) | `add_schematic_net_label` (+fields), `edit_schematic_net_label` (+fields) | schematic | done |  |
| F-SCH-LBL-007 | Multiple-label entry in the label dialog | `add_schematic_net_label` | schematic | done |  |
| F-SCH-LBL-008 | "Change To" label, text or textbox conversions | `edit_schematic_net_label` (+change_type) | schematic | done |  |
| F-SCH-LBL-009 | Swap pin labels / swap unit labels | `swap_schematic_items` [new] | schematic | done |  |
| F-SCH-HIER-001 | Add a hierarchical subsheet (name, file, page number) | `add_hierarchical_sheet` | schematic | done |  |
| F-SCH-HIER-002 | Reuse one sheet file several times (multichannel schematics) | `add_hierarchical_sheet` | schematic | done |  |
| F-SCH-HIER-003 | Multiple top-level sheets | `set_top_level_sheets` [new] | schematic | done |  |
| F-SCH-HIER-004 | Sheet pins; place pins from sheet labels | `add_sheet_pin`, `import_sheet_pins` | schematic | done |  |
| F-SCH-HIER-005 | Sync Sheet Pins dialog (add, delete, match sheet pins against hierarchical labels) | `import_sheet_pins`, `validate_sheet_pins`, `delete_sheet_pin` | schematic | done |  |
| F-SCH-HIER-006 | Enter, leave and navigate sheets; edit page numbers | `get_sheet_hierarchy`, `renumber_sheet_pages`, `edit_hierarchical_sheet` (+page_number) | schematic | done |  |
| F-SCH-HIER-007 | Import an existing sheet file; draw a sheet from a file or a design block | `add_hierarchical_sheet`, `place_design_block` | schematic | done |  |
| F-SCH-HIER-008 | Rename a sheet from the hierarchy navigator | `edit_hierarchical_sheet` | schematic | done |  |
| F-SCH-HIER-009 | Sheet-level attributes (DNP, exclude from BOM, board or sim) | `edit_hierarchical_sheet` (+attributes) | schematic | done |  |
| F-SCH-HIER-010 | Save the current sheet as a copy | `duplicate_hierarchical_sheet` | schematic | done |  |
| F-SCH-FLD-001 | Edit Reference, Value, Footprint, Datasheet, Description and user fields | `edit_schematic_component`, `set_schematic_component_property` | schematic | done |  |
| F-SCH-FLD-002 | Autoplace fields | `autoplace_schematic_fields` | schematic | done |  |
| F-SCH-FLD-003 | Symbol Fields Table: bulk edit, group, filter, copy/paste, export CSV | `batch_edit_schematic_components`, `export_bom` | schematic, export-manufacturing | done |  |
| F-SCH-FLD-004 | Virtual fields (`${QUANTITY}`, `${ITEM_NUMBER}`, `${DNP}` and others) | `export_bom` | export-manufacturing | in-progress |  |
| F-SCH-FLD-005 | Field name templates (project and global) | `set_kicad_project_settings` [new], `set_kicad_settings` [new] | project, config | done |  |
| F-SCH-FLD-006 | Text markup in fields (super/subscript, overbar) and text variables (`${REF:FIELD}`) | `edit_schematic_component`, `expand_text` [new] | schematic, project | done |  |
| F-SCH-FLD-007 | Edit Text & Graphic Properties (bulk restyle) | `restyle_schematic_items` [new] | schematic | done |  |
| F-SCH-FLD-008 | Increment and decrement text, pin numbers and labels with scroll or hotkeys | `repeat_schematic_item` [new] | schematic | done |  |
| F-SCH-ANN-001 | Annotate schematic: scope, order (X/Y), numbering (first free or sheet × 100/1000), reset | `annotate_schematic` (+order, +numbering) | schematic | done |  |
| F-SCH-ANN-002 | Automatic annotation on placement | `annotate_schematic` | schematic | done |  |
| F-SCH-ANN-003 | Clear annotation | `annotate_schematic` (+action clear) | schematic | done |  |
| F-SCH-ANN-004 | Increment annotations from a given reference | `annotate_schematic` (+start_number) | schematic | done |  |
| F-SCH-ANN-005 | Allow reference reuse; unit notation settings | `annotate_schematic` (+allow_reuse), `set_kicad_project_settings` [new] | schematic, project | done |  |
| F-SCH-ANN-006 | Back-annotation of references from the PCB (geographical reannotation round trip) | `reannotate_board` [new], `backannotate_footprints` (+scope) | pcb | done |  |
| F-SCH-NC-001 | Net class definitions (wire/bus style; DRC values) in Schematic Setup | `create_netclass` (+schematic style) | routing | done |  |
| F-SCH-NC-002 | Net class pattern assignments (wildcard, regex); "Assign Netclass…" | `assign_net_to_class` (+pattern) | routing | done |  |
| F-SCH-NC-003 | Several net classes on one net, with priority ordering and an effective aggregate class | `create_netclass`, `get_netclasses` | routing | done |  |
| F-SCH-NC-004 | Net class colour highlighting on wires | `create_netclass` (+schematic style) | routing | done |  |
| F-SCH-NC-005 | Component Class field, and assignment by directive label plus rule area | `add_schematic_net_label` (+directive), `set_schematic_shape` [new], `set_component_classes` [new] | schematic, routing | done |  |
| F-SCH-NC-006 | Schematic rule areas (attach directives; sim/BOM/board/DNP attributes) | `set_schematic_shape` [new] | schematic | done |  |
| F-SCH-GFX-001 | Text items with TTF or KiCad fonts, markup, and hyperlinks | `add_schematic_text` (+font, +href), `set_schematic_text_item` [new] | schematic | done |  |
| F-SCH-GFX-002 | Text boxes (reflowing, border, fill) | `set_schematic_text_item` [new] | schematic | done |  |
| F-SCH-GFX-003 | Tables: add or delete rows and columns, merge cells, export CSV | `set_schematic_table` | schematic | done |  |
| F-SCH-GFX-004 | Shapes: line, rectangle, circle, arc, bezier, polygon (stroke, fill) | `set_schematic_shape` [new], `set_schematic_rectangle` | schematic | done |  |
| F-SCH-GFX-005 | Ellipses and elliptical arcs | — | schematic | excluded | KiCad 11 watchlist (ellipses; file tokens unconfirmed) |
| F-SCH-GFX-006 | Bitmap images: place, scale, greyscale, drag-and-drop (10), paste from clipboard | `set_schematic_image` [new] | schematic | done |  |
| F-SCH-GFX-007 | Import vector graphics (DXF, SVG) | `import_graphics` [new] | pcb | done |  |
| F-SCH-GFX-008 | Page settings and title block; embed a drawing sheet | `set_schematic_page` (+title_block, +drawing_sheet) | schematic | done |  |
| F-SCH-GFX-009 | Custom ERC errors and warnings via `${ERC_ERROR …}` / `${ERC_WARNING …}` in text | `add_schematic_text`, `run_erc` | schematic, verification | done |  |
| F-SCH-GRP-001 | Groups (nested; enter and leave; library link to a design block) | `set_schematic_group` [new] | schematic | done |  |
| F-SCH-GRP-002 | Align left/centre/right/top/middle/bottom | `align_schematic_items` [new] | schematic | done |  |
| F-SCH-GRP-003 | Swap positions of selected items (Alt+S) | `swap_schematic_items` [new] | schematic | done |  |
| F-SCH-GRP-004 | Unconstrained pin swap and gate (unit) swap | `swap_schematic_items` [new] | schematic | done |  |
| F-SCH-GRP-005 | Find and Replace (regex, hidden fields, pins, nets) | `search_schematic` [new], `replace_schematic_text` [new] | schematic | done |  |
| F-SCH-GRP-006 | Paste Special (keep or reset annotation) | `copy_schematic_items` | schematic | done |  |
| F-SCH-GRP-007 | Copy as Text | `search_schematic` [new] | schematic | done |  |
| F-SCH-SETUP-001 | Formatting: text sizes, label offsets, junction size, hop-over size, operating-point overlay | `get_kicad_project_settings` [new], `set_kicad_project_settings` [new] | project | done |  |
| F-SCH-SETUP-002 | BOM presets and BOM format presets | `set_kicad_project_settings` [new], `export_bom` | project, export-manufacturing | done |  |
| F-SCH-SETUP-003 | ERC severities and pin conflict map | `get_check_settings` [new], `set_check_settings` [new] | verification | done |  |
| F-SCH-SETUP-004 | Embedded files panel (`kicad-embed://`; embed fonts) | `manage_embedded_files` [new] | project | done |  |
| F-SCH-SETUP-005 | Allow unconstrained pin swaps option | `set_kicad_settings` [new] | config | done |  |
| F-SCH-ERC-001 | Run ERC; save report as text or JSON | `run_erc` | verification | in-progress |  |
| F-SCH-ERC-002 | Severity filters, units, exit code on violations | `run_erc` | verification | in-progress |  |
| F-SCH-ERC-003 | Exclusions with comments; remove or edit exclusions | `manage_exclusions` [new] | verification | done |  |
| F-SCH-ERC-004 | Change severity / ignore a test from a violation | `set_check_settings` [new] | verification | done |  |
| F-SCH-ERC-005 | "Show all errors" (every error per net) | `set_check_settings` [new] | verification | in-progress |  |
| F-SCH-ERC-006 | Checks for label/global same-name, unconnected endpoints, and others | `run_erc` | verification | in-progress |  |
| F-SCH-ERC-007 | ERC through the API as an async task with markers | `run_erc` | verification | in-progress |  |
| F-SCH-INSP-001 | Search panel (filters, regex, hidden fields, metadata) | `search_schematic` [new] | schematic | done |  |
| F-SCH-INSP-002 | Net highlighting | `render_schematic` (+highlight_nets), `get_net_connectivity` | schematic | done |  |
| F-SCH-INSP-003 | Net Navigator (all nets; items per net per sheet) | `get_net_connections`, `get_netlist_summary` | schematic | done |  |
| F-SCH-INSP-004 | Cross-probing to the PCB and 3D viewer (selection, nets) | `resolve_cross_probe_target`, `set_editor_selection` | project | done |  |
| F-SCH-INSP-005 | Symbol checker from the schematic | `check_library_item` [new] | libraries | done |  |
| F-SCH-FPA-001 | Set the Footprint field in symbol properties / Footprint Chooser (filters, pin count, preview) | `edit_schematic_component`, `search_footprints` | schematic, libraries | done |  |
| F-SCH-FPA-002 | Footprint Assignment Tool (three panes, four filters) | `assign_footprints` | schematic | done |  |
| F-SCH-FPA-003 | Equivalence (`.equ`) files for automatic assignment | `assign_footprints` | schematic | done |  |
| F-SCH-FPA-004 | Import or export footprint assignments (`.cmp`) | `assign_footprints` | schematic | in-progress |  |
| F-SCH-FPA-005 | Footprint filters on library symbols | `set_library_symbol_metadata` [new] | libraries | done |  |
| F-SCH-XANN-001 | Update PCB from Schematic (F8): re-link by refdes, group by symbol group, replace footprints, delete orphans, override locks, update or remove fields | `update_pcb_from_schematic` (+apply_groups) | pcb | in-progress |  |
| F-SCH-XANN-002 | Update Schematic from PCB: refdes, values, attributes, fields, footprints, net names, prefer unit/pin swaps | `backannotate_footprints` (+scope) | pcb | in-progress |  |
| F-SCH-XANN-003 | Transfer of variant data to the PCB | `update_pcb_from_schematic` (+variants) | pcb | planned |  |
| F-SCH-OUT-001 | Print (colour, theme, background, drawing sheet) | `export_schematic_pdf` | export-manufacturing | in-progress |  |
| F-SCH-OUT-002 | Plot to PDF (property popups, hierarchical links, metadata, theme, B/W, page selection) | `export_schematic_pdf` | export-manufacturing | in-progress |  |
| F-SCH-OUT-003 | Plot to SVG | `export_schematic_svg` | export-manufacturing | in-progress |  |
| F-SCH-OUT-004 | Plot to DXF | `export_schematic_dxf` | export-manufacturing | planned |  |
| F-SCH-OUT-005 | Plot to PostScript | `export_schematic_ps` | export-manufacturing | planned |  |
| F-SCH-OUT-006 | Plot to HPGL | `export_schematic_hpgl` | export-manufacturing | planned |  |
| F-SCH-OUT-007 | Export to PNG (with DPI and antialiasing options) | `render_schematic` | schematic | done |  |
| F-SCH-OUT-008 | `--default-font`, `--drawing-sheet`, `--exclude-drawing-sheet`, `--no-background-color`, `--pages` | `export_schematic_pdf`, `export_schematic_svg` | export-manufacturing | in-progress |  |
| F-SCH-BOM-001 | BOM export (fields, labels, group-by, sort, filter, delimiters, DNP exclusion, presets) | `export_bom` | export-manufacturing | in-progress |  |
| F-SCH-BOM-002 | Legacy XML BOM for Python/XSLT generator scripts | `export_netlist` | export-manufacturing | in-progress |  |
| F-SCH-BOM-003 | Custom BOM generator commands (`%I %O %B %P`) | `run_netlist_generator` [new] | export-manufacturing | done |  |
| F-SCH-NET-001 | Netlist export: kicadsexpr, kicadxml, cadstar, orcadpcb2, spice, spicemodel, pads, allegro | `export_netlist` | export-manufacturing | in-progress |  |
| F-SCH-NET-002 | Custom netlist generators (Python/XSLT on intermediate XML) | `run_netlist_generator` [new] | export-manufacturing | done |  |
| F-SCH-SIM-001 | Assign simulation models: inferred R/L/C, built-in models, SPICE file (.model/.subckt), IBIS (.ibs), raw SPICE | `set_simulation_model` [new] | schematic | done |  |
| F-SCH-SIM-002 | Pin assignment between symbol and model | `set_simulation_model` [new] | schematic | done |  |
| F-SCH-SIM-003 | SPICE directives in text items | `add_schematic_text`, `run_simulation` [new] | schematic | done |  |
| F-SCH-SIM-004 | Exclude a symbol or sheet from simulation | `set_simulation_model` [new] | schematic | in-progress |  |
| F-SCH-SIM-005 | Analyses: OP, DC sweep, AC, TRAN, PZ, NOISE, SP (S-parameters), FFT, custom | `run_simulation` [new] | schematic | done |  |
| F-SCH-SIM-006 | Probe tool (voltages on wires, currents on pins) | `run_simulation` [new] | schematic | done |  |
| F-SCH-SIM-007 | Plots: cursors, measurements (min, max, RMS, p-p, integral, Fourier), user-defined signals | `run_simulation` [new] | schematic | in-progress |  |
| F-SCH-SIM-008 | OP annotation on the schematic (`${OP}` text variables, show OP voltages/currents) | `run_simulation` [new] | schematic | done |  |
| F-SCH-SIM-009 | Tuning tool (single and multi run, E-series) | `run_simulation` [new] | schematic | done |  |
| F-SCH-SIM-010 | Workbooks (`.wbk`) save and open | `run_simulation` [new] | schematic | planned |  |
| F-SCH-SIM-011 | Export plot as PNG/CSV, to clipboard or into the schematic | `run_simulation` [new] | schematic | done |  |
| F-SCH-SIM-012 | Global options (save all voltages/currents/power, compatibility mode) | `run_simulation` [new] | schematic | done |  |
| F-SCH-SIM-013 | Simulator UI layout rework and Smith chart view | — | schematic | excluded | Simulator window layout and Smith chart view are GUI presentation (KiCad 11, unconfirmed); run_simulation returns data and plots |
| F-SCH-VAR-001 | Create, rename, copy, delete and describe variants | `create_variant`, `list_variants`, `edit_variant` [new] | schematic | done |  |
| F-SCH-VAR-002 | Per-variant DNP, exclude from BOM, position files or sim; field overrides | `set_component_variant` | schematic | done |  |
| F-SCH-VAR-003 | Sheet-level variant flags | `set_component_variant` (+sheet target) | schematic | done |  |
| F-SCH-VAR-004 | Variant selector (current variant) | `list_variants`, `edit_variant` [new] | schematic | in-progress |  |
| F-SCH-VAR-005 | Variant-aware outputs and `${VARIANT}`/`${VARIANT_DESC}` variables | `export_bom`, `export_schematic_pdf` (+variant) | export-manufacturing | in-progress |  |
| F-SCH-DB-001 | Design block libraries (`.kicad_blocks` / `.kicad_block`; global and project tables) | `list_design_blocks`, `register_design_block_library` [new] | schematic, libraries | done |  |
| F-SCH-DB-002 | Save the current sheet or selection as a design block | `save_design_block` | schematic | done |  |
| F-SCH-DB-003 | Place a design block (inline, or as a sheet; repeated; keep annotation) | `place_design_block` | schematic | done |  |
| F-SCH-DB-004 | Linked design blocks: place linked, save to linked, update from selection or sheet | `place_design_block`, `update_design_block` | schematic | done |  |
| F-SCH-DB-005 | Design Blocks panel (filter, recent, pin library) | `list_design_blocks` | schematic | done |  |
| F-SCH-IMP-001 | Import a non-KiCad schematic: Altium, Eagle, LTspice, CADSTAR, EasyEDA Std/Pro (9); adds PADS Logic and gEDA/Lepton (10) | `import_eagle_project` | project | in-progress |  |
| F-SCH-IMP-002 | More importers: DipTrace, OrCAD Capture (+ .olb), P-CAD, Protel Autotrax, Sprint Layout, Easy-PC, DesignSpark, TARGET 3001!, binary PADS, newer Allegro | — | schematic | excluded | KiCad 11 watchlist (new importers unconfirmed) |
| F-SCH-ADV-001 | Text variables (system, project, field and cross-references; VCS hashes) | `expand_text` [new], `get_project_info` | project | done |  |
| F-SCH-ADV-002 | Text expressions `@{…}` (math, string, date, VCS functions) | `expand_text` [new] | project | done |  |
| F-SCH-ADV-003 | Legacy schematic opening (cache lib, rescue) | `upgrade_kicad_files` [new] | project | in-progress |  |
| F-SCH-ADV-004 | Upgrade the schematic file format | `upgrade_kicad_files` [new] | project | done |  |
| F-SYM-LIB-001 | New symbol library (global or project table) | `create_symbol`, `register_symbol_library` | libraries | done |  |
| F-SYM-LIB-002 | Unpacked symbol libraries (`.kicad_symdir`, one file per symbol) | `create_symbol` (+library_layout), `register_symbol_library` | libraries | done |  |
| F-SYM-LIB-003 | Save, Save As, Save Copy As (derived bases saved too) | `copy_symbol`, `export_symbol` | libraries | done |  |
| F-SYM-LIB-004 | Read-only library warning; create an editable copy | `copy_symbol` | libraries | done |  |
| F-SYM-LIB-005 | Upgrade or convert libraries (legacy `.lib`, Altium SchLib/IntLib, CADSTAR, Eagle `.lbr`, EasyEDA, EasyEDA Pro) | `upgrade_kicad_files` [new] | project | in-progress |  |
| F-SYM-LIB-006 | Export symbol(s) to SVG (theme, hidden pins and fields) | `export_library_svg` [new] | export-manufacturing | done |  |
| F-SYM-LIB-007 | Export view as PNG | `export_library_svg` [new] | export-manufacturing | done |  |
| F-SYM-LIB-008 | Symbol Library Browser | `list_library_symbols`, `get_symbol_info` | libraries | done |  |
| F-SYM-LIB-009 | Tabbed symbol editor | — | libraries | excluded | Editor tab layout is GUI presentation (KiCad 11, unconfirmed) |
| F-SYM-NEW-001 | New symbol dialog (name, prefix, units, interchangeable, body styles, power, exclusions) | `create_symbol` | libraries | in-progress |  |
| F-SYM-NEW-002 | Derive from an existing symbol; flatten inheritance | `derive_library_symbol` [new] | libraries | done |  |
| F-SYM-NEW-003 | Duplicate, rename, delete, copy and paste symbols | `copy_symbol`, `rename_symbol`, `delete_symbol` | libraries | done |  |
| F-SYM-NEW-004 | Import a symbol from another library file | `copy_symbol` | libraries | done |  |
| F-SYM-PROP-001 | Symbol properties: keywords, description, pin name/number display, offsets, exclusions | `set_library_symbol_metadata` [new] | libraries | done |  |
| F-SYM-PROP-002 | Unit display names; interchangeable units | `set_library_symbol_metadata` [new] | libraries | done |  |
| F-SYM-PROP-003 | Multiple named alternate body styles | `set_library_symbol_metadata` [new] | libraries | done |  |
| F-SYM-PROP-004 | Footprint filters | `set_library_symbol_metadata` [new] | libraries | done |  |
| F-SYM-PROP-005 | Jumper pin groups (duplicate-number or explicit) | `set_library_symbol_metadata` [new] | libraries | done |  |
| F-SYM-PROP-006 | Embedded files (datasheets, SPICE models) | `manage_embedded_files` [new] | project | done |  |
| F-SYM-PROP-007 | Power symbol definition (global or local) | `set_library_symbol_metadata` [new], `create_symbol` | libraries | done |  |
| F-SYM-GFX-001 | Graphics: line/polygon, rectangle, circle, arc, bezier, text, textbox | `edit_library_symbol_graphics` [new] | libraries | done |  |
| F-SYM-GFX-002 | Common to all units/body styles; "private" items | `edit_library_symbol_graphics` [new] | libraries | done |  |
| F-SYM-GFX-003 | Move anchor | `edit_library_symbol_graphics` [new] | libraries | done |  |
| F-SYM-PIN-001 | Pins: number, name, electrical type (12 types), graphic style, length, orientation, alternates | `edit_library_symbol_pins` [new] | libraries | done |  |
| F-SYM-PIN-002 | Pin Table: bulk edit, group, filter | `edit_library_symbol_pins` [new], `list_symbol_pins` | libraries | done |  |
| F-SYM-PIN-003 | Pin Table CSV/TSV import and export | `edit_library_symbol_pins` [new] | libraries | done |  |
| F-SYM-PIN-004 | Push pin length / name size / number size to other pins | `edit_library_symbol_pins` [new] | libraries | done |  |
| F-SYM-PIN-005 | Stacked pins; bracket notation `[1-3]`; convert/explode stacked pins | `edit_library_symbol_pins` [new] | libraries | done |  |
| F-SYM-PIN-006 | Synchronised pin edit mode across units | `edit_library_symbol_pins` [new] | libraries | done |  |
| F-SYM-PIN-007 | Pin dragging | `edit_library_symbol_pins` [new] | libraries | done |  |
| F-SYM-FLD-001 | Fields, and bulk-editing fields across a library or related symbols | `set_symbol_property` (+symbols) | libraries | done |  |
| F-SYM-CHK-001 | Symbol checker (off-grid pins, duplicates, bad shapes, prefixes, power symbol checks) | `check_library_item` [new] | libraries | done |  |
| F-SYM-GEN-001 | Symbol generators/wizards through the API | `create_symbol` | libraries | done |  |
| F-PCB-UI-001 | Layer visibility, active layer, non-active layer dim/hide, flip view | `set_active_layer`, `set_board_view` [new] | pcb | done |  |
| F-PCB-UI-002 | Appearance panel: object opacity, net colours, net colour mode, ratsnest display | `set_board_view` [new] | pcb | in-progress |  |
| F-PCB-UI-003 | Layer presets and viewports | `set_board_view` [new] | pcb | done | closed board only; kept in .kicad_pro |
| F-PCB-UI-004 | Selection: rectangle (9) and lasso (10); selection filter; expand selection | `get_editor_selection`, `set_editor_selection` | project | done |  |
| F-PCB-UI-005 | Net highlighting | `set_board_view` [new], `render_board` (+highlight_nets) | pcb | in-progress |  |
| F-PCB-UI-006 | Cross-probing with the schematic and 3D viewer | `resolve_cross_probe_target`, `set_editor_selection` | project | done |  |
| F-PCB-UI-007 | Grids and snapping (object snaps, magnetic points, grid overrides) | `set_kicad_settings` [new], `set_board_origin` | config, pcb | done |  |
| F-PCB-UI-008 | Focus/zoom to items | `set_board_view` [new] | pcb | done |  |
| F-PCB-UI-009 | Properties panel, and math with units in numeric fields | `update_board_graphic`, `edit_footprint`, `modify_trace` | pcb, routing | done |  |
| F-PCB-UI-010 | Point objects (snap/locate aids, not plotted) | `add_board_graphic` [new] | pcb | done |  |
| F-PCB-UI-011 | Scripting console | — | pcb | excluded | Interactive Python console inside KiCad; OKM itself is the programmatic surface |
| F-PCB-UI-012 | Refresh the editor view | `set_board_view` [new] | pcb | done |  |
| F-PCB-LAYER-001 | Enable copper layer count (up to 32) and optional layers | `set_board_layers` [new], `add_layer` | pcb | done |  |
| F-PCB-LAYER-002 | Rename layers; layer types (signal, power, mixed, jumper) | `set_board_layers` [new], `get_layer_list` | pcb | done |  |
| F-PCB-LAYER-003 | User layers, including front/back paired user layers | `set_board_layers` [new], `add_layer` | pcb | done |  |
| F-PCB-LAYER-004 | Off-board front/back user layers | `set_board_layers` [new] | pcb | done |  |
| F-PCB-LAYER-005 | Swap layers tool | `swap_board_layers` [new] | pcb | done |  |
| F-PCB-STACK-001 | Physical stackup: dielectric thickness, material, Er, loss tangent, colours | `get_board_stackup`, `set_stackup_layer`, `set_board_stackup` [new] (whole stackup in one planned call) | pcb | in-progress |  |
| F-PCB-STACK-002 | Board finish: copper finish, plated edge, edge connectors, castellated | `set_board_setup` [new] | pcb | done |  |
| F-PCB-STACK-003 | Stackup table and board characteristics table graphics | `set_board_table` [new] | pcb | done |  |
| F-PCB-STACK-004 | Frequency-dependent dielectric models | — | pcb | excluded | KiCad 11 watchlist (frequency-dependent dielectric models unconfirmed) |
| F-PCB-SETUP-001 | Solder mask and paste: expansion, minimum web, to-copper clearance, paste ratio | `get_board_setup` [new], `set_board_setup` [new] | pcb | done |  |
| F-PCB-SETUP-002 | Board-level via tenting (front/back) with per-via override | `set_board_setup` [new] | pcb | done |  |
| F-PCB-SETUP-003 | Zone hatch offsets per layer | `set_board_setup` [new] | pcb | done |  |
| F-PCB-SETUP-004 | Text and graphics defaults per layer class; dimension defaults | `get_board_setup` [new], `set_board_setup` [new] | pcb | done |  |
| F-PCB-SETUP-005 | Board-wide text variables | `set_kicad_project_settings` [new], `expand_text` [new] | project | done |  |
| F-PCB-SETUP-006 | Import settings from another board | `import_project_settings` [new] | project | done |  |
| F-PCB-SETUP-007 | Board origin, grid origin, drill/place origin | `set_board_origin`, `get_board_origin` | pcb | done |  |
| F-PCB-SETUP-008 | Page settings and title block | `set_board_setup` [new] | pcb | done |  |
| F-PCB-SETUP-009 | Embedded files on the board; collect and embed 3D models | `manage_embedded_files` [new] | project | done |  |
| F-PCB-NC-001 | Net classes: clearance, track width, via size/drill, µvia, diff pair width/gap, colour | `create_netclass`, `get_netclasses` | routing | done |  |
| F-PCB-NC-002 | Net class pattern assignments | `assign_net_to_class` (+pattern) | routing | done |  |
| F-PCB-NC-003 | Net class per net query | `get_netclasses`, `list_nets` | routing | done |  |
| F-PCB-NC-004 | Tuning profile assigned to a net class | `create_netclass` (+tuning_profile) | routing | done |  |
| F-PCB-NC-005 | Component classes with PCB-side auto-assignment rules (by ref, footprint, side, rotation, field, sheet, expression) | `set_component_classes` [new] | routing | done |  |
| F-PCB-RULE-001 | Constraints: minimum clearance, track width, annular ring, via, µvia, hole, hole-to-hole, edge clearance, silk, text | `set_design_rules`, `get_design_rules` | verification | in-progress |  |
| F-PCB-RULE-002 | Predefined track widths, via sizes, diff pair sizes | `set_predefined_sizes`, `get_predefined_sizes` | verification | done |  |
| F-PCB-RULE-003 | Arc/circle approximation, fillets outside zones, thermal spoke minimum, stackup height in lengths | `set_board_setup` [new] | pcb | done |  |
| F-PCB-RULE-004 | DRC violation severities (error, warning, ignore) | `get_check_settings` [new], `set_check_settings` [new] | verification | done |  |
| F-PCB-RULE-005 | Custom rules language (`.kicad_dru`): conditions, layers, severity, constraints | `get_custom_rules` [new], `set_custom_rules` [new] | verification | done |  |
| F-PCB-RULE-006 | Custom rule expression functions (intersectsArea, insideCourtyard, memberOfSheet, hasComponentClass, getField, fromTo …) | `set_custom_rules` [new] | verification | done |  |
| F-PCB-RULE-007 | Creepage constraint | `set_custom_rules` [new], `set_voltage_clearance_rules` | verification | done |  |
| F-PCB-RULE-008 | Time-domain (delay) constraints | `set_custom_rules` [new] | verification | done |  |
| F-PCB-RULE-009 | Custom rule syntax check | `get_custom_rules` [new], `set_custom_rules` [new] | verification | done |  |
| F-PCB-RULE-010 | Graphical DRC Rule Editor (Electrical, Manufacturability, High-speed, Footprints, Custom; Show Matches) | `set_custom_rules` [new], `set_layer_constraints` | verification | in-progress |  |
| F-PCB-RULE-011 | Clearance Resolution / Constraints Resolution inspectors | `check_clearance` (+explain_rules) | verification | done |  |
| F-PCB-DRC-001 | Run DRC: report or JSON; units; severities; all-track-errors; exit code | `run_drc`, `get_drc_violations` | verification | done |  |
| F-PCB-DRC-002 | Schematic parity check | `run_drc` | verification | done |  |
| F-PCB-DRC-003 | Refill zones before DRC and optionally save | `run_drc` | verification | in-progress |  |
| F-PCB-DRC-004 | DRC exclusions with comments; exclude all of a rule | `manage_exclusions` [new] | verification | done |  |
| F-PCB-DRC-005 | Suggested fix actions for DRC errors | — | pcb | excluded | Interactive quick-fix menu in the DRC dialog; DRC findings are returned as data and fixed by the regular edit tools |
| F-PCB-DRC-006 | Inject a custom DRC marker | `inject_drc_marker` [new] | verification | done |  |
| F-PCB-DRC-007 | User DRC errors via `${DRC_ERROR}` / `${DRC_WARNING}` text | `add_board_text`, `run_drc` | pcb, verification | in-progress |  |
| F-PCB-DRC-008 | DRC/zone fill as async API tasks | `run_drc`, `refill_zones` | verification, routing | in-progress |  |
| F-PCB-DRC-009 | New checks: track endpoint off via centre; tuning-profile geometry; footprint type mismatch | `run_drc` | verification | done |  |
| F-PCB-FP-001 | Add a footprint from the library | `place_footprint` | pcb | done |  |
| F-PCB-FP-002 | Move, rotate, flip/change side | `move_footprint`, `rotate_footprint`, `flip_footprint` | pcb | done |  |
| F-PCB-FP-003 | Interactive move (hand the user the items to place) | `set_editor_selection` (+interactive_move) | project | planned |  |
| F-PCB-FP-004 | Move exactly, position relative to, interactive offset tool | `move_footprint` (+relative_to) | pcb | done |  |
| F-PCB-FP-005 | Swap footprint positions | `set_footprint_placements` | pcb | done |  |
| F-PCB-FP-006 | Pack and move; select unconnected / grab nearest unconnected | `plan_placement`, `get_ratsnest` | placement | done |  |
| F-PCB-FP-007 | Footprint fields (visibility, layer, position) | `edit_footprint`, `set_footprint_field_visibility`, `set_footprint_field_position` | pcb | done |  |
| F-PCB-FP-008 | Footprint attributes (type THT/SMD/unspecified; not in pos/BOM; DNP; exclude from board) | `set_footprint_attributes` | pcb | done |  |
| F-PCB-FP-009 | Per-footprint clearance, mask and paste overrides; zone connection override | `set_footprint_attributes` (+overrides) | pcb | done |  |
| F-PCB-FP-010 | Update footprints from library; change footprints | `update_footprints_from_library`, `replace_footprint` | pcb | done |  |
| F-PCB-FP-011 | Compare footprint with library | `compare_with_library` [new] | libraries | done |  |
| F-PCB-FP-012 | Edit a board footprint in the footprint editor | `export_footprints_to_library` [new], `edit_placed_footprint_graphic` | libraries, pcb | done |  |
| F-PCB-FP-013 | Lock/unlock; override locks | `edit_footprint` | pcb | done |  |
| F-PCB-FP-014 | Variant-specific footprint state | `set_footprint_attributes` (+variant) | pcb | done |  |
| F-PCB-FP-015 | Footprint jumper settings (suppress ratsnest across jumpers) | `set_footprint_attributes` (+jumper_pad_groups) | pcb | done |  |
| F-PCB-FP-016 | Export footprints from the board to a library | `export_footprints_to_library` [new] | libraries | done |  |
| F-PCB-PAD-001 | Pad types: SMD, PTH, NPTH, edge connector, aperture | `edit_placed_pad` [new], `edit_footprint_pad` (+pad_type) | pcb, libraries | done |  |
| F-PCB-PAD-002 | Pad shapes: circle, oval, rect, rounded rect, chamfered, trapezoid, custom | `edit_placed_pad` [new], `edit_footprint_pad` | pcb, libraries | done |  |
| F-PCB-PAD-003 | Padstacks: Normal / Front-Inner-Back / Custom per layer | `edit_placed_pad` [new], `edit_footprint_pad` (+padstack) | pcb, libraries | done |  |
| F-PCB-PAD-004 | Hole shape, offset, plating | `edit_placed_pad` [new], `edit_footprint_pad` (+hole) | pcb, libraries | done |  |
| F-PCB-PAD-005 | Fabrication property (BGA, fiducial, test point, heatsink, castellated, press-fit, mechanical) | `edit_placed_pad` [new], `edit_footprint_pad` (+fabrication_property) | pcb, libraries | done |  |
| F-PCB-PAD-006 | Pad-to-die length and delay | `edit_placed_pad` [new], `edit_footprint_pad` (+die_length) | pcb, libraries | done |  |
| F-PCB-PAD-007 | Zone connection and thermal relief per pad | `edit_placed_pad` [new], `edit_footprint_pad` | pcb, libraries | done |  |
| F-PCB-PAD-008 | Pad as polygon / padstack presence per layer | `get_footprint_pads` (+include_polygons) | pcb | done |  |
| F-PCB-PAD-009 | Swap pad nets / swap gate nets (pin and gate swap) | `edit_placed_pad` [new] | pcb | done |  |
| F-PCB-PAD-010 | Remove unused pads / via layers (keep outer layers) | `edit_placed_pad` [new], `modify_vias` (+unconnected_layer_removal) | pcb, routing | in-progress |  |
| F-PCB-TRK-001 | Create a straight track segment | `route_trace`, `route_path` | routing | done |  |
| F-PCB-TRK-002 | Arc tracks | `route_arc_trace` | routing | done |  |
| F-PCB-TRK-003 | Track properties: width, layer, net, lock | `modify_trace`, `route_trace` | routing | done |  |
| F-PCB-TRK-004 | Track solder mask opening with expansion | `modify_trace` (+solder_mask_margin) | routing | done |  |
| F-PCB-TRK-005 | Drag tracks (45° and free angle) with shove | — | pcb | excluded | Interactive push-and-shove dragging; geometric edits use modify_trace and edit_track_geometry |
| F-PCB-TRK-006 | Fillet tracks; track corner modes (45, 90, rounded) | `edit_track_geometry` [new] | routing | done |  |
| F-PCB-TRK-007 | Break track; select or delete a full track | `edit_track_geometry` [new], `delete_trace` | routing | done |  |
| F-PCB-TRK-008 | Edit Track & Via Properties (bulk with filters) | `batch_edit_board_items` [new] | pcb | done |  |
| F-PCB-TRK-009 | Cleanup Tracks & Vias (shorts, redundant vias, dangling, colinear merge) | `cleanup_tracks` [new] | routing | done |  |
| F-PCB-TRK-010 | Unroute selected; delete all tracks on a net | `delete_trace` | routing | done |  |
| F-PCB-TRK-011 | Query connected items | `get_board_connected_items` [new] | routing | done |  |
| F-PCB-TRK-012 | Nets: list, items by net or net class; add/rename/delete nets | `list_nets`, `add_net`, `edit_board_net` [new] | routing | done |  |
| F-PCB-VIA-001 | Through, blind/buried and micro vias | `add_via` (+layer_pair), `modify_vias` | routing | done |  |
| F-PCB-VIA-002 | Per-layer via annular rings (padstack) and annular ring modes | `add_via` (+padstack), `modify_vias` (+padstack) | routing | done |  |
| F-PCB-VIA-003 | Free vias (stitching) with net from track, pad or zone | `add_via`, `add_stitching_vias` | routing | done |  |
| F-PCB-VIA-004 | Via protection IPC-4761 types (tenting, covering, plugging, filling, capping) | `add_via` (+protection), `modify_vias` (+protection) | routing | done |  |
| F-PCB-VIA-005 | Backdrill (top, bottom, both; must-cut layer; size) | `add_via` (+backdrill), `modify_vias` (+backdrill) | routing | done |  |
| F-PCB-VIA-006 | Counterbore and countersink on pads and vias (front/back) | `add_via` (+post_machining), `modify_vias` (+post_machining), `edit_placed_pad` [new] | routing, pcb | in-progress |  |
| F-PCB-VIA-007 | Microvia stacks for HDI/BGA fanout | — | pcb | excluded | KiCad 11 watchlist (via stack object type unconfirmed) |
| F-PCB-VIA-008 | Via stitching and guard vias in zones | `add_stitching_vias` | routing | done |  |
| F-PCB-RTR-001 | Interactive router: highlight-collisions, shove, and walk-around modes | — | pcb | excluded | Interactive router modes (highlight, shove, walk-around) act on live mouse input |
| F-PCB-RTR-002 | Router options: free angle, allow DRC violations, shove vias, jump obstacles, remove redundant, optimise pad connections, smooth dragged segments | `set_kicad_settings` [new] | config | in-progress |  |
| F-PCB-RTR-003 | Multiple-track dragging in push-and-shove | — | pcb | excluded | Interactive multi-track drag in push-and-shove |
| F-PCB-RTR-004 | Route selected / from other end; attempt finish (single-net autoroute) | `autoroute`, `route_pad_to_pad` | routing | done |  |
| F-PCB-RTR-005 | Track width auto / netclass / predefined; switch width while routing | — | pcb | excluded | Interactive width switching while routing; tools take explicit widths or net-class values |
| F-PCB-RTR-006 | Layer pair presets; cycle presets (Shift+V) | `set_board_view` [new] | pcb | in-progress | file format unconfirmed in KiCad 10.0.6 |
| F-PCB-RTR-007 | Place via while routing (through, blind, micro; select layer) | — | pcb | excluded | Interactive via placement while routing; add_via and route_pad_to_pad place vias directly |
| F-PCB-RTR-008 | External autorouting via Specctra DSN export / SES import | `export_specctra_dsn`, `route_specctra_dsn`, `apply_specctra_ses` | routing | done |  |
| F-PCB-DP-001 | Route differential pairs (`_P/_N`, `+/-` naming) with automatic fan-out | `route_differential_pair` | routing | done |  |
| F-PCB-DP-002 | Differential pair dimensions (width, gap, via gap) | `create_netclass` | routing | done |  |
| F-PCB-DP-003 | Diff pair skew and acute-angle DRC checks | `run_drc` | verification | done |  |
| F-PCB-TUNE-001 | Single-track length tuner (meanders) | `set_tuning_pattern` [new] | routing | done |  |
| F-PCB-TUNE-002 | Diff pair length tuner and skew tuner | `set_tuning_pattern` [new] | routing | done |  |
| F-PCB-TUNE-003 | Tuning pattern properties: target length/delay/skew, spacing, amplitude, corner style, single-sided, override rules | `set_tuning_pattern` [new] | routing | done |  |
| F-PCB-TUNE-004 | Update all tuning patterns; generators manager; rebuild generators | `set_tuning_pattern` [new] | routing | done |  |
| F-PCB-TUNE-005 | Tuning profiles (per-layer geometry and propagation delay; impedance calc; via delays) | `set_tuning_profile` [new] | routing | done |  |
| F-PCB-TUNE-006 | Time-domain tuning (match propagation delay) | `set_tuning_pattern` [new], `get_net_lengths` [new] | routing | done |  |
| F-PCB-TUNE-007 | Net Inspector time-domain details | `get_net_lengths` [new] | routing | done |  |
| F-PCB-TUNE-008 | From-To path rules for lengths | `set_custom_rules` [new] | verification | done |  |
| F-PCB-ZONE-001 | Create a copper zone (layers, net, name, outline) | `add_zone` | routing | done |  |
| F-PCB-ZONE-002 | Fill all zones / unfill | `refill_zones` (+action unfill) | routing | done |  |
| F-PCB-ZONE-003 | Zone clearance, minimum width, priority | `add_zone`, `edit_zone` [new] | routing | done |  |
| F-PCB-ZONE-004 | Pad connection: solid, thermal, THT-only thermal, none; relief gap and spoke width | `add_zone` (+thermal), `edit_zone` [new] | routing | done |  |
| F-PCB-ZONE-005 | Island removal (always, never, below area) | `add_zone` (+island_removal), `edit_zone` [new] | routing | done |  |
| F-PCB-ZONE-006 | Hatched fill (orientation, width, gap, smoothing, per-layer offsets) | `add_zone` (+hatch), `edit_zone` [new] | routing | done |  |
| F-PCB-ZONE-007 | Corner smoothing (chamfer, fillet) | `add_zone` (+corner_smoothing), `edit_zone` [new] | routing | done |  |
| F-PCB-ZONE-008 | Zone Manager (priority ordering, preview, refill) | `edit_zone` [new], `list_zones`, `refill_zones` | routing | done |  |
| F-PCB-ZONE-009 | Merge zones, add cutout, duplicate onto layer, add similar zone, create zone from selection | `transform_board_shapes` [new] | pcb | done |  |
| F-PCB-ZONE-010 | Per-layer zone property overrides | `edit_zone` [new] | routing | done |  |
| F-PCB-ZONE-011 | Read filled polygons | `list_zones` (+include_fill) | routing | done |  |
| F-PCB-ZONE-012 | Draft fill selected | `refill_zones` | routing | in-progress |  |
| F-PCB-ZONE-013 | Copper thieving zones (dots, squares, crosshatch) | `add_copper_thieving` [new] | routing | done |  |
| F-PCB-ZONE-014 | Guard zones | — | pcb | excluded | KiCad 11 watchlist (guard zones unconfirmed) |
| F-PCB-TEAR-001 | Teardrop default parameters (round, rect, track-to-track) | `set_board_setup` [new] | pcb | done |  |
| F-PCB-TEAR-002 | Per-pad / per-via teardrop settings | `edit_placed_pad` [new], `modify_vias` (+teardrop) | pcb, routing | in-progress |  |
| F-PCB-TEAR-003 | Edit Teardrops: bulk add/remove with scope and filters | `set_teardrops` [new] | routing | done |  |
| F-PCB-TEAR-004 | Teardrop generation geometry (created at fill time) | `refill_zones` | routing | done |  |
| F-PCB-KEEP-001 | Rule area / keepout: tracks, vias, pads, zones, footprints | `add_rule_area` | routing | done |  |
| F-PCB-KEEP-002 | Rule area as a custom-rule scope (by name) | `add_rule_area`, `set_custom_rules` [new] | routing, verification | in-progress |  |
| F-PCB-KEEP-003 | Placement rule areas (sheet, component class, group source) | `add_rule_area` (+placement), `generate_placement_rule_areas` [new] | routing, placement | done |  |
| F-PCB-KEEP-004 | Footprint-level keepouts | `set_footprint_graphics` (+rule_area) | libraries | done |  |
| F-PCB-EDGE-001 | Board outline on Edge.Cuts; malformed outline check | `set_board_outline`, `add_board_outline`, `check_pcb_readiness` | pcb, verification | in-progress |  |
| F-PCB-EDGE-002 | Heal shapes (close small gaps) | `transform_board_shapes` [new] | pcb | done |  |
| F-PCB-EDGE-003 | Board bounding box query | `get_board_extents` | pcb | done |  |
| F-PCB-GFX-001 | Lines, arcs, rectangles, circles, polygons, beziers | `add_board_graphic` [new], `list_board_graphics`, `update_board_graphic` | pcb | done |  |
| F-PCB-GFX-002 | Native rounded rectangles | `add_board_graphic` [new] | pcb | done |  |
| F-PCB-GFX-003 | Hatched fills on graphic shapes | `add_board_graphic` [new] | pcb | done |  |
| F-PCB-GFX-004 | Shape solder mask opening | `add_board_graphic` [new] | pcb | done |  |
| F-PCB-GFX-005 | Shape modification: fillet, chamfer, dogbone, extend lines, merge, subtract, intersect polygons, simplify, heal | `transform_board_shapes` [new] | pcb | done |  |
| F-PCB-GFX-006 | Create from selection: polygon, zone, rule area, lines, outsets, tracks, arc | `transform_board_shapes` [new] | pcb | done |  |
| F-PCB-GFX-007 | Precise point editing for polygons (edit corners table) | `update_board_graphic` | pcb | done |  |
| F-PCB-GFX-008 | Import graphics (DXF, SVG) | `import_graphics` [new], `import_svg_logo` | pcb | done |  |
| F-PCB-GFX-009 | Cleanup graphics | `transform_board_shapes` [new] | pcb | done |  |
| F-PCB-GFX-010 | Ellipses and elliptical arcs; line endings (arrows) | — | pcb | excluded | KiCad 11 watchlist (ellipses and line endings unconfirmed) |
| F-PCB-GFX-011 | Geometric constraints (coincident, parallel, tangent, equal length, fixed …) | — | pcb | excluded | KiCad 11 watchlist (geometric constraints unconfirmed) |
| F-PCB-GFX-012 | Grid items (cartesian/polar layout grid objects) | — | pcb | excluded | KiCad 11 watchlist (grid items unconfirmed) |
| F-PCB-TXT-001 | Text (KiCad/TTF fonts, knockout, bold/italic, mirrored) | `add_board_text` (+font, +knockout) | pcb | done |  |
| F-PCB-TXT-002 | Text boxes | `add_board_text` (+kind textbox) | pcb | done |  |
| F-PCB-TXT-003 | Text metrics and text-as-shapes | `measure_text` [new] | pcb | done |  |
| F-PCB-TXT-004 | Tables (borders, header, merge, CSV export) | `set_board_table` [new] | pcb | done |  |
| F-PCB-TXT-005 | Barcodes: Code 39, Code 128, Data Matrix, QR, Micro QR | `add_board_barcode` [new] | pcb | done |  |
| F-PCB-DIM-001 | Dimensions: aligned, orthogonal, centre, radial, leader | `add_board_dimension` [new] | pcb | done |  |
| F-PCB-DIM-002 | Dimension format: units, precision, arrows inward/outward, text position, frame | `add_board_dimension` [new], `update_board_graphic` | pcb | done |  |
| F-PCB-IMG-001 | Reference images (position, layer, scale, opacity, reference point) | `set_board_reference_image` [new] | pcb | done |  |
| F-PCB-IMG-002 | Paste clipboard image as reference image | `set_board_reference_image` [new] | pcb | done |  |
| F-PCB-GRP-001 | Groups: create, ungroup, add/remove items, name, lock, library link | `group_footprints`, `edit_board_group` [new] | pcb | done |  |
| F-PCB-GRP-002 | Lock / unlock items | `batch_edit_board_items` [new], `edit_footprint` | pcb | done |  |
| F-PCB-GRP-003 | Align (6 modes) and distribute (centres or even gaps) | `align_footprints` | pcb | in-progress |  |
| F-PCB-GRP-004 | Create array: grid (count, spacing, stagger), circular (count, angle), with refdes options | `place_footprint_array` | pcb | in-progress |  |
| F-PCB-GRP-005 | Duplicate and increment | `duplicate_footprint` | pcb | done |  |
| F-PCB-GRP-006 | Copy with reference; Paste Special | `copy_board_items` [new] | pcb | done |  |
| F-PCB-PLACE-001 | Autoplace selected footprints / off-board footprints | `plan_placement` | placement | done |  |
| F-PCB-PLACE-002 | Global deletions (by item type) | `delete_board_items` [new] | pcb | done |  |
| F-PCB-XANN-001 | Update PCB from Schematic (see F-SCH-XANN-001) | `update_pcb_from_schematic` | pcb | done |  |
| F-PCB-XANN-002 | Import netlist (legacy) | `update_pcb_from_schematic` (+netlist) | pcb | planned |  |
| F-PCB-XANN-003 | Geographical reannotation (direction, scope, prefixes, start numbers) | `reannotate_board` [new] | pcb | done |  |
| F-PCB-XANN-004 | Pin and gate swap back-annotated to the schematic | `backannotate_footprints` (+scope) | pcb | planned |  |
| F-PCB-MC-001 | Generate placement rule areas from sheets/classes/groups | `generate_placement_rule_areas` [new] | placement | done |  |
| F-PCB-MC-002 | Repeat layout (copy placement, routing, other items to channels; topology matching) | `replicate_layout` [new], `copy_routing_pattern` | placement, routing | done |  |
| F-PCB-DB-001 | PCB design blocks: save board or selection as a block; update | `save_design_block`, `update_design_block` | schematic | done |  |
| F-PCB-DB-002 | Place a design block / linked block; apply design block layout | `place_design_block` | schematic | done |  |
| F-PCB-VAR-001 | Variant selector and variant-aware display (DNP X marks) | `edit_variant` [new], `list_variants` | schematic | in-progress |  |
| F-PCB-VAR-002 | Variant-aware plot, position and 3D export | `export_pcb_pdf` (+variant), `export_position_file` (+variant), `export_3d` (+variant), `render_board` (+variant) | export-manufacturing, pcb | done |  |
| F-PCB-INSP-001 | Board statistics (counts, areas, minimum track/clearance/drill, drill table) | `get_board_statistics` [new] | pcb | done |  |
| F-PCB-INSP-002 | Measurement tool | `check_clearance` | verification | done |  |
| F-PCB-INSP-003 | Find tool and search panel | `search_board` [new] | pcb | done |  |
| F-PCB-INSP-004 | Net Inspector (pad/via counts, lengths per layer, die length; CSV) | `get_net_lengths` [new] | routing | done |  |
| F-PCB-INSP-005 | Footprint report / footprint associations | `list_footprints`, `get_footprint_properties`, `export_board_report` [new] | pcb, export-manufacturing | done |  |
| F-PCB-INSP-006 | Hit test at a point | `search_board` [new] | pcb | done |  |
| F-PCB-INSP-007 | Footprint checker on the board | `check_library_item` [new] | libraries | done |  |
| F-PCB-INSP-008 | Repair board / rescue | `validate_pcb_file` [new] | verification | done |  |
| F-PCB-3D-001 | 3D viewer: orbit/pan/zoom, standard views, navigator | — | pcb | excluded | Interactive 3D viewer window (orbit, pan, zoom); render_board produces 3D pictures headlessly |
| F-PCB-3D-002 | Ray-traced render to PNG/JPEG (side, zoom, pan, rotate, pivot, lights, quality, preset, floor, perspective) | `render_board` (+camera) | pcb | done |  |
| F-PCB-3D-003 | Appearance presets, stackup colours, model visibility filters (DNP, THT, SMD, not-in-pos) | `render_board` (+preset) | pcb | done |  |
| F-PCB-3D-004 | Export 3D viewer image / copy to clipboard | `render_board` | pcb | done |  |
| F-PCB-3D-005 | Footprint 3D models: STEP/WRL/IGES path, offset, scale, rotation, opacity | `set_placed_footprint_models`, `set_footprint_models` | pcb, libraries | done |  |
| F-PCB-3D-006 | Official 3D library shipped as STEP only | — | pcb | excluded | Not a capability: a fact about how KiCad's stock 3D library is packaged (STEP only) |
| F-PCB-3D-007 | 3D body extrusion from footprint outlines; placeholder boxes | — | pcb | excluded | KiCad 11 watchlist (extruded 3D bodies unconfirmed) |
| F-PCB-IMP-001 | Import a non-KiCad board: Altium, CADSTAR, Eagle, EasyEDA Std/Pro, Fabmaster, P-CAD, SolidWorks PCB | `import_board` | project | in-progress |  |
| F-PCB-IMP-002 | Import Allegro, PADS, gEDA/Lepton boards | `import_board` | project | in-progress |  |
| F-PCB-IMP-003 | Import report (none/json/text) | `import_board` | project | done |  |
| F-PCB-IMP-004 | Layer mapping dialog | `import_board` | project | planned |  |
| F-PCB-IMP-005 | Append a board | `copy_board_items` [new] | pcb | done |  |
| F-PCB-IMP-006 | Upgrade the board file format | `upgrade_kicad_files` [new] | project | done |  |
| F-PCB-IMP-007 | More importers (see F-SCH-IMP-002) | — | pcb | excluded | KiCad 11 watchlist (new board importers unconfirmed) |
| F-FPE-LIB-001 | New footprint library (`.pretty`); new footprint | `create_footprint`, `register_footprint_library` | libraries | in-progress |  |
| F-FPE-LIB-002 | Save, Save As, export or import a single footprint; rename, duplicate, delete | `manage_library_footprint` [new] | libraries | done |  |
| F-FPE-LIB-003 | Load footprint from board; insert footprint into board | `export_footprints_to_library` [new], `place_footprint` | libraries, pcb | done |  |
| F-FPE-LIB-004 | Footprint Library Browser | `list_library_footprints`, `get_footprint_info` | libraries | done |  |
| F-FPE-LIB-005 | Upgrade/convert footprint libraries (legacy, Altium, CADSTAR, Eagle, EasyEDA, gEDA) | `upgrade_kicad_files` [new] | project | in-progress |  |
| F-FPE-LIB-006 | Export footprint(s) to SVG (layers, theme, DNP options) | `export_library_svg` [new] | export-manufacturing | done |  |
| F-FPE-LIB-007 | Tabbed footprint editor | — | libraries | excluded | Editor tab layout is GUI presentation (KiCad 11, unconfirmed) |
| F-FPE-PROP-001 | Footprint properties: name, description, keywords, type, attributes | `set_footprint_metadata` | libraries | done |  |
| F-FPE-PROP-002 | Footprint fields (default and custom) | `set_footprint_metadata` (+fields) | libraries | done |  |
| F-FPE-PROP-003 | Footprint layers: custom stackup, user layers, private layers | `set_footprint_metadata` (+layers) | libraries | done |  |
| F-FPE-PROP-004 | Inner-layer graphics, keepouts and other objects in footprints | `set_footprint_graphics` (+inner layers, +rule_area) | libraries | done |  |
| F-FPE-PROP-005 | Clearance, mask and paste overrides | `set_footprint_metadata` (+overrides) | libraries | done |  |
| F-FPE-PROP-006 | Net ties (net tie pad groups) | `set_footprint_metadata` | libraries | done |  |
| F-FPE-PROP-007 | Jumper pads (duplicate-number or explicit groups) | `set_footprint_metadata` (+jumper_pad_groups) | libraries | done |  |
| F-FPE-PROP-008 | 3D models with offset/scale/rotation/opacity; embedded models | `set_footprint_models`, `manage_embedded_files` [new] | libraries, project | done |  |
| F-FPE-PROP-009 | Footprint reference images (editor only) | `set_footprint_graphics` (+image) | libraries | done |  |
| F-FPE-PAD-001 | Add pad; default pad properties; push/copy/paste pad properties | `edit_footprint_pad` (+action) | libraries | done |  |
| F-FPE-PAD-002 | Pad table | `edit_footprint_pad`, `get_footprint_info` | libraries | done |  |
| F-FPE-PAD-003 | Renumber pads; pad arrays with numbering schemes | `edit_footprint_pad` (+action renumber, +array) | libraries | done |  |
| F-FPE-PAD-004 | Custom pad shapes (pad edit mode; edit pad as graphics) | `edit_footprint_pad` (+custom_shape) | libraries | done |  |
| F-FPE-PAD-005 | Pad post-machining and backdrill tab | `edit_footprint_pad` (+post_machining) | libraries | done |  |
| F-FPE-GFX-001 | Graphics, text, textboxes, tables, dimensions, barcodes in footprints | `set_footprint_graphics` (+text, +table, +dimension, +barcode) | libraries | done |  |
| F-FPE-GFX-002 | Cleanup graphics (merge to rectangles, delete redundant, merge into pads) | `set_footprint_graphics` (+mode cleanup) | libraries | done |  |
| F-FPE-ANCH-001 | Place footprint anchor | `manage_library_footprint` [new] | libraries | done |  |
| F-FPE-CHK-001 | Footprint checker (courtyard, pads, holes, mask/paste, net tie checks) | `check_library_item` [new] | libraries | done |  |
| F-FPE-WIZ-001 | Footprint wizards (BGA, QFN, QFP, SOIC, DIP, FPC, QR code and others) | `generate_footprint` [new] | libraries | in-progress |  |
| F-FPE-WIZ-002 | Wizards through the IPC API (symbol and footprint content) | `generate_footprint` [new] | libraries | done |  |
| F-FPE-WIZ-003 | Integrated generators producing footprints and 3D models from the same data | `generate_footprint` [new] | libraries | done |  |
| F-FPE-REP-001 | Repair footprint | `validate_pcb_file` [new] | verification | done |  |
| F-LIB-TBL-001 | Global and project symbol library tables | `list_symbol_libraries`, `register_symbol_library`, `remove_library_table_entry` | libraries | done |  |
| F-LIB-TBL-002 | Global and project footprint library tables | `list_footprint_libraries`, `register_footprint_library`, `remove_library_table_entry` | libraries | done |  |
| F-LIB-TBL-003 | Design block library tables | `register_design_block_library` [new], `list_library_table` (+design_block) | libraries | done |  |
| F-LIB-TBL-004 | Nested library tables (table library type) | `list_library_table`, `register_symbol_library` (+row_type), `register_footprint_library` (+row_type) | libraries | done |  |
| F-LIB-TBL-005 | Enable/show/reorder entries; reset to defaults | `set_library_table_uri` (+enabled, +hidden, +position), `initialize_library_tables` [new] | libraries | done |  |
| F-LIB-TBL-006 | Migrate non-KiCad libraries to native | `upgrade_kicad_files` [new] | project | in-progress |  |
| F-LIB-TBL-007 | Library search, item listing, status, reload | `search_symbols`, `search_footprints`, `list_library_table` | libraries | done |  |
| F-LIB-FMT-001 | Symbol library formats: KiCad, legacy, Altium, CADSTAR, Eagle, EasyEDA Std/Pro, database, HTTP | `list_symbol_libraries`, `upgrade_kicad_files` [new], `set_external_library` [new] | libraries, project | in-progress |  |
| F-LIB-FMT-002 | Footprint library formats: `.pretty`, legacy `.mod`, Altium, CADSTAR, Eagle, EasyEDA, gEDA | `list_footprint_libraries`, `upgrade_kicad_files` [new] | libraries, project | in-progress |  |
| F-LIB-DB-001 | Database libraries (`.kicad_dbl`, ODBC; field/property mapping) | `set_external_library` [new], `search_symbols` (+external) | libraries | done |  |
| F-LIB-DB-002 | Direct SQLite / MS Access database libraries | — | libraries | excluded | KiCad 11 watchlist (direct SQLite/Access database libraries unconfirmed) |
| F-LIB-HTTP-001 | HTTP libraries (`.kicad_httplib`, REST, token, caching) | `set_external_library` [new], `search_symbols` (+external) | libraries | done |  |
| F-LIB-PCM-001 | PCM: browse repositories (plugins, fab plugins, libraries, colour themes) | `search_pcm_packages` [new] | libraries | done |  |
| F-LIB-PCM-002 | PCM: install, update, pin, uninstall; pending queue | `manage_pcm_package` [new] | libraries | in-progress |  |
| F-LIB-PCM-003 | PCM: install from file; download package to file | `manage_pcm_package` [new] | libraries | done |  |
| F-LIB-PCM-004 | PCM: manage repositories (add URL, reorder, default) | `manage_pcm_package` [new] | libraries | in-progress |  |
| F-LIB-PCM-005 | Auto-add installed libraries to tables with a prefix | `manage_pcm_package` [new], `set_kicad_settings` [new] | libraries, config | done |  |
| F-FAB-GBR-001 | Gerbers, multi-layer, with layer list and common layers | `export_gerbers` | export-manufacturing | done |  |
| F-FAB-GBR-002 | Single-file Gerber plot | `export_gerbers` | export-manufacturing | done |  |
| F-FAB-GBR-003 | Gerber options: X2, netlist attributes, aperture macros, Protel extensions, precision, drill origin, subtract mask from silk | `export_gerbers` | export-manufacturing | done |  |
| F-FAB-GBR-004 | Use the board's stored plot settings | `export_gerbers` | export-manufacturing | done |  |
| F-FAB-GBR-005 | Gerber job file | `export_gerbers` | export-manufacturing | done |  |
| F-FAB-GBR-006 | Fab-layer options: sketch pads, hide/sketch/cross out DNP | `export_gerbers` | export-manufacturing | done |  |
| F-FAB-GBR-007 | Plot invisible text | `export_gerbers` (+plot_invisible_text) | export-manufacturing | done |  |
| F-FAB-GBR-008 | Check/refill zones before plotting | `export_gerbers` (+check_zones) | export-manufacturing | done |  |
| F-FAB-DRL-001 | Excellon drill (units, zeros format, oval mode, mirror Y, minimal header, separate PTH/NPTH, origin) | `export_drill` | export-manufacturing | done |  |
| F-FAB-DRL-002 | Gerber X2 drill files | `export_drill` | export-manufacturing | done |  |
| F-FAB-DRL-003 | Drill map (PDF, Gerber X2, PS, DXF, SVG) | `export_drill` | export-manufacturing | done |  |
| F-FAB-DRL-004 | Drill report | `export_drill` (+generate_report) | export-manufacturing | done |  |
| F-FAB-DRL-005 | Tenting file | `export_drill` (+generate_tenting) | export-manufacturing | done |  |
| F-FAB-DRL-006 | Drill chart / drill map objects on the board | `set_board_table` [new] | pcb | done |  |
| F-FAB-POS-001 | Position file: ascii, csv, gerber; side; units; SMD-only; exclude THT; exclude DNP; bottom negate X | `export_position_file` | export-manufacturing | done |  |
| F-FAB-IPC-001 | IPC-2581 (version B/C, units, precision, compression, BOM column mapping) | `export_ipc2581` | export-manufacturing | done |  |
| F-FAB-IPC-002 | IPC-2581 BOM revision | `export_ipc2581` (+bom_revision) | export-manufacturing | done |  |
| F-FAB-ODB-001 | ODB++ (units, precision, zip/tgz/folder) | `export_odb` | export-manufacturing | done |  |
| F-FAB-D356-001 | IPC-D-356 netlist | `export_ipcd356` | export-manufacturing | done |  |
| F-FAB-GENCAD-001 | GenCAD (flip bottom pads, unique pins/footprints, origin) | `export_gencad` | export-manufacturing | done |  |
| F-FAB-3D-001 | STEP export (origins, model substitution, board-only, net filter, component filter, tracks/pads/zones/inner copper, silk, mask, fuse, min-distance) | `export_3d` | export-manufacturing | done |  |
| F-FAB-3D-002 | GLB, BREP, XAO, PLY, STL exports | `export_3d` | export-manufacturing | done |  |
| F-FAB-3D-003 | STEPZ, U3D, 3D PDF exports | `export_3d` | export-manufacturing | done |  |
| F-FAB-3D-004 | Disable extra pad thickness in 3D exports | `export_3d` (+no_extra_pad_thickness) | export-manufacturing | done |  |
| F-FAB-3D-005 | VRML (units, models dir, relative paths) | `export_3d` | export-manufacturing | done |  |
| F-FAB-3D-006 | IDFv3 export | `export_3d` (+format idf) | export-manufacturing | planned |  |
| F-FAB-PLOT-001 | PDF plot (single, separate, multipage; scale; background colour; property popups) | `export_pcb_pdf` (+scale, +background_color) | export-manufacturing | done |  |
| F-FAB-PLOT-002 | SVG plot (page-size modes, fit to board, scale) | `export_pcb_svg` | export-manufacturing | done |  |
| F-FAB-PLOT-003 | DXF plot (units, outline mode, KiCad font, scale) | `export_pcb_dxf` (+scale, +use_kicad_font) | export-manufacturing | in-progress |  |
| F-FAB-PLOT-004 | PostScript plot (scale adjust, width correction, force A4) | `export_pcb_ps` [new] | export-manufacturing | done |  |
| F-FAB-PLOT-005 | HPGL plot | — | export-manufacturing | excluded | HPGL board plotting was GUI-only in KiCad 9 and is removed in KiCad 10 |
| F-FAB-PLOT-006 | PNG export of layers | `render_board` | pcb | done |  |
| F-FAB-PLOT-007 | Print (layers, colour, scale, one page per layer) | `export_pcb_pdf` | export-manufacturing | done |  |
| F-FAB-PLOT-008 | Plot output directory semantics: `-o` is a directory for pdf/svg/dxf in 10 (a file in 9) | `export_pcb_pdf`, `export_pcb_svg`, `export_pcb_dxf`, `export_gencad` | export-manufacturing | done |  |
| F-FAB-BOM-001 | Legacy PCB BOM CSV | `export_bom` | export-manufacturing | in-progress |  |
| F-FAB-SPEC-001 | Specctra DSN export | `export_specctra_dsn` | routing | done |  |
| F-FAB-HYP-001 | HyperLynx export | `export_board_report` [new] | export-manufacturing | done |  |
| F-FAB-CMP-001 | Footprint association (`.cmp`) export | `export_board_report` [new] | export-manufacturing | done |  |
| F-FAB-RPT-001 | Footprint report (`.rpt`) | `export_board_report` [new] | export-manufacturing | done |  |
| F-GBR-LOAD-001 | Load RS-274X Gerber files (up to 32 layers) | `inspect_gerbers` [new] | export-manufacturing | done |  |
| F-GBR-LOAD-002 | Load Excellon drill files | `inspect_gerbers` [new] | export-manufacturing | done |  |
| F-GBR-LOAD-003 | Load a Gerber job file / zip | `inspect_gerbers` [new] | export-manufacturing | done |  |
| F-GBR-LAY-001 | Layers manager: show/hide, colour, sort, clear layer(s) | `inspect_gerbers` [new], `render_gerbers` [new] | export-manufacturing | done |  |
| F-GBR-DISP-001 | Sketch mode for flashes, lines, polygons | `render_gerbers` [new] | export-manufacturing | done |  |
| F-GBR-DISP-002 | Diff display mode; dim inactive layers; negative objects in ghost colour | `render_gerbers` [new], `compare_gerbers` [new] | export-manufacturing | done |  |
| F-GBR-DISP-003 | Mirror (flip) view | `render_gerbers` [new] | export-manufacturing | done |  |
| F-GBR-ATTR-001 | Highlight by X2 component, net or attribute | `render_gerbers` [new], `inspect_gerbers` [new] | export-manufacturing | done |  |
| F-GBR-ATTR-002 | D-code display and list | `inspect_gerbers` [new] | export-manufacturing | done |  |
| F-GBR-ATTR-003 | Show Gerber source text | `inspect_gerbers` [new] | export-manufacturing | done |  |
| F-GBR-MEAS-001 | Measure tool | `inspect_gerbers` [new] | export-manufacturing | done |  |
| F-GBR-EXP-001 | Export to PCB editor (flashes become vias; lines become tracks or graphics) | `import_gerbers_to_board` [new] | export-manufacturing | done |  |
| F-GBR-PRN-001 | Print; page size | `render_gerbers` [new] | export-manufacturing | done |  |
| F-GBR-CLI-001 | Gerber info (with area), diff (json, tolerance, no-align), convert to PNG | `inspect_gerbers` [new], `compare_gerbers` [new], `render_gerbers` [new] | export-manufacturing | done |  |
| F-CALC-REG-001 | Regulator resistor calculator (standard/3-terminal, Vref, Iadj); tolerance analysis (9+) | `calc_regulator` [new] | calculators | done |  |
| F-CALC-ATT-001 | RF attenuators (Pi, Tee, bridged Tee, resistive splitter) | `calc_attenuator` [new] | calculators | done |  |
| F-CALC-ESER-001 | E-series resistor combinations (with exclusions) | `calc_resistor` [new] | calculators | done |  |
| F-CALC-CC-001 | Resistor colour code | `calc_resistor` [new] | calculators | done |  |
| F-CALC-TL-001 | Transmission lines: microstrip, CPW, grounded CPW, rectangular waveguide, coax, coupled microstrip, stripline, twisted pair | `calc_transmission_line` [new] | calculators | done |  |
| F-CALC-VIA-001 | Via size (electrical and thermal properties) | `calc_via` [new] | calculators | done |  |
| F-CALC-TW-001 | Track width from current and temperature rise (IPC-2221) | `calc_track_current` [new], `solve_copper_current` [new] (DC resistance and density of the real pours) | calculators, routing | done |  |
| F-CALC-SP-001 | Electrical spacing table by voltage | `lookup_reference_table` [new] | calculators | done |  |
| F-CALC-BC-001 | Board classes reference (IPC-6011/6012) | `lookup_reference_table` [new] | calculators | done |  |
| F-CALC-FUSE-001 | Fusing current *(not in manual)* | `calc_fusing_current` [new] | calculators | done |  |
| F-CALC-CABLE-001 | Cable size *(not in manual)* | `lookup_reference_table` [new] | calculators | done |  |
| F-CALC-GALV-001 | Galvanic corrosion table *(not in manual)* | `lookup_reference_table` [new] | calculators | done |  |
| F-CALC-WAVE-001 | Wavelength *(not in manual)* | `calc_propagation` [new] | calculators | done |  |
| F-IMG-IN-001 | Load a raster image (PNG, JPEG, BMP and others) | `convert_image` [new], `create_footprint_from_image` | libraries | done |  |
| F-IMG-OPT-001 | Black/white threshold, negative, size/DPI with aspect lock | `convert_image` [new], `create_footprint_from_image` | libraries | done |  |
| F-IMG-OUT-001 | Output a symbol (`.kicad_sym`) | `convert_image` [new] | libraries | done |  |
| F-IMG-OUT-002 | Output a footprint (`.kicad_mod`) on a chosen layer (silk, mask, copper, user, fab) | `convert_image` [new], `create_footprint_from_image` | libraries | done |  |
| F-IMG-OUT-003 | Output PostScript | `convert_image` [new] | libraries | done |  |
| F-IMG-OUT-004 | Output a drawing-sheet poly-polygon logo (`.kicad_wks`) | `convert_image` [new] | libraries | done |  |
| F-WKS-ITEM-001 | Items: lines, rectangles, text (with keywords), poly-polygons, bitmaps | `get_drawing_sheet`, `set_drawing_sheet` | schematic | done |  |
| F-WKS-ITEM-002 | Reference corner, repeat count and increment, page visibility (all/first/others) | `set_drawing_sheet` | schematic | done |  |
| F-WKS-ITEM-003 | Text keywords (`${TITLE}`, `${REVISION}`, `${COMMENT1..9}`, `${SHEETNAME}`, `${#}`, `${##}` …) | `set_drawing_sheet`, `get_drawing_sheet` | schematic | done |  |
| F-WKS-ITEM-004 | Append an existing drawing sheet; design inspector | `set_drawing_sheet`, `get_drawing_sheet` | schematic | done |  |
| F-WKS-ITEM-005 | Page preview settings; print | `get_drawing_sheet` | schematic | done |  |
| F-API-IPC-001 | IPC API transport (protobuf over NNG sockets; `KICAD_API_SOCKET`, `KICAD_API_TOKEN`); one server per KiCad instance | `get_kicad_status`, `get_server_info` | project, meta | planned |  |
| F-API-IPC-002 | IPC API scope: PCB editor only, GUI must be running | `get_editor_state` | project | done |  |
| F-API-IPC-003 | Base commands: GetVersion, Ping, GetKiCadBinaryPath, GetTextExtents, GetTextAsShapes, GetPluginSettingsPath | `get_server_info`, `measure_text` [new] | meta, pcb | done |  |
| F-API-IPC-004 | Document commands: GetOpenDocuments, Save, SaveCopy, Revert, SaveDocumentToString, SaveSelectionToString, ParseAndCreateItemsFromString | `save_board`, `save_board_as`, `copy_board_items` [new] | project, pcb | in-progress |  |
| F-API-IPC-005 | Commits (BeginCommit/EndCommit for one undo step); CRUD on items; GetItemsById (10) | `route_trace`, `modify_trace`, `update_board_graphic` | routing, pcb | done |  |
| F-API-IPC-006 | RunAction (invoke a named editor action) | `run_editor_action` [new] | project | done |  |
| F-API-IPC-007 | Board commands (stackup, layers, origin, nets, zones fill, pad polygons, appearance, interactive move) | `get_board_stackup`, `set_board_origin`, `list_nets`, `refill_zones`, `get_footprint_pads` | pcb, routing | done |  |
| F-API-IPC-008 | 10.0 additions: embedded files, GetBoardLayerByName, GetConnectedItems, InjectDrcError, FlipItems, SetTitleBlockInfo, variant commands; Barcode, Point, schematic Group object types | `manage_embedded_files` [new], `get_board_connected_items` [new], `inject_drc_marker` [new], `flip_footprint`, `set_board_setup` [new], `edit_variant` [new], `add_board_barcode` [new], `add_board_graphic` [new] | project, routing, verification, pcb, schematic | done |  |
| F-API-IPC-009 | IPC plugins (`plugin.json`; Python plugins with auto venv; executable plugins; toolbar actions) | `manage_pcm_package` [new] | libraries | in-progress |  |
| F-API-IPC-010 | Plugin stdout/stderr in the status bar warnings | — | project | excluded | KiCad-internal display of plugin output in the status bar; nothing for an external client to drive |
| F-API-IPC-011 | Headless API server | — | project | excluded | KiCad 11 watchlist (headless api-server unconfirmed); the IPC adapter will probe for it |
| F-API-IPC-012 | Schematic, symbol and footprint editor coverage (hierarchy, netlist, place symbol; schematic item types) | `get_sheet_hierarchy`, `get_netlist_summary`, `add_schematic_component` | schematic | in-progress |  |
| F-API-IPC-013 | Jobs/plotting through the API (all board and schematic export jobs) | `export_gerbers`, `export_schematic_pdf`, `run_jobset` [new] | export-manufacturing | in-progress |  |
| F-API-IPC-014 | Design rules, custom rules, DRC/ERC tasks, plot settings through the API | `set_custom_rules` [new], `run_drc`, `run_erc`, `set_board_setup` [new] | verification, pcb | in-progress |  |
| F-API-IPC-015 | Library table management and search through the API | `list_library_table`, `search_symbols`, `search_footprints` | libraries | done |  |
| F-API-IPC-016 | Project-level document open/close/create; net class assignments; GetPaths; page settings; FocusOnItems; GetDocumentModifiedState | `open_project`, `launch_kicad`, `assign_net_to_class`, `set_board_view` [new] | project, routing, pcb | in-progress |  |
| F-API-IPC-017 | Forward/back annotation, netlist import, Specctra session import through the API | `update_pcb_from_schematic`, `backannotate_footprints`, `apply_specctra_ses` | pcb, routing | in-progress |  |
| F-API-CLI-001 | `kicad-cli` (fp, jobset, pcb, sch, sym, version); `-D` variable overrides; `${VARIANT}` paths | `get_server_info`, `export_gerbers` | meta, export-manufacturing | in-progress |  |
| F-API-CLI-002 | `version --format plain/commit/about` | `get_server_info` | meta | planned |  |
| F-API-SWIG-001 | `pcbnew` SWIG Python: headless load/save boards, item access, DRC, plotting, action plugins | — | project | excluded | Deprecated SWIG route (removal planned for 11); OKM's architecture uses files, kicad-cli and IPC only, which cover the same capabilities |
| F-API-SWIG-002 | SWIG removal | — | project | excluded | Not a capability: SWIG removal in KiCad 11 |
| F-API-SWIG-003 | Action plugins (Tools → External Plugins) and the scripting console | — | project | excluded | In-GUI action plugins and scripting console; same reasoning as the GUI driver excluded by owner ruling |
| F-API-ADV-001 | `kicad_advanced` config (for example `EnableAPILogging=1`) | `set_kicad_settings` [new] | config | done |  |

## Tools excluded by owner ruling

These are not KiCad features but proposed tools that the catalogue considered and excluded. They are recorded here as required by the owner ruling.

| Feature ID | Feature | Tool(s) | Domain | Status | Exclusion reason |
|---|---|---|---|---|---|
| TOOL-GUI-001 | GUI driver: install helper plugin into KiCad | `gui_install_driver` | project | excluded | Excluded by owner ruling (DECISIONS.md, 2026-12-16): drives KiCad's window UI / replaces the server process; KiCad 11's IPC API is the intended replacement |
| TOOL-GUI-002 | GUI driver: uninstall helper plugin | `gui_uninstall_driver` | project | excluded | Excluded by owner ruling (DECISIONS.md, 2026-12-16): drives KiCad's window UI / replaces the server process; KiCad 11's IPC API is the intended replacement |
| TOOL-GUI-003 | GUI driver: menu/toolbar tree | `gui_get_tree` | project | excluded | Excluded by owner ruling (DECISIONS.md, 2026-12-16): drives KiCad's window UI / replaces the server process; KiCad 11's IPC API is the intended replacement |
| TOOL-GUI-004 | GUI driver: click menu item or tool | `gui_click` | project | excluded | Excluded by owner ruling (DECISIONS.md, 2026-12-16): drives KiCad's window UI / replaces the server process; KiCad 11's IPC API is the intended replacement |
| TOOL-GUI-005 | GUI driver: run action plugin | `gui_run_action_plugin` | project | excluded | Excluded by owner ruling (DECISIONS.md, 2026-12-16): drives KiCad's window UI / replaces the server process; KiCad 11's IPC API is the intended replacement |
| TOOL-GUI-006 | GUI driver: wait for window | `gui_wait_for` | project | excluded | Excluded by owner ruling (DECISIONS.md, 2026-12-16): drives KiCad's window UI / replaces the server process; KiCad 11's IPC API is the intended replacement |
| TOOL-GUI-007 | GUI driver: window screenshot | `gui_screenshot` | project | excluded | Excluded by owner ruling (DECISIONS.md, 2026-12-16): drives KiCad's window UI / replaces the server process; KiCad 11's IPC API is the intended replacement |
| TOOL-GUI-008 | GUI driver: zoom-to-fit board snapshot | `gui_board_snapshot` | project | excluded | Excluded by owner ruling (DECISIONS.md, 2026-12-16): drives KiCad's window UI / replaces the server process; KiCad 11's IPC API is the intended replacement |
| TOOL-GUI-009 | GUI driver: reload plugins and open one | `gui_reload_and_open_plugin` | project | excluded | Excluded by owner ruling (DECISIONS.md, 2026-12-16): drives KiCad's window UI / replaces the server process; KiCad 11's IPC API is the intended replacement |
| TOOL-GUI-010 | GUI driver: scripted DRC dialog run | `gui_run_drc` | project | excluded | Excluded by owner ruling (DECISIONS.md, 2026-12-16): drives KiCad's window UI / replaces the server process; KiCad 11's IPC API is the intended replacement |
| TOOL-META-001 | Server self-replacement (reload_server) | `reload_server` | meta | excluded | Excluded by owner ruling (DECISIONS.md, 2026-12-16): drives KiCad's window UI / replaces the server process; KiCad 11's IPC API is the intended replacement |

## Summary

| | Features |
|---|---|
| Inventory features | 591 |
| Covered by existing tools only | 162 |
| Covered with new tools or new parameters | 391 |
| Excluded | 38 |
| – of which interactive or GUI-presentation only | 18 |
| – of which KiCad 11 watchlist (unconfirmed; see spec/05-open-questions.md) | 15 |
| – of which not a capability or a retired route | 5 |
| Proposed tools excluded by owner ruling (extra rows) | 11 |

Planned features: 553 of 591 (93.6 %). Every automatable (`yes` or `partial`) feature maps to a tool except three whose route is not one OKM uses (F-API-IPC-010, KiCad's own status-bar display of plugin output; F-API-SWIG-001 and F-API-SWIG-003, the deprecated SWIG and in-GUI plugin routes, whose capabilities other tools cover). Every reimplementable GUI-only feature (calculators, image converter, Gerber viewer, graphics import, reports) maps to a tool. The remaining exclusions are interactive canvas or editor behaviour, presentation-only items, and unconfirmed KiCad 11 items.

New tools by domain (111 in total): schematic 23, pcb 21, libraries 15, project 11, routing 11, export-manufacturing 10, calculators 9, verification 7, config 2, placement 2.

Catalogue size: 302 core tools + 111 inventory-derived = 413 active tools.

Status values: `planned`, `in-progress`, `done`, `excluded` (GUI-only or out of scope; give a reason).

