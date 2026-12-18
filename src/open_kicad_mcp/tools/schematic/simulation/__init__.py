# SPDX-License-Identifier: Apache-2.0
"""Toolset ``simulation``: SPICE models and ngspice runs. Spec: docs/spec/01-tools/schematic.md."""

from __future__ import annotations

from open_kicad_mcp.toolsets import Toolset, ToolSpec

from . import model, run

TOOLSET = Toolset(
    name="simulation",
    domain="schematic",
    description="Give symbols SPICE models and simulate the schematic with ngspice: operating "
    "point, sweeps, AC, transient and more, with probes and measurements.",
    tools=(
        ToolSpec(
            name="set_simulation_model",
            description="Set or clear the simulation model of symbols (Sim.* fields), their pin "
            "map and whether they are left out of simulation.",
            input=model.SimModelInput,
            output=model.SimModelOutput,
            handler=model.set_simulation_model,
            mode_class="write",
            access="write-file",
            idempotent=True,
        ),
        ToolSpec(
            name="run_simulation",
            description="Simulate the schematic with ngspice and return the probed signals, "
            "operating point and measurements; can sweep one part over values and write CSV and "
            "a PNG plot. ngspice must be installed.",
            input=run.SimulationInput,
            output=run.SimulationOutput,
            handler=run.run_simulation,
            mode_class="export",
            access="external",
            idempotent=True,
        ),
    ),
)
