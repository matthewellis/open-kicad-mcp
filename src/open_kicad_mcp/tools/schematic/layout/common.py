# SPDX-License-Identifier: Apache-2.0
"""Records and errors shared by the layout tools."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any, TypeVar

from open_kicad_mcp.errors import ErrorKind, OkmError
from open_kicad_mcp.kicad.board.geometry import Box
from open_kicad_mcp.kicad.schematic.checks import keep_connections
from open_kicad_mcp.kicad.schematic.edit import SheetEdit, edit_schematic
from open_kicad_mcp.kicad.schematic.symbols import mm
from open_kicad_mcp.server import ToolContext
from open_kicad_mcp.toolsets import Record

T = TypeVar("T")


class Bounds(Record):
    x_min: float
    y_min: float
    x_max: float
    y_max: float

    @classmethod
    def of(cls, box: Box) -> Bounds:
        """From a box in sheet units."""
        return cls(
            x_min=mm(box.x_min), y_min=mm(box.y_min), x_max=mm(box.x_max), y_max=mm(box.y_max)
        )


def bad_argument(field: str, reason: str, message: str, **more: Any) -> OkmError:
    return OkmError(ErrorKind.INVALID_ARGUMENT, message, field=field, reason=reason, **more)


async def tidy_sheet(
    ctx: ToolContext,
    schematic: str,
    plan: Callable[[SheetEdit], T],
    *,
    expected_revision: str | None = None,
    dry_run: bool = False,
) -> tuple[T, dict[str, Any]]:
    """Run an edit that must not change any connection.

    Returns what the plan returned and the output fields of a writer. After a dry run those
    describe the file as it still is.
    """
    current = ""

    def guarded(edit: SheetEdit) -> T:
        nonlocal current
        current = edit.revision
        keep_connections(edit)
        return plan(edit)

    result = await edit_schematic(
        ctx, schematic, guarded, expected_revision=expected_revision, dry_run=dry_run
    )
    fields = result.fields()
    if dry_run:
        fields |= {"revision": current, "changed": False}
    return result.value, fields
