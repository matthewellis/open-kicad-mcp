# SPDX-License-Identifier: Apache-2.0
"""``export_bom``: from a schematic with kicad-cli, or from a board's footprints."""

from __future__ import annotations

import csv
import io
import json
import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from pydantic import Field

from open_kicad_mcp.errors import ErrorKind, OkmError
from open_kicad_mcp.handles import file_revision
from open_kicad_mcp.kicad.cli import CliProbe, Output, publish_data
from open_kicad_mcp.kicad.export import Options, export, input_path, output_path
from open_kicad_mcp.kicad.live_copy import board_for_check
from open_kicad_mcp.kicad.netlist import natural_key
from open_kicad_mcp.kicad.schematic.hierarchy import load_project, node_property, walk_hierarchy
from open_kicad_mcp.kicad.sexpr import Node, parse, read_bytes
from open_kicad_mcp.projects import resolve_project
from open_kicad_mcp.server import ToolContext
from open_kicad_mcp.toolsets import ToolInput, ToolOutput

from .common import (
    CHECKED_SOURCE,
    CheckedSource,
    CliRun,
    SourceFile,
    WrittenFile,
    export_facts,
    read_design,
)
from .variants import require_registered, require_trustworthy


class ExportBomInput(ToolInput):
    source: Literal["schematic", "board"] = "schematic"
    schematic: str | None = Field(None, description="The design's root .kicad_sch.")
    project: str | None = Field(None, description="Needed for variant if not beside the schematic.")
    board: str | None = Field(None, description="The .kicad_pcb, for source board.")
    output: str = Field(description="The file to write.")
    variant: str | None = Field(None, description="Design variant. KiCad 10 schematics only.")
    fields: list[str] | None = Field(
        None, description="Columns in order, such as Reference, Value or ${QUANTITY}."
    )
    labels: list[str] | None = Field(None, description="Column headings, one for each field.")
    group_by: list[str] | None = Field(None, description="Put parts with equal fields in one row.")
    sort_field: str | None = None
    sort_ascending: bool = True
    filter: str | None = Field(None, description="Keep only references that match, such as R*.")
    exclude_dnp: bool = Field(True, description="Leave out parts marked do-not-populate.")
    include_excluded_from_bom: bool = False
    preset: str | None = Field(
        None, description="BOM preset stored in the project. It also decides about DNP parts."
    )
    format_preset: str | None = Field(
        None, description="CSV, TSV, Semicolons or a preset stored in the project."
    )
    field_delimiter: str | None = None
    string_delimiter: str | None = None
    ref_delimiter: str | None = None
    ref_range_delimiter: str | None = Field(None, description='"" lists every reference.')
    keep_tabs: bool = False
    keep_line_breaks: bool = False
    format: Literal["csv", "json"] = Field("csv", description="json needs source board.")
    group_by_value: bool = Field(True, description="For source board: one row per value.")
    overwrite: bool = True


class BomSource(SourceFile):
    kind: Literal["schematic", "board"]


class ExportBomOutput(ToolOutput):
    output: str
    files: list[WrittenFile]
    source: BomSource
    kicad_cli: CliRun | None = Field(description="Null for source board, which needs no KiCad.")
    variant: str | None
    format: str
    columns: list[str]
    row_count: int
    designator_count: int | None = Field(description="Null when no column holds references.")
    excluded_from_bom: list[str] | None = Field(None, description="For source board.")
    checked_source: CheckedSource | None = Field(
        default=None, description=f"For source board. {CHECKED_SOURCE}"
    )


_EITHER = {"source", "output", "exclude_dnp", "overwrite", "format"}
_BOARD = _EITHER | {"board", "group_by_value"}
_SCHEMATIC = set(ExportBomInput.model_fields) - {"board", "group_by_value"}


def _invalid(field: str, message: str, reason: str) -> OkmError:
    return OkmError(ErrorKind.INVALID_ARGUMENT, message, field=field, reason=reason)


async def export_bom(args: ExportBomInput, ctx: ToolContext) -> ExportBomOutput:
    allowed = _BOARD if args.source == "board" else _SCHEMATIC
    if unusable := sorted(args.model_fields_set - allowed):
        message = f"{unusable[0]} has no meaning for source {args.source}."
        raise _invalid(unusable[0], message, "option_does_not_fit_source")
    if (args.board if args.source == "board" else args.schematic) is None:
        raise _invalid(args.source, f"Source {args.source} needs {args.source}.", "required")
    raw = args.output.replace("${VARIANT}", args.variant or "${VARIANT}")
    target = output_path(raw, ctx.settings, overwrite=args.overwrite)
    if args.source == "board":
        return await _board_bom(args, target, ctx)
    return await _schematic_bom(args, target, ctx)


# From the schematic -----------------------------------------------------------------------------


@dataclass(frozen=True)
class _Delimiters:
    field: str = ","
    string: str = '"'
    reference: str = ","
    range: str = "-"


