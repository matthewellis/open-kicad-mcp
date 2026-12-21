# SPDX-License-Identifier: Apache-2.0
"""``export_netlist``: to a file, or parsed and returned."""

from __future__ import annotations

import contextlib
from pathlib import Path
from typing import Literal

from pydantic import Field

from open_kicad_mcp.errors import ErrorKind, OkmError
from open_kicad_mcp.kicad.cli import CliProbe, Output
from open_kicad_mcp.kicad.export import Options, export, input_path, output_path
from open_kicad_mcp.kicad.live_copy import CheckedBoard, board_for_check
from open_kicad_mcp.kicad.netlist import parse_netlist
from open_kicad_mcp.server import ToolContext
from open_kicad_mcp.toolsets import Record, ToolInput, ToolOutput

from .common import (
    CHECKED_SOURCE,
    CheckedSource,
    CliRun,
    SourceFile,
    WrittenFile,
    export_facts,
    read_design,
)
from .variants import apply_variant, require_registered

Format = Literal[
    "kicadsexpr",
    "kicadxml",
    "cadstar",
    "orcadpcb2",
    "spice",
    "spicemodel",
    "pads",
    "allegro",
    "python_bom",
    "ipcd356",
]


class ExportNetlistInput(ToolInput):
    schematic: str | None = Field(None, description="The design's root .kicad_sch. Or use board.")
    board: str | None = Field(None, description="A .kicad_pcb, for format ipcd356 only.")
    output: str | None = Field(
        None, description="The file to write. Without it, the parsed netlist is returned."
    )
    format: Format | None = Field(
        None, description="Default: kicadsexpr for a schematic, ipcd356 for a board."
    )
    variant: str | None = Field(None, description="Design variant to export. KiCad 10 only.")
    overwrite: bool = True


class ComponentRecord(Record):
    reference: str
    value: str
    footprint: str
    lib_id: str
    sheet_path: str
    dnp: bool
    exclude_from_bom: bool


class NodeRecord(Record):
    reference: str
    pin: str
    pin_name: str
    pin_type: str


class NetRecord(Record):
    name: str
    code: str
    nodes: list[NodeRecord]


class ExportNetlistOutput(ToolOutput):
    source: SourceFile
    checked_source: CheckedSource | None = Field(default=None, description=CHECKED_SOURCE)
    format: str
    output: str | None = None
    files: list[WrittenFile] | None = None
    kicad_cli: CliRun | None = None
    components: list[ComponentRecord] | None = Field(None, description="Only without output.")
    nets: list[NetRecord] | None = Field(None, description="Only without output.")
    component_count: int | None = None
    net_count: int | None = None


def _invalid(field: str, message: str, reason: str) -> OkmError:
    return OkmError(ErrorKind.INVALID_ARGUMENT, message, field=field, reason=reason)


async def export_netlist(args: ExportNetlistInput, ctx: ToolContext) -> ExportNetlistOutput:
    if (args.schematic is None) == (args.board is None):
        raise _invalid("schematic", "Give either schematic or board.", "one_of")
    form = args.format or ("ipcd356" if args.board else "kicadsexpr")
    if (form == "ipcd356") != (args.board is not None):
        message = "Format ipcd356 needs a board, and every other format needs a schematic."
        raise _invalid("format", message, "format_does_not_fit_input")
    if args.output is None and form not in ("kicadsexpr", "kicadxml"):
        message = f"Format {form} can only be written to a file, so give output."
        raise _invalid("output", message, "output_required")

    target = None
    if args.output is not None:
        raw = args.output.replace("${VARIANT}", args.variant or "${VARIANT}")
        target = output_path(raw, ctx.settings, overwrite=args.overwrite)
    options = Options()
    source: Path
    if args.board is not None:
        command = "pcb export ipcd356"
        source = input_path(args.board, "board", ".kicad_pcb", ctx.settings)
        if args.variant is not None:
            raise _invalid("variant", "A board netlist has no variants.", "variant_needs_schematic")
    else:
        command = "sch export python-bom" if form == "python_bom" else "sch export netlist"
        design = read_design(args.schematic or "", ctx)
        source = design.root.path
        if args.variant is not None:
            await CliProbe(ctx.kicad.cli_runner().path).require(command, "--variant")
            require_registered(args.variant, design.project_file)
            options.value("--variant", args.variant, field="variant")
        if form != "python_bom":
            options.value("--format", form if target else "kicadxml", field="format")
    async with contextlib.AsyncExitStack() as stack:
        checked: CheckedBoard | None = None
        if args.board is not None:
            checked = await stack.enter_async_context(board_for_check(ctx, source))
        done = await export(
            ctx.kicad.cli_runner(),
            command,
            source,
            Output("netlist", target),
            options,
            overwrite=args.overwrite,
            checked=checked,
        )
    facts = export_facts(done, target or source, ctx)
    if target is not None:
        return ExportNetlistOutput.model_validate({**facts, "format": form})
    content = done.contents["netlist"]
    netlist = parse_netlist(apply_variant(content, args.variant) if args.variant else content)
    return ExportNetlistOutput(
        source=SourceFile(**done.source),
        format="kicadxml",
        components=[
            ComponentRecord(**{f: getattr(c, f) for f in ComponentRecord.model_fields})
            for c in netlist.components
        ],
        nets=[
            NetRecord(
                name=net.name,
                code=net.code,
                nodes=[
                    NodeRecord(reference=n.reference, pin=n.pin, pin_name=n.name, pin_type=n.type)
                    for n in net.nodes
                ],
            )
            for net in netlist.nets
        ],
        component_count=len(netlist.components),
        net_count=len(netlist.nets),
    )
