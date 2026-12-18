# KiCad feature inventory (for MCP tool coverage)

Status: research snapshot, 2026-12-16. Written for open-kicad-mcp (Apache-2.0).

This is a list of KiCad's user-facing features. It exists so that every feature can be matched to an MCP tool, or to a recorded decision not to build one. Each feature has a stable ID, the KiCad versions that have it, how it can be automated without a person at the GUI, and a verdict.

## Sources

Everything here was taken from KiCad's own public material only:

- the docs.kicad.org 10.0 manuals (Introduction, Project Manager, Schematic Editor, PCB Editor, Gerber Viewer, Drawing Sheet Editor, Calculator Tools, CLI), read in full; the 9.0 manuals, read at table-of-contents level for version tagging; and the `master` (10.99 / KiCad 11 development) CLI and Introduction pages;
- the kicad.org release posts for 9.0.0 and 10.0.0, and the December 2026 fund-drive post, which lists the KiCad 11 feature set;
- dev-docs.kicad.org (the IPC API overview and its add-on developer page, the "PCB Python Bindings" page, and the board and schematic file format pages);
- the IPC API `.proto` files on the `9.0`, `10.0` and `master` branches of the KiCad repository. Only message and enum *names* were extracted, as interface facts. No code was copied.
- `--help` output, walked recursively through every subcommand, from the locally installed `kicad-cli` 10.0.6 and 9.0.6.

The KiCad GUI was not launched, and no running KiCad instance was contacted.

Gaps in the sources:

- **Image Converter**: neither 9.0 nor 10.0 has a manual for it (the docs index lists nine manuals, none of them for the image converter). Its rows come from the Project Manager manual, the Drawing Sheet Editor manual, and the converter's well-known options. They are marked *(no manual)*.
- **Calculator**: the manual documents nine panels. The app also has panels for fusing current, cable size, galvanic corrosion and wavelength that the manual does not cover. Those rows are marked *(not in manual)*.
- **File-format docs**: the dev-docs pages for the board and schematic formats lag behind the software. They do not document teardrops, padstacks, generators, embedded files, barcodes, points, tables, variants, groups or rule areas. Any "file edit" route for features newer than about KiCad 7 therefore depends on observing what KiCad actually writes. Treat it as needing round-trip tests.

## Legend

**Ver** (which versions have the feature):

- `9+`: present in 9.0 and 10.0. Presence in 11 is assumed but not confirmed.
- `10+`: new in 10.0. Presence in 11 is assumed.
- `9`: present in 9.0 but removed or non-functional in 10.0.
- `11?`: announced for KiCad 11 or visible only in `master` protos or nightly docs. **Unconfirmed**: 11 is unreleased (planned for early 2027) and its API is not yet declared stable.

**Route** (how a program can drive the feature):

- `F`: edit files directly (`.kicad_sch`, `.kicad_pcb`, `.kicad_sym`, `.kicad_mod`, `.kicad_pro` JSON, `.kicad_dru`, `*-lib-table`, `.kicad_jobset`, `.kicad_wks`, design-block folders). The editor must not hold the file open, or it must reload afterwards.
- `I`: the IPC API on 9.0 or 10.0. This requires a running GUI and covers **only the PCB editor** in both versions.
- `I11`: the IPC API on `master` only (unconfirmed for 11).
- `C`: `kicad-cli`. Command names are given where they exist.
- `S`: the legacy SWIG `pcbnew` Python module. It is deprecated since 9.0, still ships in 10.0, and dev-docs plans to remove it in 11.0. It covers the PCB only and can work headless on board files.
- `R`: can probably be triggered through the IPC `RunAction` command by tool-action name, PCB editor only. Behaviour is not guaranteed and is unverified. Treat it as a fallback.
- `X`: reimplement outside KiCad (for example, git, zip, ngspice, or published formulas).
- `G`: GUI only.

**Auto** (automation verdict for 10.0, with notes for other versions where they differ):

- `yes`: a supported non-GUI route covers the whole feature.
- `partial`: a route exists but misses part of the feature (for example, data can be written but KiCad's own algorithm can't be invoked), or it needs a running GUI with an incomplete API.
- `GUI-only`: no supported programmatic route.

---

## 1. Project management (Project Manager)

| ID | Feature | Ver | Route | Auto |
|---|---|---|---|---|
| F-PRJ-CORE-001 | Create a new project (blank template), with an option to skip creating a new directory | 9+ | F | yes |
| F-PRJ-CORE-002 | Create a project from a system or user template (files renamed to the project name) | 9+ | F (copy template dir) | yes |
| F-PRJ-CORE-003 | Save the current project as a user template (`meta/info.html`, `icon.png`) | 9+ | F | yes |
| F-PRJ-CORE-004 | Open, close and switch projects; open the demo project | 9+ | G (I11: OpenDocument/CloseDocument) | GUI-only (11?: partial) |
| F-PRJ-CORE-005 | Project file tree: browse files, open in a text editor, refresh | 9+ | F | yes |
| F-PRJ-CORE-006 | Launch the editors and tools (schematic, symbol, PCB, footprint, Gerber viewer, image converter, calculator, drawing sheet editor, PCM) | 9+ | G | GUI-only |
| F-PRJ-ARCH-001 | Archive the project to a zip of design, library, fab, model and doc files | 9+ | X (zip), F | yes |
| F-PRJ-ARCH-002 | Unarchive a project zip (reloads if extracted in place) | 9+ | X, F | yes |
| F-PRJ-IMP-001 | Import a non-KiCad project: Eagle, CADSTAR, EasyEDA Std/Pro (9); adds Altium, PADS and gEDA/Lepton project paths (10) | 9+ | G (boards: C `pcb import` in 10) | partial |
| F-PRJ-JOB-001 | Jobsets: create, open and save `.kicad_jobset` files | 9+ | F (JSON) | yes |
| F-PRJ-JOB-002 | Jobset job list: add, edit, reorder and describe jobs | 9+ | F | yes |
| F-PRJ-JOB-003 | Jobset destinations: Folder or Archive (zip), with per-destination job selection and output path | 9+ | F | yes |
| F-PRJ-JOB-004 | Run a jobset, or one destination, with stop-on-error | 9+ | C `jobset run [--output] [--stop-on-error]` | yes |
| F-PRJ-JOB-005 | PCB job types: 3D export, drill, DXF, GenCAD, Gerbers, IPC-2581, ODB++, PDF, position, SVG, DRC, render (9); adds PostScript, Board Statistics, 3D PDF/U3D/STPZ (10) | 9+ | F, C | yes |
| F-PRJ-JOB-006 | Schematic job types: DXF, netlist, PDF, PS, SVG, BOM, ERC; HPGL (9 only) | 9+ | F, C | yes |
| F-PRJ-JOB-007 | Special jobs: Copy Files and Execute Command (shell), each with optional failure handling | 9+ | F, C | yes |
| F-PRJ-JOB-008 | `${JOBSET_OUTPUT_WORK_PATH}` variable and a run log with per-job status | 10+ | C | yes |
| F-PRJ-VCS-001 | Git integration: add the project to version control, clone, commit (project or file), push, pull, switch branch, status icons | 9+ | X (git) | yes |
| F-PRJ-VCS-002 | Disable git integration per project; remote update interval; commit author settings | 10+ | F (settings), X | yes |
| F-PRJ-HIST-001 | Local History panel: snapshots in a hidden `.history` git repo, restore a commit, restore the project | 10+ | X (git on `.history`), G | partial |
| F-PRJ-BAK-001 | Automatic project backups (Zip in 9; Incremental or Zip in 10), with location and size limit | 9+ | F (settings) | yes |
| F-PRJ-PREF-001 | Common preferences: rendering, helper apps, icon theme/scale, session restore | 9+ | F (`kicad_common.json`) | yes |
| F-PRJ-PREF-002 | Mouse, touchpad and SpaceMouse preferences | 9+ | F | yes |
| F-PRJ-PREF-003 | Hotkey customisation, plus import of `.hotkeys` files | 9+ | F (`user.hotkeys`) | yes |
| F-PRJ-PREF-004 | "Enable KiCad API" toggle and Python interpreter path | 9+ | F (settings JSON) | yes |
| F-PRJ-PREF-005 | Packages and updates: update checks, auto-add libraries to tables, library prefix | 9+ | F | yes |
| F-PRJ-PREF-006 | Maintenance: 3D cache duration, clear history, reset dialogs and settings | 9+ | F | yes |
| F-PRJ-PREF-007 | Crash reporting opt-in (Windows; macOS in nightly) | 10+ | F | yes |
| F-PRJ-PATH-001 | Configure path variables (`KICAD10_*`, `KICAD_USER_TEMPLATE_DIR`, `SPICE_LIB_DIR`, read-only `KIPRJMOD`) | 9+ | F | yes |
| F-PRJ-PATH-002 | Automatic fallback from older versioned path variables (for example `KICAD9_*` to `KICAD10_*`) | 10+ | (built-in) | yes |
| F-PRJ-PATH-003 | Environment overrides: `KICAD_CONFIG_HOME`, `KICAD_DOCUMENTS_HOME`, `KICAD_STOCK_DATA_HOME` | 9+ | X (env) | yes |
| F-PRJ-PROJ-001 | Project text variables, shared by the schematic and the board | 9+ | F (`.kicad_pro`), I (Get/SetTextVariables, ExpandTextVariables), C `-D` | yes |
| F-PRJ-PROJ-002 | Import settings from another project or board (selectable categories) | 9+ | F (copy JSON sections) | yes |
| F-PRJ-PROJ-003 | Embedded files (fonts, datasheets, 3D models, drawing sheets) in the schematic and board | 9+ | F; I (board embedded files, 10) | yes |
| F-PRJ-MISC-001 | First-run library table setup: defaults, import previous, migrate, empty | 9+ | F | yes |
| F-PRJ-MISC-002 | Customisable toolbars in all editors | 10+ | F (settings) | yes |
| F-PRJ-MISC-003 | Dark mode on Windows; colour themes | 10+ | F | yes |
| F-PRJ-MISC-004 | Built-in diff and merge for schematics and boards (usable as a git mergetool) | 11? | unknown | unknown |
| F-PRJ-MISC-005 | Save to older KiCad file formats | 11? | unknown | unknown |

## 2. Schematic editing

### 2.1 Canvas, selection and navigation

| ID | Feature | Ver | Route | Auto |
|---|---|---|---|---|
| F-SCH-UI-001 | Zoom and pan; zoom to page, objects or selection | 9+ | G | GUI-only |
| F-SCH-UI-002 | Rectangle selection | 9+ | G | GUI-only |
| F-SCH-UI-003 | Lasso selection | 10+ | G | GUI-only |
| F-SCH-UI-004 | Selection filter by object type | 9+ | G | GUI-only |
| F-SCH-UI-005 | Grids: named grids, unequal X/Y, fast grids, per-object grid overrides | 9+ | F (settings) | partial |
| F-SCH-UI-006 | Align items to grid | 9+ | F (snap coordinates) | yes |
| F-SCH-UI-007 | Properties Manager panel and properties dialog, with math expressions in numeric fields | 9+ | F | yes |
| F-SCH-UI-008 | Hierarchy Navigator panel | 9+ | F (parse sheets); I11 GetSchematicHierarchy | yes |
| F-SCH-UI-009 | Undo and redo, including inside dialogs | 9+ (dialogs 10+) | G (use VCS or snapshots) | GUI-only |
| F-SCH-UI-010 | Show or hide hidden pins, hidden fields, ERC markers, directive labels, pin-alternate icons | 9+ | F (settings) | yes |
| F-SCH-UI-011 | Export the drawing to the clipboard | 9+ | G (C export svg/pdf instead) | partial |

### 2.2 Symbols

