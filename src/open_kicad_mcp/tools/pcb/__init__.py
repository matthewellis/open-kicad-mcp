# SPDX-License-Identifier: Apache-2.0
"""Tool domain: pcb. Spec: docs/spec/01-tools/pcb.md. Each toolset has its own modules."""

from open_kicad_mcp.toolsets import Toolset

from .board import PCB_BOARD
from .footprints import PCB_FOOTPRINTS

TOOLSETS: list[Toolset] = [PCB_BOARD, PCB_FOOTPRINTS]
