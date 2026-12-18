# Engineering calculators

SPDX-License-Identifier: Apache-2.0

## Domain intro

**Purpose.** These tools reimplement, headlessly, the engineering calculators that KiCad ships as the GUI-only "Calculator Tools" application: track width and current, via electrical and thermal properties, transmission-line impedance, E-series resistor solving and colour codes, regulator feedback resistors, RF attenuators, fusing current, wavelength and propagation delay, and the reference tables for electrical spacing, board classes, wire gauges and galvanic compatibility. They let an AI client size a track, pick a divider or check an impedance target without a person at the GUI.

They are **pure Python**. They read no design files, need no KiCad installation, no kicad-cli and no IPC, and make no network calls. Every formula comes from a public standard or textbook named in the tool entry and in `03-algorithms.md` (A-CALC-01 to A-CALC-09). None is taken from KiCad's calculator source. The harness checks them against this spec.

**Toolset in this file:** `calculators` (9 tools, not in the starter kit; load with `load_toolset`). Every tool is mode class `read`, so all of them are visible in every operating mode, including `readonly`.

| Tool | Access | Mode class | Covers |
|---|---|---|---|
| `calc_track_current` | read | read | F-CALC-TW-001 |
| `calc_via` | read | read | F-CALC-VIA-001 |
| `calc_transmission_line` | read | read | F-CALC-TL-001 |
| `calc_resistor` | read | read | F-CALC-ESER-001, F-CALC-CC-001 |
| `calc_regulator` | read | read | F-CALC-REG-001 |
| `calc_attenuator` | read | read | F-CALC-ATT-001 |
| `calc_fusing_current` | read | read | F-CALC-FUSE-001 |
| `calc_propagation` | read | read | F-CALC-WAVE-001 (plus track length and delay) |
| `lookup_reference_table` | read | read | F-CALC-SP-001, F-CALC-BC-001, F-CALC-CABLE-001, F-CALC-GALV-001 |

### Domain conventions

#### K1. Units
- Lengths in **mm**, as everywhere in OKM. Copper and plating thicknesses in **µm** (`*_um` fields). Board thickness and via length in mm.
- Temperatures in **°C**; temperature rises in **K** (numerically equal to °C differences).
- Current in A, voltage in V, resistance in Ω, power in W, frequency in Hz, time in s; capacitance is reported in pF, inductance in nH, delay in ps and ps/mm, attenuation in dB.
- Copper weight may be given as `copper_oz` instead of a thickness. It is converted with 1 oz/ft² = 34.8 µm (1.37 mil), the nominal value commonly listed for 1 oz copper. A caller who wants a different nominal passes the thickness directly. Giving both is `invalid_argument` (`reason: conflicting_inputs`).
- Material defaults: copper resistivity ρ20 = 1.7241 × 10⁻⁸ Ω·m at 20 °C and temperature coefficient α = 0.00393 K⁻¹ (IEC 60028 annealed copper standard); copper thermal conductivity 401 W/(m·K); copper melting point 1083 °C. Each default can be overridden by an input field and is echoed in the output `assumptions` object.

#### K2. Output shape
Every result has:
- the computed quantities, each a number in the unit named by its field suffix;
- `inputs`: the normalised inputs actually used (after unit conversion and defaults);
- `assumptions`: material constants and model choices (for example `model: "hammerstad_jensen_1980"`);
- `warnings: [{code, message}]`: validity-range and plausibility warnings (K3);
- `method`: the algorithm ID (`A-CALC-nn`) and the named source.

Numbers are returned as IEEE doubles, unrounded. A `display` object gives each main quantity rounded to 4 significant figures for human reading. Tests compare the unrounded values within the tolerance stated by the scenario.

#### K3. Validity ranges
Each formula has a published validity range (stated in A-CALC). Inputs outside it still compute, but add a warning `outside_validity_range` naming the parameter, its value and the range. Physically impossible inputs (non-positive dimensions, gap or clearance that makes geometry overlap, εr < 1, a target that no geometry can reach in synthesis) fail with `invalid_argument` and a `reason`.

