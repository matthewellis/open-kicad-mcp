# SPDX-License-Identifier: Apache-2.0
"""upgrade_kicad_files (A-INV-PRJ-08)."""

from __future__ import annotations

import os
import shutil
import tempfile
from collections import Counter
from pathlib import Path
from typing import Annotated, Any, Literal

from pydantic import Field

from open_kicad_mcp.errors import ErrorKind, OkmError
from open_kicad_mcp.handles import file_revision
from open_kicad_mcp.kicad import embedded_files, formats
from open_kicad_mcp.kicad.cli import Argument, CliProbe, CliRunner, Output
from open_kicad_mcp.kicad.formats import FileType
from open_kicad_mcp.kicad.safety import FileChange, current_revision
from open_kicad_mcp.kicad.schematic import walk_hierarchy
from open_kicad_mcp.kicad.sexpr import parse, read_bytes
from open_kicad_mcp.server import ToolContext
from open_kicad_mcp.settings import resolve_path
from open_kicad_mcp.toolsets import ToolInput, ToolOutput

from .common import DryRun, exists, invalid, not_found, refuse_open, write_files

#: kind -> (type of one document, KiCad's own extension)
KINDS = {
    "sch": (FileType.SCHEMATIC, ".kicad_sch"),
    "pcb": (FileType.BOARD, ".kicad_pcb"),
    "sym": (FileType.SYMBOL_LIBRARY, ".kicad_sym"),
    "fp": (FileType.FOOTPRINT, ".pretty"),
}


class UpgradeInput(ToolInput):
    kind: Literal["sch", "pcb", "sym", "fp"]
    input: Annotated[
        str,
        Field(
            description="A KiCad file, a footprint library folder, or a legacy or third-party "
            "library to convert."
        ),
    ]
    output: Annotated[
        str | None, Field(description="New path; <name>.upgraded.<ext> beside the input if unset.")
    ] = None
    in_place: Annotated[bool, Field(description="Replace the input itself.")] = False
    confirm_in_place: Annotated[
        bool, Field(description="Must be true with in_place: older KiCads cannot read the result.")
    ] = False
    force: Annotated[bool, Field(description="Rewrite a file that is already current.")] = False
    dry_run: DryRun = True
    overwrite: bool = False


class UpgradeOutput(ToolOutput):
    input: dict[str, Any]
    target_version: int
    needs_upgrade: bool
    command: list[str]
    output: dict[str, Any] | None = None
    kicad_cli_version: str
    stderr_tail: str | None = None
    dry_run: bool
    changed: bool


