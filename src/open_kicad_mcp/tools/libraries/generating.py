# SPDX-License-Identifier: Apache-2.0
"""generate_footprint: a footprint from package dimensions (A-INV-LIB-01, -02, -04)."""

from __future__ import annotations

import hashlib
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Annotated, Any, Literal, TypeVar

import anyio.to_thread
import segno
from pydantic import Field

from open_kicad_mcp.kicad.footprint_items import (
    XY,
    ModelSpec,
    PadSpec,
    Rect,
    TextItem,
    graphic_node,
)
from open_kicad_mcp.kicad.footprint_new import (
    FootprintSpec,
    _polygon,  # pyright: ignore[reportPrivateUsage]
    check_spec,
    generate,
)
from open_kicad_mcp.kicad.land_patterns import (
    LEVEL,
    QR_CAPACITY,
    SUFFIX,
    Density,
    Land,
    Pad,
    Pattern,
    Range,
    bga_land,
    bga_name,
    exposed_pad,
    four_rows,
    goals_for,
    hundredths,
    invalid,
    land,
    qr_mode,
    qr_rectangles,
    row,
    through_hole,
    two_rows,
)
from open_kicad_mcp.kicad.safety import current_revision, write_document
from open_kicad_mcp.server import ToolContext
from open_kicad_mcp.settings import resolve_path
from open_kicad_mcp.standards import load_table
from open_kicad_mcp.toolsets import Record, ToolInput, ToolOutput, ToolSpec

from .authoring_footprints import (
    _major,  # pyright: ignore[reportPrivateUsage]
    _publish,  # pyright: ignore[reportPrivateUsage]
    _refuse_existing,  # pyright: ignore[reportPrivateUsage]
    _target,  # pyright: ignore[reportPrivateUsage]
)
from .managing_footprints import board_project

T = TypeVar("T")
Kind = Literal[
    "chip", "molded", "sot", "soic", "ssop", "tssop", "qfp", "qfn", "dfn",
    "bga", "dip", "pin_header", "fpc", "qr_code",
]  # fmt: skip
Mm = Annotated[float, Field(gt=0, le=500)]
TABLE = "ipc7351b_land"
#: Courtyard excess by density when the table does not give one (IPC-7351B).
DEFAULT_EXCESS = (0.5, 0.25, 0.1)
GULL_WINGS = ("sot", "soic", "ssop", "tssop", "qfp")
VRML_UNIT_MM = 2.54  # KiCad reads VRML in tenths of an inch
QUIET_ZONE = 4


class Body(Record):
    length: Annotated[
        Mm,
        Field(description="Chips, quads and grids: along X. Two-row parts: along the rows (Y)."),
    ]
    width: Annotated[Mm, Field(description="The other side.")]
    height: Mm | None = None


class MinMax(Record):
    min: Annotated[float, Field(ge=0, le=500)]
    max: Annotated[float, Field(ge=0, le=500)]


class Grid(Record):
    rows: Annotated[int, Field(ge=1, le=100)]
    columns: Annotated[int, Field(ge=1, le=100)]


class Vias(Record):
    rows: Annotated[int, Field(ge=1, le=20)]
    cols: Annotated[int, Field(ge=1, le=20)]
    drill: Annotated[float, Field(gt=0, le=2)]


class PasteGrid(Record):
    rows: Annotated[int, Field(ge=1, le=20)]
    cols: Annotated[int, Field(ge=1, le=20)]


class ExposedPad(Record):
    length: Annotated[Mm, Field(description="Along X.")]
    width: Annotated[Mm, Field(description="Along Y.")]
    paste_ratio: Annotated[float, Field(gt=0, le=1)] = 0.5
    paste_grid: Annotated[
        PasteGrid | None, Field(description="Paste windows. Default: about one per 1.25 mm.")
    ] = None
    vias: Vias | None = None


class MountPads(Record):
    width: Mm
    height: Mm
    x: Annotated[float, Field(gt=0, le=500, description="The two pads sit at -x and +x.")]
    y: Annotated[float, Field(ge=-500, le=500)]


