# SPDX-License-Identifier: Apache-2.0
"""``export_board_report``: footprint report, associations and HyperLynx (A-INV-EXP-01, -03)."""

from __future__ import annotations

from typing import Literal

from pydantic import Field

from open_kicad_mcp.handles import file_revision
from open_kicad_mcp.kicad import board_report
from open_kicad_mcp.kicad.board.model import BoardDoc
from open_kicad_mcp.kicad.cli import publish_data
from open_kicad_mcp.kicad.export import input_path, output_path
from open_kicad_mcp.kicad.live_copy import board_for_check
from open_kicad_mcp.kicad.sexpr import read_bytes
from open_kicad_mcp.server import ToolContext
from open_kicad_mcp.toolsets import Record, ToolInput

from .boards import invalid
from .common import ExportResult, SourceFile, WrittenFile


class HyperlynxOptions(Record):
    include_zones: bool = Field(default=True, description="Write filled zones as copper polygons.")
    arc_segments: int = Field(
        default=16,
        ge=4,
        le=360,
        description="Kept for compatibility: arcs stay arcs.",
    )
    unrouted_nets: bool = Field(default=False, description="Also write nets that have pins only.")


class BoardReportInput(ToolInput):
    board: str = Field(description="The .kicad_pcb. KiCad's open board is read when it has one.")
    format: Literal["footprint_rpt", "cmp", "hyperlynx"]
    output: str = Field(description="The file to write.")
    units: Literal["mm", "in"] | None = Field(None, description="footprint_rpt only. Default mm.")
    hyperlynx_options: HyperlynxOptions | None = None
    overwrite: bool = True


class Omitted(Record):
    kind: str
    count: int
    reason: str


class BoardReportOutput(ExportResult):
    kicad_cli: None = None
    format: str
    footprint_count: int
    net_count: int | None = None
    experimental: bool
    omitted: list[Omitted]


async def export_board_report(args: BoardReportInput, ctx: ToolContext) -> BoardReportOutput:
    if args.units is not None and args.format != "footprint_rpt":
        raise invalid("units", "units is only for format footprint_rpt.", "footprint_rpt_only")
    if args.hyperlynx_options is not None and args.format != "hyperlynx":
        raise invalid(
            "hyperlynx_options", "hyperlynx_options is only for format hyperlynx.", "hyperlynx_only"
        )
    path = input_path(args.board, "board", ".kicad_pcb", ctx.settings)
    target = output_path(args.output, ctx.settings, overwrite=args.overwrite)
    async with board_for_check(ctx, path) as checked:
        board = BoardDoc.parse(read_bytes(checked.board), file_revision, path=str(path))
    if args.format == "cmp":
        report = board_report.write_cmp(board)
    elif args.format == "footprint_rpt":
        report = board_report.write_rpt(board, args.units or "mm")
    else:
        given = args.hyperlynx_options or HyperlynxOptions()
        options = board_report.HyperlynxOptions(
            include_zones=given.include_zones,
            arc_segments=given.arc_segments,
            unrouted_nets=given.unrouted_nets,
        )
        report = board_report.write_hyperlynx(board, options)
        board_report.read_hyperlynx(report.text)  # what we write must read back
    publish_data(report.text.encode("utf-8"), target, overwrite=args.overwrite)
    if message := checked.open_in_kicad("used"):
        ctx.warn("open_in_kicad", message)
    return BoardReportOutput(
        output=str(target),
        files=[WrittenFile(path=str(target), bytes=target.stat().st_size)],
        source=SourceFile(path=str(path), revision=board.revision),
        checked_source=checked.source,
        format=args.format,
        footprint_count=report.footprint_count,
        net_count=report.net_count if args.format == "hyperlynx" else None,
        experimental=args.format == "hyperlynx",
        omitted=[
            Omitted(kind=kind, count=count, reason=reason)
            for (kind, reason), count in sorted(report.omitted.items())
        ],
    )
