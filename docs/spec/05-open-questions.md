# 05 — Open questions for the owner

SPDX-License-Identifier: Apache-2.0

Decisions the spec could not make, scope questions, candidate exclusions, behaviour choices, KiCad facts to verify, and gaps. Each item says what the spec currently assumes, so implementation can proceed until the owner decides. Domain files contain further minor questions in their notes; the important ones are collected here.

Legend: **[Scope]** include or not, **[Excl]** candidate exclusion (GUI-only or unsafe), **[Design]** a design choice to confirm, **[Verify]** a KiCad or third-party fact to check before implementing, **[Gap]** behaviour not yet specified.

---

## A. Candidate exclusions (GUI-only or unsafe)

Under the owner's rule, every automatable KiCad feature gets a tool; only GUI-only or unsafe features may be excluded, and only by the owner.

- **OQ-01 [CLOSED] [Excl] GUI driver (10 tools: `gui_install_driver`, `gui_uninstall_driver`, `gui_get_tree`, `gui_click`, `gui_run_action_plugin`, `gui_wait_for`, `gui_screenshot`, `gui_board_snapshot`, `gui_reload_and_open_plugin`, `gui_run_drc`).** GUI-only: they drive KiCad's window UI (menus, toolbars, dialogs) through a helper plugin installed into KiCad's user plugin folder, listening on a loopback port; on Linux an accessibility-bus variant. Reasons to exclude: needs code running inside KiCad (a plugin OKM must write, package and install into the user's KiCad config); clicks by English label (breaks on localised KiCad, can hit destructive items); overlaps typed paths (`run_drc`, `refill_zones`, `set_editor_selection`); install writes into KiCad's user folders, which conflicts with the sandbox rule unless carefully isolated. If kept: roadmap M10, as a separate optional package with its own plugin and a file-based enable flag. Assumed: excluded until decided. **Closed (owner ruling, DECISIONS.md 2026-12-16):** excluded; none of the 10 GUI-driver tools is built. KiCad 11's IPC API is the intended replacement. Recorded as `excluded` in docs/coverage.md.
- **OQ-02 [CLOSED] [Excl] `reload_server`.** Unsafe: replaces the running server process with whatever is on disk. For a Python package there is no single verifiable binary to swap to, and clients restart stdio servers anyway. If kept: M10, stdio-only, opt-in `OKM_ALLOW_SELF_RELOAD=1`. Assumed: excluded. **Closed (owner ruling, DECISIONS.md 2026-12-16):** excluded; `reload_server` is not built. Recorded as `excluded` in docs/coverage.md.
- **OQ-03 [Excl/Scope] Native Specctra exporter bridge.** A `native_bridge_mode` option on `export_specctra_dsn` that asks an in-KiCad plugin to run KiCad's own DSN exporter. Needs a KiCad plugin (same distribution concern as OQ-01) and a loopback authenticated protocol. Assumed: OKM's own exporter only; bridge scheduled M10 if kept.

- **OQ-74 [Excl] Interactive-only KiCad features from the feature inventory.** These have no non-interactive meaning, so no tool is planned; each is `excluded` in docs/coverage.md with its reason. Assumed excluded until the owner decides otherwise.
  - Schematic canvas: zoom/pan (F-SCH-UI-001), rectangle and lasso selection (F-SCH-UI-002/003), selection filter (F-SCH-UI-004), editor undo/redo (F-SCH-UI-009; snapshots and `project_vcs` restore are the substitute).
  - Legacy bus migration dialog (F-SCH-BUS-005): interactive per-bus choices for KiCad 5-era syntax that 9/10 files no longer contain.
  - PCB: scripting console (F-PCB-UI-011), push-and-shove drag (F-PCB-TRK-005), interactive router modes (F-PCB-RTR-001), multi-track drag (F-PCB-RTR-003), width switching while routing (F-PCB-RTR-005), via placement while routing (F-PCB-RTR-007), DRC quick-fix menu (F-PCB-DRC-005), live 3D viewer window (F-PCB-3D-001; `render_board` covers pictures).
  - GUI presentation only: simulator window layout / Smith chart (F-SCH-SIM-013), tabbed symbol and footprint editors (F-SYM-LIB-009, F-FPE-LIB-007), plugin output in the status bar (F-API-IPC-010).
  - Not capabilities or retired routes: stock 3D library packaging (F-PCB-3D-006), HPGL board plot (F-FAB-PLOT-005; GUI-only in 9, removed in 10), SWIG `pcbnew` (F-API-SWIG-001/002; deprecated and removed in 11), in-GUI action plugins and console (F-API-SWIG-003; same reasoning as OQ-01).

## B. Scope questions (kept active, phase assigned)

- **OQ-04 [CLOSED] [Scope] Online parts services.** JLCPCB official API (download source and signed requests; 3 credentials), open parts registry (3 tools; no default URL), Digi-Key (3 tools; OAuth client credentials). All specified and scheduled M8. Questions: which ship enabled by default; is the third-party community JLCPCB feed acceptable as the built-in default download URL (assumed yes, overridable by `OKM_JLCPCB_FEED_URL`); should a live per-part JLCPCB lookup tool be added to `parts_online` (assumed no in v1). **Closed (owner ruling, DECISIONS.md 2026-12-16):** no provider is enabled by default and the server makes no network calls unless configured. Every provider (JLCPCB/LCSC, parts registry, Digi-Key) is an opt-in plug-in behind an `OKM_ENABLE_*` key (parts-sourcing.md, 02-behaviours §8); full build-out is roadmap phase M14. Still open: whether a live per-part JLCPCB lookup is added in M14.
- **OQ-05 [Scope] Freerouting.** Both of Freerouting's interfaces (command line; headless MCP job API) are specified. Ship both or one? Container execution (Docker/Podman) when no Java is installed is not specified. Freerouting is GPL: it is invoked only as an external program, never bundled; confirm this matches the licence policy.
- **OQ-06 [Scope] Schematic viewer.** `open_schematic_viewer` delegates to a user-configured command or the OS SVG handler (M9). Should OKM ship its own viewer application instead?
- **OQ-07 [Scope] Eagle schematic conversion.** `import_eagle_project` includes an OKM-written Eagle XML → KiCad schematic converter (large). Prefer kicad-cli when the probe finds a schematic importer. Confirm whether KiCad 10's kicad-cli has one and whether the in-house converter is wanted.
- **OQ-08 [Scope] Guidance content.** MCP servers often come with workflow "skills", agent definitions, hook snippets and an installer CLI. OKM specifies none: whether to ship MCP prompts, client skills, docs, or an installer is open. Prompts are not exposed in v1 (00-architecture §8.4).
- **OQ-09 [Scope] Resources.** A small `okm://` resource set mirroring read tools is specified for M9. Keep, extend, or drop?
- **OQ-10 [Scope] Later-phase review checks.** LED series resistor, floating inputs/shorted outputs beyond ERC, regulator output capacitor, via-in-pad, acid traps, silk-over-pad, lifecycle/stock in BOM health, decoupling capacitor-to-pin distance. Scheduled M9; reported in `not_checked` until then. Confirm the list and order.
- **OQ-11 [CLOSED] [Scope] Feature inventory gaps.** A separate KiCad feature inventory will be compared with this catalogue; missing automatable features become new tools (M9+). Known gaps already noticed by the writers: placed-symbol attributes (`dnp`, `in_bom`, `on_board`, `exclude_from_sim`) have no dedicated input; no edit tool for free schematic text or text boxes; no delete/rename variant; blind/buried/micro vias; diff-pair corners and length tuning; schematic groups as native KiCad 10 objects; `remove_design_guideline`. **Closed (owner ruling, DECISIONS.md 2026-12-16):** resolved by the inventory comparison (docs/coverage.md): 111 inventory-derived tools and parameter extensions were added (phases M11–M13), including attributes on placed symbols, text and text-box editing, variant rename/delete, blind/buried/micro vias, length tuning, and native KiCad 10 schematic groups. `remove_design_guideline` remains a small open item for config.md.
- **OQ-12 [Scope] Vendor import fixtures.** `import_board` (Altium, PADS, etc. through kicad-cli) needs test fixtures under a clean licence; owner to provide or approve a source.

## C. Architecture and protocol

- **OQ-13 [Verify] MCP 2026-07-28 final text.** The spec assumes: no protocol session; Streamable HTTP single endpoint; OAuth 2.1 resource-server authorization; how `tools/list_changed` works without sessions. Re-check before M0 (DECISIONS requires it), in particular the `_meta` key `io.github.open-kicad-mcp/toolset_profile` and the reverse-DNS naming rule.
- **OQ-14 [Design] Toolset profile handle.** Self-describing, stateless handle (no server registry, no expiry). Acceptable? Should HTTP deployments default to eager toolsets instead?
- **OQ-15 [Design] Call log on HTTP.** `get_recent_calls`/`get_server_stats` are process-wide; on a shared HTTP server one client sees others' tool names. Filter per client (needs an identity), or hide these tools on HTTP?
- **OQ-16 [Design] Live revision cost.** Live `revision` hashes a full IPC serialisation of the board after each commit. Make it opt-in on large boards?
- **OQ-17 [Design] Seen-live latch reset.** The process-lifetime latch blocks file edits of a board once seen live and then lost. Offer an explicit, logged reset tool, or keep restart-only?
- **OQ-18 [CLOSED] [Design] Lock file before every board file write.** The spec checks KiCad's lock file before every file edit (not only when KiCad is unreachable). A stale lock after a crash blocks edits until removed. Confirm. **Closed (owner ruling, DECISIONS.md 2026-12-16):** confirmed and widened: a present lock file means KiCad holds the file; the write is refused with `not_permitted` (`file_open_in_kicad`), or made live over IPC where IPC covers it.
- **OQ-19 [Design] Optional backups.** No backups by default. Offer `OKM_BACKUP_DIR` (outside the project) for destructive tools?
- **OQ-20 [CLOSED] [Design] Project files while KiCad has the project open.** `.kicad_pro`/`.kicad_dru` writers warn (`project_open_in_kicad`) rather than refuse; KiCad may overwrite on its next save. Refuse instead? **Closed (owner ruling, DECISIONS.md 2026-12-16):** refuse. Project-file writers fail with `not_permitted` (`file_open_in_kicad`, hint to close the project in KiCad) while KiCad has the project open, unless an IPC command covers the change.
- **OQ-21 [CLOSED] [Design] Schematic open-in-KiCad escape hatch.** No override for the lock-file / open-in-KiCad refusal. Keep absolute? **Closed (owner ruling, DECISIONS.md 2026-12-16):** absolute. There is no override setting; the error hint tells the user to close the file in KiCad.
- **OQ-22 [Design] Plan/apply defaults.** Full plan/apply (dry run by default) for multi-object, hard-to-undo tools; direct apply for single-object and cosmetic tools (e.g. annotate, replace symbol, delete board graphics, lint cosmetic). Confirm the split per tool.
- **OQ-23 [Design] `.okm/` inside the project.** Preferences, requirements, part evidence, CPL corrections, baselines, snapshots and journals live in `<project>/.okm/`. Acceptable, or move baselines/snapshots to the user data dir?
- **OQ-24 [Design] Format of new library files in KiCad 9 projects.** Spec allows writing new libraries in 9 format inside 9 projects (KiCad 9 cannot load 10 libraries), an exception to "new files in 10 format". Confirm.
- **OQ-25 [Design] `save_board` and KiCad's own upgrade.** `save_board` refuses when KiCad would upgrade an older-format board unless `allow_format_upgrade: true`. Is this the intended reading of "never silently upgrade"?
- **OQ-26 [Design] Credential-shaped arguments.** Rejecting them requires seeing unknown argument names despite closed schemas. Confirm the SDK allows it, or drop the rule.
- **OQ-27 [Design] Global library tables.** Writable only when KiCad's config dir is inside `OKM_ALLOWED_ROOTS`; a missing global table is never created. Dedicated opt-in instead?

## D. Licensing and dependencies

- **OQ-28 [CLOSED] [Verify] kicad-python licence** must be Apache-compatible. **Closed (owner ruling, DECISIONS.md 2026-12-16):** kicad-python is MIT-licensed, compatible with Apache-2.0.
- **OQ-29 [Design] LGPL policy.** CairoSVG (LGPL) is excluded pending policy; resvg (Apache-2.0 OR MIT as bundled in resvg-py) used for SVG→PNG. Is LGPL acceptable as an unmodified runtime dependency? Same question for any GEOS-based geometry library (assumed: use pyclipper, MIT).
- **OQ-30 [Design] Process listing dependency** (psutil, BSD) for `get_kicad_status`. Confirm.
- **OQ-31 [Verify] Third-party algorithm credits.** Placement scoring weights and the hierarchical placement method may resemble published methods. If OKM adopts numbers or methods from another open-source project, add attribution in NOTICE; otherwise derive constants independently.

## E. Behaviour choices to confirm

- **OQ-32 [Design] Analysis engine.** Design-wide net queries from a kicad-cli netlist with an OKM file tracer as fallback (`connectivity_source` reported). Require kicad-cli and drop the fallback?
- **OQ-33 [Design] Unknown net names** fail with `not_found` rather than returning an empty success. Confirm.
- **OQ-34 [Verify] Mid-span connections.** Wires and pins landing mid-span are split and a junction added; T contacts without a junction are not connected. Confirm against kicad-cli netlists on 9 and 10 early (SC-SCH-053, SC-SCH-506).
- **OQ-35 [Design] Diagonal wires** refused by default (`diagonal: route_hv|route_vh|allow` opt-ins). Confirm.
- **OQ-36 [Verify] Power-symbol reference format** (`#PWR010` vs `#PWR10`) after annotation.
- **OQ-37 [Design] `connect_to_net` default label kind** `auto` (global label or power symbol when the project already uses one for that net). Could surprise callers expecting a local label.
- **OQ-38 [Design] `duplicate_hierarchical_sheet`** renumbers references of the copy (alternative: leave to `annotate_schematic`).
- **OQ-39 [Design] `update_pcb_from_schematic` rename rule.** Footprints follow re-annotated symbols (with collision conflict). The alternative is to refuse renames. Confirm.
- **OQ-40 [Design] File path for PCB tools that could be live-only.** `update_footprints_from_library`, `set_placed_footprint_models`, `edit_placed_footprint_graphic`, `set_footprint_field_visibility`, `delete_footprint`, arrays/align/duplicate now also work on closed boards. Confirm v1 scope or mark some `live_only`.
- **OQ-41 [Design] `add_layer` with a stackup.** Inserts default stackup rows for new copper layers (alternative: refuse, point to Board Setup).
- **OQ-42 [Design] `render_board` default view** (2D layer plot vs 3D top render).
- **OQ-43 [Design] DSN profile breadth.** Back-side footprints, oval drills, inner cut-outs, 4-layer boards with planes accepted. Acceptance depends on Freerouting round trips.
- **OQ-44 [Design] `run_drc` defaults.** Zone refill and schematic parity on by default (slower; may give `incomplete` on board-only projects).
- **OQ-45 [Design] `check_pcb_readiness` check set:** `erc`, `erc_exclusions`, `schematic_board_sync`, `drc`, `unconnected`, `schematic_parity`, `board_outline`, `zones_filled`. Detect stale fills too?
- **OQ-46 [Design] `refill_zones` on a closed board** requires a kicad-cli that can fill and save without upgrading a KiCad 9 file; otherwise `unsupported_capability`. Make it live-only instead?
- **OQ-47 [Design] `audit_via_nets`** compares with a git revision via the `git` executable. Acceptable dependency, or file references only?
- **OQ-48 [Design] Verdict vocabulary:** `READY | NEEDS_REVIEW | NOT_READY | INCOMPLETE` with blocked > fail > pass. Confirm.
- **OQ-49 [Design] JLCPCB assembly geometry.** CPL positions from live pad bounding boxes (needs running KiCad). Add a file-based pad-geometry fallback?
- **OQ-50 [Design] Built-in CPL rotation corrections.** Two observed rules only, larger community table, or none (project policy files only)?
- **OQ-51 [Design] Cost model.** Uses a fixed per-fab formula (OSH Park by area). Move to area-aware pricing for all, or drop per-fab pricing claims?
- **OQ-52 [Design] `check_bom_health` part-number default:** all parts (noisy) vs ICs only.
- **OQ-53 [Design] Export overwrite default** (`overwrite: true` for derived outputs; design files never overwritten). Confirm.
- **OQ-54 [Design] Default fab house** in preferences is `null`; tools then fall back to `jlcpcb`. Should the fallback be `generic` instead?
- **OQ-55 [Design] Datasheet URLs.** `enrich_datasheets` writes catalogue URLs first, then constructed LCSC pattern URLs (unverified). Catalogue-only by default?
- **OQ-56 [Design] Stitching-via ground net detection list** (`GND`, `/GND`, `GROUND`, `VSS`, `AGND`, `DGND`).
- **OQ-57 [Design] `delete_trace` by net** needs `confirm: true`; UUID deletes do not. Confirm.

## F. KiCad facts to verify before implementation

- **OQ-58 [Verify]** Zone defaults for new zones (spec: clearance 0.5 mm, min width 0.25 mm) and Default net-class values used to complete a missing Default class.
- **OQ-59 [Verify]** Net-class pattern semantics (wildcard vs regular expression).
- **OQ-60 [Verify]** ERC exclusion storage in `.kicad_pro` and kicad-cli's reporting of excluded violations (9 and 10).
- **OQ-61 [Verify]** Which Freerouting versions honour a boundary clearance class in DSN.
- **OQ-62 [Verify]** IPC availability on 9.x/10.x of: board origin, active layer, group creation, save-a-copy, schematic document queries; and KiCad 10 behaviour when a track names a net that does not exist yet.
- **OQ-63 [Verify]** KiCad 10 layer-id table for inner copper layers (file ids are not simply 1..30).
- **OQ-64 [Verify]** Lock-file naming per KiCad version and platform.
- **OQ-65 [Verify] [CLOSED]** Whether kicad-cli 10 accepts `--variant` for schematic plots and position files (spec uses it only for BOM). **Closed:** the KiCad feature inventory (Appendix A, recursive `--help` of kicad-cli 10.0.6) lists `--variant` on `sch export bom/netlist/pdf/svg/dxf/ps` and on the board plot, position, 3D and render commands; still capability-probed per flag.
- **OQ-66 [Verify]** Digi-Key v4 lifecycle status ids (spec assumes 0 = active).
- **OQ-67 [Verify]** NPTH pad layer set of KiCad's own mounting-hole footprints.

## G. Unspecified content to be authored

- **OQ-68 [Gap]** Template contents (six reference sub-circuits): values, notes, citations, and `lib_id`s valid in KiCad 10 libraries; to be authored.
- **OQ-69 [Gap]** Design-requirements record schema v1 (OKM-defined; limited evaluable quantities: rail load, headroom, voltage rating margin). Review.
- **OQ-70 [Gap]** Part-evidence record format (`.okm/part_evidence.json`). Review.
- **OQ-71 [Gap]** Per-fab DFM thresholds (jlcpcb, pcbway, oshpark, generic) as one table; values to be sourced from public fab capability pages.
- **OQ-72 [Gap]** Visual-baseline diff threshold definition (share of differing pixels at a per-channel tolerance).
- **OQ-73 [Gap]** Numeric choices made by the spec writers (pin-name width factor 0.65 × text height, pin snap tolerance 0.635 mm, Levenshtein ≤ 3 for suggestions, registry JSON size cap 20 MiB, search cap 10 000). Confirm or tune.

## H. Inventory-derived additions (questions from the coverage work)

Assumptions in force until the owner decides. KiCad 11 items with no confirmed status are on the "KiCad 11 watchlist" in 06-roadmap.md, not here.

- **OQ-75 [Design] Standards data in an Apache-2.0 repository.** `lookup_reference_table` (IPC-2221B Table 6-1 spacing, IPC-6011/6012 class minima, MIL-STD-889 anodic index) and `generate_footprint` (IPC-7351B fillet goals and BGA land tables) need numeric values transcribed from those standards. Assumed: the owner transcribes them into data files; until then the tools return `table_data_missing` / `fillet_table_missing`. Is shipping transcribed factual values acceptable?
- **OQ-76 [Design] IPC-2152.** `calc_track_current` implements IPC-2221 only (IPC-2152 has no closed-form equation). Add a published curve fit later, or leave it out? Also confirm 34.8 µm per oz copper (vs 35 µm) and treating a via barrel as an external conductor for its current estimate.
- **OQ-77 [Verify] Undocumented KiCad 10 tokens and layouts.** Needed from KiCad-written fixtures (round-trip tests on 9 and 10): schematic groups, top-level sheet list, schematic rule areas, sheet-level attributes, design-block metadata, via protection/backdrill/post-machining, tuning patterns and profiles, zone per-layer overrides, board tables (gated as 10-only, `fmt_pcb_table`, until a 9 file confirms them), embedded-file layout and compression, `.kicad_pro` JSON pointers and units for settings sections, ERC/DRC exclusion strings (with OQ-60), `.rpt`/`.cmp`/jobset JSON layouts, and the `.wbk` simulator workbook (written with a `workbook_unverified` warning).
- **OQ-78 [Scope] `run_editor_action`.** Kept behind a view-only allowlist and a built-in denylist of destructive actions, live only. Given the GUI-driver exclusion, should it ship at all?
- **OQ-79 [Design] `set_kicad_settings` and a running KiCad.** Specified as refusing when any KiCad of the same major version is running (KiCad rewrites its settings on exit). This is stricter than the per-file ruling. Confirm.
- **OQ-80 [Design] New optional dependencies.** pyclipper (MIT, already proposed), ezdxf (MIT) for DXF import, Pillow (HPND) for images, segno (BSD-3) for QR codes (or an in-house encoder), pyodbc (MIT, optional) for database-library tests, matplotlib (PSF) for simulation plots, ngspice (BSD, external program). Confirm.
- **OQ-81 [Design] HyperLynx export.** `export_board_report format: hyperlynx` is marked experimental until an external reader or validation route is approved.
- **OQ-82 [Design] Tuning patterns on a live board.** 9/10 IPC cannot create KiCad's tuning-pattern generator object, so a live `set_tuning_pattern` writes grouped plain tracks with a warning (`require_generator: true` refuses instead). Acceptable? `rebuild_all` on a live board relies on an unverified RunAction name.
- **OQ-83 [Design] Backups for global library tables.** `initialize_library_tables replace: true` writes a `.okm-backup` beside the global table; this touches OQ-19.
- **OQ-84 [Design] Non-Eagle schematic importers.** F-SCH-IMP-001 is covered only for Eagle (`import_eagle_project`). Altium, CADSTAR, EasyEDA, LTspice, PADS and gEDA schematic import are GUI-only in 9/10. Assumed: wait for a kicad-cli schematic importer (KiCad 11 watchlist) rather than writing converters.
- **OQ-85 [Verify] Approximate text metrics.** `measure_text` without a live KiCad uses stroke-font ratios that must be measured against KiCad during development (flagged `approximate: true`).

