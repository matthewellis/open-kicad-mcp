# Circuit practice to build into the schematic

The board can only be as good as the schematic it comes from. Decide these points while drawing.

## Power

- **One source per rail.** Name each rail by its voltage (`+3V3`, `+5V`), not by a function, and use the name consistently on every sheet.
- **Decoupling.** Put one small capacitor (typically 100 nF X7R) at each IC power pin, and one bulk capacitor (1–10 µF or more) per rail near where it enters a block. High-speed parts often want a third, smaller value. Draw each capacitor next to the pin it serves, so placement follows. `audit_decoupling` and `audit_power_rails` check this.
- **Regulators.** Input and output capacitors as the datasheet specifies (value, dielectric, ESR range). Add a test point and, for debug, a 0 Ω link or jumper where a rail can be broken.
- **Protection.** Reverse-polarity and over-current protection on external power inputs, and ESD protection on connectors a user touches.

## Ground

- Use one ground net unless the design truly needs separate domains (isolated supplies, precise analogue). Separate grounds join at one deliberate point (a net tie or 0 Ω), so the board does not join them by accident.
- Every signal needs a return path. Keep that in mind for connectors: give fast signals ground pins beside them.

## Signals

- **Defined states.** Pull-ups or pull-downs on open-drain lines, resets, enables and boot-mode pins. `audit_connections` checks I²C and active-low resets.
- **Differential pairs.** Name the halves `NAME_P`/`NAME_N` (or `NAME+`/`NAME-`). Series and termination resistors as the interface requires.
- **Series resistors** (22–33 Ω) on fast single-ended clock and data lines near the driver reduce ringing; draw them at the driver.
- **No floating inputs.** Tie unused op-amp and logic inputs as the datasheet says, and flag truly unused pins with no-connects.

## Requirements first

Record the design's targets with `set_design_requirements`: supply ranges, currents, interfaces, fab class. `check_design_requirements` compares the design with them later, so reviews have something to measure against.
