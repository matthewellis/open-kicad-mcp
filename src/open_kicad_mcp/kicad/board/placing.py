# SPDX-License-Identifier: Apache-2.0
"""What every tool that places footprints needs: the board's libraries and free references."""

from __future__ import annotations

from itertools import count
from pathlib import Path
from typing import TYPE_CHECKING

from ...errors import ErrorKind, OkmError
from ..libraries import Libraries, find_paths
from .footprint_model import reference_of
from .model import BoardDoc

if TYPE_CHECKING:
    from ...server import ToolContext


async def board_libraries(ctx: ToolContext, board: Path) -> Libraries:
    """The libraries a board sees: its project's table, then the user's, then KiCad's own."""
    major = (await ctx.kicad.cli_version() or "").partition(".")[0]
    paths = find_paths(ctx.kicad.cli().path, int(major) if major.isdigit() else None)
    return Libraries(paths, board.parent, ctx.warn)


def new_reference(board: BoardDoc, wanted: str | None, prefix: str) -> str:
    """``wanted`` if no footprint has it yet, or the first free ``<prefix><n>``."""
    used = {reference_of(f) for f in board.footprints()}
    if wanted is None:
        return next(name for n in count(1) if (name := f"{prefix}{n}") not in used)
    if wanted in used:
        raise OkmError(
            ErrorKind.CONFLICT,
            f"The board already has a footprint {wanted}.",
            reason="reference_exists",
            details=[wanted],
        )
    return wanted
