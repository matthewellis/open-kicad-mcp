# SPDX-License-Identifier: Apache-2.0
"""Tool domain: review. Spec: docs/spec/01-tools/review.md."""

from __future__ import annotations

from open_kicad_mcp.toolsets import Toolset, ToolSpec

from . import audits, bom, design_review, manufacturing, requirements
from .model import ScopedInput

TOOLSETS: list[Toolset] = [
    Toolset(
        name="review",
        domain="review",
        description="Judge a saved design: decoupling, pull-ups, supply rails, BOM data, "
        "manufacturability, and a record of design requirements that can be checked.",
        tools=(
            ToolSpec(
                name="audit_decoupling",
                description="Find supply pins of parts whose net has no capacitor. Capacitors on "
                "other sheets count. Distances on the board are not judged.",
                input=audits.DecouplingInput,
                output=audits.DecouplingOutput,
                handler=audits.audit_decoupling,
            ),
            ToolSpec(
                name="audit_connections",
                description="Check that I2C lines and active-low reset pins have a pull-up "
                "resistor to a supply.",
                input=ScopedInput,
                output=audits.ConnectionsOutput,
                handler=audits.audit_connections,
            ),
            ToolSpec(
                name="audit_power_rails",
                description="Report supply rails without a capacitor, without bulk capacitance or "
                "without a test point.",
                input=audits.RailsInput,
                output=audits.RailsOutput,
                handler=audits.audit_power_rails,
            ),
            ToolSpec(
                name="audit_manufacturing",
                description="Check a saved board against a fab house: outline, track widths, the "
                "minimum width rule, parts on both sides and footprints on top of each other. "
                "This is not a DRC; use run_drc for that.",
                input=manufacturing.ManufacturingInput,
                output=manufacturing.ManufacturingOutput,
                handler=manufacturing.audit_manufacturing,
            ),
            ToolSpec(
                name="check_bom_health",
                description="Find parts in the bill of materials without a value, a footprint or "
                "a part number.",
                input=bom.BomHealthInput,
                output=bom.BomHealthOutput,
                handler=bom.check_bom_health,
            ),
            ToolSpec(
                name="run_design_review",
                description="Review a whole saved design: ERC, the audits and, with a board, the "
                "manufacturing audit and DRC. The verdict is READY only when every check ran and "
                "found nothing; a check that did not run makes it INCOMPLETE.",
                input=design_review.ReviewInput,
                output=design_review.ReviewOutput,
                handler=design_review.run_design_review,
            ),
            ToolSpec(
                name="get_design_requirements",
                description="Read the project's design requirements record: blocks, ports, supply "
                "rails, part ratings and checkable requirements.",
                input=requirements.ProjectInput,
                output=requirements.GetRequirementsOutput,
                handler=requirements.get_design_requirements,
            ),
            ToolSpec(
                name="set_design_requirements",
                description="Replace the whole design requirements record of a project. Pass the "
                "record_sha256 that you read, so that nobody's changes are lost.",
                input=requirements.SetRequirementsInput,
                output=requirements.SetRequirementsOutput,
                handler=requirements.set_design_requirements,
                mode_class="write",
                access="write-project-file",
                destructive=True,
            ),
            ToolSpec(
                name="check_design_requirements",
                description="Check the design requirements record against the netlist: missing "
                "nets and parts, current budgets, voltage ratings, port peers, unexplained open "
                "pins and conclusions that the design has outgrown.",
                input=requirements.CheckRequirementsInput,
                output=requirements.CheckRequirementsOutput,
                handler=requirements.check_design_requirements,
            ),
        ),
    )
]
