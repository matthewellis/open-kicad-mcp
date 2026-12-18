# SPDX-License-Identifier: Apache-2.0
"""Tools that draw on a board: shapes, points, dimensions and barcodes."""

from __future__ import annotations

from pathlib import Path
from typing import Annotated, Any, Literal

from pydantic import Field

from open_kicad_mcp.errors import ErrorKind, OkmError
from open_kicad_mcp.kicad.board import (
    BoardEdit,
    Facts,
    board_path,
    edit_board,
    facts_of,
    is_copper,
    item_id,
)
from open_kicad_mcp.kicad.board.annotations import (
    add_dimension,
    check_encodable,
    display_text,
    measured,
    require_live_10,
)
from open_kicad_mcp.kicad.board.contact import refuse_contact
from open_kicad_mcp.kicad.board.geometry import arc_center, polygon_area, same_point
from open_kicad_mcp.kicad.board.outline import EDGE
from open_kicad_mcp.kicad.board.routing import resolve_net
from open_kicad_mcp.kicad.board.schemas import (
    XY,
    BoardEditInput,
    BoardEditOutput,
    Millimetres,
    PositiveMm,
    xy,
)
from open_kicad_mcp.kicad.board.setup import read_project_section
from open_kicad_mcp.kicad.json_file import read_json
from open_kicad_mcp.kicad.sexpr import Node
from open_kicad_mcp.server import ToolContext
from open_kicad_mcp.toolsets import ToolInput

Length = Annotated[float, Field(ge=0, allow_inf_nan=False)]
_CLASSES = {
    "SilkS": "silkscreen",
    "Cu": "copper",
    "Cuts": "edge_cuts",
    "CrtYd": "courtyard",
    "Fab": "fab",
}


def _bad(field: str, reason: str, message: str) -> OkmError:
    return OkmError(ErrorKind.INVALID_ARGUMENT, message, field=field, reason=reason)


def _defaults(board: Path, section: str) -> dict[str, Any]:
    """A section of the project file, or KiCad's own defaults without one."""
    path = board.with_suffix(".kicad_pro")
    return read_project_section(read_json(path) if path.is_file() else {}, section)


def _text_defaults(board: Path, layer: str) -> dict[str, Any]:
    """Line and text sizes for the class of the layer. Outline and courtyard have no text sizes."""
    classes = _defaults(board, "text_defaults")
    return classes["other"] | classes[_CLASSES.get(layer.rpartition(".")[2], "other")]


def _refuse_others(args: ToolInput, kind: str, kinds_of: dict[str, str]) -> None:
    """Refuse an argument that this kind cannot have. One given as its default, such as
    ``fill: "none"`` on a line, asks for nothing and passes."""
    for name in sorted(args.model_fields_set & kinds_of.keys()):
        default = type(args).model_fields[name].default
        if kind not in kinds_of[name].split() and getattr(args, name) != default:
            raise _bad(name, "property_not_applicable", f"A {kind} has no {name}.")


# add_board_graphic --------------------------------------------------------------------------------

_SHAPES = {
    "line": "line",
    "arc": "arc",
    "rectangle": "rect",
    "circle": "circle",
    "polygon": "poly",
    "bezier": "curve",
    "point": "point",
}
_GEOMETRY = {
    "line": ("start", "end"),
    "arc": ("start", "mid", "end"),
    "rectangle": ("start", "end"),
    "circle": ("center", "radius"),
    "polygon": ("points",),
    "bezier": ("points",),
    "point": ("position",),
}
_STROKED = "line arc rectangle circle polygon bezier"
#: Which kinds can have each argument.
_GRAPHIC_KINDS = {
    "start": "line arc rectangle",
    "mid": "arc",
    "end": "line arc rectangle",
    "center": "circle",
    "radius": "circle",
    "points": "polygon bezier",
    "position": "point",
    "size": "point",
    "fill": "rectangle circle polygon",
    "corner_radius": "rectangle",
    **dict.fromkeys(("width", "stroke_style", "net", "solder_mask_margin", "locked"), _STROKED),
}


