---
name: kicad-schematic
description: Use when drawing or changing a KiCad schematic through open-kicad-mcp. That covers creating a project or sheet, placing symbols, wiring pins, labels and power, hierarchical sheets and repeated channels, annotation, footprint assignment and part selection. Not for board layout (kicad-pcb) or for checking a finished design (kicad-review).
---

# Schematic design with open-kicad-mcp

Follow the kicad-basics rules: load toolsets, carry revisions, dry-run first. Schematic edits are always file edits. KiCad cannot take them while it has the sheet open, so ask the user to close the schematic editor first.

## The flow

1. **Project.** `create_project` for a new design, `open_project` for an existing one. Read `get_sheet_hierarchy` to see the sheets before you change any.
2. **Parts first, from libraries.** Find symbols with `search_symbols`, check pins with `get_symbol_info`, then place them with `add_schematic_component` or `batch_add_schematic_components`. Give each symbol its footprint as you place it. A symbol without one stops the board sync later.
3. **Connect by intent.** Use `connect_pins` or `batch_connect_pins` for pin-to-pin wires. Use `connect_to_net` and `batch_connect_to_net` to put a pin on a named net, and `add_power_symbol` for rails. Name every net that matters; unnamed nets make review hard. Put `add_no_connect` on every pin that is unused on purpose.
4. **Hierarchy.** Give each function block its own sheet with `add_hierarchical_sheet`, and use `import_sheet_pins` to create the parent's pins from the child's hierarchical labels. When one sheet file is used more than once (repeated channels), set each use's designators with `edit_schematic_component` and `sheet_instance_path`.
5. **Annotate, then assign.** `annotate_schematic` (dry run first) numbers the parts. `assign_footprints` suggests and applies footprints for any symbols that still lack one.
6. **Check as you go.** Run `validate_component_connections` and `find_single_pin_nets` after each wiring step. Run `run_erc` when a sheet is complete, and use `render_schematic` to look at the result. Fix the errors before you move on.

## Electrical habits

- Every IC power pin gets its own decoupling capacitor on the same sheet, drawn next to the pin it serves: typically 100 nF per pin plus bulk capacitance per rail.
- Every rail has exactly one source. Mark rails driven from off-sheet, connector or regulator outputs so ERC knows they are driven.
- Open-drain lines (I²C, resets, interrupts) need pull-ups. Every input needs a defined state.
- Mark a test point on every rail and on key signals.
- Label differential pairs with matching `_P`/`_N` (or `+`/`-`) suffixes, so the board can treat them as pairs.

Details and pitfalls: [reference/wiring-and-hierarchy.md](reference/wiring-and-hierarchy.md). Circuit practice: [reference/circuit-practice.md](reference/circuit-practice.md).
