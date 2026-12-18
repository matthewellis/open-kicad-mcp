# Rebuild scorecard

Can a design be rebuilt from scratch using only this server's tools, and does KiCad then see the same design? This file is the answer for 12 reference designs.

## How the test works

- **Library.** The designs are KiCad's own demos (gitlab.com/kicad/code/kicad, tag 10.0.6) and the project templates shipped with KiCad 10.0.6. They live outside the repo, at `~/projects/okm-reference-designs/`, with a `MANIFEST.md` giving each design's source, format versions, stated licence, size and difficulty. No design file is copied into this repo.
- **Harness.** `harness/rebuild/` (`uv run python -m harness.rebuild --library <dir> --out <dir> --design <name>`) does three things:
  - reads the original's files into plain data (`source.py`);
  - calls the server in-process, through `tests.helpers.Tools`, to make a new project (`schematic.py`, `board.py`);
  - compares the two with kicad-cli 10.0.6 (`compare.py`), in a private config folder with a timeout.
- **What the rebuild may use.** Only tool calls, with one exception: the symbol library file is written from the original's embedded `lib_symbols`, because authoring symbols is not under test here. Footprint libraries are made with `export_footprints_to_library` from the original board.
- **What is compared:**
  - **Netlist** (`sch export netlist`): nets are matched by their pin sets, so a net counts as equal when it joins the same pins. KiCad 10 names some nets differently from the stored originals (`{slash}` against `/`, `Net-(C3-Pad1)` against `Net-(C3-~-Pad1)`), so names are not compared.
  - **ERC and DRC** (`--severity-all`): counts by type. The original's project severities are copied with `set_check_settings`.
  - **Board items:** footprints matched by designator, with position, side, rotation, footprint and pad nets; track segments, arcs and vias matched end-to-end within 1 µm, with width, layer and net; zone outlines; the stackup.
- **Teardrops.** Teardrop zones are not drawn. KiCad's refill makes them again from the pads' teardrop settings.

## Results

Run on branch `impl/rebuild`, with KiCad 10.0.6. Columns:
- "orig → rebuilt" gives the number of violations kicad-cli reports on each.
- "tool failures" counts failed calls, excluding the severity calls that the harness retries without the rule names KiCad 10 no longer knows (B8).

| design | time (s) | netlist (nets equal / total) | footprints | tracks matched | vias matched | zones (same outline) | ERC orig → rebuilt | DRC orig → rebuilt | tool failures |
|---|---|---|---|---|---|---|---|---|---|
| ecc83 | 7.2 | equivalent (13/13) | 15/15 | 59/59 | 0/0 | 1/1 (1) | 6 → 0 | 2 → 2 | 0 of 124 |
| sonde_xilinx | 16.5 | equivalent (42/42) | 25/25 | 208/208 | 3/3 | 1/1 (1) | 31 → 0 | 1 → 0 | 0 of 306 |
| interf_u | 72.8 | equivalent (173/173) | 25/25 | 731/731 | 84/84 | 1/1 (1) | 22 → 0 | 3 → 2 | 0 of 957 |
| complex_hierarchy | 50.1 | equivalent (52/52) | 68/68 | 364/364 | 0/0 | 168/166 (31) | 40 → 0 | 0 → 3 | 0 of 619 |
| pic_programmer | 44.1 | equivalent (111/111) | 63/63 | 370/370 | 6/6 | 1/1 (1) | 44 → 0 | 41 → 6 | 0 of 613 |
| multichannel | 436.6 | equivalent (80/80) | 114/114 | 576/576 | 29/29 | 2/2 (6) | 42 → 4 | 103 → 17 | 0 of 1104 |
| microwave | 1.0 | no schematic | 4/4 | 0/0 | 0/0 | 0/0 (0) | - | 24 → 24 | 0 of 31 |
| stickhub | 210.8 | equivalent (47/47) | 94/94 | 1293/1293 | 87/87 | 5/5 (5) | 0 → 0 | 0 → 1 | 0 of 1655 |
| coldfire | 1421.2 | equivalent (278/278) | 160/160 | 2935/2935 | 253/253 | 3/3 (3) | 59 → 59 | 47 → 171 | 0 of 3650 |
| video | not run | | | | | | | | |
| tpl_raspberrypi_hat | 2.4 | equivalent (35/35) | 5/5 | 0/0 | 0/0 | 0/0 (1) | 43 → 29 | 14 → 9 | 0 of 93 |
| tpl_arduino_uno | 2.2 | equivalent (28/28) | 8/8 | 0/0 | 0/0 | 0/0 (0) | 39 → 26 | 10 → 6 | 0 of 78 |