class AddBoardGraphicInput(BoardEditInput):
    kind: Literal["line", "arc", "rectangle", "circle", "polygon", "bezier", "point"]
    start: XY | None = None
    mid: Annotated[XY | None, Field(description="A point on the arc, between its ends.")] = None
    end: XY | None = None
    center: XY | None = None
    radius: PositiveMm | None = None
    points: Annotated[
        list[XY] | None,
        Field(description="Polygon: 3 or more corners. Bezier: start, two controls, end."),
    ] = None
    position: Annotated[XY | None, Field(description="Of a point.")] = None
    size: Annotated[PositiveMm, Field(description="Of the cross that marks a point.")] = 1.0
    layer: str
    width: Annotated[
        Length | None,
        Field(description="Line width. Default: the project's for this layer. 0 only if filled."),
    ] = None
    stroke_style: Literal["solid", "dash", "dot", "dash_dot", "dash_dot_dot"] = "solid"
    fill: Annotated[
        Literal["none", "solid", "hatch"], Field(description="hatch: KiCad 10 boards.")
    ] = "none"
    corner_radius: Annotated[Length, Field(description="Rectangles, on KiCad 10 boards.")] = 0
    solder_mask_margin: Annotated[
        Millimetres | None,
        Field(description="F.Cu or B.Cu: also open the solder mask, this much around the shape."),
    ] = None
    net: Annotated[str | None, Field(description="Copper layers.")] = None
    locked: bool = False
    allow_edge_cuts: Annotated[
        bool, Field(description="Allow Edge.Cuts. Prefer set_board_outline or add_board_outline.")
    ] = False


class AddBoardGraphicOutput(BoardEditOutput):
    uuid: str
    kind: str
    geometry: dict[str, Any]
    layer: str
    width: float | None
    fill: Literal["none", "solid", "hatch"] | None
    net: str | None
    locked: bool


def _graphic_facts(args: AddBoardGraphicInput) -> Facts:
    """The geometry, checked to be something that KiCad can draw."""
    facts: Facts = {}
    for name in _GEOMETRY[args.kind]:
        value = getattr(args, name)
        if value is None:
            raise _bad(name, "missing_geometry", f"A {args.kind} needs {name}.")
        facts[name] = value.point if isinstance(value, XY) else value
    if args.points is not None:
        facts["points"] = [p.point for p in args.points]
    points: list[tuple[float, float]] = facts.get("points", [])
    if args.kind == "line" and same_point(facts["start"], facts["end"]):
        raise _bad("end", "zero_size", "The line starts and ends at the same point.")
    if args.kind == "arc" and arc_center(facts["start"], facts["mid"], facts["end"]) is None:
        raise _bad("mid", "not_an_arc", "The start, middle and end are on one line.")
    if args.kind == "rectangle":
        sides = [abs(a - b) for a, b in zip(facts["start"], facts["end"], strict=True)]
        if min(sides) < 1e-6:
            raise _bad("end", "zero_size", "The rectangle has no area.")
        if args.corner_radius > min(sides) / 2:
            raise _bad("corner_radius", "corner_radius", "It is more than half the shorter side.")
        facts["corner_radius"] = args.corner_radius
    if args.kind == "polygon":
        if len(points) < 3:
            raise _bad("points", "too_few_points", "A polygon needs at least 3 points.")
        if abs(polygon_area(points)) < 1e-9:
            raise _bad("points", "zero_area", "The polygon has no area.")
    if args.kind == "bezier":
        if len(points) != 4:
            raise _bad("points", "wrong_point_count", "A Bezier curve has exactly 4 points.")
        if all(same_point(points[0], p) for p in points):
            raise _bad("points", "zero_size", "The points are all the same.")
    return facts


