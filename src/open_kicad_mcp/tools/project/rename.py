# SPDX-License-Identifier: Apache-2.0
"""rename_project (A-PRJ-03)."""

from __future__ import annotations

import contextlib
import os
from pathlib import Path
from typing import Annotated, Any

from pydantic import Field

from open_kicad_mcp.handles import file_revision, plan_revision
from open_kicad_mcp.kicad.libraries import find_paths
from open_kicad_mcp.kicad.project_files import TABLES, project_sheets, rename_in_file
from open_kicad_mcp.kicad.safety import FileChange
from open_kicad_mcp.kicad.sexpr import read_bytes
from open_kicad_mcp.projects import ProjectFiles, resolve_project
from open_kicad_mcp.server import ToolContext
from open_kicad_mcp.toolsets import ToolInput, ToolOutput

from .common import (
    DryRun,
    PlanRevision,
    ProjectPath,
    check_plan,
    exists,
    invalid,
    project_name,
    refuse_open,
    write_files,
)

RENAMED_ROLES = ("project_file", "root_schematic", "board", "local_settings", "custom_rules")


class RenameProjectInput(ToolInput):
    project: ProjectPath
    new_name: Annotated[str, Field(description="The new project name, used as the file stem.")]
    rename_directory: Annotated[
        bool, Field(description="Also rename the folder when it has the project's old name.")
    ] = False
    dry_run: DryRun = True
    expected_plan_revision: PlanRevision = None


class RenameProjectOutput(ToolOutput):
    dry_run: bool
    old_name: str
    new_name: str
    renamed: bool
    files: list[dict[str, str]]
    content_rewrites: list[dict[str, Any]]
    backups_folder: dict[str, str] | None
    directory: dict[str, str] | None
    plan_revision: str
    revisions: dict[str, str] | None = None
    changed: bool


async def rename_project(args: RenameProjectInput, ctx: ToolContext) -> RenameProjectOutput:
    files = resolve_project(args.project, ctx.settings)
    old, new, folder = files.name, project_name(args.new_name, "new_name"), files.directory
    if new == old:
        return RenameProjectOutput(
            dry_run=args.dry_run,
            old_name=old,
            new_name=new,
            renamed=False,
            files=[],
            content_rewrites=[],
            backups_folder=None,
            directory=None,
            plan_revision=plan_revision("rename_project", [old, new], {}, []),
            changed=False,
        )
    moves = {
        path: folder / (new + path.suffix)
        for role in RENAMED_ROLES
        if (path := files.roles[role]).is_file()
    }
    if any(t.exists() and t.samefile(s) for s, t in moves.items()):
        raise invalid(
            "new_name",
            "This file system does not tell upper and lower case apart, so these names are the "
            "same file. Rename to another name first.",
            "case_only_change",
        )
    if taken := [t for t in moves.values() if os.path.lexists(t)]:
        raise exists(taken)

    sheets, problems = project_sheets(files, ctx.settings.allowed_roots)
    for problem in problems:
        ctx.warn(problem.kind, problem.message)
    inside = [p for p in sheets if p.is_relative_to(folder)]
    for path in sheets.keys() - set(inside):
        ctx.warn(
            "sheet_outside_project",
            f"{path} is outside the project and keeps the old name in its symbol instances, so "
            "its symbols lose their references until the design is annotated again.",
        )
    await refuse_open(ctx, inside, project=files)

    # Content comes first: every file is read once, so the plan and the result cannot differ.
    before: dict[Path, bytes] = {p: read_bytes(p) for p in dict.fromkeys([*moves, *inside])}
    after: dict[Path, bytes] = {}
    rewrites: list[dict[str, Any]] = []
    for path, data in before.items():
        after[path], counts = rename_in_file(path, data, old, new)
        name = path.relative_to(folder).as_posix()
        rewrites += [{"file": name, "kind": k, "count": n} for k, n in counts.items()]

    directory = _directory_plan(files, new) if args.rename_directory else None
    base = Path(directory["to"]) if directory and "to" in directory else folder
    backups = _backups_plan(folder, base, old, new)
    renames = [
        {"from": str(source), "to": str(base / target.name), "role": role}
        for role in RENAMED_ROLES
        if (target := moves.get(source := files.roles[role])) is not None
    ]
    revisions = {str(p): file_revision(d) for p, d in before.items()}
    revision = plan_revision(
        "rename_project",
        [str(files.project_file), new, args.rename_directory],
        revisions,
        [renames, rewrites, directory, backups],
    )
    check_plan(args.dry_run, args.expected_plan_revision, revision)
    _warn_library_tables(ctx, folder)

    written = None
    if not args.dry_run:
        changes: list[FileChange] = []
        for path, data in after.items():
            if target := moves.get(path):
                changes.append(FileChange(target, None, data))
                changes.append(FileChange(path, revisions[str(path)], None))
            elif data != before[path]:
                changes.append(FileChange(path, revisions[str(path)], data))
        done = write_files(ctx, folder, changes, "rename_project")
        backups = _move(backups, ctx, folder / f"{old}-backups", folder / f"{new}-backups")
        directory = _move(directory, ctx, folder, folder.with_name(new))
        base = Path(directory["to"]) if directory and "to" in directory else folder
        if backups and "to" in backups:
            backups = {**backups, "to": str(base / f"{new}-backups")}
        for rename in renames:
            rename["to"] = str(base / Path(rename["to"]).name)
        written = {str(base / p.relative_to(folder)): r for p, r in done.items() if r is not None}
    return RenameProjectOutput(
        dry_run=args.dry_run,
        old_name=old,
        new_name=new,
        renamed=True,
        files=renames,
        content_rewrites=rewrites,
        backups_folder=backups,
        directory=directory,
        plan_revision=revision,
        revisions=written,
        changed=not args.dry_run,
    )


def _directory_plan(files: ProjectFiles, new: str) -> dict[str, str]:
    folder = files.directory
    if folder.name != files.name:
        reason = "The folder does not have the project's old name."
    elif os.path.lexists(folder.with_name(new)):
        reason = "The target folder exists."
    else:
        return {"from": str(folder), "to": str(folder.with_name(new))}
    return {"from": str(folder), "skipped_reason": reason}


def _backups_plan(folder: Path, base: Path, old: str, new: str) -> dict[str, str] | None:
    source = folder / f"{old}-backups"
    if not source.is_dir():
        return None
    if os.path.lexists(folder / f"{new}-backups"):
        return {"from": str(source), "skipped_reason": "The target folder exists."}
    return {"from": str(source), "to": str(base / f"{new}-backups")}


def _move(
    plan: dict[str, str] | None, ctx: ToolContext, source: Path, target: Path
) -> dict[str, str] | None:
    """Rename a folder after the files are safe. A failure is reported, not raised."""
    if plan is None or "to" not in plan:
        return plan
    try:
        source.rename(target)
        return plan
    except OSError as exc:
        ctx.warn("folder_not_renamed", f"{source} could not be renamed: {exc.strerror}")
        return {"from": str(source), "skipped_reason": str(exc.strerror)}


def _warn_library_tables(ctx: ToolContext, folder: Path) -> None:
    config = find_paths(ctx.kicad.cli().path).config_dir
    if config is None:
        return
    for name in TABLES:
        with contextlib.suppress(OSError, ValueError):
            if str(folder) in (config / name).read_text("utf-8"):
                ctx.warn(
                    "global_library_table",
                    f"KiCad's global {name} mentions this project's folder. It was not changed.",
                )
