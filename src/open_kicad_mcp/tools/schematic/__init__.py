# SPDX-License-Identifier: Apache-2.0
"""Tool domain: schematic. Spec: docs/spec/01-tools/schematic.md."""

from __future__ import annotations

from open_kicad_mcp.toolsets import Toolset

from . import (
    analysis,
    design_blocks,
    drawing_sheets,
    edit,
    hierarchy,
    layout,
    simulation,
    templates,
    wiring,
)

TOOLSETS: list[Toolset] = [
    edit.TOOLSET,
    wiring.TOOLSET,
    layout.TOOLSET,
    analysis.TOOLSET,
    templates.TOOLSET,
    hierarchy.TOOLSET,
    drawing_sheets.TOOLSET,
    design_blocks.TOOLSET,
    simulation.TOOLSET,
]
