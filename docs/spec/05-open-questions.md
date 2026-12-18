# 05 — Open questions

SPDX-License-Identifier: Apache-2.0

Questions the spec could not settle by itself. Binding rulings are in `docs/DECISIONS.md`, and choices made while building the server are in `docs/decision-log.md`. Under DECISIONS.md ("Spec defaults"), any [Design] question without a ruling takes the assumption stated in the tool's spec entry, and [Verify] questions are settled by tests against KiCad.

The spec, the decision log and the code cite these IDs, so every question keeps its ID. Resolved questions keep only one line each, in the index at the end.

## Still open

- **OQ-03 Native Specctra exporter bridge.** A `native_bridge_mode` option on `export_specctra_dsn` that would run KiCad's own DSN exporter through an in-KiCad plugin. It has not been built, so OKM's own exporter is the only one.
- **OQ-04 (remainder) Live per-part JLCPCB lookup.** Should `parts_online` get a tool that looks up a single part live? None has been added.
- **OQ-12 Vendor import fixtures.** `import_board` (Altium, PADS and others, through kicad-cli) needs test fixtures under a clean licence. The owner is to provide or approve a source.

## KiCad 11 watchlist

KiCad 11 is unreleased and none of these items is confirmed, so the spec does not yet define a capability-gated tool for any of them. When 11's status is confirmed (a stable release or a frozen API), each becomes a tool or parameter behind a probed capability. Inventory IDs are in brackets.
- Save to older file formats (F-PRJ-MISC-005). Built-in schematic and board merge (the merge half of F-PRJ-MISC-004; `diff_design_files` covers the diff).
- Pin-to-pad mapping (F-SCH-SYM-018). Net chains (F-SCH-WIRE-011). Ellipses and elliptical arcs in schematics (F-SCH-GFX-005) and boards, plus line endings (F-PCB-GFX-010). Geometric constraints (F-PCB-GFX-011). Grid items (F-PCB-GFX-012).
- New schematic and board importers (F-SCH-IMP-002, F-PCB-IMP-007), including a kicad-cli schematic importer (OQ-84).
- Frequency-dependent dielectric models (F-PCB-STACK-004). Microvia stacks (F-PCB-VIA-007). Guard zones (F-PCB-ZONE-014). Native copper-thieving fills (F-PCB-ZONE-013; `add_copper_thieving` writes plain copper for now). Extruded 3D bodies (F-PCB-3D-007). Drill chart and drill map objects (F-FAB-DRL-006; `set_board_table` generates a drill table for now).
- Direct SQLite and Access database libraries (F-LIB-DB-002).
- Headless IPC through `kicad-cli api-server` (F-API-IPC-011), and the IPC additions in 11 (F-API-IPC-012 to 017): the schematic API, jobs, design rules, ERC and DRC tasks, library tables, document open and close, annotation, and Specctra session import. OKM already covers these through files and kicad-cli. When the probe finds them on 11, the adapter may use IPC instead, including live schematic edits to files KiCad holds open (DECISIONS.md, "File safety").
- `kicad-cli gerber info/diff/convert` (F-GBR-CLI-001) as an oracle for the `gerber` toolset. `sch export png` and `pcb export png` (F-SCH-OUT-007, F-FAB-PLOT-006) as alternatives to OKM's own rasteriser.

## Resolved

"Spec assumption" means the assumption stated in the tool's spec entry stands (DECISIONS.md, "Spec defaults"). "Tests" means a [Verify] item that the KiCad-backed tests settle.

