# SPDX-License-Identifier: Apache-2.0
"""Tool domain: export_manufacturing. Spec: docs/spec/01-tools/export-manufacturing.md."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import replace
from typing import Any

from open_kicad_mcp.server import ToolContext
from open_kicad_mcp.toolsets import ToolInput, ToolOutput, Toolset, ToolSpec

from . import gerber
from .board_data import (
    DrillInput,
    DrillOutput,
    GencadInput,
    Ipc2581Input,
    Ipc2581Output,
    Ipcd356Input,
    OdbInput,
    OdbOutput,
    PositionInput,
    PositionOutput,
    export_drill,
    export_gencad,
    export_ipc2581,
    export_ipcd356,
    export_odb,
    export_position_file,
)
from .board_plots import (
    DxfInput,
    DxfOutput,
    GerbersInput,
    GerbersOutput,
    LookOutput,
    PdfInput,
    PsInput,
    PsOutput,
    SvgInput,
    export_gerbers,
    export_pcb_dxf,
    export_pcb_pdf,
    export_pcb_ps,
    export_pcb_svg,
)
from .board_report import BoardReportInput, BoardReportOutput, export_board_report
from .bom import ExportBomInput, ExportBomOutput, export_bom
from .common import ExportOutput
from .cost import CostInput, CostOutput, estimate_cost
from .gerber_import import ImportGerbersInput, ImportGerbersOutput, import_gerbers_to_board
from .jobset_run import RunJobsetInput, RunJobsetOutput, run_jobset
from .jobsets import ManageJobsetInput, ManageJobsetOutput, manage_jobset
from .library_svg import LibrarySvgInput, LibrarySvgOutput, export_library_svg
from .models import Export3dInput, Export3dOutput, export_3d
from .netlist import ExportNetlistInput, ExportNetlistOutput, export_netlist
from .netlist_generator import (
    NetlistGeneratorInput,
    NetlistGeneratorOutput,
    run_netlist_generator,
)
from .package import PackageInput, PackageOutput, export_manufacturing_package
from .plots import (
    SchematicDxfInput,
    SchematicHpglInput,
    SchematicPagesOutput,
    SchematicPdfInput,
    SchematicPdfOutput,
    SchematicPsInput,
    SchematicSvgInput,
    SchematicSvgOutput,
    export_schematic_dxf,
    export_schematic_hpgl,
    export_schematic_pdf,
    export_schematic_ps,
    export_schematic_svg,
)
from .readiness import ReadinessInput, ReadinessOutput, validate_for_manufacturing


def _export(
    handler: Callable[[Any, ToolContext], Awaitable[ToolOutput]],
    input: type[ToolInput],
    output: type[ToolOutput],
    description: str,
    *aliases: str,
) -> ToolSpec:
    return ToolSpec(
        name=handler.__name__,
        description=description,
        input=input,
        output=output,
        handler=handler,
        mode_class="export",
        access="write-file",
        aliases=aliases,
    )


TOOLSETS: list[Toolset] = [
    Toolset(
        name="export",
        domain="export_manufacturing",
        description="Write plots, netlists and bills of materials from saved schematics and "
        "from boards as KiCad has them open, unsaved changes included.",
        tools=(
            _export(
                export_bom,
                ExportBomInput,
                ExportBomOutput,
                "Write a bill of materials from a schematic, optionally for one design variant, "
                "or from the footprints of a board that has no schematic.",
                "export_sch_bom",
                "export_variant_bom",
            ),
            _export(
                export_netlist,
                ExportNetlistInput,
                ExportNetlistOutput,
                "Write a schematic's netlist in one of KiCad's formats, or return its parts and "
                "nets when no output is given. A board gives an IPC-D-356 test netlist.",
                "generate_netlist",
                "export_sch_python_bom",
            ),
            _export(
                export_schematic_pdf,
                SchematicPdfInput,
                SchematicPdfOutput,
                "Plot a schematic to one PDF, with every sheet or chosen pages.",
                "export_sch_pdf",
            ),
            _export(
                export_schematic_svg,
                SchematicSvgInput,
                SchematicSvgOutput,
                "Plot a schematic to SVG: one page to a file, or one file per page to a directory.",
                "export_sch_svg",
            ),
            _export(
                export_schematic_dxf,
                SchematicDxfInput,
                SchematicPagesOutput,
                "Plot schematic pages to DXF, one file per page.",
            ),
            _export(
                export_schematic_ps,
                SchematicPsInput,
                SchematicPagesOutput,
                "Plot schematic pages to PostScript, one file per page.",
            ),
            _export(
                export_schematic_hpgl,
                SchematicHpglInput,
                SchematicPagesOutput,
                "Plot schematic pages to HPGL pen-plotter files, one per page. KiCad 9 only.",
            ),
            _export(
                export_gerbers,
                GerbersInput,
                GerbersOutput,
                "Write the Gerber and drill files that a fab needs from a board, or merge "
                "chosen layers into one Gerber file.",
                "export_gerber",
                "export_gerber_single",
            ),
            _export(
                export_drill,
                DrillInput,
                DrillOutput,
                "Write a board's drill files, with a drill map, hole report or via protection "
                "files on request.",
            ),
            _export(
                export_pcb_pdf,
                PdfInput,
                LookOutput,
                "Plot board layers to PDF: on one page, as pages, or as one file per layer.",
                "export_pdf",
            ),
            _export(
                export_pcb_svg,
                SvgInput,
                LookOutput,
                "Plot board layers to one SVG, or to one SVG per layer.",
                "export_svg",
            ),
            _export(
                export_pcb_dxf,
                DxfInput,
                DxfOutput,
                "Plot board layers to DXF for mechanical CAD.",
                "export_dxf",
            ),
            _export(
                export_pcb_ps,
                PsInput,
                PsOutput,
                "Plot board layers to PostScript, with fine scale and track width correction. "
                "KiCad 10 only.",
            ),
            _export(
                export_3d,
                Export3dInput,
                Export3dOutput,
                "Export a 3D model of a board as STEP, VRML, GLB, STL or another format, and list "
                "the parts whose models are missing.",
                "export_3d_cli",
                "export_vrml",
            ),
            _export(
                export_board_report,
                BoardReportInput,
                BoardReportOutput,
                "Write the board reports that KiCad makes only in its window: the footprint "
                "report, the footprint associations (.cmp), or a HyperLynx board (experimental).",
            ),
            ToolSpec(
                name="run_netlist_generator",
                description="Run a BOM or netlist generator from the server's config (an XSLT "
                "stylesheet, Python script or program) on a schematic's XML netlist, as KiCad's "
                "Generate BOM dialog does.",
                input=NetlistGeneratorInput,
                output=NetlistGeneratorOutput,
                handler=run_netlist_generator,
                mode_class="export",
                access="external",
                idempotent=True,
            ),
            _export(
                export_position_file,
                PositionInput,
                PositionOutput,
                "Write the pick-and-place file of a board, with KiCad's footprint positions.",
                "export_pos",
            ),
            _export(
                export_ipcd356,
                Ipcd356Input,
                ExportOutput,
                "Write the IPC-D-356 netlist that a fab uses to test bare boards.",
            ),
            _export(export_gencad, GencadInput, ExportOutput, "Write a board as a GenCAD file."),
            _export(
                export_ipc2581,
                Ipc2581Input,
                Ipc2581Output,
                "Write a board as an IPC-2581 file, plain or compressed.",
            ),
            _export(
                export_odb,
                OdbInput,
                OdbOutput,
                "Write a board as an ODB++ job: an archive or a directory.",
            ),
            _export(
                export_library_svg,
                LibrarySvgInput,
                LibrarySvgOutput,
                "Draw the symbols or footprints of a library as SVG or PNG files.",
            ),
        ),
    ),
    Toolset(
        name="jobsets",
        domain="export_manufacturing",
        description="Keep a project's outputs as a KiCad jobset, and run it.",
        tools=(
            ToolSpec(
                name="manage_jobset",
                description="Create, read or edit a .kicad_jobset: its jobs, their order, and the "
                "folders or archives that collect their files.",
                input=ManageJobsetInput,
                output=ManageJobsetOutput,
                handler=manage_jobset,
                mode_class="write",
                access="write-project-file",
                destructive=True,
                idempotent=False,
            ),
            ToolSpec(
                name="run_jobset",
                description="Run a jobset, or one destination of it, and report each job. Board "
                "jobs read the board as KiCad has it open; schematic jobs read the saved files.",
                input=RunJobsetInput,
                output=RunJobsetOutput,
                handler=run_jobset,
                time_needed=lambda args: args.timeout_seconds + 60,
                mode_class="export",
                access="external",
            ),
        ),
    ),
    Toolset(
        name="manufacturing",
        domain="export_manufacturing",
        description="Make a complete, checked package for a fab house, judge a board's "
        "readiness, and estimate its cost.",
        tools=(
            ToolSpec(
                name="export_manufacturing_package",
                description="Write everything a fab house needs in one go: Gerbers, drill files "
                "and, for assembly, a BOM and a placement file (a JLCPCB CPL from the board open "
                "in KiCad). Nothing is written unless every part succeeds and the BOM and "
                "placement agree.",
                input=PackageInput,
                output=PackageOutput,
                handler=export_manufacturing_package,
                mode_class="export",
                access="write-file",
            ),
            ToolSpec(
                name="estimate_cost",
                description="Give a rough, offline price for bare boards and assembly from the "
                "board's size, layers and part count. Not a quote.",
                input=CostInput,
                output=CostOutput,
                handler=estimate_cost,
            ),
            ToolSpec(
                name="validate_for_manufacturing",
                description="Say whether the board, as KiCad has it open, is ready for a fab "
                "house, from its outline, parts, routing, track widths and a full DRC. A check "
                "that could not run gives INCOMPLETE, never READY.",
                input=ReadinessInput,
                output=ReadinessOutput,
                handler=validate_for_manufacturing,
                time_needed=lambda args: 660,
            ),
        ),
    ),
    replace(
        gerber.TOOLSET,
        tools=(
            *gerber.TOOLSET.tools,
            ToolSpec(
                name="import_gerbers_to_board",
                title="Import Gerber files to a board",
                description=(
                    "Turn Gerber and drill files into a new .kicad_pcb: round flashes over "
                    "plated holes become vias, round draws become tracks, regions become "
                    "polygons or zones, the profile becomes Edge.Cuts. Lists what it could only "
                    "approximate. Never changes an existing board."
                ),
                input=ImportGerbersInput,
                output=ImportGerbersOutput,
                handler=import_gerbers_to_board,
                mode_class="write",
                access="write-file",
                idempotent=False,
            ),
        ),
    ),
]