| ID | Feature | Ver | Route | Auto |
|---|---|---|---|---|
| F-SCH-SYM-001 | Place a symbol from the library (Choose Symbol dialog: wildcard, key:value and regex search) | 9+ | F (copy lib_symbol + instance); I11 PlaceSymbolFromLibrary | yes |
| F-SCH-SYM-002 | Place a power symbol | 9+ | F | yes |
| F-SCH-SYM-003 | Local power symbols (do not connect across sheets) | 10+ | F | yes |
| F-SCH-SYM-004 | Move, drag (keeping wires), rotate and mirror symbols | 9+ | F (move/drag with wire rubber-banding must be reimplemented) | partial |
| F-SCH-SYM-005 | Symbol properties: unit, body style, attributes (exclude from sim, BOM or board; DNP; exclude from position files in 10) | 9+ | F | yes |
| F-SCH-SYM-006 | Multi-unit symbols: place the next unit, cycle units | 9+ | F | yes |
| F-SCH-SYM-007 | Multiple alternate body styles (more than De Morgan) | 10+ | F | yes |
| F-SCH-SYM-008 | Alternate pin functions: choose per pin; shown as an indicator icon | 9+ | F | yes |
| F-SCH-SYM-009 | Update symbol(s) from library (which fields and attributes to keep) | 9+ | F (re-embed lib_symbol) | partial |
| F-SCH-SYM-010 | Change symbol(s) to a different library symbol | 9+ | F | partial |
| F-SCH-SYM-011 | Edit symbol library links in bulk; map orphans | 9+ | F | yes |
| F-SCH-SYM-012 | Compare a symbol with its library version (summary and visual diff) | 9+ | F (diff s-expr) | partial |
| F-SCH-SYM-013 | Rescue symbols / remap legacy library symbols (5.x and earlier projects) | 9+ | G (C `sch upgrade` covers the format only) | partial |
| F-SCH-SYM-014 | Show datasheet (open link or embedded file) | 9+ | F (read field) | yes |
| F-SCH-SYM-015 | Edit with Symbol Editor (schematic copy or library copy) | 9+ | F | yes |
| F-SCH-SYM-016 | Jumpered pins (pins internally connected inside the part) | 10+ | F | yes |
| F-SCH-SYM-017 | Repeat last item with pitch and label auto-increment | 9+ | F | yes |
| F-SCH-SYM-018 | Pin-to-pad mapping (symbol pin numbers can differ from footprint pad numbers) | 11? | I11 (PinMap types) | unknown |

### 2.3 Wires, junctions and connectivity

| ID | Feature | Ver | Route | Auto |
|---|---|---|---|---|
| F-SCH-WIRE-001 | Draw wires (free, 90° or 45° line modes; segment posture switch) | 9+ | F | yes |
| F-SCH-WIRE-002 | Wire properties (width, colour, style) | 9+ | F | yes |
| F-SCH-WIRE-003 | Junctions: automatic and manual, with size setting | 9+ | F (KiCad adds junctions only on GUI edits; the tool must compute them) | partial |
| F-SCH-WIRE-004 | Live junction updates while dragging; warning when a drag would short wires | 10+ | G | GUI-only |
| F-SCH-WIRE-005 | Wire hop-overs at unconnected crossings, with configurable size | 10+ | F (setting); C `--draw-hop-over` | yes |
| F-SCH-WIRE-006 | Slice and break wires | 9+ | F | yes |
| F-SCH-WIRE-007 | Select connection / expand to the whole net | 9+ | F (connectivity computed by the tool) | partial |
| F-SCH-WIRE-008 | No-connect flags | 9+ | F | yes |
| F-SCH-WIRE-009 | Pin helpers: add a wire, no-connect, or net/hierarchical/global label on selected pins | 10+ | F | yes |
| F-SCH-WIRE-010 | Net name assignment rules (label priority, power symbols, auto names) | 9+ | X (reimplement) or C `sch export netlist` | yes |
| F-SCH-WIRE-011 | Net chains (one signal across multiple parts; usable in net classes, DRC and tuning) | 11? | unknown | unknown |

### 2.4 Buses

| ID | Feature | Ver | Route | Auto |
|---|---|---|---|---|
| F-SCH-BUS-001 | Draw buses; vector buses (`D[0..7]`) and group buses (`{SDA SCL}`) | 9+ | F | yes |
| F-SCH-BUS-002 | Wire-to-bus and bus-to-bus entries | 9+ | F | yes |
| F-SCH-BUS-003 | Unfold a member from a bus (creates an entry, wire and label) | 9+ | F | yes |
| F-SCH-BUS-004 | Bus aliases (Schematic Setup) | 9+ | F (`.kicad_pro`) | yes |
| F-SCH-BUS-005 | Migrate legacy buses dialog | 9+ | G | GUI-only |

### 2.5 Labels

| ID | Feature | Ver | Route | Auto |
|---|---|---|---|---|
| F-SCH-LBL-001 | Local net labels | 9+ | F | yes |
| F-SCH-LBL-002 | Global labels with shapes (input, output, bidi, tri-state, passive) | 9+ | F | yes |
| F-SCH-LBL-003 | Hierarchical labels | 9+ | F | yes |
| F-SCH-LBL-004 | Directive (net-class) labels with Net Class / Component Class fields | 9+ | F | yes |
| F-SCH-LBL-005 | Inter-sheet references on global labels | 9+ | F (setting) | yes |
| F-SCH-LBL-006 | Label fields (user fields on labels) | 9+ | F | yes |
| F-SCH-LBL-007 | Multiple-label entry in the label dialog | 9+ | F | yes |
| F-SCH-LBL-008 | "Change To" label, text or textbox conversions | 9+ | F | yes |
| F-SCH-LBL-009 | Swap pin labels / swap unit labels | 10+ | F | yes |

### 2.6 Hierarchy and sheets

| ID | Feature | Ver | Route | Auto |
|---|---|---|---|---|
| F-SCH-HIER-001 | Add a hierarchical subsheet (name, file, page number) | 9+ | F | yes |
| F-SCH-HIER-002 | Reuse one sheet file several times (multichannel schematics) | 9+ | F (instance paths) | yes |
| F-SCH-HIER-003 | Multiple top-level sheets | 10+ | F (`.kicad_pro`/root) | yes |
| F-SCH-HIER-004 | Sheet pins; place pins from sheet labels | 9+ | F | yes |
| F-SCH-HIER-005 | Sync Sheet Pins dialog (add, delete, match sheet pins against hierarchical labels) | 9+ | F | yes |
| F-SCH-HIER-006 | Enter, leave and navigate sheets; edit page numbers | 9+ | F (page numbers) | yes |
| F-SCH-HIER-007 | Import an existing sheet file; draw a sheet from a file or a design block | 9+ | F | yes |
| F-SCH-HIER-008 | Rename a sheet from the hierarchy navigator | 9+ | F | yes |
| F-SCH-HIER-009 | Sheet-level attributes (DNP, exclude from BOM, board or sim) | 9+ | F | yes |
| F-SCH-HIER-010 | Save the current sheet as a copy | 9+ | F | yes |

### 2.7 Fields and the Symbol Fields Table

| ID | Feature | Ver | Route | Auto |
|---|---|---|---|---|
| F-SCH-FLD-001 | Edit Reference, Value, Footprint, Datasheet, Description and user fields | 9+ | F | yes |
| F-SCH-FLD-002 | Autoplace fields | 9+ | F (reimplement placement) | partial |
| F-SCH-FLD-003 | Symbol Fields Table: bulk edit, group, filter, copy/paste, export CSV | 9+ | F | yes |
| F-SCH-FLD-004 | Virtual fields (`${QUANTITY}`, `${ITEM_NUMBER}`, `${DNP}` and others) | 9+ | C `sch export bom --fields` | yes |
| F-SCH-FLD-005 | Field name templates (project and global) | 9+ | F | yes |
| F-SCH-FLD-006 | Text markup in fields (super/subscript, overbar) and text variables (`${REF:FIELD}`) | 9+ | F | yes |
| F-SCH-FLD-007 | Edit Text & Graphic Properties (bulk restyle) | 9+ | F | yes |
| F-SCH-FLD-008 | Increment and decrement text, pin numbers and labels with scroll or hotkeys | 9+ | F | yes |

### 2.8 Annotation

| ID | Feature | Ver | Route | Auto |
|---|---|---|---|---|
| F-SCH-ANN-001 | Annotate schematic: scope, order (X/Y), numbering (first free or sheet × 100/1000), reset | 9+ | F (algorithm must be reimplemented) | partial |
| F-SCH-ANN-002 | Automatic annotation on placement | 9+ | F | partial |
| F-SCH-ANN-003 | Clear annotation | 9+ | F | yes |
| F-SCH-ANN-004 | Increment annotations from a given reference | 10+ | F | yes |
| F-SCH-ANN-005 | Allow reference reuse; unit notation settings | 10+ | F | yes |
| F-SCH-ANN-006 | Back-annotation of references from the PCB (geographical reannotation round trip) | 9+ | see F-PCB-XANN-* | partial |

### 2.9 Net classes, component classes, rule areas

| ID | Feature | Ver | Route | Auto |
|---|---|---|---|---|
| F-SCH-NC-001 | Net class definitions (wire/bus style; DRC values) in Schematic Setup | 9+ | F (`.kicad_pro`); I Get/SetNetClasses (PCB side) | yes |
| F-SCH-NC-002 | Net class pattern assignments (wildcard, regex); "Assign Netclass…" | 9+ | F; I11 Get/SetNetClassAssignments | yes |
| F-SCH-NC-003 | Several net classes on one net, with priority ordering and an effective aggregate class | 9+ | F | yes |
| F-SCH-NC-004 | Net class colour highlighting on wires | 9+ | F (setting) | yes |
| F-SCH-NC-005 | Component Class field, and assignment by directive label plus rule area | 9+ | F | yes |
| F-SCH-NC-006 | Schematic rule areas (attach directives; sim/BOM/board/DNP attributes) | 9+ | F; I11 (SchematicRuleArea) | yes |

### 2.10 Graphics, text, tables, images

| ID | Feature | Ver | Route | Auto |
|---|---|---|---|---|
| F-SCH-GFX-001 | Text items with TTF or KiCad fonts, markup, and hyperlinks | 9+ | F | yes |
| F-SCH-GFX-002 | Text boxes (reflowing, border, fill) | 9+ | F | yes |
| F-SCH-GFX-003 | Tables: add or delete rows and columns, merge cells, export CSV | 9+ | F | yes |
| F-SCH-GFX-004 | Shapes: line, rectangle, circle, arc, bezier, polygon (stroke, fill) | 9+ (bezier 9) | F | yes |
| F-SCH-GFX-005 | Ellipses and elliptical arcs | 11? | I11 (GraphicEllipse types) | unknown |
| F-SCH-GFX-006 | Bitmap images: place, scale, greyscale, drag-and-drop (10), paste from clipboard | 9+ | F (embedded base64) | yes |
| F-SCH-GFX-007 | Import vector graphics (DXF, SVG) | 9+ | G | GUI-only |
| F-SCH-GFX-008 | Page settings and title block; embed a drawing sheet | 9+ | F | yes |
| F-SCH-GFX-009 | Custom ERC errors and warnings via `${ERC_ERROR …}` / `${ERC_WARNING …}` in text | 9+ | F | yes |

### 2.11 Groups, alignment, convenience

| ID | Feature | Ver | Route | Auto |
|---|---|---|---|---|
| F-SCH-GRP-001 | Groups (nested; enter and leave; library link to a design block) | 10+ | F; I11 (Group type) | yes |
| F-SCH-GRP-002 | Align left/centre/right/top/middle/bottom | 10+ | F | yes |
| F-SCH-GRP-003 | Swap positions of selected items (Alt+S) | 10+ | F | yes |
| F-SCH-GRP-004 | Unconstrained pin swap and gate (unit) swap | 10+ | F | yes |
| F-SCH-GRP-005 | Find and Replace (regex, hidden fields, pins, nets) | 9+ | F | yes |
| F-SCH-GRP-006 | Paste Special (keep or reset annotation) | 9+ | F | yes |
| F-SCH-GRP-007 | Copy as Text | 9+ | F | yes |

### 2.12 Schematic Setup

| ID | Feature | Ver | Route | Auto |
|---|---|---|---|---|
| F-SCH-SETUP-001 | Formatting: text sizes, label offsets, junction size, hop-over size, operating-point overlay | 9+ | F (`.kicad_pro`) | yes |
| F-SCH-SETUP-002 | BOM presets and BOM format presets | 9+ | F; C `--preset/--format-preset` | yes |
| F-SCH-SETUP-003 | ERC severities and pin conflict map | 9+ | F | yes |
| F-SCH-SETUP-004 | Embedded files panel (`kicad-embed://`; embed fonts) | 9+ | F | yes |
| F-SCH-SETUP-005 | Allow unconstrained pin swaps option | 10+ | F | yes |

