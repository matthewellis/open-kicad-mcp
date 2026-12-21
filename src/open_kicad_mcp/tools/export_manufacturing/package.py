# SPDX-License-Identifier: Apache-2.0
"""``export_manufacturing_package``: Gerbers, drill, BOM and placement, all or none (A-EXP-10)."""

from __future__ import annotations

import contextlib
import csv
import io
import os
import shutil
import tempfile
from collections.abc import Mapping
from dataclasses import asdict
from pathlib import Path
from typing import Any, Literal

from pydantic import Field

from open_kicad_mcp.errors import ErrorKind, OkmError
from open_kicad_mcp.handles import file_revision
from open_kicad_mcp.kicad import fab_houses
from open_kicad_mcp.kicad.board.access import open_live_board
from open_kicad_mcp.kicad.board.model import BoardDoc
from open_kicad_mcp.kicad.cli import CliProbe, Output, publish_files
from open_kicad_mcp.kicad.export import Exported, Options, export, input_path, output_path
from open_kicad_mcp.kicad.live_copy import CheckedBoard, board_for_check
from open_kicad_mcp.kicad.netlist import natural_key
from open_kicad_mcp.kicad.schematic import Hierarchy
from open_kicad_mcp.kicad.schematic.variants import resolve
from open_kicad_mcp.kicad.sexpr import read_bytes
from open_kicad_mcp.server import ToolContext
from open_kicad_mcp.settings import resolve_path
from open_kicad_mcp.toolsets import Record, ToolInput, ToolOutput

from ..review.manufacturing import resolve_fab_house
from .board_plots import FABRICATION
from .boards import invalid
from .common import read_design
from .cpl import (
    BUILT_IN,
    DesignatorCheck,
    Placement,
    Policy,
    bom_designators,
    check_cpl,
    cross_check,
    read_policy,
    write_cpl,
)
from .snapshot import capture, parts_of
from .variants import require_registered, require_trustworthy

JLC_FIELDS = ["Value", "Reference", "Footprint", "LCSC"]
JLC_LABELS = ["Comment", "Designator", "Footprint", "JLCPCB Part #"]
JLC_GROUP = ["Value", "Footprint", "LCSC"]
#: Anchors in KiCad's position file and in the snapshot must agree to 1 nm.
FRAME_TOLERANCE_MM = 1.5e-6
NEXT_STEPS = [
    "Upload the files in gerbers/ (zipped) as the board.",
    (
        "Check every part's position and rotation in the fab's own placement preview before you "
        "order: these files were never checked against a physical board."
    ),
]

FabName = Literal["jlcpcb", "pcbway", "oshpark", "generic"]


class PackageInput(ToolInput):
    board: str = Field(description="The .kicad_pcb.")
    output_dir: str = Field(description="Folder for the package. Created when missing.")
    fab_house: str | None = Field(
        None,
        description="jlcpcb, pcbway, oshpark or generic. Default: the project's preference, then "
        "the user's, then jlcpcb.",
    )
    schematic: str | None = Field(
        None, description="Root schematic. Default: <board name>.kicad_sch beside the board."
    )
    include_assembly: bool = Field(True, description="Also a BOM and a placement file.")
    variant: str | None = Field(None, description="Design variant. KiCad 10 only.")
    gerber_layers: list[str] | None = Field(
        None, description="Default: the copper layers, both masks, both silkscreens, Edge.Cuts."
    )
    bom_fields: list[str] | None = None
    bom_labels: list[str] | None = None
    bom_group_by: list[str] | None = None
    position_side: Literal["front", "back", "both"] = "both"
    position_units: Literal["mm", "in"] = "mm"
    cpl_corrections: str | None = Field(
        None,
        description="JLCPCB CPL correction policy (JSON). Default: "
        "<project>/.okm/cpl-corrections.json when it exists.",
    )
    expected_revision: str | None = Field(
        None,
        description="The saved board's revision must be this one. The saved board is then "
        "exported, even when KiCad has unsaved changes.",
    )
    overwrite: bool = True


class PackagePart(Record):
    kind: Literal["gerbers", "drill", "bom", "placement"]
    paths: list[str]
    details: dict[str, Any]


