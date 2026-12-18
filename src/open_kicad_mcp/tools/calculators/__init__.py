# SPDX-License-Identifier: Apache-2.0
"""Tool domain: engineering calculators. Spec: docs/spec/01-tools/calculators.md.

Pure arithmetic: no files but the packaged tables, no KiCad, no network.
"""

from __future__ import annotations

from open_kicad_mcp.toolsets import Toolset, ToolSpec

from .conductors import (
    FusingCurrentInput,
    FusingCurrentOutput,
    TrackCurrentInput,
    TrackCurrentOutput,
    ViaInput,
    ViaOutput,
    calc_fusing_current,
    calc_track_current,
    calc_via,
)
from .lines import TransmissionLineInput, TransmissionLineOutput, calc_transmission_line
from .resistors import (
    AttenuatorInput,
    AttenuatorOutput,
    RegulatorInput,
    RegulatorOutput,
    ResistorInput,
    ResistorOutput,
    calc_attenuator,
    calc_regulator,
    calc_resistor,
)
from .tables import (
    PropagationInput,
    PropagationOutput,
    ReferenceTableInput,
    ReferenceTableOutput,
    calc_propagation,
    lookup_reference_table,
)

TOOLSETS: list[Toolset] = [
    Toolset(
        name="calculators",
        domain="calculators",
        description="Size tracks and vias, compute line impedance, choose resistors, and look up "
        "spacing, wire gauge and corrosion tables.",
        tools=(
            ToolSpec(
                name="calc_track_current",
                description="Size a PCB track for a current, or find the current it can carry, for "
                "a temperature rise (IPC-2221, or a fit to IPC-2152). With a length, also gives "
                "resistance, voltage drop and power loss.",
                input=TrackCurrentInput,
                output=TrackCurrentOutput,
                handler=calc_track_current,
            ),
            ToolSpec(
                name="calc_via",
                description="Estimate a plated via's resistance, current capacity, thermal "
                "resistance, capacitance, inductance and effect on rise time.",
                input=ViaInput,
                output=ViaOutput,
                handler=calc_via,
            ),
            ToolSpec(
                name="calc_transmission_line",
                description="Find a line's impedance, delay and loss from its geometry, or the "
                "width or gap for a target impedance. Covers microstrip, stripline, coupled "
                "(differential) pairs, coplanar waveguide, coax, twisted pair and waveguide.",
                input=TransmissionLineInput,
                output=TransmissionLineOutput,
                handler=calc_transmission_line,
            ),
            ToolSpec(
                name="calc_resistor",
                description="Choose standard resistor values: the nearest in an E-series, the best "
                "series or parallel combination, or a voltage divider. Also reads and writes "
                "resistor colour codes.",
                input=ResistorInput,
                output=ResistorOutput,
                handler=calc_resistor,
            ),
            ToolSpec(
                name="calc_regulator",
                description="Solve an adjustable regulator's feedback divider for its output "
                "voltage or either resistor, with the worst-case output range.",
                input=RegulatorInput,
                output=RegulatorOutput,
                handler=calc_regulator,
            ),
            ToolSpec(
                name="calc_attenuator",
                description="Find the resistors of a Pi, Tee or bridged-Tee RF attenuator or a "
                "resistive splitter. Pi and Tee also match unequal impedances.",
                input=AttenuatorInput,
                output=AttenuatorOutput,
                handler=calc_attenuator,
            ),
            ToolSpec(
                name="calc_fusing_current",
                description="Find the current that melts a copper track or wire in a given time, "
                "or the time to melt at a given current (Onderdonk).",
                input=FusingCurrentInput,
                output=FusingCurrentOutput,
                handler=calc_fusing_current,
            ),
            ToolSpec(
                name="calc_propagation",
                description="Convert between frequency, wavelength, length, delay and electrical "
                "length in a medium or on a line.",
                input=PropagationInput,
                output=PropagationOutput,
                handler=calc_propagation,
            ),
            ToolSpec(
                name="lookup_reference_table",
                description="Look up conductor spacing by voltage (IPC-2221B), board classes "
                "(IPC-6012), wire gauges, or whether two metals are galvanically compatible.",
                input=ReferenceTableInput,
                output=ReferenceTableOutput,
                handler=lookup_reference_table,
            ),
        ),
    )
]
