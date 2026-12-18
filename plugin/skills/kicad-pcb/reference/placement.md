# Placement

## Getting parts onto the board

- `update_pcb_from_schematic` is KiCad's "Update PCB from Schematic" as plan and apply. Read the plan's `status` and its conflicts before you apply it. Useful options:
  - `skip_missing_footprints`: place what resolves, and list parts whose footprint no library has (warning, counter `skipped_missing_footprint`). Fix those footprints and sync again, rather than leaving them out.
  - `delete_unused_footprints`: remove board parts that left the schematic. Off by default, so leave it off unless the user asked.
  - `allow_routed_pad_changes`: only when you accept that routed pads move or change.
- Board-only items with no symbol (logos, test coupons, fiducials, shapes) come from `place_footprint`. Several with one designator need `allow_duplicate_reference: true`.
- A board with existing parts that need new library versions: `update_footprints_from_library`, dry run first.

## Order and grouping

1. Fixed by mechanics: connectors, mounting holes, switches, LEDs that line up with a case. Lock them.
2. The main ICs, oriented to shorten their busiest connections.
3. Support parts around each IC: decoupling capacitors first, on the same side and as close to the pins as possible, then crystals, terminations and feedback networks.
4. Power stages grouped tightly with short, wide loops. Keep switching nodes small and away from sensitive analogue parts.

Tools:
- `plan_placement` (dry run) groups parts after a sync, or refines an existing layout by connectivity.
- `place_decoupling_caps` lines up named capacitors beside an IC.
- `move_footprint`, `rotate_footprint`, `flip_footprint` and `set_footprint_placements` (many at once, all or nothing).
- `align_footprints` lines up rows.
- Repeated channels: `generate_placement_rule_areas` gives each channel an area. Lay out one channel, then `replicate_layout` copies it.

## Check before routing

- `check_courtyard_overlaps` finds collisions and parts outside the outline, and can test positions before you move.
- `get_ratsnest` shows the airwires and their lengths; long or crossing airwires mean the placement isn't finished.
- `score_placement` gives a score with named deductions. Use it to compare alternatives, not as the goal.
- `render_board` gives a picture; look at it.

## Footprint hygiene

- Every footprint needs a courtyard, a fab outline and a reference. Silk must not sit on pads. `set_footprint_field_position` moves designators clear.
- Check pad-to-pin numbering for any footprint you made or swapped: `get_footprint_pads` against the symbol's pins.
- Keep thermal pads, exposed pads and heavy parts in mind for assembly: paste reduction on large pads, and symmetric pads on small passives to prevent tombstoning.