class QrCode(Record):
    text: Annotated[str, Field(min_length=1, max_length=8000)]
    module_size: Annotated[float, Field(gt=0, le=10)] = 0.5
    error_correction: Literal["L", "M", "Q", "H"] = "M"
    layer: Literal["F.SilkS", "B.SilkS", "F.Cu", "B.Cu", "F.Mask", "B.Mask", "F.Fab"] = "F.SilkS"


class Package(Record):
    body: Body | None = None
    pins: Annotated[
        Annotated[int, Field(ge=1, le=10000)] | Grid | None,
        Field(description="A count, or {rows, columns} for grids, headers and uneven quads."),
    ] = None
    pitch: Annotated[float | None, Field(gt=0, le=50)] = None
    lead_span: Annotated[MinMax | None, Field(description="Toe to toe, across X.")] = None
    lead_span_y: Annotated[
        MinMax | None, Field(description="Quads: toe to toe across Y. Default: lead_span.")
    ] = None
    lead_width: MinMax | None = None
    lead_length: Annotated[MinMax | None, Field(description="Length of the terminal.")] = None
    exposed_pad: ExposedPad | None = None
    ball_diameter: Annotated[float | None, Field(gt=0, le=2)] = None
    depopulated: Annotated[list[str], Field(max_length=10000)] = []
    drill: Annotated[float | None, Field(gt=0, le=10)] = None
    pad_diameter: Annotated[float | None, Field(gt=0, le=20)] = None
    row_spacing: Annotated[float | None, Field(gt=0, le=100)] = None
    pin1: Literal["top_left", "top_right", "bottom_left", "bottom_right"] = "top_left"
    qr: QrCode | None = None
    mount_pads: MountPads | None = None


class Model(Record):
    kind: Literal["none", "placeholder_box", "path"] = "none"
    path: str | None = None


class GenerateFootprintInput(ToolInput):
    library: Annotated[str, Field(description="A .pretty directory; created if it is missing.")]
    kind: Kind
    package: Package
    density: Density = "nominal"
    fabrication_tolerance: Annotated[float, Field(ge=0, le=1)] = 0.05
    placement_tolerance: Annotated[float, Field(ge=0, le=1)] = 0.025
    courtyard_excess: Annotated[
        float | None, Field(ge=0, le=5, description="Default by density: 0.5, 0.25, 0.1 mm.")
    ] = None
    pad_shape: Literal["rect", "roundrect", "oval", "circle"] = "roundrect"
    name: Annotated[str | None, Field(description="Default: an IPC-7351B style name.")] = None
    model: Model = Model()
    overwrite: bool = False


class PadOut(Record):
    number: str
    x: float
    y: float
    width: float
    height: float
    shape: str
    layers: list[str] | None = None
    drill: float | None = None


class CourtyardOut(Record):
    x1: float
    y1: float
    x2: float
    y2: float


class LandOut(Record):
    Zmax: float
    Gmin: float
    Xmax: float
    toe: float
    heel: float
    side: float


class GenerateFootprintOutput(ToolOutput):
    footprint: str
    path: str
    name: str
    pads: list[PadOut]
    courtyard: CourtyardOut | None
    land_pattern: LandOut | None
    model_path: str | None
    revision: str
    changed: bool
    coordinate_space: Literal["footprint_local"] = "footprint_local"


# Package checks


def _need(value: T | None, field: str) -> T:
    if value is None:
        raise invalid(f"This kind of part needs package.{field}.", f"package.{field}", "missing")
    return value


def _range(value: MinMax, field: str) -> Range:
    if value.min > value.max:
        raise invalid(f"package.{field}.min is above its max.", f"package.{field}")
    return Range(value.min, value.max)


def _count(package: Package) -> int:
    pins = _need(package.pins, "pins")
    return pins if isinstance(pins, int) else pins.rows * pins.columns