### 2.13 ERC and inspection

| ID | Feature | Ver | Route | Auto |
|---|---|---|---|---|
| F-SCH-ERC-001 | Run ERC; save report as text or JSON | 9+ | C `sch erc --format json` | yes |
| F-SCH-ERC-002 | Severity filters, units, exit code on violations | 9+ | C `--severity-* --units --exit-code-violations` | yes |
| F-SCH-ERC-003 | Exclusions with comments; remove or edit exclusions | 9+ | F (`.kicad_pro` erc exclusions) | yes |
| F-SCH-ERC-004 | Change severity / ignore a test from a violation | 9+ | F | yes |
| F-SCH-ERC-005 | "Show all errors" (every error per net) | 9+ | F (setting) | yes |
| F-SCH-ERC-006 | Checks for label/global same-name, unconnected endpoints, and others | 9+ | C | yes |
| F-SCH-ERC-007 | ERC through the API as an async task with markers | 11? | I11 StartErcTask/GetErcTaskResult | unknown |
| F-SCH-INSP-001 | Search panel (filters, regex, hidden fields, metadata) | 9+ | F | yes |
| F-SCH-INSP-002 | Net highlighting | 9+ | G | GUI-only |
| F-SCH-INSP-003 | Net Navigator (all nets; items per net per sheet) | 9+ | C `sch export netlist`; I11 GetSchematicNetlist | yes |
| F-SCH-INSP-004 | Cross-probing to the PCB and 3D viewer (selection, nets) | 9+ | G (I11 internal cross-probe msgs) | GUI-only |
| F-SCH-INSP-005 | Symbol checker from the schematic | 9+ | see F-SYM-CHK-001 | partial |

### 2.14 Footprint assignment

| ID | Feature | Ver | Route | Auto |
|---|---|---|---|---|
| F-SCH-FPA-001 | Set the Footprint field in symbol properties / Footprint Chooser (filters, pin count, preview) | 9+ | F | yes |
| F-SCH-FPA-002 | Footprint Assignment Tool (three panes, four filters) | 9+ | F (reimplement filter logic) | partial |
| F-SCH-FPA-003 | Equivalence (`.equ`) files for automatic assignment | 9+ | F | yes |
| F-SCH-FPA-004 | Import or export footprint assignments (`.cmp`) | 9+ | G | partial (format is simple; X) |
| F-SCH-FPA-005 | Footprint filters on library symbols | 9+ | F | yes |

### 2.15 Forward and back annotation

| ID | Feature | Ver | Route | Auto |
|---|---|---|---|---|
| F-SCH-XANN-001 | Update PCB from Schematic (F8): re-link by refdes, group by symbol group, replace footprints, delete orphans, override locks, update or remove fields | 9+ (groups 10+) | G; I11 UpdateBoardFromSchematic; S (netlist read, partial); F (reimplement) | partial (11?: yes) |
| F-SCH-XANN-002 | Update Schematic from PCB: refdes, values, attributes, fields, footprints, net names, prefer unit/pin swaps | 9+ | G; I11 UpdateSchematicFromBoard; F (reimplement) | partial |
| F-SCH-XANN-003 | Transfer of variant data to the PCB | 10+ | G; F | partial |

### 2.16 Outputs: print, plot, BOM, netlist

| ID | Feature | Ver | Route | Auto |
|---|---|---|---|---|
| F-SCH-OUT-001 | Print (colour, theme, background, drawing sheet) | 9+ | G (C PDF instead) | partial |
| F-SCH-OUT-002 | Plot to PDF (property popups, hierarchical links, metadata, theme, B/W, page selection) | 9+ | C `sch export pdf` | yes |
| F-SCH-OUT-003 | Plot to SVG | 9+ | C `sch export svg` | yes |
| F-SCH-OUT-004 | Plot to DXF | 9+ | C `sch export dxf` | yes |
| F-SCH-OUT-005 | Plot to PostScript | 9+ | C `sch export ps` | yes |
| F-SCH-OUT-006 | Plot to HPGL | 9 | C `sch export hpgl` (stub in 10) | yes in 9; removed in 10 |
| F-SCH-OUT-007 | Export to PNG (with DPI and antialiasing options) | 11? | C `sch export png` (nightly docs) | unknown |
| F-SCH-OUT-008 | `--default-font`, `--drawing-sheet`, `--exclude-drawing-sheet`, `--no-background-color`, `--pages` | 9+ | C | yes |
| F-SCH-BOM-001 | BOM export (fields, labels, group-by, sort, filter, delimiters, DNP exclusion, presets) | 9+ | C `sch export bom` | yes |
| F-SCH-BOM-002 | Legacy XML BOM for Python/XSLT generator scripts | 9+ | C `sch export python-bom` + X | yes |
| F-SCH-BOM-003 | Custom BOM generator commands (`%I %O %B %P`) | 9+ | X | yes |
| F-SCH-NET-001 | Netlist export: kicadsexpr, kicadxml, cadstar, orcadpcb2, spice, spicemodel, pads, allegro | 9+ | C `sch export netlist --format` | yes |
| F-SCH-NET-002 | Custom netlist generators (Python/XSLT on intermediate XML) | 9+ | C kicadxml + X | yes |

### 2.17 Simulation (ngspice)

| ID | Feature | Ver | Route | Auto |
|---|---|---|---|---|
| F-SCH-SIM-001 | Assign simulation models: inferred R/L/C, built-in models, SPICE file (.model/.subckt), IBIS (.ibs), raw SPICE | 9+ | F (Sim.* fields) | yes |
| F-SCH-SIM-002 | Pin assignment between symbol and model | 9+ | F | yes |
| F-SCH-SIM-003 | SPICE directives in text items | 9+ | F | yes |
| F-SCH-SIM-004 | Exclude a symbol or sheet from simulation | 9+ | F | yes |
| F-SCH-SIM-005 | Analyses: OP, DC sweep, AC, TRAN, PZ, NOISE, SP (S-parameters), FFT, custom | 9+ | C `netlist --format spice` + X (ngspice) | partial |
| F-SCH-SIM-006 | Probe tool (voltages on wires, currents on pins) | 9+ | G | GUI-only |
| F-SCH-SIM-007 | Plots: cursors, measurements (min, max, RMS, p-p, integral, Fourier), user-defined signals | 9+ | X (post-process ngspice output) | partial |
| F-SCH-SIM-008 | OP annotation on the schematic (`${OP}` text variables, show OP voltages/currents) | 9+ | G | GUI-only |
| F-SCH-SIM-009 | Tuning tool (single and multi run, E-series) | 9+ | X | partial |
| F-SCH-SIM-010 | Workbooks (`.wbk`) save and open | 9+ | F | partial |
| F-SCH-SIM-011 | Export plot as PNG/CSV, to clipboard or into the schematic | 9+ | G (X equivalent) | partial |
| F-SCH-SIM-012 | Global options (save all voltages/currents/power, compatibility mode) | 9+ | F | partial |
| F-SCH-SIM-013 | Simulator UI layout rework and Smith chart view | 11? | G | GUI-only |

### 2.18 Design variants

| ID | Feature | Ver | Route | Auto |
|---|---|---|---|---|
| F-SCH-VAR-001 | Create, rename, copy, delete and describe variants | 10+ | F; I (variant commands; board side) | yes |
| F-SCH-VAR-002 | Per-variant DNP, exclude from BOM, position files or sim; field overrides | 10+ | F | yes |
| F-SCH-VAR-003 | Sheet-level variant flags | 10+ | F | yes |
| F-SCH-VAR-004 | Variant selector (current variant) | 10+ | I Set/GetCurrentVariant (PCB) | yes |
| F-SCH-VAR-005 | Variant-aware outputs and `${VARIANT}`/`${VARIANT_DESC}` variables | 10+ | C `--variant` (repeatable) | yes |

### 2.19 Design blocks (schematic)

| ID | Feature | Ver | Route | Auto |
|---|---|---|---|---|
| F-SCH-DB-001 | Design block libraries (`.kicad_blocks` / `.kicad_block`; global and project tables) | 9+ | F | yes |
| F-SCH-DB-002 | Save the current sheet or selection as a design block | 9+ | F | yes |
| F-SCH-DB-003 | Place a design block (inline, or as a sheet; repeated; keep annotation) | 9+ | F | yes |
| F-SCH-DB-004 | Linked design blocks: place linked, save to linked, update from selection or sheet | 10+ | F | partial |
| F-SCH-DB-005 | Design Blocks panel (filter, recent, pin library) | 9+ | G | GUI-only |

### 2.20 Import and advanced

| ID | Feature | Ver | Route | Auto |
|---|---|---|---|---|
| F-SCH-IMP-001 | Import a non-KiCad schematic: Altium, Eagle, LTspice, CADSTAR, EasyEDA Std/Pro (9); adds PADS Logic and gEDA/Lepton (10) | 9+ | G | GUI-only |
| F-SCH-IMP-002 | More importers: DipTrace, OrCAD Capture (+ .olb), P-CAD, Protel Autotrax, Sprint Layout, Easy-PC, DesignSpark, TARGET 3001!, binary PADS, newer Allegro | 11? | unknown | unknown |
| F-SCH-ADV-001 | Text variables (system, project, field and cross-references; VCS hashes) | 9+ (VCS 10+) | F | yes |
| F-SCH-ADV-002 | Text expressions `@{…}` (math, string, date, VCS functions) | 10+ | F | yes |
| F-SCH-ADV-003 | Legacy schematic opening (cache lib, rescue) | 9+ | C `sch upgrade` (10) | partial |
| F-SCH-ADV-004 | Upgrade the schematic file format | 10+ | C `sch upgrade [--force]` | yes |

## 3. Symbol editor and symbol libraries

| ID | Feature | Ver | Route | Auto |
|---|---|---|---|---|
| F-SYM-LIB-001 | New symbol library (global or project table) | 9+ | F | yes |
| F-SYM-LIB-002 | Unpacked symbol libraries (`.kicad_symdir`, one file per symbol) | 10+ | F | yes |
| F-SYM-LIB-003 | Save, Save As, Save Copy As (derived bases saved too) | 9+ | F | yes |
| F-SYM-LIB-004 | Read-only library warning; create an editable copy | 9+ | F | yes |
| F-SYM-LIB-005 | Upgrade or convert libraries (legacy `.lib`, Altium SchLib/IntLib, CADSTAR, Eagle `.lbr`, EasyEDA, EasyEDA Pro) | 9+ | C `sym upgrade` | yes |
| F-SYM-LIB-006 | Export symbol(s) to SVG (theme, hidden pins and fields) | 9+ | C `sym export svg` | yes |
| F-SYM-LIB-007 | Export view as PNG | 9+ | G | GUI-only |
| F-SYM-LIB-008 | Symbol Library Browser | 9+ | F | yes |
| F-SYM-LIB-009 | Tabbed symbol editor | 11? | G | GUI-only |
| F-SYM-NEW-001 | New symbol dialog (name, prefix, units, interchangeable, body styles, power, exclusions) | 9+ | F | yes |
| F-SYM-NEW-002 | Derive from an existing symbol; flatten inheritance | 9+ | F | yes |
| F-SYM-NEW-003 | Duplicate, rename, delete, copy and paste symbols | 9+ | F | yes |
| F-SYM-NEW-004 | Import a symbol from another library file | 9+ | F | yes |
| F-SYM-PROP-001 | Symbol properties: keywords, description, pin name/number display, offsets, exclusions | 9+ | F | yes |
| F-SYM-PROP-002 | Unit display names; interchangeable units | 9+ (names 10+) | F | yes |
| F-SYM-PROP-003 | Multiple named alternate body styles | 10+ | F | yes |
| F-SYM-PROP-004 | Footprint filters | 9+ | F | yes |
| F-SYM-PROP-005 | Jumper pin groups (duplicate-number or explicit) | 10+ | F | yes |
| F-SYM-PROP-006 | Embedded files (datasheets, SPICE models) | 9+ | F | yes |
| F-SYM-PROP-007 | Power symbol definition (global or local) | 9+ (local 10+) | F | yes |
| F-SYM-GFX-001 | Graphics: line/polygon, rectangle, circle, arc, bezier, text, textbox | 9+ | F | yes |
| F-SYM-GFX-002 | Common to all units/body styles; "private" items | 9+ | F | yes |
| F-SYM-GFX-003 | Move anchor | 9+ | F | yes |
| F-SYM-PIN-001 | Pins: number, name, electrical type (12 types), graphic style, length, orientation, alternates | 9+ | F | yes |
| F-SYM-PIN-002 | Pin Table: bulk edit, group, filter | 9+ | F | yes |
| F-SYM-PIN-003 | Pin Table CSV/TSV import and export | 10+ | F | yes |
| F-SYM-PIN-004 | Push pin length / name size / number size to other pins | 9+ | F | yes |
| F-SYM-PIN-005 | Stacked pins; bracket notation `[1-3]`; convert/explode stacked pins | 10+ | F | yes |
| F-SYM-PIN-006 | Synchronised pin edit mode across units | 9+ | F | yes |
| F-SYM-PIN-007 | Pin dragging | 9+ | F | yes |
| F-SYM-FLD-001 | Fields, and bulk-editing fields across a library or related symbols | 9+ | F | yes |
| F-SYM-CHK-001 | Symbol checker (off-grid pins, duplicates, bad shapes, prefixes, power symbol checks) | 9+ | X (reimplement) | partial |
| F-SYM-GEN-001 | Symbol generators/wizards through the API | 11? | I11 (WCT_SYMBOL wizards) | unknown |

