---
name: kicad-pcb
description: Use when laying out a KiCad board through open-kicad-mcp. That covers board outline and layers, stackup, net classes and design rules, bringing parts in from the schematic, placement, routing tracks, vias and differential pairs, length tuning, copper zones and refill. Not for drawing the schematic (kicad-schematic), pre-fab sign-off (kicad-review) or fab outputs (kicad-manufacture).
---

# Board layout with open-kicad-mcp

Follow the kicad-basics rules first. Board edits go live when KiCad has the board open (one undo step per call, unsaved until `save_board`). Otherwise they go to the file, and only when KiCad provably does not hold it.

## The order that works

Each step constrains the next, so don't skip ahead.

1. **Stackup and layers.** `set_board_layers` (dry run first) sets the copper count. `get_board_stackup` shows the stackup. On a new board with none, pass `create_stackup: true` to `set_stackup_layer` once, then set thicknesses and materials to the fab's real build.
2. **Rules before copper.** `set_design_rules` sets the fab's minimums. `create_netclass` and `assign_net_to_class` set widths, clearances and via sizes per class (power, signal, pairs). `set_predefined_sizes` offers the widths you mean to use, and `set_custom_rules` covers the rest. For impedance-controlled nets, size the geometry with `calc_transmission_line` against the stackup, and keep it in `set_tuning_profile`.
3. **Outline and fixed features.** `set_board_outline`, `add_mounting_hole` and connectors at their mechanical positions. Lock what must not move with `edit_footprint` (`locked: true`).
4. **Bring parts in.** `update_pcb_from_schematic` with `dry_run: true`, read the plan, then apply it with `expected_plan_revision`. If some library footprints no longer exist, `skip_missing_footprints: true` places the rest and lists the skipped ones. Fix those and sync again.
5. **Place.** Connectors and mechanical parts first, then the main ICs, then their support parts. `plan_placement` gives a first grouping, and `place_decoupling_caps` puts capacitors at their IC. Check with `check_courtyard_overlaps`, `get_ratsnest` and `score_placement` before routing.
6. **Route.** Critical nets first (clocks, pairs, power), then the rest. Read pad positions with `get_footprint_pads`, plan each path around other copper, and send whole routes together: `route_path` takes many routes in one call, each a list of points, with a via wherever a point names a new layer, and adds all or none (`dry_run: true` checks a large batch first). Don't send one `route_trace` per segment: each call is a round trip, so a board takes hundreds. `route_pad_to_pad` joins two pads simply, and `route_differential_pair` draws pairs. On a simple board, route power and critical nets by hand, then let `autoroute` do the rest (`check_freerouting` first) and check its result with DRC. Match lengths with `set_tuning_pattern` after the run is routed.
7. **Zones, then refill.** `add_zone` for planes and pours, `add_stitching_vias` for ground, then `refill_zones`. Zones are only right after a refill.
8. **Check.** Save if live, then `run_drc` and fix, and repeat until clean or until every remaining item is a reasoned exclusion. Hand over to kicad-review.

## Habits

- After each step, read back (`get_board_info`, `list_footprints`, `query_traces`) instead of assuming.
- Dry-run every bulk tool: `batch_edit_board_items`, `delete_board_items`, `cleanup_tracks`, `set_teardrops`, `add_stitching_vias`.
- Board-only parts that share a designator (art, shapes, fiducials) need `allow_duplicate_reference: true` on `place_footprint`. Address them by `uuid` afterwards.

Details: [reference/setup-and-rules.md](reference/setup-and-rules.md), [reference/placement.md](reference/placement.md), [reference/routing-and-zones.md](reference/routing-and-zones.md).
