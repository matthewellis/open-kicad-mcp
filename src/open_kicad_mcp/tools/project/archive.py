# SPDX-License-Identifier: Apache-2.0
"""archive_project (A-INV-PRJ-01)."""

from __future__ import annotations

import hashlib
import re
import stat
import tempfile
import zipfile
from datetime import datetime
from pathlib import Path, PurePosixPath
from typing import Annotated, Any, Literal

from pydantic import Field

from open_kicad_mcp.errors import ErrorKind, OkmError
from open_kicad_mcp.handles import file_revision
from open_kicad_mcp.kicad.project_files import collect, project_tree
from open_kicad_mcp.kicad.safety import FileChange, atomic_write, current_revision
from open_kicad_mcp.projects import ProjectFiles, resolve_project
from open_kicad_mcp.server import ToolContext
from open_kicad_mcp.settings import resolve_path
from open_kicad_mcp.toolsets import ToolInput, ToolOutput

from . import describe
from .common import exists, invalid, not_found, refuse_open, write_files

Category = Literal["design", "libraries", "fabrication", "models", "documents"]
MAX_EXPANDED_BYTES = 4 << 30
MAX_RATIO = 50
PRIVATE_FOLDERS = {".git", ".okm", ".history"}


class ArchiveProjectInput(ToolInput):
    action: Literal["archive", "unarchive"]
    project: Annotated[str | None, Field(description="archive: the project to pack.")] = None
    output: Annotated[
        str | None, Field(description="archive: the zip; by default a dated one in the project.")
    ] = None
    include: Annotated[
        list[Category], Field(description="archive: kinds of files. design is always included.")
    ] = ["design", "libraries", "fabrication", "models", "documents"]
    extra_globs: Annotated[
        list[str] | None, Field(description="archive: more files, relative to the project folder.")
    ] = None
    archive: Annotated[str | None, Field(description="unarchive: the zip to unpack.")] = None
    extract_to: Annotated[
        str | None, Field(description="unarchive: the target folder; created if missing.")
    ] = None
    overwrite: bool = False
    expected_revision: Annotated[
        str | None,
        Field(description="unarchive: revision of the .kicad_pro that would be replaced."),
    ] = None


class ArchiveProjectOutput(ToolOutput):
    archive: dict[str, Any] | None = None
    entries: list[dict[str, Any]] | None = None
    missing_references: list[dict[str, Any]] | None = None
    extracted: list[dict[str, Any]] | None = None
    project: dict[str, Any] | None = None
    replaced: list[str] | None = None
    changed: bool


async def archive_project(args: ArchiveProjectInput, ctx: ToolContext) -> ArchiveProjectOutput:
    if args.action == "archive":
        _only(args, ("archive", "extract_to", "expected_revision"), "archive")
        if args.project is None:
            raise invalid("project", "Archiving needs a project.", "missing")
        return _archive(args, resolve_project(args.project, ctx.settings), ctx)
    _only(args, ("project", "output", "include", "extra_globs"), "unarchive")
    for name in ("archive", "extract_to"):
        if getattr(args, name) is None:
            raise invalid(name, f"Unarchiving needs {name}.", "missing")
    assert args.archive is not None
    assert args.extract_to is not None
    source = resolve_path(args.archive, ctx.settings)
    if not source.is_file():
        raise not_found("archive", source)
    return await _unarchive(args, source, resolve_path(args.extract_to, ctx.settings), ctx)


def _only(args: ArchiveProjectInput, others: tuple[str, ...], action: str) -> None:
    if wrong := [name for name in others if name in args.model_fields_set]:
        raise invalid(wrong[0], f"{wrong[0]} has no use with {action}.", "wrong_action")


def matching_files(folder: Path, globs: list[str], field: str) -> list[Path]:
    """Files of a project folder that match patterns such as ``docs/**/*.pdf``."""
    tree = set(project_tree(folder))
    found: dict[Path, None] = {}
    for index, pattern in enumerate(globs):
        if not pattern or pattern.startswith("/") or ".." in PurePosixPath(pattern).parts:
            raise invalid(f"{field}[{index}]", "Give a pattern inside the project.", "bad_glob")
        found.update((path, None) for path in sorted(folder.glob(pattern)) if path in tree)
    return list(found)


def _archive(
    args: ArchiveProjectInput, files: ProjectFiles, ctx: ToolContext
) -> ArchiveProjectOutput:
    folder = files.directory
    now = datetime.now().astimezone()  # the local time, for a file name the user reads
    output = (
        resolve_path(args.output, ctx.settings)
        if args.output is not None
        else folder / f"{files.name}-{now:%Y%m%d-%H%M%S}.zip"
    )
    if output.suffix.lower() != ".zip":
        raise invalid("output", "Expected a .zip file.", "unsupported_extension")
    if output.exists() and not args.overwrite:
        raise exists([output], "file_exists")
    content = collect(files, args.include, allowed_roots=ctx.settings.allowed_roots)
    for path in matching_files(folder, args.extra_globs or [], "extra_globs"):
        content.add(path, "extra")
    content.files.pop(output, None)
    if output.parent != folder and output.parent in {p.parent for p in content.files}:
        # The next archive would contain this one.
        raise invalid(
            "output",
            f"The archive includes files of the folder {output.parent.name}.",
            "output_inside_archive",
        )

    entries: list[dict[str, Any]] = []
    output.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="okm-zip-") as temporary:
        staged = Path(temporary) / "project.zip"
        with zipfile.ZipFile(staged, "w", zipfile.ZIP_DEFLATED, strict_timestamps=False) as packed:
            for path, category in sorted(content.files.items(), key=lambda i: content.name(i[0])):
                name = content.name(path)
                packed.write(path, name)
                size = packed.getinfo(name).file_size
                entries.append({"name": name, "size": size, "category": category})
        data = staged.read_bytes()
    atomic_write(output, data, must_not_exist=not args.overwrite)
    return ArchiveProjectOutput(
        archive={
            "path": str(output),
            "size_bytes": len(data),
            "sha256": hashlib.sha256(data).hexdigest(),
        },
        entries=entries,
        missing_references=[vars(m) for m in content.missing.values()],
        changed=True,
    )


