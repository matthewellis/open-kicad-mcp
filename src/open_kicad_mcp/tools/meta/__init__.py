# SPDX-License-Identifier: Apache-2.0
"""Tool domain: meta. Spec: docs/spec/01-tools/meta.md.

These tools are always visible and belong to no toolset.
"""

from __future__ import annotations

from open_kicad_mcp.toolsets import Toolset, ToolSpec

from .info import INFO_TOOLS
from .toolset_tools import TOOLSET_TOOLS

TOOLSETS: list[Toolset] = []
META_TOOLS: tuple[ToolSpec, ...] = (*TOOLSET_TOOLS, *INFO_TOOLS)