class SchematicSource(Record):
    path: str
    revision: str


class DesignatorReport(Record):
    bom_only: list[str]
    placement_only_excluded_from_bom: list[str]
    matched: int


class PolicyUse(Record):
    id: str
    origin: Literal["built_in", "project"]
    path: str | None = None
    precedence: int


class Correction(Record):
    designator: str
    footprint: str
    match: Literal["designator_override", "project_footprint_rule", "built_in_footprint_rule"]
    rule_id: str
    rotation_before: float
    rotation_after: float
    x_before: float
    y_before: float
    x_after: float
    y_after: float


class XY(Record):
    x: float
    y: float


class Geometry(Record):
    designator: str
    anchor: XY
    centroid: XY
    method: Literal["pad_bbox_union", "anchor_no_pads"]


class Evidence(Record):
    status: Literal["PREVIEW_REQUIRED"] = "PREVIEW_REQUIRED"
    physical_validation: Literal[False] = False
    policies: list[PolicyUse]
    applied_corrections: list[Correction]
    unmatched_footprints: list[str]
    geometry: list[Geometry]


class PackageOutput(ToolOutput):
    complete: bool
    fab_house: str
    fab_house_source: str
    output_dir: str
    files: list[str] = Field(description="Relative to output_dir, sorted.")
    parts: list[PackagePart]
    board_source: Literal["live_snapshot", "live_copy", "saved_file"] = Field(
        description="live_snapshot for JLCPCB assembly; otherwise live_copy when a copy of the "
        "board open in KiCad was exported, unsaved changes included."
    )
    board_revision: str
    schematic_source: SchematicSource | None
    designator_check: DesignatorReport | None
    placement_evidence: Evidence | None
    next_steps: list[str]


# Arguments --------------------------------------------------------------------------------------


def _policies(
    args: PackageInput, board: Path, jlc_assembly: bool, ctx: ToolContext
) -> list[Policy]:
    if args.cpl_corrections is not None and not jlc_assembly:
        raise invalid(
            "cpl_corrections",
            "A CPL correction policy is only for JLCPCB with assembly.",
            "needs_jlcpcb_assembly",
        )
    if not jlc_assembly:
        return []
    if args.cpl_corrections is not None:
        path = resolve_path(args.cpl_corrections, ctx.settings)
    else:
        path = board.parent / ".okm" / "cpl-corrections.json"
        if not path.is_file():
            return [BUILT_IN]
        path = resolve_path(str(path), ctx.settings)
    return [read_policy(path), BUILT_IN]


def _schematic(args: PackageInput, board: Path, ctx: ToolContext) -> Hierarchy | None:
    if args.schematic is not None:
        return read_design(args.schematic, ctx)
    beside = board.with_suffix(".kicad_sch")
    if beside.is_file():
        return read_design(str(beside), ctx)
    return None


def _variant_dnp(design: Hierarchy | None, variant: str | None) -> set[str]:
    if design is None or variant is None:
        return set()
    parts, _ = resolve(design, variant)
    return {p.reference for p in parts if p.flags["dnp"]}


# Steps ------------------------------------------------------------------------------------------


class Package:
    """Files kept in memory until every step has passed."""

    def __init__(self) -> None:
        self.files: dict[str, bytes] = {}

    def add(self, done: Exported, key: str, folder: str = "") -> list[str]:
        names: list[str] = []
        prefix = f"{key}/"
        for name, data in done.contents.items():
            if name == key or name.startswith(prefix):
                relative = folder + name.removeprefix(prefix).removeprefix(key)
                self.files[relative] = data
                names.append(relative)
        return sorted(names)


def _empty(names: Mapping[str, bytes]) -> list[str]:
    return sorted(n for n, data in names.items() if not data)