async def _unarchive(
    args: ArchiveProjectInput, source: Path, target: Path, ctx: ToolContext
) -> ArchiveProjectOutput:
    if target.exists() and not target.is_dir():
        raise invalid("extract_to", "The path is not a folder.", "not_a_directory")
    try:
        with zipfile.ZipFile(source) as packed:
            infos = _checked(packed, source, ctx)
            places = {target / name: info for name, info in infos.items()}
            for path in places:
                if not path.resolve().is_relative_to(target):  # a link that is already there
                    raise _unsafe(path.relative_to(target).as_posix())
            present = [p for p in places if p.exists()]
            if present and not args.overwrite:
                raise exists(present, "file_exists")
            await refuse_open(ctx, [*places, *target.glob("*.kicad_pro")])
            projects = [p for p in places if p.suffix == ".kicad_pro" and p.parent == target]
            _check_expected(args.expected_revision, projects)
            content = {path: packed.read(info) for path, info in places.items()}
    except (zipfile.BadZipFile, NotImplementedError, EOFError, RuntimeError) as exc:
        raise invalid("archive", f"The file is not a readable zip: {exc}", "not_a_zip") from exc
    if not content:
        raise invalid("archive", "The zip holds no files.", "empty_archive")
    target.mkdir(parents=True, exist_ok=True)
    changes = [FileChange(p, current_revision(p), d) for p, d in content.items()]
    write_files(ctx, target, changes, "archive_project")
    project = None
    if projects:
        files = resolve_project(str(min(projects)), ctx.settings)
        project = {
            "name": files.name,
            "directory": str(files.directory),
            "project_file": str(files.project_file),
            "files": {r: describe.describe_file(p, ctx.warn) for r, p in files.roles.items()},
        }
    return ArchiveProjectOutput(
        extracted=[{"path": str(p), "size": len(d)} for p, d in content.items()],
        project=project,
        replaced=[str(p) for p in present],
        changed=True,
    )


def _unsafe(name: str) -> OkmError:
    return invalid(
        "archive",
        f"The zip entry {name!r} is not a plain file inside the target folder.",
        "unsafe_entry",
        entry=name,
    )


def _checked(packed: zipfile.ZipFile, source: Path, ctx: ToolContext) -> dict[str, zipfile.ZipInfo]:
    """The files to extract by relative name, after looking at every entry."""
    found: dict[str, zipfile.ZipInfo] = {}
    skipped: list[str] = []
    folded: set[str] = set()
    for info in packed.infolist():
        # zipfile cuts names at a NUL and turns the system's separator into a slash.
        raw = info.orig_filename
        name = raw.replace("\\", "/")
        mode = info.external_attr >> 16
        path = PurePosixPath(name)
        if (
            not path.parts
            or "\0" in raw
            or path.is_absolute()
            or ".." in path.parts
            or re.match(r"[A-Za-z]:", name)
            or stat.S_IFMT(mode) not in {0, stat.S_IFREG, stat.S_IFDIR}
        ):
            raise _unsafe(raw)
        if info.is_dir():
            continue
        if info.flag_bits & 1:
            raise invalid("archive", "The zip is encrypted.", "encrypted")
        if PRIVATE_FOLDERS & {part.lower() for part in path.parts}:
            skipped.append(name)
            continue
        if (key := str(path).casefold()) in folded:
            raise _unsafe(raw)  # two entries for one file
        folded.add(key)
        found[str(path)] = info
    total = sum(i.file_size for i in packed.infolist())
    if total > min(MAX_EXPANDED_BYTES, MAX_RATIO * source.stat().st_size):
        raise invalid(
            "archive",
            "The zip would expand to far more data than a project holds.",
            "zip_bomb_suspected",
            expanded_bytes=total,
        )
    if skipped:
        ctx.warn(
            "private_entries_skipped",
            f"{len(skipped)} entries in git, history or server folders were not extracted.",
        )
    return found


def _check_expected(expected: str | None, projects: list[Path]) -> None:
    if expected is None:
        return
    for path in projects:
        if path.exists() and file_revision(path.read_bytes()) == expected:
            return
    raise OkmError(
        ErrorKind.CONFLICT,
        "The project in the target folder is not the expected one. Nothing was written.",
        reason="revision_mismatch",
        paths=[str(p) for p in projects],
    )
