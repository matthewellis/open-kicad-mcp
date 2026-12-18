# SPDX-License-Identifier: Apache-2.0
"""``manage_jobset``: create, read and edit KiCad jobset files (A-INV-EXP-04)."""

from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path
from typing import Any, Literal

from pydantic import Field

from open_kicad_mcp.errors import ErrorKind, OkmError
from open_kicad_mcp.handles import file_revision
from open_kicad_mcp.kicad.formats import inspect
from open_kicad_mcp.kicad.jobset import (
    JobType,
    blank_jobset,
    describe_job,
    encode_settings,
    job_type,
    new_id,
    read_jobset,
    to_bytes,
)
from open_kicad_mcp.kicad.safety import check_not_open_in_kicad, write_document
from open_kicad_mcp.kicad.sexpr import parse, read_bytes
from open_kicad_mcp.server import ToolContext
from open_kicad_mcp.settings import resolve_path
from open_kicad_mcp.toolsets import Record, ToolInput, ToolOutput

from .board_plots import FABRICATION
from .boards import SavedBoard, invalid
from .jobset_commands import command_problem

Action = Literal[
    "create",
    "get",
    "add_job",
    "update_job",
    "remove_job",
    "move_job",
    "add_destination",
    "update_destination",
    "remove_destination",
]


class JobInput(Record):
    id: str | None = Field(None, description="To update, remove or move a job.")
    type: str | None = Field(
        None,
        description="gerbers, drill, position, gencad, ipcd356, ipc2581, odb, pcb_pdf, pcb_svg, "
        "pcb_dxf, pcb_ps, step, stpz, brep, xao, glb, stl, ply, vrml, u3d, pdf3d, stats, render, "
        "drc, schematic_pdf, schematic_svg, schematic_dxf, schematic_ps, schematic_hpgl, bom, "
        "netlist, erc, copy_files or execute_command.",
    )
    description: str | None = None
    settings: dict[str, Any] = Field(
        default_factory=dict,
        description="Options of the matching export tool, and output: the file or folder to "
        "write inside the destination. copy_files takes source, destination, overwrite and "
        "generate_error_if_missing. execute_command takes command, ignore_exit_code, "
        "record_output and output_path.",
    )


class DestinationInput(Record):
    id: str | None = Field(None, description="To update or remove a destination.")
    type: Literal["folder", "archive"] | None = None
    description: str | None = None
    output_path: str | None = Field(
        None, description="Relative to the project. May use ${PROJECTNAME} and text variables."
    )
    archive_format: Literal["zip"] | None = None
    jobs: list[str] | None = Field(None, description="Job ids. An empty list means every job.")


class ManageJobsetInput(ToolInput):
    path: str = Field(description="The .kicad_jobset, absolute or relative to project.")
    project: str | None = Field(None, description="The project's .kicad_pro or folder.")
    action: Action
    job: JobInput | None = None
    position: int | None = Field(None, ge=0, description="move_job: the new place, from 0.")
    destination: DestinationInput | None = None
    expected_revision: str | None = None


class JobRecord(Record):
    id: str
    type: str = Field(description="KiCad's own name when this server does not know the type.")
    description: str
    settings: dict[str, Any]
    kicad_settings: dict[str, Any] = Field(description="Settings this server does not know.")


class DestinationRecord(Record):
    id: str
    type: str
    description: str
    output_path: str
    jobs: list[str] = Field(description="Empty means every job.")


class JobsetRecord(Record):
    jobs: list[JobRecord]
    destinations: list[DestinationRecord]


class ManageJobsetOutput(ToolOutput):
    path: str
    revision: str
    changed: bool
    id: str | None = Field(None, description="The job or destination that was added or changed.")
    jobset: JobsetRecord


async def manage_jobset(args: ManageJobsetInput, ctx: ToolContext) -> ManageJobsetOutput:
    path, project = _locate(args, ctx)
    if args.action == "create":
        if path.exists():
            raise OkmError(
                ErrorKind.CONFLICT,
                f"{path.name} already exists.",
                reason="target_exists",
                paths=[str(path)],
            )
        data, before = blank_jobset(path.name), None
        changed = None
    else:
        data, raw = read_jobset(path)
        before = file_revision(raw)
        if args.expected_revision not in (None, before):
            raise OkmError(
                ErrorKind.CONFLICT,
                f"{path.name} changed since it was read.",
                reason="revision_mismatch",
                paths=[str(path)],
                expected_revision=args.expected_revision,
                current_revision=before,
            )
        if args.action == "get":
            return _result(path, before, False, None, data)
        changed = await _edit(args, data, project, ctx)
    for document in _documents(path, project):
        check_not_open_in_kicad(document)
    new = to_bytes(data)
    if before is not None and new == read_bytes(path):
        return _result(path, before, False, changed, data)
    revision = write_document(
        path,
        new,
        lock_dir=ctx.settings.lock_dir,
        expected_revision=before,
        must_not_exist=before is None,
        backup=ctx.settings.backup_policy,
    )
    return _result(path, revision, True, changed, data)


