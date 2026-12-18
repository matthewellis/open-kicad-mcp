# SPDX-License-Identifier: Apache-2.0
"""Project creation and template copy (A-PRJ-02)."""

from __future__ import annotations

import json
import os
from datetime import datetime
from pathlib import Path
from typing import Annotated, Any

from pydantic import Field

from open_kicad_mcp.errors import ErrorKind, OkmError
from open_kicad_mcp.handles import file_revision
from open_kicad_mcp.kicad import formats
from open_kicad_mcp.kicad.documents import blank_board, blank_project, blank_schematic, new_uuid
from open_kicad_mcp.kicad.project_files import file_kind, rename_in_file
from open_kicad_mcp.kicad.safety import FileChange, run_transaction
from open_kicad_mcp.kicad.sexpr import Document, build, parse_file, read_bytes, sym
from open_kicad_mcp.server import ToolContext
from open_kicad_mcp.settings import resolve_path
from open_kicad_mcp.toolsets import ToolInput, ToolOutput

from . import describe
from .common import exists, invalid, not_found, project_name
from .template import Template, find_template

PAPERS = {
    name.lower(): name
    for name in (
        *("A5", "A4", "A3", "A2", "A1", "A0", "A", "B", "C", "D", "E"),
        *("USLetter", "USLegal", "USLedger"),
    )
}


class CreateProjectInput(ToolInput):
    directory: Annotated[str, Field(description="Target directory; created if it is missing.")]
    name: Annotated[str, Field(description="Project name, used as the file stem.")]
    paper: Annotated[str, Field(description="Schematic paper, e.g. A4, A3 or USLetter.")] = "A4"
    portrait: bool = False
    title: Annotated[str | None, Field(description="Title-block title; the name if unset.")] = None
    template_board: Annotated[
        str | None, Field(description="A .kicad_pcb whose board setup is copied.")
    ] = None
    include_template_rules: Annotated[
        bool, Field(description="Also copy the template's .kicad_dru file.")
    ] = True
    template: Annotated[
        str | None,
        Field(
            description="A KiCad project template to copy: the name of one of KiCad's or the "
            "user's templates, or the path of its folder. Paper and title then come from it."
        ),
    ] = None
    create_subdirectory: Annotated[
        bool, Field(description="Create the project in a new folder <directory>/<name>.")
    ] = False


class CreateProjectOutput(ToolOutput):
    project: dict[str, str]
    files: list[dict[str, Any]]
    template: dict[str, Any] | None
    changed: bool


def _read_template(
    raw: str, ctx: ToolContext
) -> tuple[Path, Path | None, Document, formats.FormatInfo]:
    path = resolve_path(raw, ctx.settings)
    if path.suffix != ".kicad_pcb":
        raise invalid("template_board", "Expected a .kicad_pcb file.", "unsupported_extension")
    if not path.is_file():
        raise not_found("template_board", path)
    document = parse_file(path)
    info = formats.inspect(document)
    if info.file_type is not formats.FileType.BOARD:
        raise invalid("template_board", "The file is not a board.", "not_a_board")
    if info.newer_than_known or not info.supports("board_layer_ids_v9"):
        raise OkmError(
            ErrorKind.UNSUPPORTED_CAPABILITY,
            "Templates must be in the KiCad 9 or 10 board format.",
            capability="template_board_format",
            detected=str(info.version),
        )
    project = path.with_suffix(".kicad_pro")
    return path, project if project.is_file() else None, document, info


def _copy_board_setup(board: Document, template: Document) -> None:
    for head in ("general", "layers", "setup"):
        source = template.root.find(head)
        target = board.root.find(head)
        assert target is not None
        if source is None:
            continue
        node = source.copy()
        if head == "setup" and (origin := node.find("aux_axis_origin")) is not None:
            node.remove(origin)
        board.root.replace(target, node)


def _copy_project_settings(project: dict[str, Any], template: dict[str, Any]) -> None:
    design = describe.json_object(describe.json_object(template, "board"), "design_settings")
    if design:
        kept = {k: v for k, v in design.items() if k != "drc_exclusions"}
        project["board"]["design_settings"] = kept
    nets = describe.json_object(template, "net_settings")
    for key in ("classes", "netclass_patterns"):
        if nets.get(key):
            project["net_settings"][key] = nets[key]