Times are wall-clock times on a machine shared with other test runs. They include kicad-cli's checks. The final runs were at 7983606/f78ea17 and later, after the `route_trace` speed-up (026aa8e) and the B14 fix. coldfire ran before B17–B19 merged; see its note.

### Summary

- **Netlists:** 11 of 11 designs with a schematic are equivalent, every net matching by pins.
- **Footprints:** every footprint is present, with none moved and every pad net equal.
- **Copper:** every track, arc and via matches within 1 µm (6,322 track segments and arcs, 462 vias), and every zone outline is equal.
- **ERC:** no rebuild has an ERC violation that its original lacks. The rebuilds lack the originals' library-table warnings (`footprint_link_issues`, `lib_symbol_issues`), because the rebuild registers its own libraries.
- **DRC:** the remaining differences come from three open spec gaps (B15, B16, U5), a KiCad-side classification difference (microwave), and two items not traced (stickhub `silk_edge_clearance` 1; interf_u's original `copper_edge_clearance` 1, which the rebuild does not have).

### Per design

- **ecc83** is exact: 13/13 nets, 15 footprints, 59 tracks, the zone, and DRC 2 = 2. The original's 6 ERC warnings are `footprint_link_issues`, because its footprint libraries are not in a table.
- **sonde_xilinx** is exact: 42/42 nets, 25 footprints, 208 tracks, 3 vias.
  - DRC: the original's only item is a `lib_footprint_mismatch`.
  - The schematic names `Connector_Dsub:DSUB-25_Male_EdgeMount_P2.77mm`, which KiCad 10's library has dropped, so footprint ids come from the board (B2).
- **interf_u** is exact in netlist (173) and copper (731 tracks, 84 vias). The 2 `starved_thermal` match the original. The original's one `copper_edge_clearance` does not appear on the rebuild (not traced).
- **complex_hierarchy** is exact in netlist (52/52) and copper (364 tracks).
  - `ampli_ht.kicad_sch` is used twice. Its 32 designators are set per use (B11), and all match the original.
  - Zones: 166 in the original (1 copper zone and 165 teardrops), 168 after KiCad's refill, which draws the teardrops again.
  - DRC 0 → 3: `copper_edge_clearance` 2 come from a copper text with glyphs narrower than they are tall (B15), and `silk_over_copper` 1 from a user text moved on one instance (B16).
- **pic_programmer** is exact in netlist (111) and copper (370 tracks, 6 vias). The original's DRC 41 are all `lib_footprint_issues`. The rebuild's 6 are:
  - `clearance` 3 and `solder_mask_bridge` 1: copper texts with narrow glyphs (B15);
  - `silk_over_copper` 2: diode `K` user texts moved per instance (B16).
  - The earlier `starved_thermal` 4 went away once `min_resolved_spokes` was copied (B18).
- **multichannel** (the channel sheet is used four times; 5 sheets) is exact in netlist (80/80), footprints (114), copper (576 tracks, 29 vias) and all 6 zones, including the 4 placement rule areas (`placement`, sheet source).
  - 104 designators of the shared sheet were set per use (B11).
  - ERC: the 4 that remain are the original's own.
  - DRC: the original's own `clearance` 12, `silk_over_copper` 4 and `silk_edge_clearance` 1 are reproduced. Two original items do not appear:
    - `connection_width` 4 on the refilled GND zone (KiCad 10's refill);
    - `nonmirrored_text_on_back_layer` 1. R3's reference on B.SilkS is not mirrored on the original; the rebuild mirrors it, as KiCad does when a footprint goes to the back, and no tool sets a field's mirror (U5).
- **microwave** (board only; four `POLY` microwave shapes, all with designator `POLY`):
  - It needs `allow_duplicate_reference` (B12), `duplicate_names: "suffix"` (B13) and the source uuid in `written` (B13b).
  - All four shapes and pads now sit where the original has them. The same 8 polygon-to-pad contacts are reported, but KiCad classes 2 of them as `clearance` rather than `shorting_items` (clearance 2 → 4, shorting 6 → 4). These are touching shapes on a sub-nanometre boundary, after the export normalised them and the placement turned them back.
- **stickhub** (flat, 94 parts, 180 arcs, 5 zones) is exact after B17–B19: 47/47 nets, 94/94 footprints, 1,293/1,293 tracks and arcs, 87 vias, 5 zones. ERC 0 = 0. DRC 0 → 1 (`silk_edge_clearance`, not traced). Before the fixes it had 91/94 footprints, 1,289 tracks and DRC 0 → 43.
- **coldfire** (3 sheets, 4 copper layers) is exact in netlist (278/278), footprints (160), copper (2,935 tracks, 253 vias), zones (3) and stackup.
  - ERC 59 = 59 (`footprint_filter`, the original's own).
  - Its run predates B18, so DRC showed `text_height` 158 and `starved_thermal` 13. The original sets `min_text_height` 0.6 and `min_resolved_spokes` 1, against KiCad's defaults of 0.8 and 2.
  - Setting the six new `set_design_rules` keys on the rebuilt project with the original's values, then running DRC again, leaves 0 violations. The original's 47 are all `lib_footprint_mismatch`.
- **video** (8 sheets, 4 layers, 7,932 tracks, 808 vias) was not run. It is left as an optional long run (P1).
- **tpl_raspberrypi_hat** and **tpl_arduino_uno** are exact in netlist (35/35, 28/28) and footprints. Every ERC/DRC count is equal apart from the originals' library-table warnings.

## Gaps by tool

| tool | gap | status |
|---|---|---|
| `export_footprints_to_library` | crash on a field without `(at)` (B1); same-named footprints lost (B13); no source uuid in `written` (B13b) | fixed: 78389ae, ff27377, 24e88f9 |
| `update_pcb_from_schematic` | one unresolvable footprint blocked the sync (B2) | fixed: `skip_missing_footprints` |
| `set_stackup_layer` | no way to create a stackup (B3) | fixed: `create_stackup` |
| `initialize_library_tables` | refused whenever any KiCad ran (B4) | fixed: 657011f |
| all tools | arguments at their default value refused (B5) | fixed on impl/rebuild-fixes-pcb |
| `add_power_symbol` | no reference, no mirror (B7) | fixed: 48d23da |
| `set_check_settings` | refuses rule names KiCad 10 dropped; pin map not importable as `.kicad_pro` integers (B8) | fixed on impl/rebuild-gaps: retired names warn `retired_rule`; `pin_matrix` |
| kicad-cli environment | stock footprint libraries found by the server but not by kicad-cli (B9) | fixed on impl/rebuild-fixes-pcb |
| `refill_zones` | failed when KiCad made teardrops (B10) | fixed: 32b2c36 |
| `edit_schematic_component` | no per-use designator in a shared sheet (B11) | fixed: 9def2cb |
| `place_footprint` | refused a repeated designator (B12) | fixed: ff27377 |
| `sexpr` key log (all edit tools) | each edit pins a whole parsed board in memory (B14) | fixed: 901823d |
| `add_board_text` | one size for glyph height and width (B15) | fixed on impl/rebuild-gaps: `glyph_width` |
| `set_footprint_field_position` | cannot move a footprint's user texts (`fp_text user`) per instance (B16) | fixed on impl/rebuild-gaps: `user_text`, `user_text_uuid`; `mirror` for U5 |
| `export_footprints_to_library` | skipped back-side footprints with a turned or Y-offset 3D model (B17) | fixed: 00f2abe |
| `set_design_rules` | had no `min_text_height`, `min_text_thickness`, `min_resolved_spokes` and other keys (B18) | fixed: 00f2abe |
| `route_trace` | refused 1 nm segments (B19) | fixed: 00f2abe |
| `add_zone` | cannot mark a zone as a teardrop | open (minor: refill regenerates them) |
| `route_trace`, `add_via`, `add_zone`, `add_bus_entry` | cost grows with board size; no bulk form (P1) | `route_trace` sped up in 026aa8e (multichannel 1,520 s → 437 s, interf_u 299 s → 73 s); still one call per track |

## Bugs, with minimal reproductions

Each item has a minimal reproduction with our tools. Status is as of the last run on impl/rebuild. "Was" is the behaviour before the fix.

### B1. export_footprints_to_library crashed on a field without a place (fixed, 78389ae)
- **Tools:** `export_footprints_to_library`, and any turn or flip of such a footprint (`place()`/`flip()` in `kicad/board/footprint_model.py`).
- **Repro:** take a board footprint that carries `(property ki_fp_filters "CP_*")` with no `(at)`, as KiCad writes it (every footprint on ecc83's board), and call `export_footprints_to_library(board, library="Out.pretty", references=["C1"])`.
- **Was:** `internal_error` from `assert at is not None` in `_set_turn`.
- **Now:** the field is left alone. Regression test: `test_export_keeps_fields_without_a_place`.

### B2. update_pcb_from_schematic: one unresolvable footprint blocked the whole sync (fixed on impl/rebuild-fixes-pcb)
- **Repro:** sonde_xilinx: the schematic names `Connector_Dsub:DSUB-25_Male_EdgeMount_P2.77mm`, which KiCad 10's library no longer has. Call `update_pcb_from_schematic(dry_run=true)`.
- **Was:** `plan_blocked/footprint_library_resolution_failed`, nothing placed. KiCad warns and places the rest.
- **Now:** `skip_missing_footprints: true` skips such parts with a warning. The harness uses it.

### B3. No stackup on a new board, and no way to make one (fixed on impl/rebuild-fixes-pcb)
- **Repro:** `create_project`, then `set_stackup_layer(board, layer="F.Cu", thickness=0.035)`.
- **Was:** `not_found/stackup: The board file has no stackup section`. No tool wrote one.
- **Now:** `set_stackup_layer(create_stackup=true)` writes KiCad's default stackup first.

### B4. initialize_library_tables refused whenever any KiCad ran on the machine (fixed, 657011f)
- **Repro:** set `KICAD_CONFIG_HOME` to an empty private folder, start any KiCad elsewhere (another agent's sandbox is enough), then call `initialize_library_tables(mode="defaults")`.
- **Was:** `not_permitted/file_open_in_kicad: KiCad is running, and it writes its library tables again when it exits.` The refusal came and went with other agents' sandboxes: ecc83 passed and complex_hierarchy failed in the same hour.
- **Fixed** in 657011f: the refusal applies only while a KiCad uses the same config folder.

### B5. Arguments at their default value were refused (fixed on impl/rebuild-fixes-pcb)
- **Repro:** `add_board_graphic(kind="line", fill="none", ...)`.
- **Was:** `invalid_argument/property_not_applicable: A line has no fill.`

### B6. (withdrawn) set_schematic_page title
- Not a server bug: `title_block.title` is in the published schema. My schema dump removed every key named `title`, including this property. The harness now sets the title.

### B7. add_power_symbol: no reference and no mirror (fixed, 48d23da)
- **Repro:** `add_power_symbol(symbols=[{"x": 100, "y": 50, "net": "GND", "lib_id": "power:GND"}])` cannot be given `#PWR05`.
- **Was:** power designators were renumbered (#PWR01 became #PWR08, and so on), and a mirrored power symbol needed `batch_add_schematic_components`. Nets were unaffected.
- **Fixed** in 48d23da: `reference` and `mirror` are accepted, per item too. The harness now passes both.

### B8. set_check_settings: no import of the .kicad_pro pin map; old rule names refused (fixed on impl/rebuild-gaps)
- **Repro 1:** `set_check_settings(kind="erc", pin_map=...)` takes `"output/output": "error"` names, so the integer matrix in a `.kicad_pro` cannot be copied over as it is. Not exercised by the harness.
- **Repro 2:** pass the `erc.rule_severities` of any KiCad 9 demo project, such as ecc83.
- **Got:** `invalid_argument/unknown_rule: KiCad 10 has no ERC check named 'bus_label_syntax'`. `conflicting_netclasses`, `global_label_dangling`, `hole_near_hole`, `overlapping_pads` and `zone_has_empty_net` are refused the same way.
- **Expected:** KiCad 10 loads these projects and ignores the obsolete names. Suggest ignoring them with a warning; the error already lists `known_rules`, which the harness uses to filter.

### B9. The server finds stock footprint libraries that kicad-cli does not (fixed on impl/rebuild-fixes-pcb)
- **Repro:** ecc83 before the fix. `update_pcb_from_schematic` resolved `Capacitor_THT:...` from KiCad's stock folder with no table naming it; kicad-cli DRC then reported `lib_footprint_issues` (6).
- **Now:** kicad-cli gets KiCad's template tables, and ecc83's DRC matches the original (2 = 2).

### B10. refill_zones failed with readback_mismatch "zone None is missing" when KiCad made teardrops (fixed, 32b2c36)
- **Repro:** complex_hierarchy, whose pads have `(teardrops (enabled yes) ...)`. Rebuild its tracks and its one copper zone, draw none of the 165 teardrop zones, then call `refill_zones(board)`.
- **Was:** `readback_mismatch: The result does not match the request: zone None is missing. The board file was not changed.` This happened whether or not the original's teardrop zones were first copied as plain zones. The rebuilt board stayed unfilled, giving 25 `unconnected_items` in DRC against 0 on the original.
- **Cause:** kicad-cli's refill writes the teardrop zones it generates without a uuid, and the read-back (`_item_mismatch` in `kicad/board/access.py`) looked the zone up by `item_id`, which was None.
- **Fixed** in 32b2c36 (impl/refill-fix), with `tests/tools/routing/test_refill_teardrops.py`.
- **Now:** the refill keeps KiCad's teardrops; complex_hierarchy's DRC has no `unconnected_items`.
- **Related gap:** `add_zone` cannot mark a zone as a teardrop (`attr (teardrop (type padvia))`), so a teardrop zone cannot be copied as such.

### B11. No per-instance designator for a sheet used more than once (fixed, 9def2cb)
- **Repro:** complex_hierarchy uses `ampli_ht.kicad_sch` twice: R201.. in one instance and R301.. in the other. `add_schematic_component(reference=...)` and `edit_schematic_component` set one designator for all instances. No tool takes a sheet instance path for designators: `edit_hierarchical_sheet` and `set_component_variant` have `sheet_instance_path`, but neither sets a reference.
- **Got:** the only route is `annotate_schematic(scope="hierarchy", numbering="sheet_x100")`. Its order differs from the original's (rebuilt R312/R313 at the original's R306/R307), so the designators cannot match the original. The harness maps designators by sheet name and position to compare.
- **Fixed** in 9def2cb: `edit_schematic_component(reference, new_reference, sheet_instance_path="/B/")` sets one use's designator. The harness now annotates, then renames each use back to the original (through temporary designators, so that swaps within one use cannot clash).

### B12. place_footprint refused a designator the board already has (fixed, ff27377)
- **Repro:** microwave: four footprints all named `POLY` with designator `POLY` (KiCad's microwave shapes; mounting holes with `REF**` are the same). Call `place_footprint(board, footprint="lib:POLY", reference="POLY", ...)` twice.
- **Got:** `conflict/reference_exists: The board already has a footprint POLY.` KiCad allows repeated designators on a board (DRC reports them as `duplicate_footprints`, which can be ignored).
- **Was:** only 1 of microwave's 4 footprints could be rebuilt.
- **Fixed** in ff27377: `place_footprint(allow_duplicate_reference=true)` places it with a `duplicate_reference` warning. `set_footprint_field_position` then needs the footprint's `uuid` (by designator it is `ambiguous_target`, as it should be).

### B13. export_footprints_to_library could not keep footprints that share a name (fixed, ff27377 and 24e88f9)
- **Repro:** microwave's four footprints are all `POLY` but have different shapes. Call `export_footprints_to_library(board, library="X.pretty")`; with `name_from="reference"` it is the same, since all four are `POLY`.
- **Got:** "of several with one name, the first is saved", so three shapes are lost, and `references` cannot pick one because they share a designator.
- **Fixed** in ff27377: `duplicate_names: "suffix"` saves `POLY`, `POLY_2`, `POLY_3`, `POLY_4`.
- **B13b (fixed, 24e88f9):** before this fix, `written[]` gives only `reference`, `name` and `path`, not the uuid of the board footprint each file came from. With repeated designators a caller cannot tell which board footprint became `POLY_2`. The order of `written` is not the board's order: the harness matched them in board order and put `POLY` (pads at y +0.3048) where the original has a `y 0` shape, so 3 of 4 microwave shapes landed at the wrong anchor. 24e88f9 adds `uuid` to `written[]` and `skipped[]` and lists both in board order; the harness now matches by uuid.

### B14. Every edit kept a whole parsed board alive (memory leak, fixed, 901823d)
- **Found on:** multichannel. After 25 minutes the harness process had an 18 GB physical footprint, and the machine was 20 GB into swap. The run was stopped.
- **Cause:** `sexpr._KEY_LOG` (`kicad/sexpr.py`) is a module-level list of nodes whose key may have changed. `_log_key` appends the changed list, for example the board's top level when `route_trace` adds a segment. Each node links to its parent, so a logged node keeps its entire parsed tree alive after the call ends. The log is capped at 4096 entries, not by size.
- **Repro:** call `route_trace` in one process on interf_u's board (600 KB), with a different short GND segment each time. Every 10 calls, run `gc.collect()` and read RSS.

  | calls | RSS (MB) | entries in `_KEY_LOG` | distinct board trees it pins |
  |---|---|---|---|
  | 0 | 214 | 1 | 1 |
  | 10 | 434 | 11 | 11 |
  | 20 | 631 | 21 | 21 |
  | 30 | 866 | 31 | 31 |

  Clearing `_KEY_LOG` and collecting brings RSS back to 296 MB. That is about 21 MB per call for a 600 KB board, and about 50 MB for multichannel's 1.4 MB board. The worst case is 4096 parsed boards. Any long-running server process that makes many edits is exposed.
- **Not the cause:** the undo history, which is kept on disk.
- **Fixed** in 901823d: the key log now lives on the document. The harness's temporary workaround (clearing the log after each call) was removed.
- **Suggested fix:** keep the key log with the document it describes, so it is dropped with the tree, or hold weak references and skip dead ones in `key_changes`. A smaller count cap would also bound it, because an epoch bump only forces an index rebuild.

### B15. add_board_text has one size for glyph height and width (fixed on impl/rebuild-gaps: `glyph_width`)
- **Repro:** complex_hierarchy's copper text `"Complex hierarchy\nDemo"` has `(size 2.032 1.524)`, so its glyphs are narrower than they are tall. `add_board_text(size=...)` takes a single number used for both, so the text cannot be copied as it is.
- **Got:** with `size=2.032` the text is a third wider and crosses the board edge: 2 `copper_edge_clearance` errors in DRC that the original does not have. The design-settings `text_defaults` already has `text_size_x`/`text_size_y`, and the schematic's `font` has `size_x`/`size_y`.
- **Suggest:** optional `size_x`/`size_y` (or `width`/`height`) on `add_board_text` and the board-text edit tools.

### B16. No tool moves a footprint's own user text on one board instance (fixed on impl/rebuild-gaps: `set_footprint_field_position(user_text=...)`)
- **Repro:** on pic_programmer, D7 and the other `Diode_THT:D_DO-35_SOD27_P7.62mm_Horizontal` diodes each carry a silkscreen user text `K` (`fp_text user "K"`). The board author moved it on D7 to `(1.2, -0.7)`; the library places it at `(0, -1.8)`. `export_footprints_to_library` saves one file per footprint name (the first instance), and `set_footprint_field_position` moves fields (`Reference`, `Value`, named properties) but not `fp_text user` items.
- **Got:** the rebuilt D7's `K` sits at the library place, over a pad of a neighbour: `silk_over_copper` on pic_programmer (D7, D11) and complex_hierarchy (D202). These are not in the originals.
- **Suggest:** let `set_footprint_field_position` (or a sibling) address a footprint's user texts by index or text, or let `export_footprints_to_library` save per-instance variants on request.

### B17. export_footprints_to_library skipped back-side footprints whose 3D model is offset in Y or turned about X or Y (fixed, merged in 00f2abe)
- **Repro:** stickhub. Call `export_footprints_to_library(board="StickHub.kicad_pcb", references=["U2", "Y1", "C38"], library="x.pretty", duplicate_names="suffix")`.
- **Got:** all three are in `skipped` with `reason: model_transform`: "Cannot flip U2, because its 3D model has a Y offset or an X or Y rotation." The call still succeeds, and `written` is empty for them.
- **Effect:** the three parts cannot be placed from the exported library (`place_footprint`: `not_found`). The rebuild has 91 of 94 footprints, plus 3 ERC `footprint_link_issues` and dangling tracks at those pads.
- **Suggest:** when normalising, mirror the model's offset and rotation the way KiCad's flip does, rather than refusing. Or offer `normalise: false` per item, so the footprint can be saved as it is on the board.

### B18. set_design_rules could not set several board minimums that projects use (fixed, merged in 00f2abe)
- **Repro:** stickhub's `.kicad_pro` has `min_text_height: 0.4`, `min_text_thickness: 0.1`, `min_resolved_spokes: 2`, `min_connection`, `min_groove_width`, `solder_mask_to_copper_clearance`, `max_error`, `allow_microvias` and `allow_blind_buried_vias`. `set_design_rules` accepts only the 11 keys in its table.
- **Got:** the rebuilt project keeps KiCad's default `min_text_height` (0.8 mm), so DRC reports 34 `text_height` warnings that the original does not have.
- **Now:** six keys were added (`min_text_height`, `min_text_thickness`, `min_connection`, `min_groove_width`, `solder_mask_to_copper_clearance`, `min_resolved_spokes`). On coldfire's rebuild, setting them removes all 171 extra DRC items (158 `text_height`, 13 `starved_thermal`). `max_error`, `allow_microvias` and `allow_blind_buried_vias` are still not settable.

### B19. route_trace refused a 1 nm track that KiCad boards contain (fixed, merged in 00f2abe)
- **Repro:** stickhub has `(segment (start 144.391064 95.737258) (end 144.391064 95.737259) ...)`. `route_trace` with those points returns `invalid_argument/zero_length`, because `check_path` treats a distance up to `SAME_MM` as the same point.
- **Effect:** 4 of stickhub's 1,113 segments cannot be copied. Their absence gives `track_dangling` warnings where they joined other tracks. Such slivers are usually left by an interactive router, and KiCad's own cleanup removes them, so refusing them is defensible; it should be a documented choice.

### P1. route_trace costs O(board) per track, and nothing adds tracks in bulk (performance; improved in 026aa8e)
- **Spec:** no list form of `route_trace`, no batch track creation, and no multi-item board transaction (`batch_edit_board_items` only edits existing items). A user rebuilding or importing a routed board must make one call per segment.
- **Measured:** about 0.43 s per `route_trace` on interf_u's board (730 tracks, 600 KB), with a full pytest run on the machine; 0.04 s on ecc83's.
- **Profile (cProfile, 5 calls):**

  | Share of time | Where it goes |
  |---|---|
  | 74% | two full `sexpr.parse` runs per call: `_read_file` before the plan, then `BoardDoc.parse` of the bytes for the pre-write read-back in `prepare_board_file` |
  | 18% | `contact.refuse_contact`: `ContactIndex.__init__` builds copper shapes for every footprint and track on each call (`copper_of`, `_footprint_copper`) |
  | 8% | the rest |

- **Cost:** a rebuild of N tracks is O(N × board size). video (7,932 tracks) takes about 50 min of `route_trace` alone.
- **Suggestions:**
  - a `tracks: [...]` list form of `route_trace` (one transaction, one parse, one contact index);
  - cache the parsed board by file revision between calls;
  - build the contact index only near the new track's box.
- `add_zone` (0.5–0.7 s per call), `add_via` (0.45 s) and `add_bus_entry` (0.3–0.5 s) show the same pattern.
- **Since 026aa8e** (parse once per call, contact checks near the new copper only), whole rebuilds are 3–4× faster: interf_u 299 s → 73 s, complex_hierarchy 181 s → 50 s, multichannel 1,520 s → 437 s. coldfire (2,935 tracks) still takes 24 min, and video (7,932) was not run. A list form of `route_trace` is still the open suggestion.

## Untested or unexplained

- **U1 (harness artefact, resolved).** `lib_symbol_mismatch` on symbols with hidden pin names (interf_u JP1/D1/D2; both templates). The harness wrote its symbol libraries with KiCad 9's header (`version 20241209`) around KiCad 9.0+ syntax (`(pin_names (hide yes))`). With that header KiCad 10 reads the library symbol differently from the embedded copy. With KiCad 10's header (20251024) the warning goes away (interf_u: 3 → 0). The harness now writes 20251024. Runs made before this change show the warning.
- **U2.** `set_check_settings(pin_map=...)` was not exercised. None of the originals changes the default pin map in a way the harness copies.
- **U3 (resolved).** The extra `starved_thermal` items (pic_programmer 4, coldfire 13, sonde_xilinx 1) came from `min_resolved_spokes`, not from zone thermal settings. The originals set it to 1, and a new project gets KiCad's default of 2. With the B18 keys copied they are gone.
- **U4.** Not covered (video, the only design with 808 vias and 8 sheets, was not run) by any design in the library: differential pairs, length tuning, blind/buried and micro vias, net ties, groups, dimensions, images, design blocks, variants, jobsets. Live (IPC) editing was not used: every call went through files.
- **U5 (fixed on impl/rebuild-gaps: `set_footprint_field_position(mirror=...)`).** No tool sets a footprint field's mirror flag. Placement mirrors back-side text as KiCad does, so a design that left a back-side field unmirrored (multichannel R3, flagged by KiCad as `nonmirrored_text_on_back_layer`) cannot be copied as it is.
- **U6.** Footprints and symbols were not authored from scratch. Symbol libraries come from the embedded copies, and footprints from `export_footprints_to_library`.