async def add_board_graphic(args: AddBoardGraphicInput, ctx: ToolContext) -> AddBoardGraphicOutput:
    _refuse_others(args, args.kind, _GRAPHIC_KINDS)
    facts, path = _graphic_facts(args), board_path(ctx, args.board)
    if args.width == 0 and args.fill == "none":
        raise _bad("width", "invisible", "Only a filled shape can have no line.")

    def plan(edit: BoardEdit) -> Node:
        board = edit.board
        layer = board.layers.resolve(
            args.layer, allowed=lambda n: n != EDGE or args.allow_edge_cuts
        )
        if args.kind == "point":
            board.info.require("fmt_point")
            if edit.live:
                raise OkmError(
                    ErrorKind.UNSUPPORTED_CAPABILITY,
                    "KiCad's API cannot make points while it has the board open.",
                    hint="Close the board in KiCad and retry.",
                    capability="ipc_point",
                )
            return edit.create("point", {**facts, "size": args.size, "layer": layer})
        if args.corner_radius:
            board.info.require("fmt_rounded_rect")
        if args.fill == "hatch":
            board.info.require("fmt_hatched_shape")
        if args.net is not None and not is_copper(layer):
            raise _bad("net", "not_copper", f"{layer} is not a copper layer, so it has no nets.")
        if args.solder_mask_margin is not None and layer not in ("F.Cu", "B.Cu"):
            raise _bad(
                "solder_mask_margin",
                "not_outer_copper",
                "Only graphics on F.Cu and B.Cu can open the solder mask.",
            )
        width = args.width
        if width is None:
            width = _text_defaults(path, layer)["line_width"]
        wanted = {
            **facts,
            "layer": layer,
            "width": width,
            "stroke_style": args.stroke_style,
            "solder_mask_margin": args.solder_mask_margin,
            "net": None if args.net is None else resolve_net(board, args.net, ctx.warn),
            "locked": args.locked,
        }
        if args.kind in _GRAPHIC_KINDS["fill"].split():
            wanted["fill"] = args.fill == "solid"
            wanted["fill_pattern"] = "hatch" if args.fill == "hatch" else None
        node = edit.create(_SHAPES[args.kind], wanted)
        if is_copper(layer):
            refuse_contact(board, [node], "add_board_graphic")
        return node

    result = await edit_board(
        ctx,
        args.board,
        plan,
        operation="add_board_graphic",
        expected_revision=args.expected_revision,
    )
    node = result.item(result.value)
    now = facts_of(node)
    geometry: dict[str, Any] = {
        name: xy(now[name]) for name in ("start", "mid", "end", "center", "position") if name in now
    }
    if "points" in now:
        geometry["points"] = [xy(p) for p in now["points"]]
    geometry |= {name: now[name] for name in ("radius", "corner_radius", "size") if name in now}
    fill = None if "fill" not in now else "solid" if now["fill"] else "none"
    return AddBoardGraphicOutput(
        uuid=item_id(node) or "",
        kind=args.kind,
        geometry=geometry,
        width=now.get("width"),
        fill="hatch" if now.get("fill_pattern") == "hatch" else fill,
        net=now.get("net"),
        layer=now["layer"],
        locked=now["locked"],
        **result.fields(),
    )


# add_board_dimension ------------------------------------------------------------------------------

Kind = Literal["aligned", "orthogonal", "center", "radial", "leader"]


class DimensionFormat(ToolInput):
    units: Annotated[
        Literal["inches", "mils", "mm", "automatic"] | None,
        Field(description="automatic: the units of the editor; display_text then uses mm."),
    ] = None
    units_format: Literal["no_suffix", "bare_suffix", "wrap_suffix"] | None = None
    precision: Annotated[int | None, Field(ge=0, le=5, description="Decimals.")] = None
    suppress_trailing_zeros: Annotated[
        bool | None, Field(description="Default: false when precision is given.")
    ] = None
    prefix: str = ""
    suffix: str = ""
    override_text: Annotated[
        str | None, Field(description="Shown in place of the value. The text of a leader.")
    ] = None