async def create_project(args: CreateProjectInput, ctx: ToolContext) -> CreateProjectOutput:
    name = project_name(args.name)
    paper = PAPERS.get(args.paper.lower())
    if paper is None:
        raise invalid("paper", "Unknown paper size.", "unknown_paper")
    directory = resolve_path(args.directory, ctx.settings)
    if args.create_subdirectory:
        directory = resolve_path(str(directory / name), ctx.settings)
    if directory.exists() and not directory.is_dir():
        raise invalid("directory", "The path is not a directory.", "not_a_directory")
    if args.template is not None:
        return await _from_template(args, args.template, name, directory, ctx)
    title = name if args.title is None else args.title

    targets = {
        "project_file": directory / f"{name}.kicad_pro",
        "root_schematic": directory / f"{name}.kicad_sch",
        "board": directory / f"{name}.kicad_pcb",
    }
    template = template_rules = None
    if args.template_board is not None:
        template = _read_template(args.template_board, ctx)
        rules = template[0].with_suffix(".kicad_dru")
        if args.include_template_rules and rules.is_file():
            template_rules = rules.read_bytes()
            targets["custom_rules"] = directory / f"{name}.kicad_dru"
    if existing := [path for path in targets.values() if os.path.lexists(path)]:
        raise exists(existing, "exists")

    root_uuid = new_uuid()
    schematic = blank_schematic(paper=paper, sheet_uuid=root_uuid)
    board = blank_board()
    project: dict[str, Any] = json.loads(blank_project(name, root_sheet_uuid=root_uuid))
    for document in (schematic, board):
        paper_node = document.root.find("paper")
        assert paper_node is not None
        if document is schematic and args.portrait:
            document.root.replace(paper_node, build("paper", paper, sym("portrait")))
            paper_node = document.root.find("paper")
            assert paper_node is not None
        today = datetime.now().astimezone().date().isoformat()  # KiCad writes the local date
        block = build("title_block", build("title", title), build("date", today))
        document.root.insert_after(paper_node, block)
    if template is not None:
        _copy_board_setup(board, template[2])
        if template[1] is not None:
            _copy_project_settings(project, describe.load_project_json(template[1]))

    content = {
        "project_file": (json.dumps(project, indent=2, ensure_ascii=False) + "\n").encode(),
        "root_schematic": schematic.to_bytes(),
        "board": board.to_bytes(),
    }
    if template_rules is not None:
        content["custom_rules"] = template_rules
    changes = [FileChange(targets[role], None, data) for role, data in content.items()]
    run_transaction(directory, changes, lock_dir=ctx.settings.lock_dir, label="create_project")

    if (await ctx.kicad.cli_version() or "").startswith("9."):
        ctx.warn("created_in_kicad10_format", "KiCad 9 cannot open these KiCad 10 files.")
    return CreateProjectOutput(
        project=_descriptor(name, directory),
        files=[_read_back(role, targets[role], content[role]) for role in content],
        template=_template_report(template, template_rules is not None),
        changed=True,
    )


def _descriptor(name: str, directory: Path) -> dict[str, str]:
    return {
        "name": name,
        "directory": str(directory),
        "project_file": str(directory / f"{name}.kicad_pro"),
        "schematic": str(directory / f"{name}.kicad_sch"),
        "board": str(directory / f"{name}.kicad_pcb"),
    }


async def _from_template(
    args: CreateProjectInput, raw: str, name: str, directory: Path, ctx: ToolContext
) -> CreateProjectOutput:
    if args.template_board is not None:
        raise invalid("template", "Give either template or template_board.", "mutually_exclusive")
    if unused := sorted({"paper", "portrait", "title"} & args.model_fields_set):
        ctx.warn("ignored_with_template", f"The template decides these: {', '.join(unused)}.")
    template: Template = await find_template(raw, ctx)
    content: dict[Path, bytes] = {}
    renamed: list[dict[str, str]] = []
    for relative, source in template.files.items():
        target = directory / relative
        if source.stem == template.name:
            target = target.with_name(name + source.suffix)
            renamed.append({"from": relative, "to": target.relative_to(directory).as_posix()})
        content[target], _ = rename_in_file(source, read_bytes(source), template.name, name)
    if existing := [path for path in content if os.path.lexists(path)]:
        raise exists(existing, "exists")
    majors = {
        formats.inspect(data, path=path).major
        for path, data in content.items()
        if path.suffix in {".kicad_sch", ".kicad_pcb"}
    }
    if 9 in majors:
        ctx.warn("template_kicad9_format", "The template is in the KiCad 9 format and keeps it.")
    changes = [FileChange(path, None, data) for path, data in content.items()]
    run_transaction(directory, changes, lock_dir=ctx.settings.lock_dir, label="create_project")
    project = _descriptor(name, directory)
    roles = {
        project["project_file"]: "project_file",
        project["schematic"]: "root_schematic",
        project["board"]: "board",
    }
    return CreateProjectOutput(
        project=project,
        files=[
            _read_back(roles.get(str(path)) or file_kind(path), path, data)
            for path, data in content.items()
        ],
        template={"source": str(template.folder), "renamed": renamed},
        changed=True,
    )


def _read_back(role: str, path: Path, expected: bytes) -> dict[str, Any]:
    data = path.read_bytes()
    if data != expected:
        raise OkmError(
            ErrorKind.READBACK_MISMATCH,
            f"{path.name} is not what was written.",
            operation="create_project",
            details={"path": str(path)},
        )
    version: int | None = None
    if role in {"root_schematic", "board"}:
        version = formats.inspect(parse_file(path)).version
    elif role == "project_file":
        version = describe.json_object(json.loads(data), "meta").get("version")
    return {
        "path": str(path),
        "role": role,
        "revision": file_revision(data),
        "format_version": version,
    }


def _template_report(
    template: tuple[Path, Path | None, Document, formats.FormatInfo] | None,
    rules: bool,
) -> dict[str, Any] | None:
    if template is None:
        return None
    path, project_file, document, _ = template
    copied = ["copper_layer_count", "enabled_layers", "layer_names", "layer_types"]
    setup = document.root.find("setup")
    if setup is not None and setup.find("stackup") is not None:
        copied.append("stackup")
    if project_file is not None:
        copied += ["design_settings", "net_classes"]
    if rules:
        copied.append("custom_rules")
    return {
        "board": str(path),
        "project_file": str(project_file) if project_file else None,
        "copied": copied,
    }