async def upgrade_kicad_files(args: UpgradeInput, ctx: ToolContext) -> UpgradeOutput:
    source = resolve_path(args.input, ctx.settings)
    if not source.exists():
        raise not_found("input", source)
    file_type, suffix = KINDS[args.kind]
    own = source.suffix == suffix and source.is_dir() == (args.kind == "fp")
    if not own:
        _check_foreign(args, source, suffix)
    if args.in_place and not args.confirm_in_place:
        raise invalid(
            "confirm_in_place",
            "Older KiCad versions cannot open the upgraded file. Set confirm_in_place to accept.",
            "confirmation_required",
        )
    if args.in_place and args.output is not None:
        raise invalid("output", "Give either output or in_place.", "mutually_exclusive")

    runner = ctx.kicad.cli_runner()
    probe = CliProbe(runner.path)
    major = await probe.major()
    if not await probe.has_subcommand(f"{args.kind} upgrade"):
        raise OkmError(
            ErrorKind.UNSUPPORTED_CAPABILITY,
            f"This kicad-cli cannot upgrade {args.kind} files.",
            capability=f"cli_{args.kind}_upgrade",
            required_version="10",
            detected=await probe.version(),
        )
    try:
        target_version = formats.stamp(file_type, major)
    except ValueError as exc:
        raise OkmError(
            ErrorKind.UNSUPPORTED_CAPABILITY,
            f"The file format of KiCad {major} is not known to this server.",
            capability="file_format_write_versions",
            detected=await probe.version(),
        ) from exc

    version, generator = _format_of(source, file_type) if own else (None, None)
    if version is not None and version > target_version:
        raise OkmError(
            ErrorKind.UNSUPPORTED_CAPABILITY,
            f"{source.name} is newer than KiCad {major} can read.",
            capability="file_format",
            detected=await probe.version(),
        )
    needed = args.force or version is None or version < target_version
    output = source if args.in_place else _output(args, source, suffix, ctx)
    if output != source and output.exists() and not args.overwrite:
        raise exists([output], "output_exists")

    sources = _documents(source, args.kind, ctx) if own else {}
    for path, data in sources.items():  # also in a dry run, which does not reach the runner
        embedded_files.check_document(data, path.name)
    embedded = _embedded(sources)
    await refuse_open(ctx, [*(sources if args.in_place else ()), output])
    force = ["--force"] if args.force else []
    arguments: list[Argument]
    if args.kind in {"sch", "pcb"}:
        arguments = [args.kind, "upgrade", *force, Path(source.name)]
    else:
        arguments = [args.kind, "upgrade", *force, "--output", Output(output.name), source]
    shown = [a.name if isinstance(a, Output | Path) else a for a in arguments]
    result = UpgradeOutput(
        input={"path": str(source), "format_version": version, "generator_version": generator},
        target_version=target_version,
        needs_upgrade=needed,
        command=["kicad-cli", *shown],
        kicad_cli_version=await probe.version(),
        dry_run=args.dry_run,
        changed=False,
    )
    if major >= 10 and needed and _has_kicad9_files(source):
        ctx.warn(
            "kicad9_cannot_open_result",
            "Other files beside it are in the KiCad 9 format, and KiCad 9 cannot open the result.",
        )
    if args.dry_run or not needed:
        return result

    if args.kind in {"sch", "pcb"}:
        contents, result.stderr_tail = await _in_copy(runner, arguments, source, sources)
    elif args.kind == "fp":
        contents, result.stderr_tail = await _library(runner, arguments, output)
    else:
        done = await runner.run(arguments, overwrite=True)
        result.stderr_tail = done.stderr_tail
        contents = {output: done.contents[output.name]}
    for path, data in contents.items():
        info = formats.inspect(data, path=path)
        if info.file_type is not file_type or info.version != target_version:
            raise OkmError(
                ErrorKind.READBACK_MISMATCH,
                f"kicad-cli did not write {path.name} in the expected format.",
                operation="upgrade_kicad_files",
                details={"format_version": info.version, "expected": target_version},
            )
    if lost := embedded - _embedded(contents):
        ctx.warn(
            "embedded_files_lost",
            "kicad-cli left out embedded files: " + ", ".join(sorted(lost)),
        )
    if output != source and args.kind in {"sch", "pcb"}:
        contents = _beside(contents, source, output, args.overwrite, ctx)
    changes = [FileChange(p, current_revision(p), data) for p, data in contents.items()]
    if args.kind == "fp" and output.is_dir():  # a library that is replaced must lose old parts
        stale = [p for p in output.glob("*.kicad_mod") if p not in contents]
        changes += [FileChange(p, current_revision(p), None) for p in stale]
    changes = [c for c in changes if c.before != c.after]
    folder = output if output.is_dir() else output.parent
    if changes:
        write_files(ctx, output.parent, changes, "upgrade_kicad_files")
    result.output = {
        "path": str(output),
        "format_version": target_version,
        "revision": file_revision(contents[output]) if output in contents else None,
        "files": [str(p) for p in contents if p.is_relative_to(folder)],
    }
    result.changed = bool(changes)
    return result


def _check_foreign(args: UpgradeInput, source: Path, suffix: str) -> None:
    """Anything that is not KiCad's own format of this kind. Only libraries can be converted."""
    other = {s for _, s in KINDS.values()} - {suffix}
    if source.suffix in other or (source.is_dir() and args.kind != "fp"):
        raise invalid("input", f"{source.name} is not a {args.kind} file.", "kind_mismatch")
    if args.kind in {"sch", "pcb"}:
        raise OkmError(
            ErrorKind.UNSUPPORTED_CAPABILITY,
            f"kicad-cli upgrades only {suffix} files.",
            capability=f"cli_{args.kind}_convert_legacy",
            hint="Open the file in KiCad and save it.",
        )
    if args.in_place:
        raise invalid(
            "in_place", "A converted library is a new file; give an output.", "conversion"
        )


def _format_of(source: Path, file_type: FileType) -> tuple[int | None, str | None]:
    """The oldest format in a file or footprint library."""
    files = sorted(source.glob("*.kicad_mod")) if source.is_dir() else [source]
    found = [formats.inspect_file(f) for f in files]
    if not found or any(f.file_type is not file_type for f in found):
        raise invalid("input", f"{source.name} holds no files of this kind.", "kind_mismatch")
    oldest = min(found, key=lambda f: f.version or 0)
    return oldest.version, oldest.generator_version