def _gerber_layers(args: PackageInput, board: BoardDoc) -> list[str]:
    table = board.layers
    enabled = [layer.name for layer in table]
    if args.gerber_layers is not None:
        unknown = [n for n in args.gerber_layers if n not in enabled]
        if unknown:
            raise invalid(
                "gerber_layers",
                f"The board has no layer {', '.join(unknown)}.",
                "unknown_layer",
                unknown=unknown,
                enabled=enabled,
            )
        return [n for n in enabled if n in args.gerber_layers]
    wanted = [layer.name for layer in table if layer.copper or layer.name in FABRICATION]
    if not wanted:
        raise invalid("gerber_layers", "The board has no layers to fabricate.", "no_layers")
    return wanted


def _position_rows(text: str) -> list[dict[str, str]]:
    return [dict(row) for row in csv.DictReader(io.StringIO(text))]


def _filter_rows(text: str, drop: set[str]) -> tuple[str, list[str]]:
    rows = list(csv.reader(io.StringIO(text)))
    kept = [rows[0], *(r for r in rows[1:] if r and r[0] not in drop)]
    out = io.StringIO()
    csv.writer(out, lineterminator="\n", quoting=csv.QUOTE_MINIMAL).writerows(kept)
    return out.getvalue(), [r[0] for r in kept[1:]]


def _check_frames(rows: list[dict[str, str]], placements: list[Placement]) -> None:
    """KiCad's position file is Y-up: negating its Y must give the snapshot's anchors."""
    anchors = {p.designator: p.anchor for p in placements}
    problems: list[str] = []
    for row in rows:
        name = row.get("Ref", "")
        if name not in anchors:
            continue
        x, y = float(row["PosX"]), -float(row["PosY"])
        ax, ay = anchors.pop(name)
        if abs(x - ax) > FRAME_TOLERANCE_MM or abs(y - ay) > FRAME_TOLERANCE_MM:
            problems.append(name)
    problems += sorted(anchors)  # parts the position file left out
    if problems:
        raise OkmError(
            ErrorKind.PLAN_BLOCKED,
            "KiCad's position file and the captured board disagree about where parts are: "
            + ", ".join(sorted(problems, key=natural_key)),
            reasons=["position_frame_mismatch"],
            designators=sorted(problems, key=natural_key),
        )