class AddBoardDimensionInput(BoardEditInput):
    kind: Kind
    start: Annotated[
        XY, Field(description="center and radial: the centre. leader: the tip of the arrow.")
    ]
    end: Annotated[
        XY,
        Field(
            description="center: a point on the mark. radial: a point on the circle. leader: where "
            "the text is."
        ),
    ]
    height: Annotated[
        Millimetres,
        Field(description="From the points to the dimension line; the sign chooses the side."),
    ] = 5
    orientation: Literal["horizontal", "vertical"] = "horizontal"
    layer: str = "Dwgs.User"
    format: Annotated[
        DimensionFormat, Field(description="Values left out come from the project.")
    ] = DimensionFormat()
    text_position: Literal["outside", "inline", "manual"] | None = None
    text_at: Annotated[XY | None, Field(description="For text_position manual.")] = None
    arrow_direction: Literal["outward", "inward"] = "outward"
    arrow_length: PositiveMm | None = None
    extension_offset: Length | None = None
    line_width: PositiveMm | None = None
    text_size: PositiveMm | None = None
    text_thickness: PositiveMm | None = None
    leader_frame: Literal["none", "rect", "circle", "roundrect"] = "none"


class AddBoardDimensionOutput(BoardEditOutput):
    uuid: str
    kind: Kind
    measured_value: Annotated[
        float | None, Field(description="In mm. Null for a centre mark and a leader.")
    ]
    display_text: str
    layer: str
    start: dict[str, float]
    end: dict[str, float]
    height: float | None
    orientation: str | None
    text_at: dict[str, float] | None
    line_width: float
    text_size: float | None


_MEASURING = "aligned orthogonal"
_LETTERED = f"{_MEASURING} radial leader"
_DIMENSION_KINDS = {
    "height": _MEASURING,
    "orientation": "orthogonal",
    "arrow_direction": _MEASURING,
    "extension_offset": f"{_MEASURING} leader",
    "leader_frame": "leader",
    **dict.fromkeys(("format", "text_position", "text_at", "text_size"), _LETTERED),
    **dict.fromkeys(("text_thickness", "arrow_length"), _LETTERED),
}


def _dimension_facts(args: AddBoardDimensionInput, path: Path, layer: str) -> Facts:
    """Every fact of the dimension, from the arguments or the project's defaults."""
    text, form = _text_defaults(path, layer), args.format
    given = {
        "units": form.units,
        "units_format": form.units_format,
        "precision": form.precision,
        "suppress_trailing_zeros": form.suppress_trailing_zeros,
        "text_position": args.text_position,
        "arrow_length": args.arrow_length,
        "extension_offset": args.extension_offset,
    }
    if form.precision is not None and form.suppress_trailing_zeros is None:
        given["suppress_trailing_zeros"] = False
    facts = _defaults(path, "dimension_defaults")
    facts |= {name: value for name, value in given.items() if value is not None}
    facts |= {
        "dimension": args.kind,
        "layer": layer,
        "points": [args.start.point, args.end.point],
        "height": args.height,
        "orientation": args.orientation,
        "leader_length": 3 * facts["arrow_length"],
        "arrow_direction": args.arrow_direction,
        "frame": args.leader_frame,
        "prefix": form.prefix,
        "suffix": form.suffix,
        "override_text": form.override_text,
        "width": args.line_width or text["line_width"],
        "text_size": args.text_size or text["text_size_y"],
        "text_thickness": args.text_thickness or text["text_thickness"],
    }
    if args.text_at is not None:
        facts["position"] = args.text_at.point
    return facts


