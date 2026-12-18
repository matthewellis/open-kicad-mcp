# Stackup, rules and net classes

## Stackup first

- Ask the user which fab and build they target. A stackup is a promise about thickness, dielectric and copper weight, and impedances depend on it.
- `set_board_layers` (dry run, then apply) sets the copper count and optional user layers. Removing layers that carry items needs `delete_items`, so check the plan first.
- A new board may have no stackup section. `set_stackup_layer` with `create_stackup: true` writes KiCad's default stackup for the board's layer count. Then set each row: `thickness`, `material`, `epsilon_r` and `loss_tangent` from the fab's data.
- `get_board_stackup` with `expected` compares the board with the intended build and flags differences.
- Four layers (signal, ground, power or ground, signal) is the usual floor for anything with fast edges: every signal layer gets an adjacent reference plane.

## Board-wide minimums

`set_design_rules` writes the fab's capability: clearance, track width, via diameter and annular ring, hole sizes, hole-to-hole, copper-to-edge, silk clearance, text size. Use the fab's numbers with a margin, not the bare limits. `audit_manufacturing` and `validate_for_manufacturing` compare against a fab profile later.

## Net classes

- Make classes by function: `Default`, `Power` (wide), `HighCurrent`, a class per impedance-controlled interface, and any high-voltage group. `create_netclass` sets `track_width`, `clearance`, `via_diameter`, `via_drill` and, for pairs, `diff_pair_width` and `diff_pair_gap`.
- `assign_net_to_class` assigns nets by exact name or `pattern`. Check the result with `get_netclasses`, which lists the board nets each class matches.
- Size power tracks for their current with `calc_track_current`, and vias with `calc_via` (several vias in parallel for high current).
- `set_predefined_sizes` fills KiCad's width and via pick lists, so manual routing in KiCad uses the same sizes.

## Impedance and tuning

- Compute trace geometry with `calc_transmission_line` (microstrip or coupled microstrip on outer layers, stripline inside) using the stackup's dielectric height and εr. Put the result into the net class.
- On KiCad 10, `set_tuning_profile` stores per-layer geometry and propagation delay. `compute_from_stackup` derives it, and the board must have a stackup. Link a class to it with `create_netclass` (`tuning_profile`).

## High voltage and creepage

`set_voltage_clearance_rules` generates clearance and creepage rules between net classes from a voltage table, as a managed block in the custom rules file. Use it for mains, isolated supplies and anything above about 30 V. It is no substitute for the safety standard that applies to the product, so confirm the distances against it.

## Custom rules

`set_custom_rules` writes named rules in KiCad's rule language (validated before writing), for example extra clearance around a switching node, or a minimum width on a layer. `get_custom_rules` reads them back with syntax errors located. `set_layer_constraints` is the shortcut for per-layer minimums.