## 4. PCB editing

### 4.1 Canvas, display and selection

| ID | Feature | Ver | Route | Auto |
|---|---|---|---|---|
| F-PCB-UI-001 | Layer visibility, active layer, non-active layer dim/hide, flip view | 9+ | I (Get/SetVisibleLayers, Get/SetActiveLayer, appearance settings) | yes |
| F-PCB-UI-002 | Appearance panel: object opacity, net colours, net colour mode, ratsnest display | 9+ | I (partial appearance), F | partial |
| F-PCB-UI-003 | Layer presets and viewports | 9+ | F (`.kicad_prl`) | partial |
| F-PCB-UI-004 | Selection: rectangle (9) and lasso (10); selection filter; expand selection | 9+ | I (Get/Add/Remove/ClearSelection, HitTest) | partial |
| F-PCB-UI-005 | Net highlighting | 9+ | R | partial |
| F-PCB-UI-006 | Cross-probing with the schematic and 3D viewer | 9+ | G | GUI-only |
| F-PCB-UI-007 | Grids and snapping (object snaps, magnetic points, grid overrides) | 9+ | F (settings) | partial |
| F-PCB-UI-008 | Focus/zoom to items | 9+ | I11 FocusOnItems; R | partial |
| F-PCB-UI-009 | Properties panel, and math with units in numeric fields | 9+ | I UpdateItems | yes |
| F-PCB-UI-010 | Point objects (snap/locate aids, not plotted) | 10+ | F; I (KOT_PCB_POINT) | yes |
| F-PCB-UI-011 | Scripting console | 9+ | G | GUI-only |
| F-PCB-UI-012 | Refresh the editor view | 9+ | I RefreshEditor | yes |

### 4.2 Board setup, layers, stackup

| ID | Feature | Ver | Route | Auto |
|---|---|---|---|---|
| F-PCB-LAYER-001 | Enable copper layer count (up to 32) and optional layers | 9+ | I Get/SetBoardEnabledLayers; F | yes |
| F-PCB-LAYER-002 | Rename layers; layer types (signal, power, mixed, jumper) | 9+ | F; I GetBoardLayerName / GetBoardLayerByName (10) | yes |
| F-PCB-LAYER-003 | User layers, including front/back paired user layers | 9+ | F | yes |
| F-PCB-LAYER-004 | Off-board front/back user layers | 10+ | F | yes |
| F-PCB-LAYER-005 | Swap layers tool | 9+ | F; R | yes |
| F-PCB-STACK-001 | Physical stackup: dielectric thickness, material, Er, loss tangent, colours | 9+ | I Get/UpdateBoardStackup; F | yes |
| F-PCB-STACK-002 | Board finish: copper finish, plated edge, edge connectors, castellated | 9+ | F | yes |
| F-PCB-STACK-003 | Stackup table and board characteristics table graphics | 9+ | R; F; I11 StackupTable | partial |
| F-PCB-STACK-004 | Frequency-dependent dielectric models | 11? | unknown | unknown |
| F-PCB-SETUP-001 | Solder mask and paste: expansion, minimum web, to-copper clearance, paste ratio | 9+ | F; I11 SolderMaskPasteDefaults | yes |
| F-PCB-SETUP-002 | Board-level via tenting (front/back) with per-via override | 9+ | F; I (via mask settings) | yes |
| F-PCB-SETUP-003 | Zone hatch offsets per layer | 10+ | F | yes |
| F-PCB-SETUP-004 | Text and graphics defaults per layer class; dimension defaults | 9+ | F; I GetGraphicsDefaults (read) | yes |
| F-PCB-SETUP-005 | Board-wide text variables | 9+ | F; I | yes |
| F-PCB-SETUP-006 | Import settings from another board | 9+ | F | yes |
| F-PCB-SETUP-007 | Board origin, grid origin, drill/place origin | 9+ | I Get/SetBoardOrigin; F | yes |
| F-PCB-SETUP-008 | Page settings and title block | 9+ | I Get/SetTitleBlockInfo (set 10+); F; I11 Get/SetPageSettings | yes |
| F-PCB-SETUP-009 | Embedded files on the board; collect and embed 3D models | 9+ | I Get/Add/SetEmbeddedFiles (10); F | yes |

### 4.3 Net classes, component classes, design rules, DRC

| ID | Feature | Ver | Route | Auto |
|---|---|---|---|---|
| F-PCB-NC-001 | Net classes: clearance, track width, via size/drill, µvia, diff pair width/gap, colour | 9+ | I Get/SetNetClasses; F | yes |
| F-PCB-NC-002 | Net class pattern assignments | 9+ | F; I11 | yes |
| F-PCB-NC-003 | Net class per net query | 9+ | I GetNetClassForNets | yes |
| F-PCB-NC-004 | Tuning profile assigned to a net class | 10+ | F | yes |
| F-PCB-NC-005 | Component classes with PCB-side auto-assignment rules (by ref, footprint, side, rotation, field, sheet, expression) | 9+ (PCB rules 10+) | F | yes |
| F-PCB-RULE-001 | Constraints: minimum clearance, track width, annular ring, via, µvia, hole, hole-to-hole, edge clearance, silk, text | 9+ | F; I11 Get/SetBoardDesignRules | yes |
| F-PCB-RULE-002 | Predefined track widths, via sizes, diff pair sizes | 9+ | F; I11 PredefinedSizes | yes |
| F-PCB-RULE-003 | Arc/circle approximation, fillets outside zones, thermal spoke minimum, stackup height in lengths | 9+ (stackup 10+) | F | yes |
| F-PCB-RULE-004 | DRC violation severities (error, warning, ignore) | 9+ | F; I11 DrcSeveritySetting | yes |
| F-PCB-RULE-005 | Custom rules language (`.kicad_dru`): conditions, layers, severity, constraints | 9+ | F; I11 Get/SetCustomDesignRules | yes |
| F-PCB-RULE-006 | Custom rule expression functions (intersectsArea, insideCourtyard, memberOfSheet, hasComponentClass, getField, fromTo …) | 9+ | F | yes |
| F-PCB-RULE-007 | Creepage constraint | 9+ | F | yes |
| F-PCB-RULE-008 | Time-domain (delay) constraints | 10+ | F | yes |
| F-PCB-RULE-009 | Custom rule syntax check | 9+ | C `pcb drc` (reports rule errors) | partial |
| F-PCB-RULE-010 | Graphical DRC Rule Editor (Electrical, Manufacturability, High-speed, Footprints, Custom; Show Matches) | 10+ | F (same `.kicad_dru`) | yes |
| F-PCB-RULE-011 | Clearance Resolution / Constraints Resolution inspectors | 9+ | G | GUI-only |
| F-PCB-DRC-001 | Run DRC: report or JSON; units; severities; all-track-errors; exit code | 9+ | C `pcb drc`; S | yes |
| F-PCB-DRC-002 | Schematic parity check | 9+ | C `--schematic-parity` | yes |
| F-PCB-DRC-003 | Refill zones before DRC and optionally save | 10+ | C `--refill-zones --save-board` | yes |
| F-PCB-DRC-004 | DRC exclusions with comments; exclude all of a rule | 9+ | F (`.kicad_pro`) | yes |
| F-PCB-DRC-005 | Suggested fix actions for DRC errors | 10+ | G | GUI-only |
| F-PCB-DRC-006 | Inject a custom DRC marker | 10+ | I InjectDrcError | yes |
| F-PCB-DRC-007 | User DRC errors via `${DRC_ERROR}` / `${DRC_WARNING}` text | 9+ | F | yes |
| F-PCB-DRC-008 | DRC/zone fill as async API tasks | 11? | I11 StartDrcTask, StartRefillZonesTask | unknown |
| F-PCB-DRC-009 | New checks: track endpoint off via centre; tuning-profile geometry; footprint type mismatch | 10+ | C | yes |

### 4.4 Footprints on the board

| ID | Feature | Ver | Route | Auto |
|---|---|---|---|---|
| F-PCB-FP-001 | Add a footprint from the library | 9+ | F; I CreateItems (footprint must be supplied); I11 PlaceFootprintFromLibrary | partial (11?: yes) |
| F-PCB-FP-002 | Move, rotate, flip/change side | 9+ | I UpdateItems, FlipItems (10) | yes |
| F-PCB-FP-003 | Interactive move (hand the user the items to place) | 9+ | I InteractiveMoveItems | yes |
| F-PCB-FP-004 | Move exactly, position relative to, interactive offset tool | 9+ | I (compute and set position) | yes |
| F-PCB-FP-005 | Swap footprint positions | 9+ | I | yes |
| F-PCB-FP-006 | Pack and move; select unconnected / grab nearest unconnected | 9+ | R | partial |
| F-PCB-FP-007 | Footprint fields (visibility, layer, position) | 9+ | I; F | yes |
| F-PCB-FP-008 | Footprint attributes (type THT/SMD/unspecified; not in pos/BOM; DNP; exclude from board) | 9+ | I; F | yes |
| F-PCB-FP-009 | Per-footprint clearance, mask and paste overrides; zone connection override | 9+ | I (FootprintDesignRuleOverrides); F | yes |
| F-PCB-FP-010 | Update footprints from library; change footprints | 9+ | G; R; F (reimplement) | partial |
| F-PCB-FP-011 | Compare footprint with library | 9+ | F | partial |
| F-PCB-FP-012 | Edit a board footprint in the footprint editor | 9+ | F | yes |
| F-PCB-FP-013 | Lock/unlock; override locks | 9+ | I (LockedState); F | yes |
| F-PCB-FP-014 | Variant-specific footprint state | 10+ | I (FootprintVariant); F | yes |
| F-PCB-FP-015 | Footprint jumper settings (suppress ratsnest across jumpers) | 10+ | I (JumperSettings); F | yes |
| F-PCB-FP-016 | Export footprints from the board to a library | 9+ | S; F | yes |

### 4.5 Pads and padstacks

