# SPDX-License-Identifier: Apache-2.0
"""What the library authoring tools share: opening a library for writing, and saving."""

from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path
from typing import Annotated

from pydantic import Field

from open_kicad_mcp.errors import ErrorKind, OkmError
from open_kicad_mcp.kicad.libraries import Kind, Libraries
from open_kicad_mcp.kicad.library_edit import SymbolLibraryEdit, check_revision, save
from open_kicad_mcp.kicad.safety import FileChange
from open_kicad_mcp.server import ToolContext
from open_kicad_mcp.settings import resolve_path

from .common import locate

ExpectedRevision = Annotated[
    str | None,
    Field(description="Fail unless this is still the file's revision, from an earlier result."),
]
PlanRevision = Annotated[
    str | None,
    Field(description="The plan_revision of the dry run. Required when `dry_run` is false."),
]


def commit(ctx: ToolContext, path: Path, changes: Sequence[FileChange], label: str) -> bool:
    """Write the changes to the library or table at ``path``; return whether there were any."""
    folders = (path.parent, *path.parent.parents)
    project = next((f for f in folders if any(f.glob("*.kicad_pro"))), None)
    return save(
        changes,
        lock_dir=ctx.settings.lock_dir,
        journal_dir=project or ctx.settings.data_dir,
        backup=ctx.settings.backup_policy,
        allowed_roots=ctx.settings.allowed_roots,
        label=label,
    )


def open_library(
    raw: str, ctx: ToolContext, libs: Libraries, expected_revision: str | None
) -> SymbolLibraryEdit:
    """An existing library, by nickname or path, that the server may write to."""
    path = resolve_path(str(locate(raw, Kind.SYMBOL, ctx, libs)[1]), ctx.settings)
    return _checked(SymbolLibraryEdit.open(path), expected_revision)


def target_library(
    raw: str,
    field: str,
    ctx: ToolContext,
    expected_revision: str | None,
    *,
    base: Path | None = None,
) -> tuple[SymbolLibraryEdit, bool]:
    """A library by path, and whether it is a new one."""
    if not raw.endswith((".kicad_sym", ".kicad_symdir")):
        raise OkmError(
            ErrorKind.INVALID_ARGUMENT,
            "Name a .kicad_sym file or a .kicad_symdir directory.",
            field=field,
            reason="unsupported_extension",
        )
    path = resolve_path(raw, ctx.settings, base=base)
    if path.exists():
        if path.is_dir() != (path.suffix == ".kicad_symdir"):
            raise OkmError(
                ErrorKind.INVALID_ARGUMENT,
                f"{path.name} is not a KiCad symbol library.",
                field=field,
                reason="wrong_file_type",
                path=str(path),
            )
        return _checked(SymbolLibraryEdit.open(path), expected_revision), False
    check_revision(path, None, expected_revision)
    edit = SymbolLibraryEdit.create(path)
    if edit.major < 10:
        ctx.warn(
            "kicad9_format",
            "The new library is in the KiCad 9 format, because its project is a KiCad 9 project.",
        )
    return edit, True


def _checked(edit: SymbolLibraryEdit, expected_revision: str | None) -> SymbolLibraryEdit:
    check_revision(edit.path, edit.revision, expected_revision)
    return edit


def already_there(name: str, path: Path, field: str) -> OkmError:
    return OkmError(
        ErrorKind.CONFLICT,
        f"{path.name} already has a symbol called {name}.",
        reason="exists",
        field=field,
        paths=[str(path)],
    )


def check_plan(dry_run: bool, expected: str | None, current: str) -> None:
    """Applying needs the revision of the plan that the caller has seen."""
    if dry_run:
        return
    if expected is None:
        raise OkmError(
            ErrorKind.INVALID_ARGUMENT,
            "Applying needs the plan_revision of a dry run.",
            field="expected_plan_revision",
            reason="missing",
        )
    if expected != current:
        raise OkmError(
            ErrorKind.STALE_TARGET,
            "The library or the request changed since the dry run.",
            reason="plan_revision_mismatch",
            hint="Run the dry run again.",
            expected_plan_revision=expected,
            plan_revision=current,
        )
