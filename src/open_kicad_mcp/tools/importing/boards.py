# SPDX-License-Identifier: Apache-2.0
"""import_board: a vendor PCB file to .kicad_pcb through kicad-cli (A-PRJ-11)."""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Annotated, Any, Literal

from pydantic import Field

from open_kicad_mcp.errors import ErrorKind, OkmError
from open_kicad_mcp.kicad import formats
from open_kicad_mcp.kicad.cli import CliProbe, CliRunner, Output
from open_kicad_mcp.kicad.safety import check_not_open_in_kicad, current_revision
from open_kicad_mcp.kicad.sexpr import parse
from open_kicad_mcp.server import ToolContext
from open_kicad_mcp.settings import resolve_path
from open_kicad_mcp.toolsets import ToolInput, ToolOutput

#: Every format the spec names; kicad-cli's own list decides which of them work (A-PRJ-11).
FORMATS = ("auto", "altium", "cadstar", "eagle", "fabmaster", "pads", "pcad", "solidworks")
IMPORT_TIMEOUT_S = 600.0
REPORT_SUFFIX = {"json": ".json", "text": ".txt"}


def invalid(field: str, message: str, reason: str = "invalid_value", **more: Any) -> OkmError:
    return OkmError(ErrorKind.INVALID_ARGUMENT, message, field=field, reason=reason, **more)


def missing(path: Path, field: str) -> OkmError:
    return OkmError(
        ErrorKind.NOT_FOUND, f"{path} does not exist.", what="file", path=str(path), field=field
    )


def target_exists(paths: list[Path]) -> OkmError:
    return OkmError(
        ErrorKind.CONFLICT,
        "The output already exists.",
        reason="target_exists",
        paths=[str(p) for p in paths],
        hint="Set overwrite to replace it.",
    )


async def import_formats(probe: CliProbe) -> tuple[str, ...]:
    """The formats `pcb import` accepts, from its help, or refuse when it has no import."""
    if not await probe.has_subcommand("pcb import"):
        raise OkmError(
            ErrorKind.UNSUPPORTED_CAPABILITY,
            "This kicad-cli cannot import boards; KiCad 10 or later is needed.",
            capability="kicad-cli pcb import",
            required_version="10",
            detected=await probe.version(),
        )
    text = await probe.help_text("pcb import")
    match = re.search(r"--format\s+.*?:\s*([a-z, ]+?)\s*\(default", text)
    if match is None:
        return FORMATS
    return tuple(f.strip() for f in match[1].split(",") if f.strip())


def count_footprints(data: bytes) -> tuple[int, int | None]:
    """Footprints at the top level of a board, and its format version."""
    root = parse(data).root
    version = root.find("version")
    stamp = version.get(0) if version is not None else None
    count = sum(1 for _ in root.find_all("footprint"))
    return count, int(stamp) if stamp and stamp.isdigit() else None


async def run_import(
    runner: CliRunner,
    source: Path,
    target: Path,
    fmt: str,
    report: str = "none",
    *,
    overwrite: bool,
    publish: bool = True,
) -> tuple[bytes, str | None, bytes | None]:
    """Run `pcb import` into the staging folder; publish onto ``target`` unless told not to."""
    board = Output("board.kicad_pcb", publish_to=target if publish else None)
    args: list[Any] = ["pcb", "import", "--format", fmt]
    report_out = None
    if report != "none":
        report_out = Output(f"report{REPORT_SUFFIX[report]}")
        args += ["--report-format", report, "--report-file", report_out]
    args += ["-o", board, source]
    result = await runner.run(args, timeout_s=IMPORT_TIMEOUT_S, overwrite=overwrite)
    data = target.read_bytes() if publish else result.contents[board.name]
    detected = re.search(r"using (\S+) format", result.stdout)
    report_data = result.contents.get(report_out.name) if report_out is not None else None
    return data, detected[1].lower() if detected else None, report_data


class ImportBoardInput(ToolInput):
    input_file: Annotated[str, Field(description="The vendor board file.")]
    output: Annotated[
        str | None, Field(description="Default: <input dir>/<input stem>.kicad_pcb.")
    ] = None
    format: Annotated[
        str,
        Field(
            description="auto, altium, cadstar, eagle, fabmaster, pads, pcad or solidworks. "
            "Binary Allegro boards use auto."
        ),
    ] = "auto"
    report: Annotated[str, Field(description="none, json or text: an import report.")] = "none"
    overwrite: Annotated[bool, Field(description="Replace an existing output.")] = False


class ImportBoardOutput(ToolOutput):
    output: str
    format: str
    report: dict[str, Any] | str | None = None
    revision: str
    format_version: int | None
    footprint_count: int
    changed: Literal[True] = True


async def import_board(args: ImportBoardInput, ctx: ToolContext) -> ImportBoardOutput:
    if args.format not in FORMATS:
        raise invalid("format", f"{args.format!r} is not a board format.", valid=list(FORMATS))
    if args.report not in ("none", "json", "text"):
        raise invalid("report", f"{args.report!r} is not a report format.")
    source = resolve_path(args.input_file, ctx.settings)
    if not source.is_file():
        raise missing(source, "input_file")
    raw = args.output or str(source.with_suffix(".kicad_pcb"))
    target = resolve_path(raw, ctx.settings)
    if target.suffix != ".kicad_pcb":
        raise invalid("output", "The output is a .kicad_pcb file.", "wrong_suffix")
    if target.exists():
        if not args.overwrite:
            raise target_exists([target])
        check_not_open_in_kicad(target)
    runner = ctx.kicad.cli_runner()
    accepted = await import_formats(CliProbe(runner.path))
    if args.format not in accepted:
        raise OkmError(
            ErrorKind.UNSUPPORTED_CAPABILITY,
            f"This kicad-cli does not import {args.format} boards.",
            capability=f"kicad-cli pcb import --format {args.format}",
            accepted=list(accepted),
        )
    data, detected, report_data = await run_import(
        runner, source, target, args.format, args.report, overwrite=args.overwrite
    )
    count, version = count_footprints(data)
    report: dict[str, Any] | str | None = None
    if report_data is not None:
        text = report_data.decode("utf-8", "replace")
        report = text
        if args.report == "json":
            try:
                loaded = json.loads(text)
            except ValueError:
                ctx.warn("report_unparsed", "The import report is not valid JSON.")
            else:
                report = loaded if isinstance(loaded, dict) else text
    major = formats.inspect(data).major if data else None
    if major is not None and major < formats.BASELINE_MAJOR:
        ctx.warn("older_format", f"kicad-cli wrote a KiCad {major} board.")
    return ImportBoardOutput(
        output=str(target),
        format=detected or args.format,
        report=report,
        revision=current_revision(target) or "",
        format_version=version,
        footprint_count=count,
    )
