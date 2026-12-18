# SPDX-License-Identifier: Apache-2.0
"""What every library tool needs: the resolver for a call, and library and project arguments."""

from __future__ import annotations

import functools
import os
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Annotated, TypeVar

import anyio.to_thread
from pydantic import Field

from open_kicad_mcp.errors import ErrorKind, OkmError
from open_kicad_mcp.kicad.libraries import Box, Kind, Libraries, find_paths
from open_kicad_mcp.server import ToolContext
from open_kicad_mcp.settings import resolve_path
from open_kicad_mcp.toolsets import Record, ToolInput

PATH_SUFFIXES = (".kicad_sym", ".kicad_symdir", ".pretty")

ProjectPath = Annotated[
    str | None,
    Field(
        description="Project whose library tables to add: its .kicad_pro, its directory, "
        "or any file inside it."
    ),
]
SymbolLibraryArg = Annotated[
    str, Field(description="Library nickname, .kicad_sym file or .kicad_symdir directory.")
]
FootprintLibraryArg = Annotated[
    str, Field(description="Library nickname or .pretty directory path.")
]
In = TypeVar("In", bound=ToolInput)
Out = TypeVar("Out")


class Bounds(Record):
    x_min: float
    y_min: float
    x_max: float
    y_max: float
    width: float
    height: float

    @classmethod
    def of(cls, box: Box | None) -> Bounds | None:
        if box is None:
            return None
        return cls(
            x_min=box.x_min,
            y_min=box.y_min,
            x_max=box.x_max,
            y_max=box.y_max,
            width=box.width,
            height=box.height,
        )


def library_tool(
    run: Callable[[In, ToolContext, Libraries], Out],
) -> Callable[[In, ToolContext], Awaitable[Out]]:
    """Run a blocking handler in a worker thread, with the resolver for its ``project``."""

    @functools.wraps(run)
    async def handler(args: In, ctx: ToolContext) -> Out:
        cli = ctx.kicad.cli().path
        major = (await ctx.kicad.cli_version() or "").partition(".")[0]

        def work() -> Out:
            project: str | None = getattr(args, "project", None)
            folder = project_directory(project, ctx) if project is not None else None
            paths = find_paths(cli, int(major) if major.isdigit() else None)
            return run(args, ctx, Libraries(paths, folder, ctx.warn))

        return await anyio.to_thread.run_sync(work)

    return handler


def project_directory(raw: str, ctx: ToolContext) -> Path:
    """The nearest directory, from ``raw`` upwards, that holds a .kicad_pro."""
    path = resolve_path(raw, ctx.settings)
    if path.exists():
        start = path if path.is_dir() else path.parent
        for folder in (start, *start.parents):
            if any(folder.glob("*.kicad_pro")):
                return resolve_path(str(folder), ctx.settings)
    raise OkmError(
        ErrorKind.NOT_FOUND,
        "No KiCad project was found.",
        what="project_file",
        name=path.name,
        path=str(path),
        field="project",
    )


def locate(raw: str, kind: Kind, ctx: ToolContext, libs: Libraries) -> tuple[str | None, Path]:
    """A ``library`` argument as its nickname, if it has one, and its path."""
    if not raw.strip():
        raise OkmError(
            ErrorKind.INVALID_ARGUMENT, "The library is empty.", field="library", reason="empty"
        )
    if not ("/" in raw or "\\" in raw or raw.endswith(PATH_SUFFIXES)):
        return raw, libs.library_path(kind, raw)
    # KiCad's own libraries may be named by path even when they are outside the allowed roots.
    stock = tuple(libs.paths.stock.values())
    path = resolve_path(raw, ctx.settings, base=libs.project_dir, extra_roots=stock)
    if not path.exists():
        raise OkmError(
            ErrorKind.NOT_FOUND,
            f"No such library: {path}",
            what="library",
            name=path.name,
            path=str(path),
        )
    suffixes = PATH_SUFFIXES[2:] if kind is Kind.FOOTPRINT else PATH_SUFFIXES[:2]
    if path.suffix not in suffixes or path.is_dir() == (path.suffix == ".kicad_sym"):
        raise OkmError(
            ErrorKind.INVALID_ARGUMENT,
            f"{path.name} is not a {kind.label} library.",
            field="library",
            reason="wrong_file_type",
            path=str(path),
        )
    return libs.nickname_of(kind, path), path


def lib_id(nickname: str | None, name: str) -> str | None:
    return f"{nickname}:{name}" if nickname else None


def same_path(a: Path, b: Path) -> bool:
    return os.path.realpath(a) == os.path.realpath(b)
