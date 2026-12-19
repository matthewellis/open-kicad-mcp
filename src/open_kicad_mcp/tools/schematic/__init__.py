# SPDX-License-Identifier: Apache-2.0
"""Tool domain: schematic. Spec: docs/spec/01-tools/schematic.md."""

from __future__ import annotations

import dataclasses
import functools
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import TYPE_CHECKING, Any

from open_kicad_mcp.errors import OkmError
from open_kicad_mcp.kicad.schematic.edit import warn_if_open_in_editor
from open_kicad_mcp.projects import resolve_project
from open_kicad_mcp.settings import resolve_path
from open_kicad_mcp.toolsets import ToolOutput, Toolset, ToolSpec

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

if TYPE_CHECKING:
    from open_kicad_mcp.server import ToolContext

Handler = Callable[[Any, "ToolContext"], Awaitable[ToolOutput]]


def read_target(args: Any, ctx: ToolContext) -> Path | None:
    """The schematic a read tool reads, or None when it names none that can be found."""
    raw = getattr(args, "schematic", None)
    project = getattr(args, "project", None)
    try:
        if isinstance(raw, str):
            base = None
            if isinstance(project, str):
                base = resolve_path(project, ctx.settings)
                base = base if base.is_dir() else base.parent
            return resolve_path(raw, ctx.settings, base=base)
        if isinstance(project, str):
            return resolve_project(project, ctx.settings).roles["root_schematic"]
    except OkmError:
        pass
    return None


def warning_on_open(handler: Handler) -> Handler:
    """``handler``, warning when the schematic editor holds the file it read (C.2)."""

    @functools.wraps(handler)
    async def run(args: Any, ctx: ToolContext) -> ToolOutput:
        output = await handler(args, ctx)
        if (path := read_target(args, ctx)) is not None and path.suffix == ".kicad_sch":
            await warn_if_open_in_editor(ctx, path)
        return output

    return run


def _reads_schematic(tool: ToolSpec) -> bool:
    fields = tool.input.model_fields
    return tool.mode_class == "read" and (
        "schematic" in fields or (tool.name == "list_variants" and "project" in fields)
    )


def _with_warnings(toolset: Toolset) -> Toolset:
    tools = tuple(
        dataclasses.replace(tool, handler=warning_on_open(tool.handler))
        if _reads_schematic(tool)
        else tool
        for tool in toolset.tools
    )
    return dataclasses.replace(toolset, tools=tools)


TOOLSETS: list[Toolset] = [
    _with_warnings(toolset)
    for toolset in (
        edit.TOOLSET,
        wiring.TOOLSET,
        layout.TOOLSET,
        analysis.TOOLSET,
        templates.TOOLSET,
        hierarchy.TOOLSET,
        drawing_sheets.TOOLSET,
        design_blocks.TOOLSET,
        simulation.TOOLSET,
    )
]