def _fits(count: int, pitch: float, along: float, lead: float) -> None:
    if (count - 1) * pitch + lead > along + 1e-9:
        raise invalid(
            f"{count} pins at a pitch of {pitch:g} mm do not fit along a body of {along:g} mm.",
            "package.pitch",
            "inconsistent",
        )


def _height(body: Body | None) -> str:
    return hundredths(body.height) if body and body.height else "0"


@dataclass
class _Built:
    pattern: Pattern
    body: tuple[float, float] | None  # X, Y
    name: str


def _family(kind: str, package: Package) -> str:
    if kind == "chip":
        return "chip" if _need(package.body, "body").length >= 1.6 else "chip_small"
    if kind == "molded":
        return "molded"
    if kind in ("qfn", "dfn"):
        return "no_lead"
    return "gull_wing" if _need(package.pitch, "pitch") > 0.625 else "gull_wing_fine"


Table = dict[str, Any] | None


def _two_terminal(args: GenerateFootprintInput, table: Table) -> _Built:
    package = args.package
    body = _need(package.body, "body")
    goals = goals_for(table, _family(args.kind, package), args.density)
    pattern = Pattern()
    given = package.lead_span
    span = _range(given, "lead_span") if given else Range(body.length, body.length)
    if package.lead_width:
        width = _range(package.lead_width, "lead_width")
    else:
        width = Range(body.width, body.width)
    found = land(
        span,
        _range(_need(package.lead_length, "lead_length"), "lead_length"),
        width,
        goals,
        pitch=None,
        fabrication=args.fabrication_tolerance,
        placement=args.placement_tolerance,
        warn=lambda code, message: pattern.warnings.append((code, message)),
    )
    pattern.land = found
    pattern.pads = [
        Pad("1", -found.centre, 0, found.length, found.x_max, shape=args.pad_shape),
        Pad("2", found.centre, 0, found.length, found.x_max, shape=args.pad_shape),
    ]
    prefix = "CHIP" if args.kind == "chip" else "MOLD"
    size = f"{hundredths(body.length)}X{hundredths(body.width)}X{_height(body)}"
    return _Built(pattern, (body.length, body.width), f"{prefix}{size}{SUFFIX[args.density]}")