| ID | Feature | Ver | Route | Auto |
|---|---|---|---|---|
| F-PCB-PAD-001 | Pad types: SMD, PTH, NPTH, edge connector, aperture | 9+ | I; F | yes |
| F-PCB-PAD-002 | Pad shapes: circle, oval, rect, rounded rect, chamfered, trapezoid, custom | 9+ | I; F | yes |
| F-PCB-PAD-003 | Padstacks: Normal / Front-Inner-Back / Custom per layer | 9+ | I (PadStack); F | yes |
| F-PCB-PAD-004 | Hole shape, offset, plating | 9+ | I; F | yes |
| F-PCB-PAD-005 | Fabrication property (BGA, fiducial, test point, heatsink, castellated, press-fit, mechanical) | 9+ | I (PadFabricationProperty, 10); F | yes |
| F-PCB-PAD-006 | Pad-to-die length and delay | 9+ (delay 10+) | I; F | yes |
| F-PCB-PAD-007 | Zone connection and thermal relief per pad | 9+ | I; F | yes |
| F-PCB-PAD-008 | Pad as polygon / padstack presence per layer | 9+ | I GetPadShapeAsPolygon, CheckPadstackPresenceOnLayers | yes |
| F-PCB-PAD-009 | Swap pad nets / swap gate nets (pin and gate swap) | 10+ | I (update nets); R | partial |
| F-PCB-PAD-010 | Remove unused pads / via layers (keep outer layers) | 9+ | I (UnconnectedLayerRemoval); R | yes |

### 4.6 Tracks, vias and routing

| ID | Feature | Ver | Route | Auto |
|---|---|---|---|---|
| F-PCB-TRK-001 | Create a straight track segment | 9+ | I CreateItems (Track); F; S | yes |
| F-PCB-TRK-002 | Arc tracks | 9+ | I (Arc); F | yes |
| F-PCB-TRK-003 | Track properties: width, layer, net, lock | 9+ | I; F | yes |
| F-PCB-TRK-004 | Track solder mask opening with expansion | 9+ | F | yes |
| F-PCB-TRK-005 | Drag tracks (45° and free angle) with shove | 9+ | G | GUI-only |
| F-PCB-TRK-006 | Fillet tracks; track corner modes (45, 90, rounded) | 9+ | R; G | partial |
| F-PCB-TRK-007 | Break track; select or delete a full track | 9+ | I (compute); F | yes |
| F-PCB-TRK-008 | Edit Track & Via Properties (bulk with filters) | 9+ | I (UpdateItems in a commit) | yes |
| F-PCB-TRK-009 | Cleanup Tracks & Vias (shorts, redundant vias, dangling, colinear merge) | 9+ | R; X | partial |
| F-PCB-TRK-010 | Unroute selected; delete all tracks on a net | 9+ | I GetItemsByNet + DeleteItems | yes |
| F-PCB-TRK-011 | Query connected items | 10+ | I GetConnectedItems | yes |
| F-PCB-TRK-012 | Nets: list, items by net or net class; add/rename/delete nets | 9+ | I GetNets, GetItemsByNet, GetItemsByNetClass; F | yes |
| F-PCB-VIA-001 | Through, blind/buried and micro vias | 9+ | I (Via, ViaType); F | yes |
| F-PCB-VIA-002 | Per-layer via annular rings (padstack) and annular ring modes | 9+ | I; F | yes |
| F-PCB-VIA-003 | Free vias (stitching) with net from track, pad or zone | 9+ | I; F | yes |
| F-PCB-VIA-004 | Via protection IPC-4761 types (tenting, covering, plugging, filling, capping) | 10+ | I (ViaCovering/Plugging/Filling/Capping modes); F | yes |
| F-PCB-VIA-005 | Backdrill (top, bottom, both; must-cut layer; size) | 10+ | I (post-machining props); F | yes |
| F-PCB-VIA-006 | Counterbore and countersink on pads and vias (front/back) | 10+ | I (ViaDrillPostMachiningMode); F | yes |
| F-PCB-VIA-007 | Microvia stacks for HDI/BGA fanout | 11? | I11 (ViaStack) | unknown |
| F-PCB-VIA-008 | Via stitching and guard vias in zones | 11? | I11 (ViaStitchArea, VSM_STITCH/GUARD) | unknown |
| F-PCB-RTR-001 | Interactive router: highlight-collisions, shove, and walk-around modes | 9+ | G (mode setting via F) | GUI-only |
| F-PCB-RTR-002 | Router options: free angle, allow DRC violations, shove vias, jump obstacles, remove redundant, optimise pad connections, smooth dragged segments | 9+ | F (settings) | GUI-only (behaviour) |
| F-PCB-RTR-003 | Multiple-track dragging in push-and-shove | 9+ | G | GUI-only |
| F-PCB-RTR-004 | Route selected / from other end; attempt finish (single-net autoroute) | 9+ | R; G | partial |
| F-PCB-RTR-005 | Track width auto / netclass / predefined; switch width while routing | 9+ | G | GUI-only |
| F-PCB-RTR-006 | Layer pair presets; cycle presets (Shift+V) | 9+ | F | partial |
| F-PCB-RTR-007 | Place via while routing (through, blind, micro; select layer) | 9+ | G | GUI-only |
| F-PCB-RTR-008 | External autorouting via Specctra DSN export / SES import | 9+ | S (ExportSpecctraDSN/ImportSpecctraSES); I11 ImportSpecctraSession + DSN job | partial (11?: yes) |
| F-PCB-DP-001 | Route differential pairs (`_P/_N`, `+/-` naming) with automatic fan-out | 9+ | G (create tracks directly: I) | partial |
| F-PCB-DP-002 | Differential pair dimensions (width, gap, via gap) | 9+ | F; I (netclass) | yes |
| F-PCB-DP-003 | Diff pair skew and acute-angle DRC checks | 9+ | C | yes |
| F-PCB-TUNE-001 | Single-track length tuner (meanders) | 9+ | G; F/I (generator objects, partial) | partial |
| F-PCB-TUNE-002 | Diff pair length tuner and skew tuner | 9+ | G | partial |
| F-PCB-TUNE-003 | Tuning pattern properties: target length/delay/skew, spacing, amplitude, corner style, single-sided, override rules | 9+ (delay 10+) | F; I11 TuningPattern | partial |
| F-PCB-TUNE-004 | Update all tuning patterns; generators manager; rebuild generators | 9+ | R | partial |
| F-PCB-TUNE-005 | Tuning profiles (per-layer geometry and propagation delay; impedance calc; via delays) | 10+ | F | yes |
| F-PCB-TUNE-006 | Time-domain tuning (match propagation delay) | 10+ | F; G | partial |
| F-PCB-TUNE-007 | Net Inspector time-domain details | 10+ | G | GUI-only |
| F-PCB-TUNE-008 | From-To path rules for lengths | 9+ | F | yes |

### 4.7 Zones and teardrops

| ID | Feature | Ver | Route | Auto |
|---|---|---|---|---|
| F-PCB-ZONE-001 | Create a copper zone (layers, net, name, outline) | 9+ | I CreateItems (Zone); F; S | yes |
| F-PCB-ZONE-002 | Fill all zones / unfill | 9+ | I RefillZones; C (`--check-zones`, `drc --refill-zones`); S | yes |
| F-PCB-ZONE-003 | Zone clearance, minimum width, priority | 9+ | I; F | yes |
| F-PCB-ZONE-004 | Pad connection: solid, thermal, THT-only thermal, none; relief gap and spoke width | 9+ | I; F | yes |
| F-PCB-ZONE-005 | Island removal (always, never, below area) | 9+ | I; F | yes |
| F-PCB-ZONE-006 | Hatched fill (orientation, width, gap, smoothing, per-layer offsets) | 9+ | I (HatchFillSettings); F | yes |
| F-PCB-ZONE-007 | Corner smoothing (chamfer, fillet) | 9+ | I (ZoneCornerSmoothingMode, 10); F | yes |
| F-PCB-ZONE-008 | Zone Manager (priority ordering, preview, refill) | 9+ | I (priorities); G | partial |
| F-PCB-ZONE-009 | Merge zones, add cutout, duplicate onto layer, add similar zone, create zone from selection | 9+ | I/F (geometry ops reimplemented); R | partial |
| F-PCB-ZONE-010 | Per-layer zone property overrides | 10+ | I (ZoneLayerOverride); F | yes |
| F-PCB-ZONE-011 | Read filled polygons | 9+ | I (ZoneFilledPolygons) | yes |
| F-PCB-ZONE-012 | Draft fill selected | 9+ | R | partial |
| F-PCB-ZONE-013 | Copper thieving zones (dots, squares, crosshatch) | 11? | I11 (ThievingFillSettings) | unknown |
| F-PCB-ZONE-014 | Guard zones | 11? | I11 | unknown |
| F-PCB-TEAR-001 | Teardrop default parameters (round, rect, track-to-track) | 9+ | F; I11 TeardropDefaults | yes |
| F-PCB-TEAR-002 | Per-pad / per-via teardrop settings | 9+ | I (PadTeardropSettings, 10); F | yes |
| F-PCB-TEAR-003 | Edit Teardrops: bulk add/remove with scope and filters | 9+ | R; G | partial |
| F-PCB-TEAR-004 | Teardrop generation geometry (created at fill time) | 9+ | I RefillZones; C | yes |

### 4.8 Rule areas (keepouts), board outline

| ID | Feature | Ver | Route | Auto |
|---|---|---|---|---|
| F-PCB-KEEP-001 | Rule area / keepout: tracks, vias, pads, zones, footprints | 9+ | I (RuleAreaSettings); F | yes |
| F-PCB-KEEP-002 | Rule area as a custom-rule scope (by name) | 9+ | F | yes |
| F-PCB-KEEP-003 | Placement rule areas (sheet, component class, group source) | 9+ | I (PlacementRuleSourceType); F | yes |
| F-PCB-KEEP-004 | Footprint-level keepouts | 9+ | F | yes |
| F-PCB-EDGE-001 | Board outline on Edge.Cuts; malformed outline check | 9+ | I; F | yes |
| F-PCB-EDGE-002 | Heal shapes (close small gaps) | 9+ | R; X | partial |
| F-PCB-EDGE-003 | Board bounding box query | 9+ | I GetBoundingBox; I11 GetBoardBoundingBox | yes |

### 4.9 Graphics, text, dimensions, tables, barcodes, images

| ID | Feature | Ver | Route | Auto |
|---|---|---|---|---|
| F-PCB-GFX-001 | Lines, arcs, rectangles, circles, polygons, beziers | 9+ (bezier 9) | I (BoardGraphicShape); F | yes |
| F-PCB-GFX-002 | Native rounded rectangles | 10+ | I; F | yes |
| F-PCB-GFX-003 | Hatched fills on graphic shapes | 10+ | F | yes |
| F-PCB-GFX-004 | Shape solder mask opening | 9+ | F | yes |
| F-PCB-GFX-005 | Shape modification: fillet, chamfer, dogbone, extend lines, merge, subtract, intersect polygons, simplify, heal | 9+ (dogbone, simplify 9) | X (geometry) + I/F; R | partial |
| F-PCB-GFX-006 | Create from selection: polygon, zone, rule area, lines, outsets, tracks, arc | 9+ | X + I/F; R | partial |
| F-PCB-GFX-007 | Precise point editing for polygons (edit corners table) | 10+ | I; F | yes |
| F-PCB-GFX-008 | Import graphics (DXF, SVG) | 9+ | G | GUI-only |
| F-PCB-GFX-009 | Cleanup graphics | 9+ | R | partial |
| F-PCB-GFX-010 | Ellipses and elliptical arcs; line endings (arrows) | 11? | I11 | unknown |
| F-PCB-GFX-011 | Geometric constraints (coincident, parallel, tangent, equal length, fixed …) | 11? | I11 (Constraint) | unknown |
| F-PCB-GFX-012 | Grid items (cartesian/polar layout grid objects) | 11? | I11 (GridItem) | unknown |
| F-PCB-TXT-001 | Text (KiCad/TTF fonts, knockout, bold/italic, mirrored) | 9+ | I (BoardText); F | yes |
| F-PCB-TXT-002 | Text boxes | 9+ | I (BoardTextBox); F | yes |
| F-PCB-TXT-003 | Text metrics and text-as-shapes | 9+ | I GetTextExtents, GetTextAsShapes | yes |
| F-PCB-TXT-004 | Tables (borders, header, merge, CSV export) | 9+ | I (Table, 10); F | yes |
| F-PCB-TXT-005 | Barcodes: Code 39, Code 128, Data Matrix, QR, Micro QR | 10+ | I (Barcode); F | yes |
| F-PCB-DIM-001 | Dimensions: aligned, orthogonal, centre, radial, leader | 9+ | I (Dimension); F | yes |
| F-PCB-DIM-002 | Dimension format: units, precision, arrows inward/outward, text position, frame | 9+ | I; F | yes |
| F-PCB-IMG-001 | Reference images (position, layer, scale, opacity, reference point) | 9+ | I (ReferenceImage); F | yes |
| F-PCB-IMG-002 | Paste clipboard image as reference image | 9+ | G | GUI-only |