async def add_board_dimension(
    args: AddBoardDimensionInput, ctx: ToolContext
) -> AddBoardDimensionOutput:
    _refuse_others(args, args.kind, _DIMENSION_KINDS)
    if same_point(args.start.point, args.end.point):
        raise _bad("end", "coincident_points", "The start and end are the same point.")
    if (args.text_position == "manual") != (args.text_at is not None):
        raise _bad("text_at", "missing_text_at", "text_at and text_position manual go together.")
    if args.kind == "leader" and not args.format.override_text:
        raise _bad("format.override_text", "missing_text", "A leader needs its text.")
    path = board_path(ctx, args.board)

    def plan(edit: BoardEdit) -> Node:
        layer = edit.board.layers.resolve(args.layer, allowed=lambda n: n != EDGE)
        facts = _dimension_facts(args, path, layer)
        if measured(facts) == 0:
            raise _bad("orientation", "zero_size", "The points are level in this orientation.")
        return add_dimension(edit, facts)

    result = await edit_board(
        ctx,
        args.board,
        plan,
        operation="add_board_dimension",
        expected_revision=args.expected_revision,
    )
    node = result.item(result.value)
    now = facts_of(node)
    value = measured(now)
    return AddBoardDimensionOutput(
        uuid=item_id(node) or "",
        kind=args.kind,
        measured_value=None if value is None else round(value, 6),
        display_text=display_text(now),
        layer=now["layer"],
        start=xy(now["points"][0]),
        end=xy(now["points"][1]),
        height=now.get("height"),
        orientation=now.get("orientation"),
        text_at=xy(now["position"]) if "position" in now else None,
        line_width=now["width"],
        text_size=now.get("text_size"),
        **result.fields(),
    )


# add_board_barcode --------------------------------------------------------------------------------


class AddBoardBarcodeInput(BoardEditInput):
    kind: Literal["code39", "code128", "datamatrix", "qr", "micro_qr"]
    text: Annotated[
        str, Field(min_length=1, description="May hold text variables such as ${REVISION}.")
    ]
    x: Annotated[Millimetres, Field(description="Of the centre.")]
    y: Millimetres
    width: PositiveMm = 10
    height: Annotated[
        PositiveMm, Field(description="Only code39 and code128; the others are square.")
    ] = 10
    layer: str = "F.SilkS"
    rotation: Millimetres = 0
    knockout: Annotated[bool, Field(description="Cut the code out of a filled box.")] = False
    error_correction: Annotated[
        Literal["L", "M", "Q", "H"], Field(description="qr and micro_qr; micro_qr has no H.")
    ] = "M"
    show_text: Annotated[bool, Field(description="code39 and code128: also write the text.")] = (
        False
    )
    locked: bool = False


class AddBoardBarcodeOutput(BoardEditOutput):
    uuid: str
    kind: str
    text: str
    x: float
    y: float
    width: float
    height: float
    rotation: float
    layer: str
    knockout: bool
    error_correction: str | None
    show_text: bool
    locked: bool


async def add_board_barcode(args: AddBoardBarcodeInput, ctx: ToolContext) -> AddBoardBarcodeOutput:
    check_encodable(args.kind, args.text, args.error_correction)
    flat = args.kind in ("code39", "code128")
    if args.show_text and not flat:
        raise _bad("show_text", "property_not_applicable", f"A {args.kind} has no text beside it.")
    correction = args.error_correction if args.kind in ("qr", "micro_qr") else None

    def plan(edit: BoardEdit) -> Node:
        try:
            edit.board.info.require("fmt_barcode")
            require_live_10(edit, "ipc_barcode", "barcodes")
        except OkmError as exc:
            exc.hint = (
                "generate_footprint with kind qr_code makes a QR code of polygons, which KiCad 9 "
                "can hold."
            )
            raise
        facts = {
            "barcode": args.kind,
            "text": args.text,
            "position": (args.x, args.y),
            "rotation": args.rotation % 360,
            "size": (args.width, args.height if flat else args.width),
            "layer": edit.board.layers.resolve(args.layer, allowed=lambda n: n != EDGE),
            "knockout": args.knockout,
            "error_correction": correction,
            "show_text": args.show_text,
            "text_height": 1.27,
            "locked": args.locked,
        }
        return edit.create("barcode", facts)

    result = await edit_board(
        ctx,
        args.board,
        plan,
        operation="add_board_barcode",
        expected_revision=args.expected_revision,
    )
    node = result.item(result.value)
    now = facts_of(node)
    names = ("text", "rotation", "layer", "knockout", "error_correction", "show_text", "locked")
    return AddBoardBarcodeOutput(
        uuid=item_id(node) or "",
        kind=now["barcode"],
        **xy(now["position"]),
        width=now["size"][0],
        height=now["size"][1],
        **{name: now[name] for name in names},
        **result.fields(),
    )