async def export_manufacturing_package(args: PackageInput, ctx: ToolContext) -> PackageOutput:
    # 1. Every argument, before anything runs.
    board_path = input_path(args.board, "board", ".kicad_pcb", ctx.settings)
    fab, fab_source = resolve_fab_house(args.fab_house, board_path, ctx)
    assembly = args.include_assembly
    if assembly and not fab_houses.CAPABILITIES[fab].assembly:
        if "include_assembly" in args.model_fields_set:
            raise invalid(
                "include_assembly", f"{fab} does not offer assembly.", "assembly_not_offered"
            )
        assembly = False
        ctx.warn("assembly_not_offered", f"{fab} does not offer assembly, so none was included.")
    jlc_assembly = fab == "jlcpcb" and assembly
    if jlc_assembly and args.position_units != "mm":
        raise invalid("position_units", "JLCPCB assembly needs positions in mm.", "jlcpcb_needs_mm")
    policies = _policies(args, board_path, jlc_assembly, ctx)
    design = _schematic(args, board_path, ctx)
    if assembly and design is None:
        raise invalid(
            "schematic",
            f"Assembly needs a schematic, and there is no {board_path.stem}.kicad_sch beside "
            "the board.",
            "schematic_required",
        )
    runner = ctx.kicad.cli_runner()
    if args.variant is not None:
        if design is None:
            raise invalid("variant", "A variant needs the schematic.", "schematic_required")
        require_registered(args.variant, design.project_file)
        await CliProbe(runner.path).require("sch export bom", "--variant")
        require_trustworthy(args.variant, design)
    saved_data = read_bytes(board_path)
    saved_revision = file_revision(saved_data)
    if args.expected_revision is not None and args.expected_revision != saved_revision:
        raise OkmError(
            ErrorKind.CONFLICT,
            "The saved board is not the expected revision.",
            reason="revision_mismatch",
            expected=args.expected_revision,
            actual=saved_revision,
        )
    target = output_path(
        args.output_dir,
        ctx.settings,
        kind="directory",
        overwrite=args.overwrite,
        field="output_dir",
    )
    dnp = _variant_dnp(design, args.variant)

    async with contextlib.AsyncExitStack() as stack:
        private = stack.enter_context(tempfile.TemporaryDirectory(prefix="okm-package-"))
        # 2. JLCPCB assembly works from one capture of the open board, the others from a copy of
        # the board open in KiCad, unless the saved revision was asked for.
        source = board_path
        captured = None
        checked: CheckedBoard | None = None
        board = BoardDoc.parse(saved_data, file_revision, path=str(board_path))
        revision = saved_revision
        if not jlc_assembly:
            live = args.expected_revision is None
            checked = await stack.enter_async_context(board_for_check(ctx, board_path, live=live))
            if checked.live:
                board = BoardDoc.parse(
                    read_bytes(checked.board), file_revision, path=str(board_path)
                )
                revision = board.revision
            elif message := checked.open_in_kicad():
                ctx.warn("open_in_kicad", message)
        if jlc_assembly:
            live = await open_live_board(ctx, str(board_path))
            captured = await capture(live, dnp)
            board, revision = captured.board, captured.board.revision
            copy = Path(os.path.realpath(private)) / "snapshot"
            copy.mkdir()
            source = copy / board_path.name
            source.write_text(captured.text, "utf-8")
            for suffix in (".kicad_pro", ".kicad_dru"):
                sibling = board_path.with_suffix(suffix)
                if sibling.is_file():
                    shutil.copyfile(sibling, source.with_suffix(suffix))

        package = Package()
        parts: list[PackagePart] = []
        stem = board_path.stem

        # 3. Gerbers.
        layers = _gerber_layers(args, board)
        options = Options().joined("--layers", layers, field="gerber_layers")
        done = await export(
            runner,
            "pcb export gerbers",
            source,
            Output("gerbers", None, "directory"),
            options,
            checked=checked,
        )
        gerbers = package.add(done, "gerbers", "gerbers/")
        parts.append(PackagePart(kind="gerbers", paths=gerbers, details={"layers": layers}))

        # 4. Drill: separate plated and unplated Excellon files, mm, absolute origin.
        options = (
            Options()
            .value("--format", "excellon", field="output_dir")
            .value("--drill-origin", "absolute", field="output_dir")
            .value("--excellon-units", "mm", field="output_dir")
            .switch("--excellon-separate-th", True)
        )
        done = await export(
            runner,
            "pcb export drill",
            source,
            Output("drill", None, "directory"),
            options,
            checked=checked,
        )
        drills = package.add(done, "drill", "gerbers/")
        parts.append(PackagePart(kind="drill", paths=drills, details={"separate_plated": True}))

        evidence = None
        check = None
        if assembly:
            assert design is not None
            # 5. Placement.
            units = "mm" if jlc_assembly else args.position_units
            side = "both" if jlc_assembly else args.position_side
            options = (
                Options()
                .value("--format", "csv", field="position_units")
                .value("--units", units, field="position_units")
                .value("--side", side, field="position_side")
                .switch("--exclude-dnp", True)
            )
            if args.variant is not None:
                await CliProbe(runner.path).require("pcb export pos", "--variant")
                options.value("--variant", args.variant, field="variant")
            done = await export(
                runner, "pcb export pos", source, Output("pos", None), options, checked=checked
            )
            positions = done.contents["pos"].decode("utf-8", "replace")
            if captured is not None:
                rows = [r for r in _position_rows(positions) if r.get("Ref") not in dnp]
                _check_frames(rows, captured.placements)
                cpl = write_cpl(captured.placements, policies)
                placed = check_cpl(cpl.text)
                name = f"CPL-{stem}.csv"
                package.files[name] = cpl.text.encode()
                evidence = Evidence(
                    policies=[
                        PolicyUse(id=p.id, origin=p.origin, path=p.path, precedence=i + 1)
                        for i, p in enumerate(policies)
                    ],
                    applied_corrections=[Correction(**asdict(a)) for a in cpl.applied],
                    unmatched_footprints=cpl.unmatched,
                    geometry=[
                        Geometry(
                            designator=p.designator,
                            anchor=XY(x=p.anchor[0], y=p.anchor[1]),
                            centroid=XY(x=round(p.centroid[0], 6), y=round(p.centroid[1], 6)),
                            method=p.method,
                        )
                        for p in captured.placements
                    ],
                )
                details = {"format": "jlcpcb_cpl", "units": "mm", "side": "both"}
            else:
                positions, placed = _filter_rows(positions, dnp)
                name = "positions.csv"
                package.files[name] = positions.encode()
                details = {
                    "format": "kicad_csv",
                    "units": args.position_units,
                    "side": args.position_side,
                }
            parts.append(
                PackagePart(
                    kind="placement", paths=[name], details={**details, "row_count": len(placed)}
                )
            )

            # 6. BOM from the saved schematic.
            fields, labels, group = args.bom_fields, args.bom_labels, args.bom_group_by
            if fab == "jlcpcb":
                fields = fields or JLC_FIELDS
                labels = labels or (JLC_LABELS if fields == JLC_FIELDS else None)
                group = group or JLC_GROUP
            if labels is not None and len(labels) != len(fields or []):
                raise invalid("bom_labels", "Give one label for each field.", "length_differs")
            options = (
                Options()
                .joined("--fields", fields, field="bom_fields")
                .joined("--labels", labels, field="bom_labels")
                .joined("--group-by", group, field="bom_group_by")
                .value("--ref-delimiter", ",", field="bom_fields")
                # Every designator on its own, so the cross-check can read them.
                .value("--ref-range-delimiter", "", field="bom_fields")
                .switch("--exclude-dnp", True)
            )
            if args.variant is not None:
                options.value("--variant", args.variant, field="variant")
            done = await export(
                runner, "sch export bom", design.root.path, Output("bom", None), options
            )
            bom_text = done.contents["bom"].decode("utf-8-sig", "replace")
            label = None
            if fields and "Reference" in fields and labels:
                label = labels[fields.index("Reference")]
            listed, row_count = bom_designators(bom_text, label, ",")
            name = f"BOM-{stem}.csv" if fab == "jlcpcb" else "bom.csv"
            package.files[name] = bom_text.encode()
            header = next(csv.reader(io.StringIO(bom_text)), [])
            parts.append(
                PackagePart(
                    kind="bom",
                    paths=[name],
                    details={
                        "columns": header,
                        "row_count": row_count,
                        "designator_count": len(listed),
                        "variant": args.variant,
                    },
                )
            )

            # 7. Every part bought is placed, and every part placed is bought.
            excluded = {p.designator for p in parts_of(board) if "exclude_from_bom" in p.flags}
            check = cross_check(listed, placed, excluded)

        # 8. Verify, then publish everything at once.
        if empty := _empty(package.files):
            raise OkmError(
                ErrorKind.EXTERNAL_TOOL_FAILED,
                "Some package files are empty: " + ", ".join(empty),
                reason="no_output",
                paths=empty,
            )
        staging = Path(os.path.realpath(private)) / "package"
        pairs: list[tuple[Path, Path]] = []
        for relative, data in package.files.items():
            staged = staging / relative
            staged.parent.mkdir(parents=True, exist_ok=True)
            staged.write_bytes(data)
            pairs.append((staged, target / relative))
        publish_files(pairs, args.overwrite)

    return PackageOutput(
        complete=True,
        fab_house=fab,
        fab_house_source=fab_source,
        output_dir=str(target),
        files=sorted(package.files),
        parts=parts,
        board_source="live_snapshot"
        if captured is not None
        else checked.source
        if checked
        else "saved_file",
        board_revision=revision,
        schematic_source=_schematic_source(design),
        designator_check=None if check is None else _report(check),
        placement_evidence=evidence,
        next_steps=NEXT_STEPS,
    )


def _report(check: DesignatorCheck) -> DesignatorReport:
    return DesignatorReport(
        bom_only=check.bom_only,
        placement_only_excluded_from_bom=check.placement_only_excluded_from_bom,
        matched=check.matched,
    )


def _schematic_source(design: Hierarchy | None) -> SchematicSource | None:
    if design is None:
        return None
    path = design.root.path
    return SchematicSource(path=str(path), revision=file_revision(read_bytes(path)))
