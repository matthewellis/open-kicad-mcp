# Reading checks and choosing fixes

## ERC

| Finding | Usual cause | Fix |
|---|---|---|
| pin not connected | a wire that stops short, a missing label, an unused pin | `get_pin_connections`; wire it, or `add_no_connect` if unused on purpose |
| power pin not driven | a rail with no source symbol on it | add the source (regulator output, connector) or a power-flag symbol where a rail enters from outside |
| conflicting pin types | outputs tied together, wrong pin type in a symbol | fix the circuit; correct the library symbol if its pin type is wrong |
| label not connected / single pin net | a typo in a label, a label off its wire | `find_single_pin_nets`, `get_net_connectivity` |
| duplicate references | repeated sheet with one designator for all uses | `annotate_schematic`, or `edit_schematic_component` with `sheet_instance_path` |
| symbol differs from library | edited embedded symbol or old library | `update_symbols_from_library` (dry run) if the library is right |

## DRC

| Finding | Meaning | Fix |
|---|---|---|
| unconnected items | routing not finished, or a zone not filled | route it; `refill_zones`; check the zone's net and island removal |
| clearance / shorting items | copper too close or touching another net | move or reroute; never shrink the rule to pass |
| copper edge clearance | copper too near the outline | pull copper in; check zone clearance to the edge |
| starved thermal | a thermal relief with too few spokes connected | adjust `spoke_width`/`thermal_gap` on the zone, move the via, or use a solid connection where heat allows |
| silk over copper / silk clipped | legend on pads | `set_footprint_field_position`; the fab clips silk from pads anyway, but read it |
| courtyards overlap | parts too close for assembly | move them; `check_courtyard_overlaps` to test positions |
| footprint library issues | board footprint differs from, or is missing in, the library | `update_footprints_from_library`, or register the library |
| parity issues | board and schematic disagree | `update_pcb_from_schematic`; back-annotate with `backannotate_footprints` if the board is right |

## Audits

- `audit_decoupling`: power pins whose net has no capacitor. Add one at the pin, don't just add one somewhere on the net.
- `audit_power_rails`: missing bulk capacitance or test points per rail.
- `audit_connections`: I²C lines and active-low resets without pull-ups.
- `check_bom_health`: parts lacking value, footprint or part number.
- `audit_manufacturing`: track widths, drills and clearances against the chosen fab's capability, without running DRC.

## Exclusions and severities

- `manage_exclusions` takes violations exactly as `run_erc`/`run_drc` returned them. Give `comment` with the reason ("net tie by design", "test coupon"). `include_exclusions` on the checks lists them for audit.
- `set_check_settings` changes a rule's severity for the whole project. KiCad 10 dropped some older rule names; the error lists `known_rules`.

## Placement and copper checks between full runs

`check_clearance` measures one gap, `check_courtyard_overlaps` and `check_placement_clearance` test placements, and `audit_via_nets` compares vias with an earlier version. They are quick, but only DRC is the final word.