#### K4. Synthesis
Tools that solve for a dimension (track width for a current, line width for a target impedance, resistor for a target voltage) use bisection on a monotonic interval documented per algorithm, to a relative tolerance of 1 × 10⁻⁹ or 200 iterations. If the target is outside the reachable interval the call fails with `invalid_argument` (`reason: target_unreachable`, `reachable: {min, max}`).

#### K5. No side effects
No calculator writes files, contacts KiCad or the network, or keeps state between calls. Results are deterministic for the same inputs and server version.

---

## Inventory-derived additions

All nine tools below are inventory-derived (KiCad's Calculator Tools are GUI-only in 9 and 10). Phase **M11**. Scenarios are `SC-INV-CALC-001` onwards in `04-acceptance-scenarios.md`.

### `calc_track_current`
- **Toolset:** `calculators` · **Mode class:** read · **Access:** read
- **Annotations:** readOnlyHint true, destructiveHint false, idempotentHint true, openWorldHint false
- **Purpose:** Size a PCB track for a current, or find the current a track can carry, for a given temperature rise using the IPC-2221 conductor-sizing chart equation; also report the track's resistance, voltage drop and power loss.
- **Input:**

  | Field | Type | Req | Default | Notes (units) |
  |---|---|---|---|---|
  | `mode` | enum `width_for_current` \| `current_for_width` | yes | | |
  | `current` | number > 0 | for `width_for_current` | | A |
  | `width` | number > 0 | for `current_for_width` | | mm |
  | `copper_thickness_um` | number > 0 | no | 35 | µm; or `copper_oz` |
  | `copper_oz` | number > 0 | no | | converted at 34.8 µm per oz (K1) |
  | `temperature_rise` | number > 0 | no | 10 | K |
  | `ambient` | number | no | 25 | °C |
  | `layer` | enum `external` \| `internal` | no | `external` | selects k (A-CALC-01) |
  | `length` | number > 0 | no | | mm; enables resistance, drop and loss |
  | `resistivity` | number > 0 | no | 1.7241e-8 | Ω·m at 20 °C |
  | `temperature_coefficient` | number | no | 0.00393 | K⁻¹ |

- **Output:** `width` (mm), `current` (A), `cross_section_mm2`, `cross_section_mil2`, `conductor_temperature` (°C = ambient + rise), and when `length` is given: `resistance` (Ω at conductor temperature), `voltage_drop` (V), `power_loss` (W); plus `inputs`, `assumptions`, `warnings`, `method`, `display` (K2).
- **Side effects:** none.
- **Errors:** `invalid_argument` (missing `current`/`width` for the mode; non-positive values; both `copper_thickness_um` and `copper_oz`).
- **KiCad versions:** independent of KiCad; pure Python (A-CALC-01). No capability needed.
- **Aliases:** none
- **Phase:** M11
- **Covers:** F-CALC-TW-001
- **Notes:** IPC-2221's chart covers currents up to 35 A, rises of 10–100 K and cross-sections up to 700 mil²; outside that a warning `outside_validity_range` is added (A-CALC-01). IPC-2152 has no closed-form equation and is not implemented; the output `assumptions.standard` is `"IPC-2221B"`.
- **Scenarios:** SC-INV-CALC-001, SC-INV-CALC-002, SC-INV-CALC-003

### `calc_via`
- **Toolset:** `calculators` · **Mode class:** read · **Access:** read
- **Annotations:** readOnlyHint true, destructiveHint false, idempotentHint true, openWorldHint false
- **Purpose:** Electrical and thermal properties of a plated through via: barrel resistance, voltage drop and power at a current, thermal resistance, an IPC-2221-based current estimate, parasitic capacitance and inductance, characteristic impedance and the rise-time degradation it causes.
- **Input:**

  | Field | Type | Req | Default | Notes (units) |
  |---|---|---|---|---|
  | `hole_diameter` | number > 0 | yes | | finished hole, mm |
  | `plating_thickness_um` | number > 0 | no | 25 | µm |
  | `length` | number > 0 | no | 1.6 | via length (usually board thickness), mm |
  | `pad_diameter` | number > 0 | no | | mm; needed for capacitance |
  | `antipad_diameter` | number > `pad_diameter` | no | | clearance hole in planes, mm; needed for capacitance |
  | `er` | number ≥ 1 | no | 4.5 | relative permittivity of the board |
  | `current` | number ≥ 0 | no | 1 | A |
  | `temperature_rise` | number > 0 | no | 10 | K, for the current estimate |
  | `ambient` | number | no | 25 | °C |
  | `source_impedance` | number > 0 | no | 50 | Ω, for the rise-time degradation |
  | `resistivity`, `temperature_coefficient`, `thermal_conductivity` | number | no | K1 defaults | Ω·m, K⁻¹, W/(m·K) |

- **Output:** `barrel_cross_section_mm2`, `resistance` (Ω), `voltage_drop` (V), `power` (W), `thermal_resistance` (K/W), `estimated_max_current` (A, for `temperature_rise`), and when pad and antipad are given: `capacitance_pf`, `inductance_nh`, `impedance` (Ω), `rise_time_degradation_ps` (10–90 %); plus K2 fields.
- **Side effects:** none.
- **Errors:** `invalid_argument` (`antipad_diameter` ≤ `pad_diameter`; `pad_diameter` ≤ hole + 2 × plating; non-positive sizes).
- **KiCad versions:** independent of KiCad; pure Python (A-CALC-02).
- **Aliases:** none
- **Phase:** M11
- **Covers:** F-CALC-VIA-001
- **Notes:** The capacitance and inductance are the closed-form approximations from Johnson & Graham, *High-Speed Digital Design* (1993); they are first-order estimates and are labelled so in `assumptions`. The current estimate treats the barrel as an external conductor in the IPC-2221 equation (`assumptions.ampacity_model: "ipc2221_external_barrel"`).
- **Scenarios:** SC-INV-CALC-004, SC-INV-CALC-005

### `calc_transmission_line`
- **Toolset:** `calculators` · **Mode class:** read · **Access:** read
- **Annotations:** readOnlyHint true, destructiveHint false, idempotentHint true, openWorldHint false
- **Purpose:** Analyse or synthesise a transmission line: characteristic impedance, effective permittivity, even/odd/differential impedance for coupled lines, losses, delay and electrical length, for microstrip, coupled microstrip, stripline, edge-coupled stripline, coplanar waveguide (with or without ground), coax, twisted pair and rectangular waveguide.
- **Input:**

  | Field | Type | Req | Default | Notes (units) |
  |---|---|---|---|---|
  | `type` | enum `microstrip` \| `coupled_microstrip` \| `stripline` \| `coupled_stripline` \| `cpw` \| `grounded_cpw` \| `coax` \| `twisted_pair` \| `rect_waveguide` | yes | | |
  | `mode` | enum `analyze` \| `synthesize` | no | `analyze` | |
  | `width` | number > 0 | per type | | trace width w, mm (planar types) |
  | `gap` | number > 0 | per type | | coupled lines: edge-to-edge spacing s; CPW: slot width s; mm |
  | `height` | number > 0 | per type | | dielectric height h (microstrip, CPW), mm |
  | `ground_spacing` | number > 0 | per type | | stripline: plane-to-plane spacing b, mm (trace centred) |
  | `thickness_um` | number ≥ 0 | no | 35 | conductor thickness t, µm (0 = ideal thin strip) |
  | `inner_diameter`, `outer_diameter` | number > 0 | coax | | d and D, mm |
  | `conductor_diameter`, `center_spacing` | number > 0 | twisted pair | | d and D, mm |
  | `twists_angle_deg` | number ≥ 0 | no | 0 | twisted pair twist angle θ, degrees |
  | `waveguide_a`, `waveguide_b` | number > 0 | waveguide | | broad and narrow inner dimensions, mm |
  | `er` | number ≥ 1 | yes | | relative permittivity |
  | `loss_tangent` | number ≥ 0 | no | 0 | tan δ |
  | `conductivity` | number > 0 | no | 5.8e7 | S/m |
  | `roughness_um` | number ≥ 0 | no | 0 | RMS surface roughness, µm |
  | `frequency` | number > 0 | no | 1e9 | Hz; for losses, skin depth, electrical length, waveguide |
  | `length` | number > 0 | no | | mm; enables total loss, delay and electrical length |
  | `target_impedance` | number > 0 | for `synthesize` | | Ω; single-ended Z0, or differential when `target_kind: differential` |
  | `target_kind` | enum `single` \| `differential` \| `even` \| `odd` | no | `single` | coupled types only for the last three |
  | `solve_for` | enum `width` \| `gap` | no | `width` | `gap` only for coupled types and CPW |

- **Output:** `z0` (Ω), `er_eff`, and for coupled types `z_even`, `z_odd`, `z_diff` (= 2·z_odd), `z_common` (= z_even/2), `er_eff_even`, `er_eff_odd`; `delay_ps_per_mm`; `skin_depth_um`; `loss_conductor_db_per_m`, `loss_dielectric_db_per_m`, `loss_total_db_per_m`; with `length`: `delay_ps`, `loss_db`, `electrical_length_deg`; waveguide: `cutoff_frequency_hz` (TE10), `z_te10` (Ω), `guide_wavelength_mm`, `propagating` (bool); synthesis: the solved `width` or `gap` (mm) and the analysed values at it; plus K2 fields.
- **Side effects:** none.
- **Errors:** `invalid_argument` (missing geometry for the type; `thickness_um` ≥ stripline `ground_spacing`; coax `inner_diameter` ≥ `outer_diameter`; `solve_for: gap` on an uncoupled type; `reason: target_unreachable` with `reachable` interval).
- **KiCad versions:** independent of KiCad; pure Python (A-CALC-03). The routing tool `set_tuning_profile` (`compute_from_stackup`) calls this calculator internally.
- **Aliases:** none
- **Phase:** M11
- **Covers:** F-CALC-TL-001
- **Notes:** Models: Hammerstad & Jensen (1980) for microstrip with their thickness correction; Kirschning & Jansen (1984) static even/odd model for coupled microstrip; Cohn (1954) exact zero-thickness and Wheeler (1978) finite-thickness stripline; Cohn (1955) edge-coupled stripline (zero thickness, with a warning when `thickness_um` > 0); Wen (1969) / Ghione & Naldi conformal mapping for CPW and grounded CPW (zero thickness); Pozar, *Microwave Engineering*, for coax, rectangular waveguide and the loss approximations; Lefferson (1971) effective permittivity for twisted pairs. Dispersion is not modelled; `assumptions.quasi_static: true`.
- **Scenarios:** SC-INV-CALC-006, SC-INV-CALC-007, SC-INV-CALC-008, SC-INV-CALC-009, SC-INV-CALC-010

### `calc_resistor`
- **Toolset:** `calculators` · **Mode class:** read · **Access:** read
- **Annotations:** readOnlyHint true, destructiveHint false, idempotentHint true, openWorldHint false
- **Purpose:** Resistor value helpers: nearest E-series value, combinations of up to four standard values that approximate a target, voltage-divider pairs for a ratio, and IEC 60062 colour-code encoding and decoding.
- **Input:**

  | Field | Type | Req | Default | Notes (units) |
  |---|---|---|---|---|
  | `action` | enum `nearest` \| `eseries_combo` \| `divider` \| `color_code_encode` \| `color_code_decode` | yes | | |
  | `target` | number > 0 | for `nearest`, `eseries_combo`, `color_code_encode` | | Ω |
  | `series` | enum `E1` \| `E3` \| `E6` \| `E12` \| `E24` \| `E48` \| `E96` \| `E192` | no | `E24` | IEC 60063 |
  | `decades` | {min, max} integer | no | {0, 6} | value range 10^min·base to 10^max·base (1 Ω to 9.1 MΩ for E24) |
  | `max_parts` | integer 1..4 | no | 2 | `eseries_combo` |
  | `topologies` | array of `series` \| `parallel` \| `mixed` | no | all | `eseries_combo`; `mixed` = series-parallel for 3 and 4 parts |
  | `exclude` | array of number | no | [] | Ω values that must not be used (KiCad's "exclusions") |
  | `vin`, `vout` | number > 0 | for `divider` | | V; or `ratio` = vout/vin in (0, 1) |
  | `total_min`, `total_max` | number > 0 | no | 1e3, 1e6 | `divider`: bounds on R1 + R2, Ω |
  | `limit` | integer 1..50 | no | 5 | number of ranked solutions returned |
  | `tolerance_percent` | number | no | 5 | `color_code_encode` tolerance band |
  | `bands` | enum 4 \| 5 \| 6 | no | 4 | `color_code_encode` |
  | `colors` | array of string | for `color_code_decode` | | IEC 60062 colour names, lowercase, left to right |

- **Output:**
  - `nearest`: `value`, `lower`, `upper` (neighbouring series values), `error_percent`.
  - `eseries_combo`: `solutions: [{parts: [Ω], topology, expression (e.g. "1.3k ∥ 24k"), value, error_percent}]`, ranked by |error|, then fewer parts, then `series` before `parallel` before `mixed`.
  - `divider`: `solutions: [{r1, r2, vout, ratio, error_percent, total}]` (R1 top, R2 bottom), same ranking.
  - `color_code_encode`: `bands: [color]`, `value`, `tolerance_percent`, `temperature_coefficient_ppm` (6-band).
  - `color_code_decode`: `value`, `tolerance_percent`, `temperature_coefficient_ppm` (6-band), `in_series` (the E-series names that contain the value).
  - plus K2 fields.
- **Side effects:** none.
- **Errors:** `invalid_argument` (missing inputs for the action; `ratio` outside (0,1); unknown colour; a value that needs more significant digits than the band count allows (`reason: not_representable`); every candidate excluded).
- **KiCad versions:** independent of KiCad; pure Python (A-CALC-04).
- **Aliases:** none
- **Phase:** M11
- **Covers:** F-CALC-ESER-001, F-CALC-CC-001
- **Scenarios:** SC-INV-CALC-011, SC-INV-CALC-012, SC-INV-CALC-013, SC-INV-CALC-014

### `calc_regulator`
- **Toolset:** `calculators` · **Mode class:** read · **Access:** read
- **Annotations:** readOnlyHint true, destructiveHint false, idempotentHint true, openWorldHint false
- **Purpose:** Solve the feedback divider of an adjustable linear or switching regulator (output voltage, or either resistor), snap to an E-series, and give the worst-case output range from reference and resistor tolerances.
- **Input:**

  | Field | Type | Req | Default | Notes (units) |
  |---|---|---|---|---|
  | `type` | enum `standard` \| `three_terminal` | no | `standard` | `standard`: Vout = Vref(1 + R2/R1); `three_terminal`: adds Iadj·R2 (A-CALC-05) |
  | `solve` | enum `vout` \| `r1` \| `r2` | yes | | |
  | `vref` | number > 0 | yes | | V |
  | `iadj` | number ≥ 0 | no | 0 | A; `three_terminal` only |
  | `vout` | number > `vref` | for `r1`, `r2` | | V |
  | `r1`, `r2` | number > 0 | as needed | | Ω; R1 is the resistor across which Vref appears (between OUT and ADJ for a three-terminal regulator; between FB and ground for a feedback-pin regulator); R2 is the other divider resistor (A-CALC-05) |
  | `series` | enum (as `calc_resistor`) \| `none` | no | `none` | snap the solved resistor to the nearest series value and recompute Vout |
  | `vref_tolerance_percent` | number ≥ 0 | no | 0 | |
  | `resistor_tolerance_percent` | number ≥ 0 | no | 0 | |
  | `iadj_max` | number ≥ 0 | no | `iadj` | A, for the worst case |

- **Output:** `vout`, `r1`, `r2` (solved or echoed), `snapped` (bool), `vout_min`, `vout_max` (worst case over tolerances), `error_percent` (snapped vs requested), plus K2 fields.
- **Side effects:** none.
- **Errors:** `invalid_argument` (`vout` ≤ `vref`; missing resistor; negative solved resistor (`reason: target_unreachable`)).
- **KiCad versions:** independent of KiCad; pure Python (A-CALC-05).
- **Aliases:** none
- **Phase:** M11
- **Covers:** F-CALC-REG-001
- **Scenarios:** SC-INV-CALC-015, SC-INV-CALC-016

### `calc_attenuator`
- **Toolset:** `calculators` · **Mode class:** read · **Access:** read
- **Annotations:** readOnlyHint true, destructiveHint false, idempotentHint true, openWorldHint false
- **Purpose:** Resistor values for a resistive RF attenuator or splitter: Pi, Tee, bridged Tee (matched) and the three-resistor splitter, including Pi and Tee between unequal impedances.
- **Input:**

  | Field | Type | Req | Default | Notes (units) |
  |---|---|---|---|---|
  | `topology` | enum `pi` \| `tee` \| `bridged_tee` \| `resistive_splitter` | yes | | |
  | `attenuation_db` | number > 0 | for all but splitter | | dB |
  | `z_in` | number > 0 | no | 50 | Ω |
  | `z_out` | number > 0 | no | `z_in` | Ω; must equal `z_in` for `bridged_tee` and `resistive_splitter` |
  | `input_power_w` | number > 0 | no | | W; enables per-resistor dissipation |

- **Output:** `resistors: [{name (R1, R2, R3, R4), role (shunt_in, series, shunt_out, bridge, arm), value}]`, `min_attenuation_db` (for z_in ≠ z_out), `actual_attenuation_db`, `dissipation_w` per resistor when `input_power_w` is given, plus K2 fields.
- **Side effects:** none.
- **Errors:** `invalid_argument` (`attenuation_db` below the minimum loss for the impedance ratio, `reason: target_unreachable`; z_out ≠ z_in for bridged Tee or splitter).
- **KiCad versions:** independent of KiCad; pure Python (A-CALC-06).
- **Aliases:** none
- **Phase:** M11
- **Covers:** F-CALC-ATT-001
- **Scenarios:** SC-INV-CALC-017, SC-INV-CALC-018

### `calc_fusing_current`
- **Toolset:** `calculators` · **Mode class:** read · **Access:** read
- **Annotations:** readOnlyHint true, destructiveHint false, idempotentHint true, openWorldHint false
- **Purpose:** The current at which a copper conductor (track or wire) melts after a given time, or the time to melt at a given current, by Onderdonk's equation.
- **Input:**

  | Field | Type | Req | Default | Notes (units) |
  |---|---|---|---|---|
  | `solve` | enum `current` \| `time` | no | `current` | |
  | `cross_section_mm2` | number > 0 | one of three | | mm² |
  | `width` + `thickness_um` | number > 0 | one of three | | track width mm and copper thickness µm |
  | `awg` | integer −3..40 | one of three | | wire gauge (−3 = 0000, −2 = 000, −1 = 00, 0 = 0) |
  | `time` | number > 0 | for `current` | 1 | s |
  | `current` | number > 0 | for `time` | | A |
  | `ambient` | number | no | 25 | °C |
  | `melting_point` | number > `ambient` | no | 1083 | °C |

- **Output:** `current` (A) or `time` (s), `cross_section_mm2`, `cross_section_cmil` (circular mils), plus K2 fields; warning `outside_validity_range` when `time` is outside 0.01–10 s (adiabatic assumption; A-CALC-07).
- **Side effects:** none.
- **Errors:** `invalid_argument` (no or several cross-section inputs; `melting_point` ≤ `ambient`).
- **KiCad versions:** independent of KiCad; pure Python (A-CALC-07).
- **Aliases:** none
- **Phase:** M11
- **Covers:** F-CALC-FUSE-001
- **Scenarios:** SC-INV-CALC-019, SC-INV-CALC-020

### `calc_propagation`
- **Toolset:** `calculators` · **Mode class:** read · **Access:** read
- **Annotations:** readOnlyHint true, destructiveHint false, idempotentHint true, openWorldHint false
- **Purpose:** Convert between frequency, wavelength, period, physical length, propagation delay and electrical length in a medium, for wavelength calculations and for track length/delay budgeting.
- **Input:**

  | Field | Type | Req | Default | Notes (units) |
  |---|---|---|---|---|
  | `mode` | enum `wavelength` \| `delay` \| `length` | yes | | `wavelength`: from frequency; `delay`: from length; `length`: from delay |
  | `frequency` | number > 0 | for `wavelength`; optional otherwise | | Hz; enables electrical length |
  | `er` | number ≥ 1 | no | 1 | relative permittivity of a homogeneous medium |
  | `er_eff` | number ≥ 1 | no | | effective permittivity of a line; overrides `er` |
  | `ur` | number ≥ 1 | no | 1 | relative permeability |
  | `velocity_factor` | number in (0, 1] | no | | overrides all of the above (v = VF·c) |
  | `length` | number > 0 | for `delay` | | mm |
  | `delay_ps` | number > 0 | for `length` | | ps |

- **Output:** `velocity_m_per_s`, `velocity_factor`, `wavelength_mm`, `quarter_wavelength_mm`, `period_ps` (with `frequency`), `delay_ps_per_mm`, `delay_ps` / `length` (per mode), `electrical_length_deg` (with `frequency` and a length), plus K2 fields.
- **Side effects:** none.
- **Errors:** `invalid_argument` (missing inputs for the mode; `velocity_factor` out of range).
- **KiCad versions:** independent of KiCad; pure Python (A-CALC-08). For a board line, the caller first gets `er_eff` from `calc_transmission_line`.
- **Aliases:** none
- **Phase:** M11
- **Covers:** F-CALC-WAVE-001 (and track length/delay budgeting)
- **Scenarios:** SC-INV-CALC-021, SC-INV-CALC-022

### `lookup_reference_table`
- **Toolset:** `calculators` · **Mode class:** read · **Access:** read
- **Annotations:** readOnlyHint true, destructiveHint false, idempotentHint true, openWorldHint false
- **Purpose:** Engineering reference tables: minimum conductor spacing by voltage (IPC-2221B), board performance classes and producibility levels (IPC-6011/6012, IPC-2221), wire gauge properties (AWG, computed from ASTM B258), and galvanic compatibility of metal pairs (anodic index).
- **Input:**

  | Field | Type | Req | Default | Notes (units) |
  |---|---|---|---|---|
  | `table` | enum `electrical_spacing` \| `board_classes` \| `wire_gauge` \| `galvanic_series` | yes | | |
  | `voltage` | number ≥ 0 | no | | V (DC or AC peak); `electrical_spacing`: return the band containing it, with the per-volt increment applied above 500 V |
  | `category` | enum `B1` \| `B2` \| `B3` \| `B4` \| `A5` \| `A6` \| `A7` | no | all | `electrical_spacing` (A-CALC-09) |
  | `class` | enum `1` \| `2` \| `3` | no | all | `board_classes` |
  | `gauge` | integer −3..40, or {min, max} | no | 0..40 | `wire_gauge` (−3 = 0000) |
  | `metals` | array of 2 strings | no | | `galvanic_series`: evaluate one pair |
  | `environment` | enum `harsh` \| `normal` \| `controlled` | no | `normal` | `galvanic_series` pair rule |

- **Output:** `table`, `source` (standard and edition), `columns: [{name, unit}]`, `rows: [ ... ]`, and for single lookups `result`:
  - `electrical_spacing`: `{band, category, min_spacing_mm}`; above 500 V, `min_spacing_mm = value_at_500 + per_volt × (V − 500)`.
  - `wire_gauge`: rows `{awg, label ("0000".."40"), diameter_mm, area_mm2, area_cmil, resistance_ohm_per_km_20c}`.
  - `galvanic_series`: rows `{metal, anodic_index_v}`; for a pair `{delta_v, limit_v, compatible}`.
  - `board_classes`: rows `{class, name, description, key_minima: {...}}`.
  - plus K2 fields.
- **Side effects:** none. The spacing, board-class and galvanic tables are static data files shipped with OKM (`okm/calculators/data/*.json`, Apache-2.0), each with a `source` record; the wire-gauge table is computed.
- **Errors:** `invalid_argument` (unknown metal, category or class; negative voltage).
- **KiCad versions:** independent of KiCad; pure Python (A-CALC-09).
- **Aliases:** none
- **Phase:** M11
- **Covers:** F-CALC-SP-001, F-CALC-BC-001, F-CALC-CABLE-001, F-CALC-GALV-001
- **Notes:** The numeric contents of the IPC-2221B spacing table, the IPC-6012 class minima and the anodic-index list are factual data transcribed by the project owner from the named standards (open question in 05-open-questions); until they are supplied the tool returns these three tables with `rows: []` and warning `table_data_missing`. The wire-gauge table needs no transcription.
- **Scenarios:** SC-INV-CALC-023, SC-INV-CALC-024, SC-INV-CALC-025