### 4.10 Groups, locking, alignment, arrays, placement

| ID | Feature | Ver | Route | Auto |
|---|---|---|---|---|
| F-PCB-GRP-001 | Groups: create, ungroup, add/remove items, name, lock, library link | 9+ | I (Group); F | yes |
| F-PCB-GRP-002 | Lock / unlock items | 9+ | I; F | yes |
| F-PCB-GRP-003 | Align (6 modes) and distribute (centres or even gaps) | 9+ | I (compute); R | yes |
| F-PCB-GRP-004 | Create array: grid (count, spacing, stagger), circular (count, angle), with refdes options | 9+ | I (compute positions); F | yes |
| F-PCB-GRP-005 | Duplicate and increment | 9+ | I; F | yes |
| F-PCB-GRP-006 | Copy with reference; Paste Special | 9+ | I SaveSelectionToString / ParseAndCreateItemsFromString | yes |
| F-PCB-PLACE-001 | Autoplace selected footprints / off-board footprints | 9+ | R | partial |
| F-PCB-PLACE-002 | Global deletions (by item type) | 9+ | I (GetItems + DeleteItems) | yes |

### 4.11 Annotation, swap, multichannel, design blocks, variants

| ID | Feature | Ver | Route | Auto |
|---|---|---|---|---|
| F-PCB-XANN-001 | Update PCB from Schematic (see F-SCH-XANN-001) | 9+ | G; I11 UpdateBoardFromSchematic | partial |
| F-PCB-XANN-002 | Import netlist (legacy) | 9+ | S (partial); I11 ImportNetlist | partial |
| F-PCB-XANN-003 | Geographical reannotation (direction, scope, prefixes, start numbers) | 9+ | I/F (reimplement); R | partial |
| F-PCB-XANN-004 | Pin and gate swap back-annotated to the schematic | 10+ | G | partial |
| F-PCB-MC-001 | Generate placement rule areas from sheets/classes/groups | 9+ | R; F | partial |
| F-PCB-MC-002 | Repeat layout (copy placement, routing, other items to channels; topology matching) | 9+ | R; G | partial |
| F-PCB-DB-001 | PCB design blocks: save board or selection as a block; update | 10+ | F | partial |
| F-PCB-DB-002 | Place a design block / linked block; apply design block layout | 10+ | G; F | partial |
| F-PCB-VAR-001 | Variant selector and variant-aware display (DNP X marks) | 10+ | I Set/GetCurrentVariant | yes |
| F-PCB-VAR-002 | Variant-aware plot, position and 3D export | 10+ | C `--variant` | yes |

### 4.12 Inspection

| ID | Feature | Ver | Route | Auto |
|---|---|---|---|---|
| F-PCB-INSP-001 | Board statistics (counts, areas, minimum track/clearance/drill, drill table) | 9+ | C `pcb export stats` (10); S | yes (10) / partial (9) |
| F-PCB-INSP-002 | Measurement tool | 9+ | X (geometry) | yes |
| F-PCB-INSP-003 | Find tool and search panel | 9+ | I GetItems; F | yes |
| F-PCB-INSP-004 | Net Inspector (pad/via counts, lengths per layer, die length; CSV) | 9+ | I (compute) | partial |
| F-PCB-INSP-005 | Footprint report / footprint associations | 9+ | F | yes |
| F-PCB-INSP-006 | Hit test at a point | 9+ | I HitTest | yes |
| F-PCB-INSP-007 | Footprint checker on the board | 9+ | X | partial |
| F-PCB-INSP-008 | Repair board / rescue | 9+ | R | partial |

### 4.13 3D viewer and 3D models

| ID | Feature | Ver | Route | Auto |
|---|---|---|---|---|
| F-PCB-3D-001 | 3D viewer: orbit/pan/zoom, standard views, navigator | 9+ | G | GUI-only |
| F-PCB-3D-002 | Ray-traced render to PNG/JPEG (side, zoom, pan, rotate, pivot, lights, quality, preset, floor, perspective) | 9+ | C `pcb render` | yes |
| F-PCB-3D-003 | Appearance presets, stackup colours, model visibility filters (DNP, THT, SMD, not-in-pos) | 9+ | C `--preset --use-board-stackup-colors` | yes |
| F-PCB-3D-004 | Export 3D viewer image / copy to clipboard | 9+ | C `pcb render` | yes |
| F-PCB-3D-005 | Footprint 3D models: STEP/WRL/IGES path, offset, scale, rotation, opacity | 9+ | I (Footprint3DModel); F | yes |
| F-PCB-3D-006 | Official 3D library shipped as STEP only | 10+ | n/a | n/a |
| F-PCB-3D-007 | 3D body extrusion from footprint outlines; placeholder boxes | 11? | I11 (Body3D/ExtrudedBody) | unknown |

### 4.14 Import

| ID | Feature | Ver | Route | Auto |
|---|---|---|---|---|
| F-PCB-IMP-001 | Import a non-KiCad board: Altium, CADSTAR, Eagle, EasyEDA Std/Pro, Fabmaster, P-CAD, SolidWorks PCB | 9+ | C `pcb import --format` (10); S/G (9) | yes (10) / partial (9) |
| F-PCB-IMP-002 | Import Allegro, PADS, gEDA/Lepton boards | 10+ | C (pads); G (allegro, geda) | partial |
| F-PCB-IMP-003 | Import report (none/json/text) | 10+ | C `--report-format --report-file` | yes |
| F-PCB-IMP-004 | Layer mapping dialog | 9+ | G (auto in CLI) | partial |
| F-PCB-IMP-005 | Append a board | 9+ | S; G | partial |
| F-PCB-IMP-006 | Upgrade the board file format | 10+ | C `pcb upgrade [--force]` | yes |
| F-PCB-IMP-007 | More importers (see F-SCH-IMP-002) | 11? | unknown | unknown |

## 5. Footprint editor and wizards

| ID | Feature | Ver | Route | Auto |
|---|---|---|---|---|
| F-FPE-LIB-001 | New footprint library (`.pretty`); new footprint | 9+ | F | yes |
| F-FPE-LIB-002 | Save, Save As, export or import a single footprint; rename, duplicate, delete | 9+ | F | yes |
| F-FPE-LIB-003 | Load footprint from board; insert footprint into board | 9+ | F | yes |
| F-FPE-LIB-004 | Footprint Library Browser | 9+ | F | yes |
| F-FPE-LIB-005 | Upgrade/convert footprint libraries (legacy, Altium, CADSTAR, Eagle, EasyEDA, gEDA) | 9+ | C `fp upgrade` | yes |
| F-FPE-LIB-006 | Export footprint(s) to SVG (layers, theme, DNP options) | 9+ | C `fp export svg` | yes |
| F-FPE-LIB-007 | Tabbed footprint editor | 11? | G | GUI-only |
| F-FPE-PROP-001 | Footprint properties: name, description, keywords, type, attributes | 9+ | F | yes |
| F-FPE-PROP-002 | Footprint fields (default and custom) | 9+ | F | yes |
| F-FPE-PROP-003 | Footprint layers: custom stackup, user layers, private layers | 9+ | F | yes |
| F-FPE-PROP-004 | Inner-layer graphics, keepouts and other objects in footprints | 10+ | F | yes |
| F-FPE-PROP-005 | Clearance, mask and paste overrides | 9+ | F | yes |
| F-FPE-PROP-006 | Net ties (net tie pad groups) | 9+ | F | yes |
| F-FPE-PROP-007 | Jumper pads (duplicate-number or explicit groups) | 10+ | F | yes |
| F-FPE-PROP-008 | 3D models with offset/scale/rotation/opacity; embedded models | 9+ | F | yes |
| F-FPE-PROP-009 | Footprint reference images (editor only) | 9+ | F | yes |
| F-FPE-PAD-001 | Add pad; default pad properties; push/copy/paste pad properties | 9+ | F | yes |
| F-FPE-PAD-002 | Pad table | 9+ | F | yes |
| F-FPE-PAD-003 | Renumber pads; pad arrays with numbering schemes | 9+ | F | yes |
| F-FPE-PAD-004 | Custom pad shapes (pad edit mode; edit pad as graphics) | 9+ | F | yes |
| F-FPE-PAD-005 | Pad post-machining and backdrill tab | 10+ | F | yes |
| F-FPE-GFX-001 | Graphics, text, textboxes, tables, dimensions, barcodes in footprints | 9+ (barcodes 10+) | F | yes |
| F-FPE-GFX-002 | Cleanup graphics (merge to rectangles, delete redundant, merge into pads) | 9+ | X | partial |
| F-FPE-ANCH-001 | Place footprint anchor | 9+ | F | yes |
| F-FPE-CHK-001 | Footprint checker (courtyard, pads, holes, mask/paste, net tie checks) | 9+ | X | partial |
| F-FPE-WIZ-001 | Footprint wizards (BGA, QFN, QFP, SOIC, DIP, FPC, QR code and others) | 9+ | S (Python wizard plugins, run in GUI) | partial |
| F-FPE-WIZ-002 | Wizards through the IPC API (symbol and footprint content) | 11? | I11 (wizards.proto) | unknown |
| F-FPE-WIZ-003 | Integrated generators producing footprints and 3D models from the same data | 10+ | X (library tooling) | partial |
| F-FPE-REP-001 | Repair footprint | 9+ | G | GUI-only |

## 6. Libraries

| ID | Feature | Ver | Route | Auto |
|---|---|---|---|---|
| F-LIB-TBL-001 | Global and project symbol library tables | 9+ | F (`sym-lib-table`); I11 library table commands | yes |
| F-LIB-TBL-002 | Global and project footprint library tables | 9+ | F (`fp-lib-table`); I11 | yes |
| F-LIB-TBL-003 | Design block library tables | 9+ | F (`design-block-lib-table`) | yes |
| F-LIB-TBL-004 | Nested library tables (table library type) | 10+ | F | yes |
| F-LIB-TBL-005 | Enable/show/reorder entries; reset to defaults | 9+ | F | yes |
| F-LIB-TBL-006 | Migrate non-KiCad libraries to native | 9+ | C `sym upgrade`, `fp upgrade` | yes |
| F-LIB-TBL-007 | Library search, item listing, status, reload | 9+ | F (parse); I11 SearchLibraries, GetLibraryItems, ReloadLibrary | yes |
| F-LIB-FMT-001 | Symbol library formats: KiCad, legacy, Altium, CADSTAR, Eagle, EasyEDA Std/Pro, database, HTTP | 9+ | F | yes |
| F-LIB-FMT-002 | Footprint library formats: `.pretty`, legacy `.mod`, Altium, CADSTAR, Eagle, EasyEDA, gEDA | 9+ | F | yes |
| F-LIB-DB-001 | Database libraries (`.kicad_dbl`, ODBC; field/property mapping) | 9+ | F + X (SQL) | yes |
| F-LIB-DB-002 | Direct SQLite / MS Access database libraries | 11? | unknown | unknown |
| F-LIB-HTTP-001 | HTTP libraries (`.kicad_httplib`, REST, token, caching) | 9+ | F + X | yes |
| F-LIB-PCM-001 | PCM: browse repositories (plugins, fab plugins, libraries, colour themes) | 9+ | X (repository JSON) | partial |
| F-LIB-PCM-002 | PCM: install, update, pin, uninstall; pending queue | 9+ | X (download + extract + tables) | partial |
| F-LIB-PCM-003 | PCM: install from file; download package to file | 9+ | X | partial |
| F-LIB-PCM-004 | PCM: manage repositories (add URL, reorder, default) | 9+ | F | yes |
| F-LIB-PCM-005 | Auto-add installed libraries to tables with a prefix | 9+ | F | yes |

## 7. Fabrication and other outputs (PCB)

