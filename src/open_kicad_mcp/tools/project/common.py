# SPDX-License-Identifier: Apache-2.0
"""Arguments and checks that several project tools share."""

from __future__ import annotations

import re
from collections.abc import Iterable, Sequence
from pathlib import Path
from typing import Annotated, Any

from pydantic import Field

from open_kicad_mcp.errors import ErrorKind, OkmError
from open_kicad_mcp.kicad import formats
from open_kicad_mcp.kicad.ipc import canonical_path
from open_kicad_mcp.kicad.safety import FileChange, check_not_open_in_kicad, run_transaction
from open_kicad_mcp.projects import ProjectFiles
from open_kicad_mcp.server import ToolContext

ProjectPath = Annotated[
    str, Field(description="Project file (.kicad_pro), its directory, or its schematic or board.")
]
DryRun = Annotated[bool, Field(description="Only return the plan. Nothing is changed.")]
PlanRevision = Annotated[
    str | None,
    Field(description="The plan_revision of a dry run of the same request. Needed to apply."),
]
LIVE_TIMEOUT_S = 5


def invalid(field: str, message: str, reason: str, **fields: Any) -> OkmError:
    return OkmError(ErrorKind.INVALID_ARGUMENT, message, field=field, reason=reason, **fields)


def not_found(what: str, path: Path | str) -> OkmError:
    name = Path(path).name
    return OkmError(
        ErrorKind.NOT_FOUND, f"{name} does not exist.", what=what, name=name, path=str(path)
    )


def exists(paths: Iterable[Path], reason: str = "target_exists") -> OkmError:
    return OkmError(
        ErrorKind.CONFLICT,
        "Files are in the way, so nothing was written.",
        reason=reason,
        paths=[str(p) for p in paths],
    )


def project_name(raw: str, field: str = "name") -> str:
    """A name that can be a file stem on every system."""
    name = raw.removesuffix(".kicad_pro")
    if (
        not 1 <= len(name) <= 100
        or name != name.strip()
        or name.endswith(".")
        or re.search(r'[<>:"/\\|?*\x00-\x1f\x7f]', name)
    ):
        raise invalid(field, "The name cannot be used as a file name.", "bad_name")
    return name


async def refuse_open(
    ctx: ToolContext, paths: Iterable[Path], *, project: ProjectFiles | None = None
) -> None:
    """Fail while KiCad has any of ``paths`` open, or anything of ``project``."""
    wanted = list(paths)
    if project is not None:
        roles = project.roles
        wanted += [roles[r] for r in ("project_file", "root_schematic", "board")]
    held: dict[str, None] = {}
    for path in wanted:
        try:
            check_not_open_in_kicad(path)
        except OkmError as exc:
            if exc.reason != "file_open_in_kicad":
                raise
            held[str(path)] = None
    try:
        documents = (await ctx.kicad.live_status(LIVE_TIMEOUT_S)).documents
    except OkmError:  # the sandbox refused the socket, so there is nothing to ask
        documents = []
    names = {canonical_path(p): p for p in wanted}
    for document in documents:
        if document.path is None:
            continue
        path = Path(document.path)
        if match := names.get(canonical_path(path)):
            held[str(match)] = None
        elif (
            project is not None
            and document.project_name == project.name
            and canonical_path(path.parent) == canonical_path(project.directory)
        ):
            held[str(path)] = None
    if not held:
        return
    files = ", ".join(Path(p).name for p in held)
    raise OkmError(
        ErrorKind.NOT_PERMITTED,
        f"KiCad has {files} open, so nothing was changed.",
        reason="file_open_in_kicad",
        hint=f"Close {'the project' if project else files} in KiCad and retry.",
        path=next(iter(held)),
        paths=list(held),
    )


def check_plan(dry_run: bool, expected: str | None, actual: str) -> None:
    """Applying needs the revision of a plan that still holds."""
    if dry_run:
        return
    if expected is None:
        raise invalid(
            "expected_plan_revision",
            "Applying needs the plan_revision of a dry run.",
            "plan_revision_required",
        )
    if expected != actual:
        raise OkmError(
            ErrorKind.STALE_TARGET,
            "The plan no longer fits the files or the request. Nothing was changed.",
            reason="plan_revision_mismatch",
            hint="Make a new dry run and check it.",
            expected_revision=expected,
            current_revision=actual,
        )


def write_files(
    ctx: ToolContext, folder: Path, changes: Sequence[FileChange], label: str
) -> dict[Path, str | None]:
    """Write several files as one undoable edit."""
    settings = ctx.settings
    return run_transaction(
        folder,
        changes,
        lock_dir=settings.lock_dir,
        backup=settings.backup_policy,
        label=label,
        allowed_roots=settings.allowed_roots,
    )


def project_major(files: ProjectFiles) -> int:
    """The KiCad release whose format a project uses. Its own file does not say."""
    majors = [
        info.major
        for role in ("root_schematic", "board")
        if files.roles[role].is_file()
        and (info := formats.inspect_file(files.roles[role])).major is not None
    ]
    return max((m for m in majors if m), default=formats.BASELINE_MAJOR)