_FORMAT_PRESETS = {
    "CSV": _Delimiters(),
    "TSV": _Delimiters(field="\t", string=""),
    "Semicolons": _Delimiters(field=";", string="'"),
}


def _named(project: Mapping[str, Any], key: str, name: str | None) -> dict[str, Any]:
    """A BOM preset stored in the project file."""
    schematic: Any = project.get("schematic")
    listed: Any = schematic.get(key) if isinstance(schematic, dict) else None
    entries: Iterable[Any] = listed if isinstance(listed, list) else []
    return next((e for e in entries if isinstance(e, dict) and e.get("name") == name), {})


def _delimiters(args: ExportBomInput, project: Mapping[str, Any]) -> _Delimiters:
    """What the file will use. A format preset beats the single options, as in kicad-cli."""
    if args.format_preset in _FORMAT_PRESETS:
        return _FORMAT_PRESETS[args.format_preset]
    names = {
        "field": "field_delimiter",
        "string": "string_delimiter",
        "reference": "ref_delimiter",
        "range": "ref_range_delimiter",
    }
    stored = _named(project, "bom_fmt_presets", args.format_preset) if args.format_preset else None
    given = {
        short: stored.get(name) if stored is not None else getattr(args, name)
        for short, name in names.items()
    }
    return _Delimiters(**{k: v for k, v in given.items() if isinstance(v, str)})


def _reference_column(args: ExportBomInput, project: Mapping[str, Any]) -> int | None:
    """The index of the column of references."""
    fields = args.fields
    if args.preset:
        stored: Any = _named(project, "bom_presets", args.preset).get("fields_ordered") or []
        fields = [f.get("name", "") for f in stored if isinstance(f, dict) and f.get("show")]  # pyright: ignore
    if fields is None:
        return 0
    return next((i for i, f in enumerate(fields) if f in ("Reference", "${REFERENCE}")), None)


def read_rows(text: str, field: str, string: str) -> list[list[str]]:
    """Split delimited text. KiCad allows delimiters that the csv module does not."""
    if not string:
        return [line.split(field) if field else [line] for line in text.splitlines() if line]
    rows: list[list[str]] = []
    row: list[str] = []
    cell, quoted, pos = "", False, 0
    while pos < len(text):
        if text.startswith(string, pos):
            pos += len(string)
            if quoted and text.startswith(string, pos):  # a doubled quote stands for one
                cell += string
                pos += len(string)
            else:
                quoted = not quoted
        elif not quoted and field and text.startswith(field, pos):
            row.append(cell)
            cell = ""
            pos += len(field)
        elif not quoted and text[pos] in "\r\n":
            if row or cell:
                rows.append([*row, cell])
            row, cell = [], ""
            pos += 1
        else:
            cell += text[pos]
            pos += 1
    if row or cell:
        rows.append([*row, cell])
    return rows


def count_references(cell: str, marks: _Delimiters) -> int:
    """The number of references in a cell such as ``R1,R3-R5``."""
    total = 0
    for part in cell.split(marks.reference) if marks.reference else [cell]:
        ends = None
        if marks.range:
            pattern = rf"(.*?)(\d+){re.escape(marks.range)}\1(\d+)"
            ends = re.fullmatch(pattern, part.strip())
        if ends and int(ends[3]) >= int(ends[2]):
            total += int(ends[3]) - int(ends[2]) + 1
        elif part.strip():
            total += 1
    return total