def _output(args: UpgradeInput, source: Path, suffix: str, ctx: ToolContext) -> Path:
    if args.output is None:
        return source.with_name(f"{source.stem}.upgraded{suffix}")
    output = resolve_path(args.output, ctx.settings)
    if output.suffix != suffix:
        raise invalid("output", f"Expected a {suffix} path.", "unsupported_extension")
    if output == source:
        raise invalid("output", "Use in_place to replace the input.", "same_file")
    if output.exists() and output.is_dir() != (args.kind == "fp"):
        raise invalid("output", "The existing path is of another kind.", "wrong_type")
    return output


def _documents(source: Path, kind: str, ctx: ToolContext) -> dict[Path, bytes]:
    """The files that an upgrade rewrites. For a schematic these are all its sheets."""
    if source.is_dir():
        files = sorted(source.glob("*.kicad_mod"))
    elif kind == "sch":
        design = walk_hierarchy(source, allowed_roots=ctx.settings.allowed_roots)
        for problem in design.problems:
            ctx.warn(problem.kind, problem.message)
        files = list(design.files)
    else:
        files = [source]
    return {f: read_bytes(f) for f in files}


async def _in_copy(
    runner: CliRunner, arguments: list[Argument], source: Path, sources: dict[Path, bytes]
) -> tuple[dict[Path, bytes], str]:
    """Upgrade a private copy, which keeps the folders between the sheets."""
    base = Path(os.path.commonpath([p.parent for p in sources]))
    copy = Path(tempfile.mkdtemp(prefix="okm-upgrade-")).resolve()
    try:
        for path, data in sources.items():
            place = copy / path.relative_to(base)
            place.parent.mkdir(parents=True, exist_ok=True)
            place.write_bytes(data)
        stderr = ""
        for path in dict.fromkeys([*sources, source]):  # kicad-cli rewrites only the file it gets
            done = await runner.run([*arguments[:-1], copy / path.relative_to(base)])
            stderr = done.stderr_tail
        written = {p: read_bytes(copy / p.relative_to(base)) for p in sources}
        return {p: _with_embedded(data, sources[p], p) for p, data in written.items()}, stderr
    finally:
        shutil.rmtree(copy, ignore_errors=True)


def _embedded(documents: dict[Path, bytes]) -> Counter[str]:
    """The names of all embedded files, also those inside symbols and footprints."""
    return Counter(
        file.name
        for path, data in documents.items()
        if b"embedded_files" in data
        for file in embedded_files.entries(parse(data, path=path).root)
    )


def _with_embedded(written: bytes, before: bytes, path: Path) -> bytes:
    """Put back the embedded files that ``sch upgrade`` of KiCad 10.0.6 drops."""
    if b"embedded_files" not in before:
        return written
    old, new = parse(before, path=path).root, parse(written, path=path)
    if old.find("embedded_files") is None or new.root.find("embedded_files") is not None:
        return written
    for head in ("embedded_fonts", "embedded_files"):
        node = old.find(head)
        if node is not None and new.root.find(head) is None:
            new.root.append(node.copy())
    return new.to_bytes()


async def _library(
    runner: CliRunner, arguments: list[Argument], output: Path
) -> tuple[dict[Path, bytes], str]:
    """Write a footprint library to a folder that does not exist yet, as kicad-cli insists."""
    with tempfile.TemporaryDirectory(prefix="okm-upgrade-") as temporary:
        made = Path(temporary).resolve() / output.name
        done = await runner.run([made if isinstance(a, Output) else a for a in arguments])
        return {output / p.name: read_bytes(p) for p in made.glob("*.kicad_mod")}, done.stderr_tail


def _beside(
    contents: dict[Path, bytes], source: Path, output: Path, overwrite: bool, ctx: ToolContext
) -> dict[Path, bytes]:
    """Where a new root goes, and its child sheets when it gets a folder of its own."""
    children = {p: d for p, d in contents.items() if p != source}
    placed = {output: contents[source]}
    if children and output.parent == source.parent:
        ctx.warn(
            "child_sheets_not_upgraded",
            "The new file still uses the original child sheets. Choose an output in another "
            "folder to get upgraded copies of them.",
        )
        return placed
    for path, data in children.items():
        if not path.is_relative_to(source.parent):
            ctx.warn("child_sheet_outside", f"{path} is outside the schematic's folder.")
            continue
        placed[output.parent / path.relative_to(source.parent)] = data
    if not overwrite and (taken := [p for p in placed if p.exists()]):
        raise exists(taken, "output_exists")
    return placed


def _has_kicad9_files(source: Path) -> bool:
    if not any(source.parent.glob("*.kicad_pro")):
        return False
    files = [*source.parent.glob("*.kicad_sch"), *source.parent.glob("*.kicad_pcb")]
    return any(f != source and formats.inspect_file(f).major == 9 for f in files)