def _locate(args: ManageJobsetInput, ctx: ToolContext) -> tuple[Path, Path | None]:
    """The jobset, and the project file it belongs to."""
    project = None
    if args.project is not None:
        project = resolve_path(args.project, ctx.settings)
        if project.is_dir():
            project = _only_project(project)
        if project is None or project.suffix != ".kicad_pro" or not project.is_file():
            raise OkmError(
                ErrorKind.NOT_FOUND, "No KiCad project was found.", what="project", field="project"
            )
    path = resolve_path(args.path, ctx.settings, base=project.parent if project else None)
    if path.suffix != ".kicad_jobset":
        raise invalid("path", "Expected a .kicad_jobset file.", "unsupported_extension")
    if args.action != "create" and not path.is_file():
        raise OkmError(
            ErrorKind.NOT_FOUND, f"No such jobset: {path}", what="jobset", path=str(path)
        )
    return path, project or _only_project(path.parent)


def _only_project(folder: Path) -> Path | None:
    found = list(folder.glob("*.kicad_pro"))
    return found[0] if len(found) == 1 else None


def _documents(path: Path, project: Path | None) -> list[Path]:
    """What KiCad may hold while it also holds the jobset."""
    if project is None:
        return [path]
    suffixes = (".kicad_pro", ".kicad_pcb", ".kicad_sch")
    return [path, *(project.with_suffix(suffix) for suffix in suffixes)]


def _result(
    path: Path, revision: str, changed: bool, changed_id: str | None, data: dict[str, Any]
) -> ManageJobsetOutput:
    jobs: list[JobRecord] = []
    for row in data["jobs"]:
        name, settings, other = describe_job(row)
        text = str(row.get("description") or "")
        jobs.append(
            JobRecord(
                id=row["id"], type=name, description=text, settings=settings, kicad_settings=other
            )
        )
    destinations = [
        DestinationRecord(
            id=row["id"],
            type=row["type"],
            description=str(row.get("description") or ""),
            output_path=str((row.get("settings") or {}).get("output_path") or ""),
            jobs=list(row.get("only") or []),
        )
        for row in data["outputs"]
    ]
    return ManageJobsetOutput(
        path=str(path),
        revision=revision,
        changed=changed,
        id=changed_id,
        jobset=JobsetRecord(jobs=jobs, destinations=destinations),
    )


# Edits ------------------------------------------------------------------------------------------


def _find(rows: list[dict[str, Any]], wanted: str | None, what: str) -> dict[str, Any]:
    if wanted is None:
        raise invalid(f"{what}.id", f"Give the id of the {what}.", "id_required")
    for row in rows:
        if row["id"] == wanted:
            return row
    raise OkmError(
        ErrorKind.NOT_FOUND,
        f"The jobset has no {what} {wanted}.",
        what=what,
        name=wanted,
        known=[row["id"] for row in rows],
    )


async def _edit(
    args: ManageJobsetInput, data: dict[str, Any], project: Path | None, ctx: ToolContext
) -> str:
    """Apply one action to ``data`` and return the id it was about."""
    if args.action.endswith("_job"):
        if args.job is None:
            raise invalid("job", f"{args.action} needs job.", "job_required")
        return await _edit_job(args, args.job, data, project, ctx)
    if args.destination is None:
        raise invalid("destination", f"{args.action} needs destination.", "destination_required")
    return _edit_destination(args.action, args.destination, data)


async def _edit_job(
    args: ManageJobsetInput,
    job: JobInput,
    data: dict[str, Any],
    project: Path | None,
    ctx: ToolContext,
) -> str:
    rows: list[dict[str, Any]] = data["jobs"]
    if args.action == "add_job":
        if job.type is None:
            raise invalid("job.type", "A new job needs a type.", "type_required")
        row: dict[str, Any] = {"id": new_id(), "type": "", "description": job.description or ""}
        major, board = await _target(project, ctx)
        known = job_type(job.type, major)
        row["type"] = known.kicad
        _require_settings(job)
        given = _with_layers(job.type, known, {**known.defaults, **job.settings}, board, ctx)
        row["settings"] = {**known.fixed, **encode_settings(job.type, known, given, major)}
        rows.append(row)
    else:
        row = _find(rows, job.id, "job")
    if args.action == "update_job":
        name, *_ = describe_job(row)
        if job.type not in (None, name):
            raise invalid("job.type", "The type of a job cannot change.", "type_is_fixed")
        if job.description is not None:
            row["description"] = job.description
        if job.settings:
            major, board = await _target(project, ctx)
            known = job_type(name, major)
            given = job.settings
            if known.layers is not None:
                _check_layers(given, board)
            row["settings"] = {
                **(row.get("settings") or {}),
                **encode_settings(name, known, given, major),
            }
    elif args.action == "move_job":
        if args.position is None or args.position >= len(rows):
            raise invalid(
                "position", f"position must be from 0 to {len(rows) - 1}.", "out_of_range"
            )
        rows.remove(row)
        rows.insert(args.position, row)
    elif args.action == "remove_job":
        _remove_job(row, data, ctx)
    if args.action != "remove_job" and row["type"] == "special_execute":
        command = str((row.get("settings") or {}).get("command") or "")
        if problem := command_problem(command, ctx.settings, project.parent if project else None):
            ctx.warn(
                "execute_command_not_allowlisted",
                f"run_jobset will refuse this job: {problem} Only the person who runs this "
                "server can allow a command, with jobset_commands in the server's config file.",
            )
    return row["id"]