| ID | Feature | Ver | Route | Auto |
|---|---|---|---|---|
| F-FAB-GBR-001 | Gerbers, multi-layer, with layer list and common layers | 9+ | C `pcb export gerbers` | yes |
| F-FAB-GBR-002 | Single-file Gerber plot | 9 | C `pcb export gerber` (removed in 10) | 9 only |
| F-FAB-GBR-003 | Gerber options: X2, netlist attributes, aperture macros, Protel extensions, precision, drill origin, subtract mask from silk | 9+ | C | yes |
| F-FAB-GBR-004 | Use the board's stored plot settings | 9+ | C `--board-plot-params`; I11 Get/SetBoardPlotSettings | yes |
| F-FAB-GBR-005 | Gerber job file | 9+ | C (with gerbers) | yes |
| F-FAB-GBR-006 | Fab-layer options: sketch pads, hide/sketch/cross out DNP | 9+ | C `--sp --hdnp --sdnp --cdnp` | yes |
| F-FAB-GBR-007 | Plot invisible text | 9 | C `--plot-invisible-text` (removed in 10) | 9 only |
| F-FAB-GBR-008 | Check/refill zones before plotting | 10+ | C `--check-zones` | yes |
| F-FAB-DRL-001 | Excellon drill (units, zeros format, oval mode, mirror Y, minimal header, separate PTH/NPTH, origin) | 9+ | C `pcb export drill` | yes |
| F-FAB-DRL-002 | Gerber X2 drill files | 9+ | C `--format gerber` | yes |
| F-FAB-DRL-003 | Drill map (PDF, Gerber X2, PS, DXF, SVG) | 9+ | C `--generate-map --map-format` | yes |
| F-FAB-DRL-004 | Drill report | 10+ | C `--generate-report --report-path` | yes |
| F-FAB-DRL-005 | Tenting file | 10+ | C `--generate-tenting` | yes |
| F-FAB-DRL-006 | Drill chart / drill map objects on the board | 11? | I11 (DrillChart, DrillMap) | unknown |
| F-FAB-POS-001 | Position file: ascii, csv, gerber; side; units; SMD-only; exclude THT; exclude DNP; bottom negate X | 9+ | C `pcb export pos` | yes |
| F-FAB-IPC-001 | IPC-2581 (version B/C, units, precision, compression, BOM column mapping) | 9+ | C `pcb export ipc2581` | yes |
| F-FAB-IPC-002 | IPC-2581 BOM revision | 10+ | C `--bom-rev` | yes |
| F-FAB-ODB-001 | ODB++ (units, precision, zip/tgz/folder) | 9+ | C `pcb export odb` | yes |
| F-FAB-D356-001 | IPC-D-356 netlist | 9+ | C `pcb export ipcd356` | yes |
| F-FAB-GENCAD-001 | GenCAD (flip bottom pads, unique pins/footprints, origin) | 9+ | C `pcb export gencad` | yes |
| F-FAB-3D-001 | STEP export (origins, model substitution, board-only, net filter, component filter, tracks/pads/zones/inner copper, silk, mask, fuse, min-distance) | 9+ | C `pcb export step` | yes |
| F-FAB-3D-002 | GLB, BREP, XAO, PLY, STL exports | 9+ | C `pcb export glb/brep/xao/ply/stl` | yes |
| F-FAB-3D-003 | STEPZ, U3D, 3D PDF exports | 10+ | C `pcb export stpz/u3d/3dpdf` | yes |
| F-FAB-3D-004 | Disable extra pad thickness in 3D exports | 10+ | C `--no-extra-pad-thickness` | yes |
| F-FAB-3D-005 | VRML (units, models dir, relative paths) | 9+ | C `pcb export vrml` | yes |
| F-FAB-3D-006 | IDFv3 export | 9+ | G (I11 IDF job) | GUI-only (11?: unknown) |
| F-FAB-PLOT-001 | PDF plot (single, separate, multipage; scale; background colour; property popups) | 9+ (scale/bg 10+) | C `pcb export pdf` | yes |
| F-FAB-PLOT-002 | SVG plot (page-size modes, fit to board, scale) | 9+ | C `pcb export svg` | yes |
| F-FAB-PLOT-003 | DXF plot (units, outline mode, KiCad font, scale) | 9+ | C `pcb export dxf` | yes |
| F-FAB-PLOT-004 | PostScript plot (scale adjust, width correction, force A4) | 10+ (CLI); 9+ GUI | C `pcb export ps` (10) | yes (10) / GUI-only (9) |
| F-FAB-PLOT-005 | HPGL plot | 9 (GUI) | removed in 10 (CLI stub) | n/a in 10 |
| F-FAB-PLOT-006 | PNG export of layers | 11? | C `pcb export png` (nightly docs) | unknown |
| F-FAB-PLOT-007 | Print (layers, colour, scale, one page per layer) | 9+ | G | GUI-only |
| F-FAB-PLOT-008 | Plot output directory semantics: `-o` is a directory for pdf/svg/dxf in 10 (a file in 9) | 10+ | C | yes |
| F-FAB-BOM-001 | Legacy PCB BOM CSV | 9+ | G | GUI-only (use F-SCH-BOM-001) |
| F-FAB-SPEC-001 | Specctra DSN export | 9+ | S; I11 job | partial |
| F-FAB-HYP-001 | HyperLynx export | 9+ | G | GUI-only |
| F-FAB-CMP-001 | Footprint association (`.cmp`) export | 9+ | G | GUI-only |
| F-FAB-RPT-001 | Footprint report (`.rpt`) | 9+ | G | GUI-only |

## 8. Gerber viewer (GerbView)

| ID | Feature | Ver | Route | Auto |
|---|---|---|---|---|
| F-GBR-LOAD-001 | Load RS-274X Gerber files (up to 32 layers) | 9+ | G | GUI-only |
| F-GBR-LOAD-002 | Load Excellon drill files | 9+ | G | GUI-only |
| F-GBR-LOAD-003 | Load a Gerber job file / zip | 9+ | G | GUI-only |
| F-GBR-LAY-001 | Layers manager: show/hide, colour, sort, clear layer(s) | 9+ | G | GUI-only |
| F-GBR-DISP-001 | Sketch mode for flashes, lines, polygons | 9+ | G | GUI-only |
| F-GBR-DISP-002 | Diff display mode; dim inactive layers; negative objects in ghost colour | 9+ | G | GUI-only |
| F-GBR-DISP-003 | Mirror (flip) view | 9+ | G | GUI-only |
| F-GBR-ATTR-001 | Highlight by X2 component, net or attribute | 9+ | G | GUI-only |
| F-GBR-ATTR-002 | D-code display and list | 9+ | G | GUI-only |
| F-GBR-ATTR-003 | Show Gerber source text | 9+ | G | GUI-only |
| F-GBR-MEAS-001 | Measure tool | 9+ | G | GUI-only |
| F-GBR-EXP-001 | Export to PCB editor (flashes become vias; lines become tracks or graphics) | 9+ | G | GUI-only |
| F-GBR-PRN-001 | Print; page size | 9+ | G | GUI-only |
| F-GBR-CLI-001 | Gerber info (with area), diff (json, tolerance, no-align), convert to PNG | 11? | C `gerber info/diff/convert png` (nightly docs) | unknown |

## 9. Calculator Tools

All panels are GUI-only. The formulas are standard and public (IPC-2221 and similar), so an MCP tool can reimplement them without KiCad.

| ID | Feature | Ver | Route | Auto |
|---|---|---|---|---|
| F-CALC-REG-001 | Regulator resistor calculator (standard/3-terminal, Vref, Iadj); tolerance analysis (9+) | 9+ | X | GUI-only (reimplementable) |
| F-CALC-ATT-001 | RF attenuators (Pi, Tee, bridged Tee, resistive splitter) | 9+ | X | GUI-only (reimplementable) |
| F-CALC-ESER-001 | E-series resistor combinations (with exclusions) | 9+ | X | GUI-only (reimplementable) |
| F-CALC-CC-001 | Resistor colour code | 9+ | X | GUI-only (reimplementable) |
| F-CALC-TL-001 | Transmission lines: microstrip, CPW, grounded CPW, rectangular waveguide, coax, coupled microstrip, stripline, twisted pair | 9+ | X | GUI-only (reimplementable) |
| F-CALC-VIA-001 | Via size (electrical and thermal properties) | 9+ | X | GUI-only (reimplementable) |
| F-CALC-TW-001 | Track width from current and temperature rise (IPC-2221) | 9+ | X | GUI-only (reimplementable) |
| F-CALC-SP-001 | Electrical spacing table by voltage | 9+ | X | GUI-only (reimplementable) |
| F-CALC-BC-001 | Board classes reference (IPC-6011/6012) | 9+ | X | GUI-only (reimplementable) |
| F-CALC-FUSE-001 | Fusing current *(not in manual)* | 9+ | X | GUI-only (reimplementable) |
| F-CALC-CABLE-001 | Cable size *(not in manual)* | 9+ | X | GUI-only (reimplementable) |
| F-CALC-GALV-001 | Galvanic corrosion table *(not in manual)* | 9+ | X | GUI-only (reimplementable) |
| F-CALC-WAVE-001 | Wavelength *(not in manual)* | 9+ | X | GUI-only (reimplementable) |

## 10. Image Converter (bitmap2component) *(no manual)*

| ID | Feature | Ver | Route | Auto |
|---|---|---|---|---|
| F-IMG-IN-001 | Load a raster image (PNG, JPEG, BMP and others) | 9+ | X | GUI-only (reimplementable) |
| F-IMG-OPT-001 | Black/white threshold, negative, size/DPI with aspect lock | 9+ | X | GUI-only (reimplementable) |
| F-IMG-OUT-001 | Output a symbol (`.kicad_sym`) | 9+ | X → F | GUI-only (reimplementable) |
| F-IMG-OUT-002 | Output a footprint (`.kicad_mod`) on a chosen layer (silk, mask, copper, user, fab) | 9+ | X → F | GUI-only (reimplementable) |
| F-IMG-OUT-003 | Output PostScript | 9+ | X | GUI-only (reimplementable) |
| F-IMG-OUT-004 | Output a drawing-sheet poly-polygon logo (`.kicad_wks`) | 9+ | X → F | GUI-only (reimplementable) |

## 11. Drawing Sheet Editor (extra area)

| ID | Feature | Ver | Route | Auto |
|---|---|---|---|---|
| F-WKS-ITEM-001 | Items: lines, rectangles, text (with keywords), poly-polygons, bitmaps | 9+ | F (`.kicad_wks`) | yes |
| F-WKS-ITEM-002 | Reference corner, repeat count and increment, page visibility (all/first/others) | 9+ | F | yes |
| F-WKS-ITEM-003 | Text keywords (`${TITLE}`, `${REVISION}`, `${COMMENT1..9}`, `${SHEETNAME}`, `${#}`, `${##}` …) | 9+ | F | yes |
| F-WKS-ITEM-004 | Append an existing drawing sheet; design inspector | 9+ | F | yes |
| F-WKS-ITEM-005 | Page preview settings; print | 9+ | G | GUI-only |

## 12. Scripting and automation surfaces