async def _schematic_bom(args: ExportBomInput, target: Path, ctx: ToolContext) -> ExportBomOutput:
    command = "sch export bom"
    if args.format == "json":
        message = "A schematic BOM is always delimited text. Use source board for json."
        raise _invalid("format", message, "json_needs_board")
    if args.labels is not None and len(args.labels) != len(args.fields or []):
        message = "labels needs one entry for each entry of fields."
        raise _invalid("labels", message, "length_differs")
    design = read_design(args.schematic or "", ctx)
    if args.project is not None:
        project_file = resolve_project(args.project, ctx.settings).project_file
        roots = ctx.settings.allowed_roots
        design = walk_hierarchy(design.root.path, project_file=project_file, allowed_roots=roots)
    runner = ctx.kicad.cli_runner()
    options = Options()
    if args.variant is not None:
        require_registered(args.variant, design.project_file)
        await CliProbe(runner.path).require(command, "--variant")
        require_trustworthy(args.variant, design)
        options.value("--variant", args.variant, field="variant")
    (
        options.value("--preset", args.preset, field="preset")
        .value("--format-preset", args.format_preset, field="format_preset")
        .joined("--fields", args.fields, field="fields")
        .joined("--labels", args.labels, field="labels")
        .joined("--group-by", args.group_by, field="group_by")
        .value("--sort-field", args.sort_field, field="sort_field")
        .value("--sort-asc", None if args.sort_ascending else "false", field="sort_ascending")
        .value("--filter", args.filter, field="filter")
        .switch("--exclude-dnp", args.exclude_dnp)
        .switch("--include-excluded-from-bom", args.include_excluded_from_bom)
        .value("--field-delimiter", args.field_delimiter, field="field_delimiter")
        .value("--string-delimiter", args.string_delimiter, field="string_delimiter")
        .value("--ref-delimiter", args.ref_delimiter, field="ref_delimiter")
        .value("--ref-range-delimiter", args.ref_range_delimiter, field="ref_range_delimiter")
        .switch("--keep-tabs", args.keep_tabs)
        .switch("--keep-line-breaks", args.keep_line_breaks)
    )
    project = load_project(design.project_file)
    marks = _delimiters(args, project)
    rows: list[list[str]] = []

    def place(staged: Mapping[str, Path]) -> dict[str, Path]:
        (name, file), *_ = staged.items()
        rows.extend(read_rows(file.read_text("utf-8-sig"), marks.field, marks.string))
        if not rows:
            raise OkmError(
                ErrorKind.EXTERNAL_TOOL_FAILED,
                "kicad-cli wrote a BOM without any column.",
                reason="no_output",
                tool="kicad-cli",
            )
        return {name: target}

    done = await export(
        runner, command, design.root.path, Output("bom", place), options, overwrite=args.overwrite
    )
    facts = export_facts(done, target, ctx)
    column = _reference_column(args, project)
    counted = None
    if column is not None:
        counted = sum(count_references(r[column], marks) for r in rows[1:] if column < len(r))
    return ExportBomOutput.model_validate(
        {
            **facts,
            "source": BomSource(**done.source, kind="schematic"),
            "variant": args.variant,
            "format": "csv",
            "columns": rows[0],
            "row_count": len(rows) - 1,
            "designator_count": counted,
        }
    )


# From the board ---------------------------------------------------------------------------------


@dataclass(frozen=True)
class _Part:
    reference: str
    value: str
    footprint: str
    side: str
    flags: frozenset[str]


def _part(node: Node) -> _Part:
    attributes = node.find("attr")
    # Boards from before KiCad 8 hold these as text items instead of properties.
    texts = {t.get(0): t.get(1) or "" for t in node.find_all("fp_text")}
    return _Part(
        reference=node_property(node, "Reference") or texts.get("reference", ""),
        value=node_property(node, "Value") or texts.get("value", ""),
        footprint=node.get(0) or "",
        side="back" if node.value_of("layer") == "B.Cu" else "front",
        flags=frozenset(a.value for a in attributes.atoms()) if attributes else frozenset(),
    )


async def _board_bom(args: ExportBomInput, target: Path, ctx: ToolContext) -> ExportBomOutput:
    """A-EXP-06."""
    path = input_path(args.board or "", "board", ".kicad_pcb", ctx.settings)
    async with board_for_check(ctx, path) as checked:
        data = read_bytes(checked.board)
    if message := checked.open_in_kicad("read"):
        ctx.warn("open_in_kicad", message)
    found = (_part(n) for n in parse(data, path=path).root.find_all("footprint"))
    parts = sorted(found, key=lambda p: natural_key(p.reference))
    excluded = [p.reference for p in parts if "exclude_from_bom" in p.flags]
    parts = [p for p in parts if "exclude_from_bom" not in p.flags]
    if args.exclude_dnp:
        parts = [p for p in parts if "dnp" not in p.flags]

    rows: list[dict[str, Any]]
    if args.group_by_value:
        columns = ["Value", "Footprint", "Quantity", "References"]
        # The parts are sorted, so the groups are in the order of their first reference.
        groups: dict[tuple[str, str], list[str]] = {}
        for part in parts:
            groups.setdefault((part.value, part.footprint), []).append(part.reference)
        rows = [
            dict(zip(columns, (value, footprint, len(refs), refs), strict=True))
            for (value, footprint), refs in groups.items()
        ]
    else:
        columns = ["Reference", "Value", "Footprint", "Side"]
        rows = [
            dict(zip(columns, (p.reference, p.value, p.footprint, p.side), strict=True))
            for p in parts
        ]
    if args.format == "json":
        text = json.dumps({"rows": rows}, indent=2, ensure_ascii=False) + "\n"
    else:
        stream = io.StringIO(newline="")
        writer = csv.writer(stream)
        writer.writerow(columns)
        for row in rows:
            writer.writerow(", ".join(v) if isinstance(v, list) else v for v in row.values())  # pyright: ignore
        text = stream.getvalue()
    content = text.encode("utf-8", "surrogateescape")
    publish_data(content, target, overwrite=args.overwrite)
    return ExportBomOutput(
        output=str(target),
        files=[WrittenFile(path=str(target), bytes=len(content))],
        source=BomSource(path=str(path), revision=file_revision(data), kind="board"),
        kicad_cli=None,
        variant=None,
        format=args.format,
        columns=columns,
        row_count=len(rows),
        designator_count=len(parts),
        excluded_from_bom=excluded,
        checked_source=checked.source,
    )
