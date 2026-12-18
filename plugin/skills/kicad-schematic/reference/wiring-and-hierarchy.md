# Wiring, labels and hierarchy

## Placing parts

- `search_symbols` searches every registered library, by name, value, keywords or part number. `get_symbol_info` shows the units and pins, so check pin numbers and types before wiring.
- Multi-unit parts (dual op-amps, logic gates) are placed one unit at a time with `unit`. Remember the power unit, whose pins are often hidden. It still needs decoupling and a rail.
- Place on the 1.27 mm (50 mil) grid. Wires snap to pin ends only on that grid. `lint_schematic_offgrid` finds strays.
- `batch_add_schematic_components` and `batch_connect_pins` are one write each. Prefer them to many single calls on large sheets.

## Connections

- A wire must end exactly on a pin end, a wire end or a junction. `get_pin_connections` shows what a pin really touches. `fix_connectivity` (dry run first) snaps near-miss wire ends.
- Labels connect by name. A local label joins nets on one sheet, a global label joins them everywhere, and a hierarchical label joins a sheet pin. Use the narrowest scope that works.
- Power symbols are global by name. `add_power_symbol` takes `designator` to keep a given `#PWR` number, and `mirror`.
- `get_net_connections` and `list_schematic_nets` show which pins share a net. `find_shorted_nets` finds two names on one net, usually a label typo or a stray wire.
- Buses: `add_schematic_bus`, `add_bus_entry`, `connect_pins_to_bus`. Bus members still need labels with member names.

## Hierarchy and repeated channels

- `add_hierarchical_sheet` creates or reuses the child file. Pins on the sheet box must match hierarchical labels in the child: `import_sheet_pins` adds missing pins, and `validate_sheet_pins` reports mismatches.
- A sheet file used several times gives each use its own designators. `annotate_schematic` numbers them, for example per sheet with `numbering`. To set a particular use's designator, call `edit_schematic_component` with `new_reference` and `sheet_instance_path` (the readable `/ch2/` form or the UUID path). Without `sheet_instance_path`, a new designator is written to every use, and KiCad then reports duplicates (warning `reference_shared_across_uses`).
- Pin, net and analysis tools also take `sheet_instance_path` when a reference alone is ambiguous.

## Footprints and parts

- `assign_footprints` with `action` set to suggest proposes footprints from each symbol's filters and pin count. Apply only choices you have checked: the pad numbering must match the symbol's pin numbers.
- Record sourcing decisions with `qualify_part`, then `set_part_selection`, which writes manufacturer, MPN and supplier fields with evidence. Search the local catalogue with `search_jlcpcb_parts` when assembling at JLCPCB.

## Layout of the drawing

- Signal flow left to right, power at the top, ground at the bottom. Keep labels and values readable: `check_schematic_overlaps`, `check_schematic_legibility`, `autoplace_schematic_fields`.
- Use `render_schematic` to look at a sheet after big edits. A picture catches what lists do not.