| ID | Feature | Ver | Route | Auto |
|---|---|---|---|---|
| F-API-IPC-001 | IPC API transport (protobuf over NNG sockets; `KICAD_API_SOCKET`, `KICAD_API_TOKEN`); one server per KiCad instance | 9+ | I | yes |
| F-API-IPC-002 | IPC API scope: PCB editor only, GUI must be running | 9, 10 | I | partial |
| F-API-IPC-003 | Base commands: GetVersion, Ping, GetKiCadBinaryPath, GetTextExtents, GetTextAsShapes, GetPluginSettingsPath | 9+ | I | yes |
| F-API-IPC-004 | Document commands: GetOpenDocuments, Save, SaveCopy, Revert, SaveDocumentToString, SaveSelectionToString, ParseAndCreateItemsFromString | 9+ | I | yes |
| F-API-IPC-005 | Commits (BeginCommit/EndCommit for one undo step); CRUD on items; GetItemsById (10) | 9+ | I | yes |
| F-API-IPC-006 | RunAction (invoke a named editor action) | 9+ | I | partial |
| F-API-IPC-007 | Board commands (stackup, layers, origin, nets, zones fill, pad polygons, appearance, interactive move) | 9+ | I | yes |
| F-API-IPC-008 | 10.0 additions: embedded files, GetBoardLayerByName, GetConnectedItems, InjectDrcError, FlipItems, SetTitleBlockInfo, variant commands; Barcode, Point, schematic Group object types | 10+ | I | yes |
| F-API-IPC-009 | IPC plugins (`plugin.json`; Python plugins with auto venv; executable plugins; toolbar actions) | 9+ | X | yes |
| F-API-IPC-010 | Plugin stdout/stderr in the status bar warnings | 10+ (10.0.1) | X | yes |
| F-API-IPC-011 | Headless API server | 11? | C `kicad-cli api-server [--socket]` | unknown |
| F-API-IPC-012 | Schematic, symbol and footprint editor coverage (hierarchy, netlist, place symbol; schematic item types) | 11? | I11 | unknown |
| F-API-IPC-013 | Jobs/plotting through the API (all board and schematic export jobs) | 11? | I11 board_jobs/schematic_jobs | unknown |
| F-API-IPC-014 | Design rules, custom rules, DRC/ERC tasks, plot settings through the API | 11? | I11 | unknown |
| F-API-IPC-015 | Library table management and search through the API | 11? | I11 library_commands | unknown |
| F-API-IPC-016 | Project-level document open/close/create; net class assignments; GetPaths; page settings; FocusOnItems; GetDocumentModifiedState | 11? | I11 | unknown |
| F-API-IPC-017 | Forward/back annotation, netlist import, Specctra session import through the API | 11? | I11 | unknown |
| F-API-CLI-001 | `kicad-cli` (fp, jobset, pcb, sch, sym, version); `-D` variable overrides; `${VARIANT}` paths | 9+ | C | yes |
| F-API-CLI-002 | `version --format plain/commit/about` | 9+ | C | yes |
| F-API-SWIG-001 | `pcbnew` SWIG Python: headless load/save boards, item access, DRC, plotting, action plugins | 9, 10 | S | yes (deprecated) |
| F-API-SWIG-002 | SWIG removal | 11? | n/a | Planned for 11.0 per dev-docs; plugins that have not migrated to IPC are expected to break |
| F-API-SWIG-003 | Action plugins (Tools → External Plugins) and the scripting console | 9, 10 | S | partial |
| F-API-ADV-001 | `kicad_advanced` config (for example `EnableAPILogging=1`) | 9+ | F | yes |

---

## Appendix A. kicad-cli 9.0.6 vs 10.0.6 (from recursive `--help`)

Commands present only in **10.0.6**:

- `pcb import`: `--format auto|pads|altium|eagle|cadstar|fabmaster|pcad|solidworks`, `--report-format none|json|text`, `--report-file`.
- `pcb upgrade [--force]` and `sch upgrade [--force]`. (`fp upgrade` and `sym upgrade` exist in both versions.)
- `pcb export stats`: `--format json|report`, `--units`, `--exclude-footprints-without-pads`, `--subtract-holes-from-board`, `--subtract-holes-from-copper`.
- `pcb export ps`: layer-based PostScript, with scale adjustment, track width correction and force-A4 options.
- `pcb export stpz`, `pcb export u3d`, `pcb export 3dpdf`. These take the same option set as STEP.
- `pcb export hpgl`: a stub whose help reads "No longer supported as of KiCad 10.0".

Commands present only in **9.0.6**:

- `pcb export gerber` (singular). It plotted the given layers into one Gerber file. Use `gerbers` in 10.

Flags added in 10.0.6:

- `--variant` (repeatable; `${VARIANT}` in the output path) on: `sch export bom/netlist/pdf/svg/dxf/ps/hpgl` and `pcb export brep/dxf/gerbers/glb/ipc2581/odb/pdf/ply/pos/step/stl/svg/vrml/xao` and `pcb render`.
- `pcb drc`: `--refill-zones`, `--save-board`.
- `pcb export drill`: `--generate-report`, `--report-path`, `--generate-tenting`.
- `pcb export gerbers/dxf/pdf/svg/odb`: `--check-zones`.
- `pcb export pdf`: `--bg-color`, `--no-property-popups`, `--scale`. `pcb export dxf/svg`: `--scale`.
- 3D exports (`step/brep/glb/ply/stl/xao`): `--no-extra-pad-thickness`.
- `pcb export ipc2581`: `--bom-rev`.
- `sch export pdf/svg/dxf/ps/hpgl`: `--draw-hop-over`. `sch export hpgl` also gains `-t/--theme` and `-b/--black-and-white`, but HPGL itself is non-functional in 10.

Flags removed in 10.0.6:

- `--plot-invisible-text` on `pcb export gerbers/dxf/pdf/svg`.

Behaviour and semantic changes:

- `pcb export pdf/svg/dxf` and `pcb export gencad`: `-o` is an **output directory** in 10 but was an **output file** in 9. A wrapper that passes a file path will misbehave on 10.
- `-D/--define-var` is marked as repeatable in 10.
- `sch export bom --include-excluded-from-bom` is deprecated and has no effect in 10.
- HPGL output is gone in 10 (both `sch` and `pcb` commands are stubs).
- Option value lists (formats, units, zero formats, map formats) are otherwise unchanged.

## Appendix B. IPC API by branch (message names only)

- **9.0**: about 25 board commands and 25 editor commands, plus project commands (net classes, text variables). The schematic command file is empty, and the schematic item types are declared but not served.
- **10.0** adds: Get/Add/SetEmbeddedFiles, GetBoardLayerByName, GetConnectedItems, InjectDrcError, FlipItems, GetItemsById, SetTitleBlockInfo, and the variant commands (Get/Add/Delete/Rename/Copy/SetDescription/Set-/GetCurrentVariant). It also adds types for barcodes, tables, reference points, jumper settings, footprint variants, via covering/plugging/filling/capping, post-machining, and per-layer zone overrides. The editors covered are still the PCB editor only.
- **master (11 development; unconfirmed)** adds:
  - board: Get/SetBoardDesignRules, Get/SetCustomDesignRules, ImportNetlist, ImportSpecctraSession, Get/SetBoardPlotSettings, PlaceFootprintFromLibrary, GetBoardBoundingBox;
  - board jobs: export for 3D, render, SVG, DXF, PDF, PS, Gerbers, drill, position, GenCAD, Specctra DSN, IPC-2581, IPC-D-356, ODB++, stats, PNG, IDF;
  - tasks: StartDrcTask, StartRefillZonesTask;
  - annotation: UpdateBoardFromSchematic, UpdateSchematicFromBoard;
  - library: Get/Add/Update/DeleteLibraryTableEntry, statuses, reload, load all, items, search;
  - project: Get/SetNetClassAssignments, Open/Close/Create/SaveDocument;
  - schematic: GetSchematicHierarchy, GetSchematicNetlist, PlaceSymbolFromLibrary, a full set of schematic item types, schematic jobs (SVG/DXF/PDF/PS/PNG/netlist/BOM), and ERC tasks;
  - wizards: symbol and footprint wizard types;
  - new board types: geometric constraints, grid items, thieving fills, via stitch/guard areas, via stacks, extruded 3D bodies, drill chart/map, stackup table, tuning patterns, ellipses and line endings.

## Appendix C. Differences that matter most to an MCP server

1. **The schematic has no live API in 9 or 10.** Every schematic write tool must edit `.kicad_sch` files and validate with `kicad-cli sch erc` / `sch export netlist`. On 11 (unconfirmed), the IPC API gains schematic hierarchy, netlist and symbol placement, so a tool layer should be designed to swap backends.
2. **The PCB IPC API needs a running GUI in 9 and 10.** Headless PCB work on 9 and 10 means either file edits plus `kicad-cli`, or SWIG `pcbnew`. SWIG is deprecated and slated for removal in 11, so do not build new tools on it. 11 adds `kicad-cli api-server` for headless IPC (unconfirmed).
3. **9 and 10 have no plotting or DRC through IPC.** Use `kicad-cli` for all outputs and checks on both versions. 11 moves jobs, DRC and ERC into the API (unconfirmed).
4. **CLI breaking changes from 9 to 10**: `pcb export gerber` is removed; `-o` becomes a directory for pdf/svg/dxf/gencad; `--plot-invisible-text` is removed; HPGL is removed. New in 10: `pcb import`, `pcb/sch upgrade`, `pcb export stats/ps/stpz/u3d/3dpdf`, `--variant`, `drc --refill-zones --save-board`. Version-gate any tool that uses these.
5. **New object types in 10 need file-format support**: variants, jumpers, schematic groups, multiple top-level sheets, local power symbols, multiple body styles, stacked-pin notation, unpacked symbol libraries, barcodes, points, rounded rectangles, hatched graphic fills, inner-layer footprint items, tuning profiles, via protection and backdrill/post-machining, and PCB design blocks. Saving 10-only constructs makes the files unreadable by 9.
6. **Features that are easy to overlook** and that are reachable today: variants (10, through files, CLI `--variant` and IPC variant commands), design blocks (files), jobsets (JSON plus `jobset run`), the graphical rule editor (same `.kicad_dru`), board statistics (`pcb export stats`), board import (`pcb import`), 3D PDF/U3D/STPZ, DRC `--schematic-parity`, IPC-2581/ODB++ with BOM columns, `pcb render` camera and lighting controls, symbol/footprint library upgrades, database and HTTP libraries, Specctra round trip (SWIG on 9/10), and DRC marker injection.
7. **Genuinely GUI-only on 9 and 10**: the interactive router (push-and-shove, diff pair routing, length tuner placement), simulator probing and plots, schematic/board import from the GUI, Gerber viewer, Update PCB from Schematic (unless reimplemented), multichannel repeat layout, autoplacement, and graphics import. Some PCB actions can be attempted through `RunAction`, but that is unverified.

## Summary table

Counts by area and by the primary automation route on 10.0. Features with several routes are counted once, under the best route (in priority order: CLI, IPC (9/10), file edit, SWIG/RunAction/external, GUI). Rows marked `11?` are counted separately.

| Area | Features | yes | partial | GUI-only | other (9-only / 11? / n/a) | via CLI | via IPC 9/10 | via file edit | via S/R/X | GUI only |
|---|---|---|---|---|---|---|---|---|---|---|
| 1. Project management (Project Manager) | 39 | 33 | 2 | 2 | 2 | 7 | 1 | 23 | 3 | 3 |
| 2. Schematic editing | 167 | 117 | 28 | 14 | 8 | 25 | 3 | 113 | 4 | 15 |
| 3. Symbol editor and symbol libraries | 33 | 29 | 1 | 1 | 2 | 2 | 0 | 27 | 1 | 1 |
| 4. PCB editing | 206 | 133 | 47 | 14 | 12 | 17 | 97 | 45 | 19 | 17 |
| 5. Footprint editor and wizards | 29 | 22 | 4 | 1 | 2 | 2 | 0 | 20 | 4 | 1 |
| 6. Libraries | 17 | 13 | 3 | 0 | 1 | 1 | 0 | 12 | 3 | 0 |
| 7. Fabrication and other outputs (PCB) | 39 | 27 | 1 | 6 | 5 | 29 | 0 | 0 | 1 | 7 |
| 8. Gerber viewer (GerbView) | 14 | 0 | 0 | 13 | 1 | 0 | 0 | 0 | 0 | 13 |
| 9. Calculator Tools | 13 | 0 | 0 | 13 | 0 | 0 | 0 | 0 | 13 | 0 |
| 10. Image Converter (bitmap2component) *(no manual)* | 6 | 0 | 0 | 6 | 0 | 0 | 0 | 3 | 3 | 0 |
| 11. Drawing Sheet Editor (extra area) | 5 | 4 | 0 | 1 | 0 | 0 | 0 | 4 | 0 | 1 |
| 12. Scripting and automation surfaces | 23 | 12 | 3 | 0 | 8 | 2 | 8 | 1 | 4 | 0 |
| **Total** | **591** | **390** | **89** | **71** | **41** | **85** | **109** | **248** | **55** | **58** |

Totals: 591 features; 390 automatable (yes), 89 partial, 71 GUI-only, 41 other (9-only, 11-only/unconfirmed, or n/a). 36 rows are KiCad 11 items (unconfirmed) and are excluded from the route columns.
