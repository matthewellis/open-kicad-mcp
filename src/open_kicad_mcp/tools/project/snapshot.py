# SPDX-License-Identifier: Apache-2.0
"""snapshot_project (A-PRJ-04)."""

from __future__ import annotations

import json
import re
import shutil
from datetime import UTC, datetime
from pathlib import Path
from typing import Annotated, Literal

from pydantic import Field

from open_kicad_mcp.errors import ErrorKind, OkmError
from open_kicad_mcp.handles import file_revision
from open_kicad_mcp.kicad.cli import CliRunner, Output
from open_kicad_mcp.kicad.export import Options, export
from open_kicad_mcp.kicad.project_files import collect
from open_kicad_mcp.kicad.safety import atomic_write, ensure_state_dir
from open_kicad_mcp.kicad.sexpr import parse_file, read_bytes
from open_kicad_mcp.projects import ProjectFiles, resolve_project
from open_kicad_mcp.server import ToolContext
from open_kicad_mcp.settings import resolve_path
from open_kicad_mcp.toolsets import ToolInput, ToolOutput

from .common import ProjectPath, not_found


class SnapshotInput(ToolInput):
    project: ProjectPath
    output_dir: Annotated[
        str | None,
        Field(description="Folder that gets the new snapshot folder; .okm/snapshots if unset."),
    ] = None
    label: Annotated[str | None, Field(min_length=1, max_length=64)] = None
    include: Annotated[
        list[Literal["pdf", "design_files"]],
        Field(min_length=1, description="PDFs of the schematic and board, or file copies."),
    ] = ["pdf", "design_files"]
    board_layers: Annotated[
        list[str] | None,
        Field(
            min_length=1,
            description="Layers of the board PDF; copper, silkscreen and outline if unset.",
        ),
    ] = None


class SnapshotOutput(ToolOutput):
    snapshot_dir: str
    files: list[dict[str, str | None]]
    manifest: str
    timestamp: str
    label: str | None


async def snapshot_project(args: SnapshotInput, ctx: ToolContext) -> SnapshotOutput:
    files = resolve_project(args.project, ctx.settings)
    schematic, board = files.roles["root_schematic"], files.roles["board"]
    if not schematic.is_file():
        raise not_found("root_schematic", schematic)
    runner = _runner(ctx) if "pdf" in args.include else None
    if args.output_dir is None:
        parent = ensure_state_dir(files.directory) / "snapshots"
    else:
        parent = resolve_path(args.output_dir, ctx.settings)

    now = datetime.now(UTC)
    name = f"{files.name}_{now:%Y%m%dT%H%M%SZ}"
    if args.label is not None:
        name += "_" + re.sub(r"[^A-Za-z0-9._-]", "_", args.label)
    folder = _new_folder(parent, name)
    sources: dict[Path, str] = {}
    written: list[dict[str, str | None]] = []
    try:
        if "design_files" in args.include:
            for source, target in _design_files(files, folder, ctx):
                data = read_bytes(source)
                atomic_write(target, data, must_not_exist=True)
                sources[source] = file_revision(data)
                written.append(_file(target, "design_file", source))
        if runner is not None:
            plots: list[tuple[str, Path, str, str, Options | None]] = [
                ("sch export pdf", schematic, "schematic_pdf", files.name, None)
            ]
            if board.is_file():
                names = args.board_layers or _plot_layers(board)
                layers = Options().joined("--layers", names, field="board_layers")
                plots.append(("pcb export pdf", board, "board_pdf", f"{files.name}_pcb", layers))
            else:
                ctx.warn("no_board", "The project has no board, so there is no board PDF.")
            for command, source, kind, stem, options in plots:
                target = folder / f"{stem}.pdf"
                result = await export(
                    runner, command, source, Output(target.name, target), options, overwrite=False
                )
                for warning in result.warnings:
                    ctx.warn(warning["code"], warning["message"])
                sources.setdefault(source, result.source["revision"])
                written.append(_file(target, kind, source))
        manifest = folder / "snapshot.json"
        body = {
            "schema_version": 1,
            "label": args.label,
            "timestamp": f"{now:%Y-%m-%dT%H:%M:%SZ}",
            "project": {"name": files.name, "project_file": str(files.project_file)},
            "sources": [
                {"path": p.relative_to(files.directory).as_posix(), "revision": r}
                for p, r in sources.items()
            ],
        }
        text = json.dumps(body, indent=2, ensure_ascii=False) + "\n"
        atomic_write(manifest, text.encode(), must_not_exist=True)
        written.append({"path": str(manifest), "kind": "manifest", "source": None})
    except BaseException:
        shutil.rmtree(folder, ignore_errors=True)
        raise
    return SnapshotOutput(
        snapshot_dir=str(folder),
        files=written,
        manifest=str(manifest),
        timestamp=body["timestamp"],
        label=args.label,
    )


def _runner(ctx: ToolContext) -> CliRunner:
    try:
        return ctx.kicad.cli_runner()
    except OkmError as exc:
        raise OkmError(
            ErrorKind.UNSUPPORTED_CAPABILITY,
            "The PDFs need kicad-cli, which was not found.",
            capability="kicad_cli",
            hint='Install KiCad, or pass include: ["design_files"].',
        ) from exc


def _plot_layers(board: Path) -> list[str]:
    """Copper, silkscreen and outline, as kicad-cli has no default."""
    table = parse_file(board).root.find("layers")
    names = [str(layer.get(0)) for layer in table.nodes()] if table else []
    wanted = (".Cu", ".SilkS", ".Silkscreen")
    return [n for n in names if n.endswith(wanted)] + ["Edge.Cuts"]


def _new_folder(parent: Path, name: str) -> Path:
    parent.mkdir(parents=True, exist_ok=True)
    number = 1
    while True:
        folder = parent / (name if number == 1 else f"{name}-{number}")
        try:
            folder.mkdir()
            return folder
        except FileExistsError:
            number += 1


def _design_files(files: ProjectFiles, folder: Path, ctx: ToolContext) -> list[tuple[Path, Path]]:
    content = collect(files, ("design", "libraries"), allowed_roots=ctx.settings.allowed_roots)
    for missing in content.missing.values():
        ctx.warn("not_copied", f"{missing.path}, used by {missing.referenced_by}, was not copied.")
    return [(source, folder / content.name(source)) for source in content.files]


def _file(path: Path, kind: str, source: Path) -> dict[str, str | None]:
    return {"path": str(path), "kind": kind, "source": str(source)}