def _require_settings(job: JobInput) -> None:
    for name in {"copy_files": ("source",), "execute_command": ("command",)}.get(
        job.type or "", ()
    ):
        if not job.settings.get(name):
            raise invalid(f"job.settings.{name}", f"A {job.type} job needs {name}.", "required")


def _remove_job(row: dict[str, Any], data: dict[str, Any], ctx: ToolContext) -> None:
    users = [d for d in data["outputs"] if row["id"] in (d.get("only") or [])]
    if alone := [d["id"] for d in users if len(d["only"]) == 1]:
        raise invalid(
            "job.id",
            f"This is the only job of destination {alone[0]}. Without it, the destination would "
            "run every job. Change or remove the destination first.",
            "only_job_of_destination",
            destinations=alone,
        )
    for destination in users:
        destination["only"].remove(row["id"])
    if users:
        ids = ", ".join(d["id"] for d in users)
        ctx.warn("job_removed_from_destinations", f"The job was also removed from {ids}.")
    data["jobs"].remove(row)


async def _target(project: Path | None, ctx: ToolContext) -> tuple[int | None, SavedBoard | None]:
    """The oldest KiCad that has to run the jobset, and the project's board."""
    text = (await ctx.kicad.cli_version() or "").partition(".")[0]
    majors = [int(text)] if text.isdigit() else []
    board = None
    if project is not None and (path := project.with_suffix(".kicad_pcb")).is_file():
        content = read_bytes(path)
        board = SavedBoard(path, parse(content, path=path).root)
        major = inspect(content, path=path).major
        majors += [] if major is None else [major]
    return (min(majors) if majors else None), board


def _check_layers(settings: dict[str, Any], board: SavedBoard | None) -> None:
    for key in ("layers", "common_layers"):
        names = settings.get(key)
        if board is not None and isinstance(names, list):
            board.require_layers([str(n) for n in names], f"job.settings.{key}")  # pyright: ignore


def _with_layers(
    name: str,
    known: JobType,
    settings: dict[str, Any],
    board: SavedBoard | None,
    ctx: ToolContext,
) -> dict[str, Any]:
    """A jobset holds explicit layers, so a selection is replaced by the board's layers."""
    if known.layers is None:
        return settings
    selection = settings.pop("layer_selection", known.layers) if name == "gerbers" else known.layers
    if "layers" in settings:
        _check_layers(settings, board)
        return settings
    if selection not in ("fabrication", "all_enabled"):
        raise invalid(
            "job.settings.layer_selection",
            "A jobset can use fabrication or all_enabled.",
            "bad_setting",
        )
    if board is None:
        if selection == "all_enabled":
            raise invalid("job.settings.layers", "Without a board, give the layers.", "no_board")
        ctx.warn("layers_assumed", "No board was found, so the job plots a two-layer board.")
        layers: Sequence[str] = ("F.Cu", "B.Cu", *FABRICATION)
    else:
        _check_layers(settings, board)
        table = board.layers
        layers = [x.name for x in table if selection != "fabrication" or _made(x.name, x.copper)]
    return {**settings, "layers": list(layers)}


def _made(name: str, copper: bool) -> bool:
    return copper or name in FABRICATION


def _edit_destination(action: Action, destination: DestinationInput, data: dict[str, Any]) -> str:
    rows: list[dict[str, Any]] = data["outputs"]
    if action == "add_destination":
        if destination.type is None or not destination.output_path:
            raise invalid(
                "destination", "A new destination needs type and output_path.", "required"
            )
        row: dict[str, Any] = {
            "id": new_id(),
            "type": destination.type,
            "description": "",
            "settings": {},
            "only": [],
        }
        rows.append(row)
    else:
        row = _find(rows, destination.id, "destination")
    if action == "remove_destination":
        rows.remove(row)
        return row["id"]
    if destination.jobs is not None:
        known = [job["id"] for job in data["jobs"]]
        if unknown := [i for i in destination.jobs if i not in known]:
            raise invalid(
                "destination.jobs",
                f"The jobset has no job {unknown[0]}.",
                "unknown_job",
                known=known,
            )
        row["only"] = list(dict.fromkeys(destination.jobs))
    if destination.type is not None:
        row["type"] = destination.type
    if destination.description is not None:
        row["description"] = destination.description
    settings: dict[str, Any] = {**(row.get("settings") or {})}
    if destination.output_path is not None:
        if not destination.output_path.strip():
            raise invalid("destination.output_path", "The path is empty.", "path")
        settings["output_path"] = destination.output_path
    if row["type"] == "archive":
        settings.setdefault("format", "zip")
    elif destination.archive_format is not None:
        raise invalid("destination.archive_format", "Only an archive has a format.", "archive_only")
    row["settings"] = settings
    return row["id"]