def _rows(args: GenerateFootprintInput, table: Table) -> _Built:
    """Two-row and four-row parts: gull wings, and QFN or DFN without leads."""
    package, kind = args.package, args.kind
    body = _need(package.body, "body")
    pitch = _need(package.pitch, "pitch")
    goals = goals_for(table, _family(kind, package), args.density)
    terminal = _range(_need(package.lead_length, "lead_length"), "lead_length")
    width = _range(_need(package.lead_width, "lead_width"), "lead_width")
    quad, no_lead = kind in ("qfp", "qfn"), kind in ("qfn", "dfn")
    pattern = Pattern()

    def span_of(given: MinMax | None, field: str, size: float) -> Range:
        if given is None:
            if not no_lead:
                raise invalid(
                    f"This kind of part needs package.{field}.", f"package.{field}", "missing"
                )
            return Range(size, size)
        found = _range(given, field)
        if not no_lead and found.min < size:
            raise invalid(
                f"package.{field}.min ({found.min:g} mm) is less than the body ({size:g} mm).",
                f"package.{field}",
                "inconsistent",
            )
        return found

    def make(span: Range) -> Land:
        return land(
            span,
            terminal,
            width,
            goals,
            pitch=pitch,
            fabrication=args.fabrication_tolerance,
            placement=args.placement_tolerance,
            warn=lambda code, message: pattern.warnings.append((code, message)),
        )

    count = _count(package)
    pins = package.pins
    if quad:
        if isinstance(pins, Grid):
            sides = (pins.rows, pins.columns)
            count = 2 * (pins.rows + pins.columns)
        else:
            if count % 4:
                raise invalid("A quad part has a multiple of four pins.", "package.pins")
            sides = (count // 4, count // 4)
        _fits(sides[0], pitch, body.width, width.max)
        _fits(sides[1], pitch, body.length, width.max)
        across_x = make(span_of(package.lead_span, "lead_span", body.length))
        across_y = make(
            span_of(package.lead_span_y or package.lead_span, "lead_span_y", body.width)
        )
        pattern.land = across_x
        pattern.pads = four_rows(sides, pitch, (across_x, across_y), args.pad_shape)
        size = (body.length, body.width)
        x_span = package.lead_span.max if package.lead_span else body.length
        y_given = package.lead_span_y or package.lead_span
        y_span = y_given.max if y_given else body.width
        spans = f"{hundredths(x_span)}X{hundredths(y_span)}"
    else:
        if count % 2:
            raise invalid("A part with two rows has an even number of pins.", "package.pins")
        _fits(count // 2, pitch, body.length, width.max)
        found = make(span_of(package.lead_span, "lead_span", body.width))
        pattern.land = found
        pattern.pads = two_rows(count, pitch, found, args.pad_shape)
        size = (body.width, body.length)
        spans = hundredths(package.lead_span.max if package.lead_span else body.width)
    total = count
    ep = package.exposed_pad
    if ep is not None:
        if ep.length >= size[0] or ep.width >= size[1]:
            raise invalid(
                "The exposed pad is larger than the body.", "package.exposed_pad", "inconsistent"
            )
        if ep.paste_grid:
            grid = (ep.paste_grid.rows, ep.paste_grid.cols)
        else:
            grid = (max(1, round(ep.width / 1.25)), max(1, round(ep.length / 1.25)))
        vias = (ep.vias.rows, ep.vias.cols, ep.vias.drill) if ep.vias else None
        total += 1
        pattern.pads += exposed_pad(str(total), (ep.length, ep.width), ep.paste_ratio, grid, vias)
    name = (
        f"{kind.upper()}{hundredths(pitch)}P{spans}X{_height(body)}-{total}{SUFFIX[args.density]}"
    )
    return _Built(pattern, size, name)


def _bga(args: GenerateFootprintInput, table: Table) -> _Built:
    package = args.package
    body = _need(package.body, "body")
    pitch = _need(package.pitch, "pitch")
    grid = _need(package.pins, "pins")
    if isinstance(grid, int):
        raise invalid("A ball grid needs pins as {rows, columns}.", "package.pins")
    _fits(grid.columns, pitch, body.length, 0)
    _fits(grid.rows, pitch, body.width, 0)
    diameter = bga_land(table, _need(package.ball_diameter, "ball_diameter"))
    names = [[bga_name(r, c) for c in range(grid.columns)] for r in range(grid.rows)]
    missing = {name.strip().upper() for name in package.depopulated}
    stray = sorted(missing - {name for line in names for name in line})
    if stray:
        raise invalid(f"{stray[0]} is not a ball of this grid.", "package.depopulated")
    pads = [
        Pad(names[r][c], x, y, diameter, diameter, shape="circle")
        for r, y in enumerate(row(grid.rows, pitch))
        for c, x in enumerate(row(grid.columns, pitch))
        if names[r][c] not in missing
    ]
    size = f"{hundredths(body.length)}X{hundredths(body.width)}X{_height(body)}"
    name = (
        f"BGA{len(pads)}C{hundredths(pitch)}P{grid.columns}X{grid.rows}_{size}"
        f"{SUFFIX[args.density]}"
    )
    return _Built(Pattern(pads), (body.length, body.width), name)


def _through(args: GenerateFootprintInput) -> _Built:
    package = args.package
    pitch = package.pitch or 2.54
    lead = package.lead_width.max if package.lead_width else None
    if lead is None and package.drill is None:
        raise invalid(
            "Give package.lead_width (the lead diameter) or package.drill.",
            "package.lead_width",
            "missing",
        )
    hole, diameter = through_hole(lead or 0, args.density, package.drill, package.pad_diameter)
    shape = "oval" if args.pad_shape == "oval" else "circle"
    pads: list[Pad] = []

    def add(x: float, y: float) -> None:
        number = str(len(pads) + 1)
        pads.append(Pad(number, x, y, diameter, diameter, "thru_hole", shape, hole))

    if args.kind == "dip":
        count = _count(package)
        if count % 2:
            raise invalid("A DIP has an even number of pins.", "package.pins")
        spacing = _need(package.row_spacing, "row_spacing")
        ys = row(count // 2, pitch)
        for y in ys:
            add(-spacing / 2, y)
        for y in reversed(ys):
            add(spacing / 2, y)
        if package.body:
            _fits(count // 2, pitch, package.body.length, 0)
        body = (package.body.width, package.body.length) if package.body else None
        name = f"DIP{hundredths(pitch)}P{hundredths(spacing)}X{_height(package.body)}-{count}"
    else:
        pins = _need(package.pins, "pins")
        grid = pins if isinstance(pins, Grid) else Grid(rows=pins, columns=1)
        for y in row(grid.rows, pitch):
            for x in row(grid.columns, pitch):
                add(x, y)
        body = (package.body.length, package.body.width) if package.body else None
        name = f"HDR{hundredths(pitch)}P{grid.columns}X{grid.rows}"
    pads[0].shape = "rect"
    return _Built(Pattern(pads), body, name + SUFFIX[args.density])


def _fpc(args: GenerateFootprintInput, table: Table) -> _Built:
    """A connector with one row of SMD contacts and two mounting pads."""
    package = args.package
    pitch = _need(package.pitch, "pitch")
    count = _count(package)
    mount = _need(package.mount_pads, "mount_pads")
    goals = goals_for(table, _family("fpc", package), args.density)
    width = _range(_need(package.lead_width, "lead_width"), "lead_width")
    terminal = _range(_need(package.lead_length, "lead_length"), "lead_length")
    pattern = Pattern()
    pad_width = round(width.min + 2 * goals.side + args.fabrication_tolerance, 2)
    if pitch - pad_width < 0.1:
        pattern.warnings.append(
            ("pad_gap_below_min", f"The pad width was narrowed to {pitch - 0.1:g} mm.")
        )
        pad_width = round(pitch - 0.1, 2)
    length = round(terminal.max + goals.toe + goals.heel, 2)
    pattern.pads = [
        Pad(str(i + 1), x, 0, pad_width, length, shape=args.pad_shape)
        for i, x in enumerate(row(count, pitch))
    ]
    for side in (-1, 1):
        pattern.pads.append(Pad("MP", side * mount.x, mount.y, mount.width, mount.height))
    body = (package.body.length, package.body.width) if package.body else None
    return _Built(pattern, body, f"FPC{hundredths(pitch)}P-{count}{SUFFIX[args.density]}")


def _flip(pattern: Pattern, corner: str) -> None:
    """Move pin 1 to another corner by mirroring the pads."""
    sx = -1 if corner.endswith("right") else 1
    sy = -1 if corner.startswith("bottom") else 1
    for pad in pattern.pads:
        pad.x, pad.y = pad.x * sx + 0.0, pad.y * sy + 0.0


# QR codes


def _qr(args: GenerateFootprintInput) -> tuple[FootprintSpec, list[list[tuple[float, float]]]]:
    qr = _need(args.package.qr, "qr")
    mode, length = qr_mode(qr.text)
    capacity = QR_CAPACITY[mode][qr.error_correction]
    try:
        code = segno.make(
            qr.text, error=qr.error_correction.lower(), micro=False, boost_error=False
        )
    except ValueError:  # segno's DataOverflowError
        code = None
    if code is None or length > capacity:
        raise invalid(
            f"The text is too long for a QR code: {length} in {mode} mode, where error "
            f"correction {qr.error_correction} holds at most {capacity}.",
            "package.qr.text",
            "too_long",
            capacity=capacity,
            mode=mode,
        )
    matrix = [list(line) for line in code.matrix]
    shapes = qr_rectangles(matrix, qr.module_size)
    half = round((len(matrix) / 2 + QUIET_ZONE) * qr.module_size, 4)
    digest = hashlib.sha256(qr.text.encode()).hexdigest()[:8]
    name = args.name or f"QR_{digest}_{hundredths(qr.module_size)}{qr.error_correction}"
    spec = FootprintSpec(
        name=name,
        pads=[],
        description=f"QR code, version {code.version}, error correction {code.error}",
        attributes=["board_only", "exclude_from_pos_files", "exclude_from_bom"],
        courtyard=Rect(x1=-half, y1=-half, x2=half, y2=half),
        silkscreen="none",
        fab="none",
        reference_position=XY(x=0, y=-half - 1),
        value_position=XY(x=0, y=half + 1),
    )
    return spec, shapes


# The tool


def _excess(args: GenerateFootprintInput, table: Table) -> float:
    if args.courtyard_excess is not None:
        return args.courtyard_excess
    levels = (table or {}).get("courtyard_excess")
    if isinstance(levels, list) and len(levels) == 3:  # pyright: ignore[reportUnknownArgumentType]
        return float(levels[LEVEL[args.density]])  # pyright: ignore[reportUnknownArgumentType]
    return DEFAULT_EXCESS[LEVEL[args.density]]


def _model(
    args: GenerateFootprintInput, path: Path, body: tuple[float, float] | None, ctx: ToolContext
) -> tuple[ModelSpec | None, Path | None, bytes | None]:
    model = args.model
    if model.kind == "none":
        return None, None, None
    if model.kind == "path":
        return ModelSpec(path=_need(model.path, "model.path")), None, None
    if body is None:
        raise invalid("A placeholder 3D body needs package.body.", "model", "missing")
    folder = path.parent
    shapes = folder.parent / f"{folder.stem}.3dshapes" / f"{path.stem}.wrl"
    wrl = resolve_path(str(shapes), ctx.settings)
    height = (args.package.body.height if args.package.body else None) or 1.0
    x, y, z = (v / VRML_UNIT_MM for v in (*body, height))
    text = (
        "#VRML V2.0 utf8\n"
        f"Transform {{ translation 0 0 {z / 2:.6f} children [\n"
        "  Shape {\n"
        "    appearance Appearance { material Material { diffuseColor 0.3 0.3 0.3 } }\n"
        f"    geometry Box {{ size {x:.6f} {y:.6f} {z:.6f} }}\n"
        "  }\n"
        "] }\n"
    )
    project = board_project(folder)
    if project is not None:
        shown = "${KIPRJMOD}/" + os.path.relpath(wrl, project).replace(os.sep, "/")
    else:
        shown = str(wrl)
    return ModelSpec(path=shown), wrl, text.encode()


def _pad_spec(pad: Pad) -> PadSpec:
    return PadSpec.model_validate(
        {
            "number": pad.number,
            "type": pad.kind,
            "shape": pad.shape,
            "x": round(pad.x, 6),
            "y": round(pad.y, 6),
            "width": round(pad.width, 6),
            "height": round(pad.height, 6),
            "drill": pad.drill,
            "layers": pad.layers,
        }
    )


def _build(args: GenerateFootprintInput, table: Table) -> _Built:
    kind = args.kind
    if kind in ("chip", "molded"):
        return _two_terminal(args, table)
    if kind in (*GULL_WINGS, "qfn", "dfn"):
        return _rows(args, table)
    if kind == "bga":
        return _bga(args, table)
    if kind == "fpc":
        return _fpc(args, table)
    return _through(args)


async def generate_footprint(
    args: GenerateFootprintInput, ctx: ToolContext
) -> GenerateFootprintOutput:
    def work() -> GenerateFootprintOutput:
        table = load_table(TABLE, ctx.settings)
        shapes: list[list[tuple[float, float]]] = []
        built: _Built | None = None
        if args.kind == "qr_code":
            spec, shapes = _qr(args)
        else:
            built = _build(args, table)
            _flip(built.pattern, args.package.pin1)
            spec = FootprintSpec(
                name=args.name or built.name,
                pads=[_pad_spec(p) for p in built.pattern.pads],
                body_width=built.body[0] if built.body else None,
                body_height=built.body[1] if built.body else None,
                courtyard_clearance=_excess(args, table),
            )
        path = _target(args.library, spec.name, ctx)
        _refuse_existing(path, args.overwrite)
        model, wrl, wrl_data = _model(args, path, built.body if built else None, ctx)
        if model is not None:
            spec = spec.model_copy(update={"models": [model]})
        check_spec(spec)
        made = generate(spec, _major(path.parent, ctx))
        root = made.document.root
        anchor = root.find("embedded_fonts")
        layer = args.package.qr.layer if args.package.qr else "F.SilkS"
        frame = made.fab or made.courtyard
        if frame is not None:  # ${REFERENCE} on F.Fab, centred (A-INV-LIB-04, step 2)
            short = min(frame.x_max - frame.x_min, frame.y_max - frame.y_min)
            size = round(max(0.1, min(1.0, short / 4)), 2)
            cx, cy = frame.center
            text = TextItem.model_validate(
                {"type": "text", "text": "${REFERENCE}", "x": round(cx, 4), "y": round(cy, 4),
                 "size": size, "thickness": round(size * 0.15, 3)}
            )  # fmt: skip
            node = graphic_node(text, "F.Fab", "text")
            if anchor is not None:
                root.insert_before(anchor, node)
            else:
                root.append(node)
        for shape in shapes:
            polygon = _polygon(shape, layer, 0, filled=True)
            if anchor is not None:
                root.insert_before(anchor, polygon)
            else:
                root.append(polygon)
        for code, message in built.pattern.warnings if built else ():
            ctx.warn(code, message)
        revision = _publish(path, made.document, ctx, overwrite=args.overwrite)
        if wrl is not None and wrl_data is not None:
            before = current_revision(wrl)
            if before is not None and not args.overwrite:
                ctx.warn("model_exists", f"{wrl} already exists and was kept.")
            else:
                write_document(
                    wrl,
                    wrl_data,
                    lock_dir=ctx.settings.lock_dir,
                    expected_revision=before,
                    must_not_exist=before is None,
                    backup=ctx.settings.backup_policy,
                )
        box = made.courtyard
        found = built.pattern.land if built else None
        pads = built.pattern.pads if built else []
        return GenerateFootprintOutput(
            footprint=f"{path.parent.stem}:{spec.name}",
            path=str(path),
            name=spec.name,
            pads=[
                PadOut(
                    number=p.number,
                    x=round(p.x, 6),
                    y=round(p.y, 6),
                    width=p.width,
                    height=p.height,
                    shape=p.shape,
                    layers=p.layers,
                    drill=p.drill,
                )
                for p in pads
            ],
            courtyard=CourtyardOut(x1=box.x_min, y1=box.y_min, x2=box.x_max, y2=box.y_max)
            if box
            else None,
            land_pattern=LandOut(
                Zmax=found.z_max,
                Gmin=found.g_min,
                Xmax=found.x_max,
                toe=found.goals.toe,
                heel=found.goals.heel,
                side=found.goals.side,
            )
            if found
            else None,
            model_path=model.path if model else None,
            revision=revision,
            changed=True,
        )

    return await anyio.to_thread.run_sync(work)


GENERATE_TOOL = ToolSpec(
    name="generate_footprint",
    description="Generate a complete footprint (pads, courtyard, fabrication and silkscreen "
    "outlines, texts, optional placeholder 3D body) from package dimensions with IPC-7351B "
    "land-pattern rules, or a QR code footprint. A family whose fillet goals are not in the "
    "checked table is refused with fillet_table_missing.",
    input=GenerateFootprintInput,
    output=GenerateFootprintOutput,
    handler=generate_footprint,
    mode_class="write",
    access="write-file",
)