| ID | Question | Outcome |
|---|---|---|
| OQ-01 | GUI-driver tools (10) | Excluded (DECISIONS.md, "Scope"). Recorded in `docs/coverage.md`. |
| OQ-02 | `reload_server` | Excluded (DECISIONS.md, "Scope"). |
| OQ-04 | Online parts services on by default? | No. Every provider is an opt-in plug-in behind `OKM_ENABLE_*` (DECISIONS.md, "Scope"). The live per-part lookup is still open (above). |
| OQ-05 | Freerouting interfaces | Command line first, with a local Java install or a configured container runtime. The headless job API comes later. Never bundled (DECISIONS.md, "Scope"). |
| OQ-06 | Schematic viewer | Delegates to a configured command or the OS handler (DECISIONS.md, "Spec defaults"). |
| OQ-07 | Eagle schematic conversion | Converted by OKM's own code, because kicad-cli has no schematic importer (decision log, "M12 library tools and imports"). |
| OQ-08 | Guidance content | A Claude Code plugin with skills, in `plugin/` (DECISIONS.md, "Scope"). |
| OQ-09 | `okm://` resources | Kept. Each resource template runs the matching read tool (decision log, "version control, the schematic viewer and resources"). |
| OQ-10 | Later-phase review checks | Implemented. Remaining gaps are reported in `not_checked` (decision log, "later review checks"). |
| OQ-11 | Feature-inventory gaps | Closed by the inventory comparison (`docs/coverage.md`). |
| OQ-13 | MCP 2026-07-28 final text | Re-checked (decision log, "MCP 2026-07-28 re-check"). |
| OQ-14 | Toolset profile handle | Stateless handle kept. Every tool is listed by default, and `OKM_EAGER_TOOLSETS=0` gives the starter kit (DECISIONS.md, "Protocol"). |
| OQ-15 | Call log shared on HTTP | Spec assumption (one log for the whole process). |
| OQ-16 | Cost of the live revision | Spec assumption (may be skipped when the caller did not ask for it). |
| OQ-17 | Resetting the seen-live latch | Spec assumption (only a restart resets it). |
| OQ-18 | Lock-file check before board writes | A lock file means KiCad holds the file: refuse, or make the change over IPC (DECISIONS.md, "File safety"). |
| OQ-19 | Backups | On by default, in the per-user data folder (DECISIONS.md, "File safety"). |
| OQ-20 | Project files while KiCad has the project open | Refused with `not_permitted` unless IPC covers the change (DECISIONS.md, "File safety"). |
| OQ-21 | Override for the open-in-KiCad refusal | None (DECISIONS.md, "File safety"). |
| OQ-22 | Plan/apply defaults | Spec assumption. |
| OQ-23 | `.okm/` inside the project | Kept. Large binary artefacts go to the per-user data folder (DECISIONS.md, "File safety"). |
| OQ-24 | KiCad 9 format for new libraries in KiCad 9 projects | Spec assumption (allowed). |
| OQ-25 | `save_board` and KiCad's format upgrade | Spec assumption (refused unless `allow_format_upgrade`). |
| OQ-26 | Credential-shaped arguments | Refused at any depth (decision log, "credentials"). |
| OQ-27 | Writing global library tables | Spec assumption (only inside `OKM_ALLOWED_ROOTS`). |
| OQ-28 | kicad-python licence | MIT, compatible with Apache-2.0 (DECISIONS.md, "Licence"). |
| OQ-29 | LGPL policy | Allowed if unmodified and installed separately (DECISIONS.md, "Licence"). Geometry uses pyclipper and rasterising uses resvg-py (decision log). |
| OQ-30 | psutil dependency | Spec assumption (used). |
| OQ-31 | Third-party algorithm credits | Constants derived from public sources (DECISIONS.md, "Spec defaults"). |
| OQ-32 | Analysis engine | Spec assumption (kicad-cli netlist, with OKM's file tracer as fallback). |
| OQ-33 | Unknown net names | Spec assumption (`not_found`). |
| OQ-34 | Connections in mid-span | Tests. |
| OQ-35 | Diagonal wires | Spec assumption (refused by default). |
| OQ-36 | Power-symbol reference format | Tests. |
| OQ-37 | Default label kind for `connect_to_net` | Spec assumption (`auto`). |
| OQ-38 | `duplicate_hierarchical_sheet` renumbering | Spec assumption. |
| OQ-39 | Rename rule in `update_pcb_from_schematic` | Spec assumption (footprints follow the symbols). |
| OQ-40 | File path for PCB tools that could be live-only | Spec assumption. |
| OQ-41 | `add_layer` with a stackup | Spec assumption (inserts default stackup rows). |
| OQ-42 | Default view for `render_board` | Spec assumption. |
| OQ-43 | Range of the DSN profile | Spec assumption. |
| OQ-44 | `run_drc` defaults | Spec assumption. |
| OQ-45 | Checks in `check_pcb_readiness` | Spec assumption. |
| OQ-46 | `refill_zones` on a closed board | Spec assumption. |
| OQ-47 | git dependency of `audit_via_nets` | Spec assumption. |
| OQ-48 | Verdict vocabulary | Spec assumption. |
| OQ-49 | JLCPCB assembly geometry | Spec assumption. |
| OQ-50 | Built-in CPL rotation corrections | Spec assumption. |
| OQ-51 | Cost model | Spec assumption. |
| OQ-52 | Part-number default in `check_bom_health` | Spec assumption. |
| OQ-53 | Default for overwriting exports | Spec assumption. |
| OQ-54 | Default fab house | Spec assumption. |
| OQ-55 | Datasheet URL sources | Spec assumption. |
| OQ-56 | Ground-net names for stitching vias | Spec assumption. |
| OQ-57 | `delete_trace` by net | Spec assumption (needs `confirm: true`). |
| OQ-58 to OQ-64, OQ-66, OQ-67 | KiCad and third-party facts (zone and net-class defaults, net-class patterns, ERC exclusions, Freerouting versions, IPC coverage, layer ids, lock-file names, Digi-Key lifecycle ids, NPTH layers) | Tests. |
| OQ-65 | `--variant` on kicad-cli 10 plots and position files | Supported. The flag is still probed per command. |
| OQ-68 to OQ-73 | Content still to be written (templates, requirements schema, part evidence, fab DFM table, baseline threshold, numeric constants) | Written during implementation. See the tool entries and `kicad/fab_houses.py`. |
| OQ-74 | KiCad features that only make sense interactively | Excluded. Each is recorded in `docs/coverage.md` with its reason. |
| OQ-75 | Standards data in an Apache-2.0 repository | Transcribed into `src/open_kicad_mcp/data/standards/` (DECISIONS.md, "Spec defaults"). Some tables are incomplete (decision log, "calculators"). |
| OQ-76 | IPC-2152 | Uses a published curve fit and always gives a warning (DECISIONS.md, decision log, "calculators"). |
| OQ-77 | Undocumented KiCad 10 tokens | Tests (round-trip against files that KiCad wrote). |
| OQ-78 | `run_editor_action` | Ships view-only, over IPC only (DECISIONS.md, "Scope"). |
| OQ-79 | `set_kicad_settings` while a KiCad is running | Stays strict (DECISIONS.md, "Spec defaults"). |
| OQ-80 | New optional dependencies | Approved (DECISIONS.md, "Licence"). |
| OQ-81 | HyperLynx export | Stays experimental (DECISIONS.md, "Spec defaults"). |
| OQ-82 | Tuning patterns on a live board | Falls back to grouped tracks (DECISIONS.md, "Spec defaults"). |
| OQ-83 | Backups for global library tables | Go to the per-user backup folder (DECISIONS.md, "Spec defaults"). |
| OQ-84 | Schematic importers other than Eagle | Eagle only for now. A kicad-cli importer is on the KiCad 11 watchlist. |
| OQ-85 | Approximate text metrics | Calibrated against kicad-cli output (DECISIONS.md, "Spec defaults"). |
