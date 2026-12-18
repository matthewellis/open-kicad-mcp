# SPDX-License-Identifier: Apache-2.0
"""Geometry of a generated symbol: pin placement, rectangles and gate shapes (A-LIB-07, 08).

Coordinates are symbol coordinates in mm, +Y up. ``build_units`` turns the pins and graphics a
caller gives into finished units and does no I/O.
"""

from __future__ import annotations

import math
import re
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, field
from typing import Annotated, Any, Literal, NoReturn

from pydantic import BeforeValidator, Field

from open_kicad_mcp.errors import ErrorKind, OkmError
from open_kicad_mcp.kicad.libraries import Box, Pin, Point, bounds
from open_kicad_mcp.kicad.sexpr import Node, build, sym
from open_kicad_mcp.kicad.symbol_pins import PIN_STYLES, PIN_TYPES
from open_kicad_mcp.toolsets import Record

GRID = 1.27
PITCH = 2.54
STROKE = 0.254
#: Average advance of KiCad's stroke font, as a share of the text size.
CHAR_WIDTH = 0.65 * 1.27

STYLE_ALIASES = {"falling_edge_clock": "edge_clock_high"}
GLYPH_NAMES = (
    "rectangle",
    "opamp",
    "buffer",
    "inverter",
    "schmitt",
    "schmitt_inverter",
    "and",
    "nand",
    "or",
    "nor",
    "xor",
    "xnor",
)
OUTPUTS = frozenset({"output", "tri_state", "open_collector", "open_emitter"})
POWER = frozenset({"power_in", "power_out"})
_GROUND = re.compile(r"(GND.*|[ADP]GND|VSSA?|VEE|V-)\Z", re.IGNORECASE)
#: Direction from the connection point to the body.
_TOWARDS: dict[int, Point] = {0: (1, 0), 90: (0, 1), 180: (-1, 0), 270: (0, -1)}
LEFT, BOTTOM, RIGHT, TOP = 0, 90, 180, 270

Warn = Callable[[str, str], None]


def _tokens(*allowed: str) -> dict[str, Any]:
    return {"enum": list(allowed)}


def _as_text(value: object) -> object:
    return str(value) if isinstance(value, int) and not isinstance(value, bool) else value


# Not enumerations in the model, because a wrong token gets a better answer from check_token.
PinType = Annotated[str, Field(json_schema_extra=_tokens(*PIN_TYPES))]
PinStyle = Annotated[str, Field(json_schema_extra=_tokens(*PIN_STYLES))]
GlyphName = Annotated[str, Field(json_schema_extra=_tokens(*GLYPH_NAMES))]
Mm = Annotated[float, Field(allow_inf_nan=False)]
Width = Annotated[float, Field(ge=0, allow_inf_nan=False)]
Fill = Literal["none", "outline", "background"]


class AlternateInput(Record):
    name: str
    type: PinType
    style: PinStyle = "line"


class PinInput(Record):
    number: Annotated[
        str,
        BeforeValidator(_as_text),
        Field(min_length=1, description="Pin number, such as 1 or A3."),
    ]
    name: Annotated[str, Field(description="Empty or ~ for a pin without a name.")] = ""
    type: PinType
    style: PinStyle = "line"
    x: Annotated[Mm | None, Field(description="Connection point. Give x and y, or neither.")] = None
    y: Mm | None = None
    angle: Annotated[
        Literal[0, 90, 180, 270] | None,
        Field(
            description="From the connection point towards the body: 0 is a pin on the left "
            "edge, 180 right, 270 top, 90 bottom."
        ),
    ] = None
    length: Annotated[float, Field(gt=0, allow_inf_nan=False)] = PITCH
    hidden: bool = False
    alternates: list[AlternateInput] = Field(default_factory=list[AlternateInput])


class PointInput(Record):
    x: Mm
    y: Mm

    @property
    def xy(self) -> Point:
        return self.x, self.y


class LineGraphic(Record):
    type: Literal["line"]
    start: PointInput
    end: PointInput
    stroke_width: Width = STROKE
    fill: Fill = "none"


class ArcGraphic(Record):
    type: Literal["arc"]
    start: PointInput
    mid: PointInput
    end: PointInput
    stroke_width: Width = STROKE
    fill: Fill = "none"


class RectGraphic(Record):
    type: Literal["rect"]
    start: PointInput
    end: PointInput
    stroke_width: Width = STROKE
    fill: Fill = "background"


class CircleGraphic(Record):
    type: Literal["circle"]
    center: PointInput
    radius: Annotated[float, Field(gt=0, allow_inf_nan=False)]
    stroke_width: Width = STROKE
    fill: Fill = "none"


class PolyGraphic(Record):
    type: Literal["poly"]
    points: Annotated[list[PointInput], Field(min_length=2)]
    stroke_width: Width = STROKE
    fill: Fill = "none"


Graphic = Annotated[
    LineGraphic | ArcGraphic | RectGraphic | CircleGraphic | PolyGraphic,
    Field(discriminator="type"),
]


class UnitInput(Record):
    pins: list[PinInput]
    glyph: Annotated[GlyphName | None, Field(description="Default: the symbol's glyph.")] = None
    graphics: Annotated[
        list[Graphic] | None, Field(description="The unit's own drawing, instead of a glyph.")
    ] = None


@dataclass(frozen=True)
class PlacedPin:
    pin: Pin
    #: The caller's position, when the pin had to move.
    requested: Point | None


@dataclass(frozen=True)
class Unit:
    glyph: str  # "custom" for the caller's own graphics
    graphics: list[Node]
    pins: list[PlacedPin]
    body: Box | None
    pin_text: float = 1.27
    #: Where this unit's pins are in the arguments.
    where: str = "pins"


@dataclass
class _Draft:
    """A pin whose place is being worked out."""

    source: PinInput
    angle: int = LEFT
    x: float = 0
    y: float = 0
    length: float = PITCH
    style: str = "line"

    @property
    def name(self) -> str:
        return "" if self.source.name == "~" else self.source.name

    @property
    def root(self) -> Point:
        """The end at the body."""
        dx, dy = _TOWARDS[self.angle]
        return self.x + dx * self.length, self.y + dy * self.length

    def put_root(self, x: float, y: float) -> None:
        dx, dy = _TOWARDS[self.angle]
        self.x, self.y = x - dx * self.length, y - dy * self.length

    def placed(self) -> PlacedPin:
        # KiCad's smallest step in a symbol is 0.0001 mm.
        given, x, y = self.source, round(self.x, 4) + 0.0, round(self.y, 4) + 0.0
        moved = given.x is not None and given.y is not None and (given.x, given.y) != (x, y)
        return PlacedPin(
            Pin(
                number=given.number,
                name=self.name,
                type=given.type,
                style=self.style,
                unit=0,
                body_style=0,
                x=x,
                y=y,
                angle=self.angle,
                length=round(self.length, 4),
                hidden=given.hidden,
                alternates=tuple(
                    (a.name, a.type, STYLE_ALIASES.get(a.style, a.style)) for a in given.alternates
                ),
            ),
            (given.x or 0, given.y or 0) if moved else None,
        )


def _invalid(message: str, where: str, reason: str) -> NoReturn:
    raise OkmError(ErrorKind.INVALID_ARGUMENT, message, field=where, reason=reason)


# Argument checks


def check_type(value: str, where: str) -> str:
    if value not in PIN_TYPES:
        nothing = value.lower() in {"not_connected", "nc", "noconnect", "unconnected"}
        raise OkmError(
            ErrorKind.INVALID_ARGUMENT,
            f"{value!r} is not a pin type.",
            field=where,
            reason="invalid_pin_type",
            hint="Use no_connect." if nothing else None,
            valid_types=list(PIN_TYPES),
        )
    return value


def check_style(value: str, where: str, warn: Warn) -> str:
    if value in STYLE_ALIASES:
        warn("style_alias", f"{where}: {value} is written as {STYLE_ALIASES[value]}.")
        return STYLE_ALIASES[value]
    if value not in PIN_STYLES:
        raise OkmError(
            ErrorKind.INVALID_ARGUMENT,
            f"{value!r} is not a pin style.",
            field=where,
            reason="invalid_pin_style",
            valid_styles=list(PIN_STYLES),
        )
    return value


def _drafts(pins: Sequence[PinInput], where: str, warn: Warn) -> list[_Draft]:
    drafts: list[_Draft] = []
    for i, pin in enumerate(pins):
        at = f"{where}[{i}]"
        check_type(pin.type, f"{at}.type")
        style = check_style(pin.style, f"{at}.style", warn)
        for j, other in enumerate(pin.alternates):
            check_type(other.type, f"{at}.alternates[{j}].type")
            check_style(other.style, f"{at}.alternates[{j}].style", warn)
        if (pin.x is None) != (pin.y is None):
            _invalid(
                "Give both x and y, or neither.", f"{at}.{'x' if pin.x is None else 'y'}", "missing"
            )
        drafts.append(_Draft(pin, pin.angle or LEFT, pin.x or 0, pin.y or 0, pin.length, style))
    return drafts


# Shapes


def _drawing(kind: str, *items: Node, width: float = STROKE, fill: str = "none") -> Node:
    return build(
        kind,
        *items,
        build("stroke", build("width", width), build("type", sym("default"))),
        build("fill", build("type", sym(fill))),
    )


def _points(points: Iterable[Point]) -> Node:
    return build("pts", *(build("xy", round(x, 4), round(y, 4)) for x, y in points))


def _graphic(item: Graphic, where: str) -> Node:
    width, fill = item.stroke_width, item.fill
    if isinstance(item, LineGraphic):
        return _drawing("polyline", _points([item.start.xy, item.end.xy]), width=width, fill=fill)
    if isinstance(item, PolyGraphic):
        return _drawing("polyline", _points(p.xy for p in item.points), width=width, fill=fill)
    if isinstance(item, CircleGraphic):
        center, radius = build("center", *item.center.xy), build("radius", item.radius)
        return _drawing("circle", center, radius, width=width, fill=fill)
    start, end = build("start", *item.start.xy), build("end", *item.end.xy)
    if isinstance(item, RectGraphic):
        return _drawing("rectangle", start, end, width=width, fill=fill)
    (ax, ay), (bx, by), (cx, cy) = item.start.xy, item.mid.xy, item.end.xy
    if abs((bx - ax) * (cy - ay) - (by - ay) * (cx - ax)) < 1e-9:
        _invalid("The three points of the arc are on one line.", where, "degenerate_arc")
    return _drawing("arc", start, build("mid", bx, by), end, width=width, fill=fill)


def _arc(center: Point, radius: float, start: float, end: float) -> list[Point]:
    """Points along an arc, at most 6 degrees apart."""
    steps = math.ceil(abs(end - start) / 6)
    angles = (math.radians(start + (end - start) * i / steps) for i in range(steps + 1))
    return [(center[0] + radius * math.cos(a), center[1] + radius * math.sin(a)) for a in angles]


@dataclass(frozen=True)
class _Glyph:
    inputs: int
    outline: Sequence[Point]
    marks: Sequence[Sequence[Point]] = ()
    inverted: bool = False
    #: Radius and centre x of the curved back of an OR gate.
    back: tuple[float, float] | None = None
    triangular: bool = False

    def front(self) -> float:
        return max(x for x, _ in self.outline)

    def edge(self, y: float) -> float:
        """Where the back of the body is at height ``y``."""
        if self.back is None:
            return min(x for x, _ in self.outline)
        radius, center = self.back
        return center + math.sqrt(radius**2 - y**2)


def _triangle(half: float, tip: float) -> list[Point]:
    return [(-tip, half), (tip, 0), (-tip, -half), (-tip, half)]


def _glyphs() -> dict[str, _Glyph]:
    h = 3.81
    hysteresis = [
        [(-2.794, -0.762), (-1.27, -0.762), (-1.27, 0.762)],
        [(-2.032, -0.762), (-2.032, 0.762), (-0.508, 0.762)],
    ]
    and_body = [(-h, h), *_arc((0, 0), h, 90, -90), (-h, -h), (-h, h)]
    # The back curves 1.27 mm in. Each side of the front is an arc that leaves the top or bottom
    # edge level and ends at the tip.
    back = ((h**2 + GRID**2) / (2 * GRID), -h + GRID - (h**2 + GRID**2) / (2 * GRID))
    turn = math.degrees(math.asin(h / back[0]))
    flat, tip = -0.635, h
    radius = ((tip - flat) ** 2 + h**2) / (2 * h)
    end = math.degrees(math.atan2(radius - h, tip - flat))
    upper = _arc((flat, h - radius), radius, 90, end)
    lower = [(x, -y) for x, y in reversed(upper)]
    curve = _arc((back[1], 0), back[0], -turn, turn)
    or_body = [*upper, *lower[1:], *curve, upper[0]]
    second = [(x - 1.016, y) for x, y in curve]
    glyphs = {
        "opamp": _Glyph(2, _triangle(5.08, 5.08), triangular=True),
        "buffer": _Glyph(1, _triangle(h, h), triangular=True),
        "schmitt": _Glyph(1, _triangle(h, h), hysteresis, triangular=True),
        "and": _Glyph(2, and_body),
        "or": _Glyph(2, or_body, back=back),
        "xor": _Glyph(2, or_body, [second], back=back),
    }
    inverting = {
        "inverter": "buffer",
        "schmitt_inverter": "schmitt",
        "nand": "and",
        "nor": "or",
        "xnor": "xor",
    }
    for name, plain in inverting.items():
        g = glyphs[plain]
        glyphs[name] = _Glyph(g.inputs, g.outline, g.marks, True, g.back, g.triangular)
    return glyphs


GLYPHS = _glyphs()


def _glyph_problem(glyph: _Glyph, pins: Sequence[_Draft]) -> str | None:
    """Why the shape cannot be used for these pins."""
    inputs = sum(p.source.type == "input" for p in pins)
    outputs = sum(p.source.type in OUTPUTS for p in pins)
    if other := [p for p in pins if p.source.type not in {"input", *OUTPUTS}]:
        return f"pin {other[0].source.number} is {other[0].source.type}"
    if inputs != glyph.inputs:
        return f"it needs {glyph.inputs} input pins, not {inputs}"
    if outputs != 1:
        return f"it needs one output pin, not {outputs}"
    return None


def _glyph_unit(name: str, pins: list[_Draft], where: str) -> Unit:
    glyph = GLYPHS[name]
    rows = [0.0] if glyph.inputs == 1 else [2.54, -2.54]
    for pin, y in zip([p for p in pins if p.source.type == "input"], rows, strict=True):
        pin.angle, pin.x, pin.y, pin.length = LEFT, -7.62, y, glyph.edge(y) + 7.62
    output = next(p for p in pins if p.source.type in OUTPUTS)
    output.angle, output.x, output.y, output.length = RIGHT, 7.62, 0, 7.62 - glyph.front()
    if glyph.inverted and "style" not in output.source.model_fields_set:
        output.style = "inverted"
    body = _drawing("polyline", _points(glyph.outline), fill="background")
    marks = [_drawing("polyline", _points(points)) for points in glyph.marks]
    return _finish(name, [body, *marks], pins, where, pin_text=0.762)


# Rectangles


def _side(pin: PinInput) -> int:
    if pin.angle is not None:
        return pin.angle
    if pin.type == "power_in":
        return BOTTOM if _GROUND.match(pin.name) else TOP
    return RIGHT if pin.type in OUTPUTS or pin.type == "power_out" else LEFT


def _snap_out(edge: float, direction: int, length: float) -> float:
    """Move an edge outwards until its pins connect on the grid."""
    steps = direction * (edge + direction * length) / GRID
    return direction * (math.ceil(steps - 1e-6) * GRID - length)


def _slots(pins: Sequence[_Draft]) -> tuple[int, dict[str, int]]:
    """Places along one side. Pins with the same number are stacked."""
    numbers = {n: i for i, n in enumerate(dict.fromkeys(p.source.number for p in pins))}
    return len(numbers), numbers


def _text_depth(pins: Iterable[_Draft], offset: float) -> float:
    """How far pin names reach into the body."""
    widths = [len(p.name) * CHAR_WIDTH for p in pins if p.name and not p.source.hidden]
    return max(widths, default=-offset) + offset


def _auto_place(pins: list[_Draft], offset: float | None) -> Box:
    """Give every pin a place on the side that suits its type; return the body."""
    for pin in pins:
        pin.angle = _side(pin.source)
    sides = {angle: [p for p in pins if p.angle == angle] for angle in _TOWARDS}
    rows = max(_slots(sides[LEFT])[0], _slots(sides[RIGHT])[0])
    columns = max(_slots(sides[TOP])[0], _slots(sides[BOTTOM])[0])
    upright = [*sides[TOP], *sides[BOTTOM]]
    if rows and upright:  # keep the rows clear of the names at the top and bottom
        margin = max(PITCH, _text_depth(upright, offset) + GRID if offset else 0)
    else:
        margin = PITCH if rows else 2 * PITCH
    half_height = max(rows - 1, 0) * GRID + margin
    half_width = max(max(columns - 1, 0) * GRID + PITCH, 2 * PITCH if rows else PITCH)
    edges: dict[int, float] = {}
    for angle, members in sides.items():
        count, slots = _slots(members)
        half = half_width if angle in {LEFT, RIGHT} else half_height
        edge = _snap_out(half, 1, members[0].length if members else 0)
        edges[angle] = edge
        for pin in members:
            along = (slots[pin.source.number] - (count - 1) / 2) * PITCH
            if angle in {LEFT, RIGHT}:
                pin.put_root(-edge if angle == LEFT else edge, -along)
            else:
                pin.put_root(along, edge if angle == TOP else -edge)
    return Box(-edges[LEFT], -edges[BOTTOM], edges[RIGHT], edges[TOP])


def _box_around_roots(pins: Sequence[_Draft]) -> Box:
    roots = [p.root for p in pins]
    xs, ys = [x for x, _ in roots] or [0], [y for _, y in roots] or [0]
    used = {p.angle for p in pins}
    low_x = min(xs) - (0 if LEFT in used else PITCH)
    high_x = max(xs) + (0 if RIGHT in used else PITCH)
    low_y = min(ys) - (0 if BOTTOM in used else PITCH)
    high_y = max(ys) + (0 if TOP in used else PITCH)
    return Box(low_x, low_y, high_x, high_y)


def _needed(pins: Sequence[_Draft], near: int, far: int, axis: int, offset: float | None) -> float:
    """The body size that keeps facing pin names apart."""
    if not offset:  # names are hidden, or outside the body
        return PITCH
    rows: dict[float, dict[int, float]] = {}
    for pin in pins:
        if pin.angle in {near, far} and pin.name and not pin.source.hidden:
            row = rows.setdefault(round((pin.x, pin.y)[axis], 4), {})
            row[pin.angle] = max(row.get(pin.angle, 0), len(pin.name) * CHAR_WIDTH)
    widths = (sum(r.values()) + (PITCH if len(r) == 2 else 0) + 2 * offset for r in rows.values())
    return max(PITCH, *widths) if rows else PITCH


def _stretch(
    low: float, high: float, needed: float, low_length: float, high_length: float
) -> tuple[float, float]:
    grow = (needed - (high - low)) / 2
    if grow <= 1e-6:
        return low, high
    return _snap_out(low - grow, -1, low_length), _snap_out(high + grow, 1, high_length)


def _rectangle_unit(pins: list[_Draft], where: str, offset: float | None) -> Unit:
    placed = [p.source.x is not None for p in pins]
    if any(placed) and not all(placed):
        i = placed.index(False)
        _invalid("Give every pin of a unit a position, or none.", f"{where}[{i}].x", "missing")
    box = _box_around_roots(pins) if any(placed) or not pins else _auto_place(pins, offset)
    lengths = {p.angle: p.length for p in reversed(pins)}
    left, right = _stretch(
        box.x_min,
        box.x_max,
        _needed(pins, LEFT, RIGHT, 1, offset),
        lengths.get(LEFT, 0),
        lengths.get(RIGHT, 0),
    )
    bottom, top = _stretch(
        box.y_min,
        box.y_max,
        _needed(pins, BOTTOM, TOP, 0, offset),
        lengths.get(BOTTOM, 0),
        lengths.get(TOP, 0),
    )
    for pin in pins:
        x, y = pin.root
        pin.put_root(
            {LEFT: left, RIGHT: right}.get(pin.angle, x),
            {BOTTOM: bottom, TOP: top}.get(pin.angle, y),
        )
    corners = [build("start", round(left, 4), round(top, 4))]
    corners.append(build("end", round(right, 4), round(bottom, 4)))
    return _finish("rectangle", [_drawing("rectangle", *corners, fill="background")], pins, where)


def _custom_unit(pins: list[_Draft], graphics: Sequence[Graphic], where: str, at: str) -> Unit:
    for i, pin in enumerate(pins):
        if pin.source.x is None:
            _invalid("With `graphics`, every pin needs x and y.", f"{where}[{i}].x", "missing")
    drawn = [_graphic(item, f"{at}[{i}]") for i, item in enumerate(graphics)]
    return _finish("custom", drawn, pins, where)


def _finish(
    glyph: str, graphics: list[Node], pins: list[_Draft], where: str, pin_text: float = 1.27
) -> Unit:
    placed = [p.placed() for p in pins]
    taken: dict[Point, str] = {}
    for i, entry in enumerate(placed):
        pin = entry.pin
        other = taken.setdefault((pin.x, pin.y), pin.number)
        if other != pin.number:
            _invalid(
                f"Pins {other} and {pin.number} are both at ({pin.x:g}, {pin.y:g}).",
                f"{where}[{i}]" if where != "power_pins" else where,
                "pins_collide",
            )
    return Unit(glyph, graphics, placed, bounds(graphics), pin_text, where)


# Units


@dataclass
class _Builder:
    name_offset: float | None
    warn: Warn
    #: Power pins taken out of units that are drawn as a gate.
    power: dict[str, _Draft] = field(default_factory=dict[str, _Draft])

    def unit(self, source: UnitInput, default_glyph: str, where: str) -> Unit:
        pins = _drafts(source.pins, f"{where}pins", self.warn)
        if source.graphics is not None:
            return _custom_unit(pins, source.graphics, f"{where}pins", f"{where}graphics")
        name = source.glyph or default_glyph
        if name not in GLYPH_NAMES:
            known = ", ".join(GLYPH_NAMES)
            self.warn("unknown_glyph", f"There is no glyph {name!r}; a rectangle is used. {known}")
        elif name != "rectangle":
            signals = [p for p in pins if p.source.type not in POWER]
            problem = _glyph_problem(GLYPHS[name], signals)
            if problem is None:
                power = [p for p in pins if p.source.type in POWER]
                self.power |= {p.source.number: p for p in power}
                if power:
                    moved = ", ".join(p.source.number for p in power)
                    self.warn(
                        "power_unit_split", f"Power pins {moved} were moved to a unit of their own."
                    )
                return _glyph_unit(name, signals, f"{where}pins")
            self.warn(
                "glyph_fallback", f"A rectangle is drawn instead of the {name} shape: {problem}."
            )
        return _rectangle_unit(pins, f"{where}pins", self.name_offset)

    def power_unit(self, pins: Sequence[PinInput]) -> Unit | None:
        own = _drafts(pins, "power_pins", self.warn)
        given = {p.source.number for p in own}
        split = [p for number, p in self.power.items() if number not in given]
        # A pin that came out of a gate loses its place there.
        drafts = [_Draft(_unplaced(p.source), style=p.style, length=p.length) for p in split] + own
        if not drafts:
            return None
        open_ended = [p for p in drafts if p.source.angle is None]
        _, slots = _slots([p for p in open_ended if p.source.y is None])
        for pin in open_ended:
            if pin.source.y is not None:
                pin.angle = BOTTOM if pin.source.y < 0 else TOP
            else:
                pin.angle = BOTTOM if slots[pin.source.number] % 2 else TOP
            pin.source = pin.source.model_copy(update={"angle": pin.angle})
        return _rectangle_unit(drafts, "power_pins", self.name_offset)


def _unplaced(pin: PinInput) -> PinInput:
    return pin.model_copy(update={"x": None, "y": None, "angle": None})


def build_units(
    *,
    pins: Sequence[PinInput] | None,
    units: Sequence[UnitInput] | None,
    power_pins: Sequence[PinInput],
    glyph: str,
    graphics: Sequence[Graphic] | None,
    name_offset: float | None,
    warn: Warn,
) -> tuple[list[Unit], int]:
    """The finished units, and how many pins the extra power unit at the end has.

    ``name_offset`` is None when pin names are not shown.
    """
    if (pins is None) == (units is None):
        _invalid("Give either `pins` or `units`.", "pins", "exactly_one_of")
    if units is not None and graphics is not None:
        _invalid("With `units`, put the graphics inside each unit.", "graphics", "not_with_units")
    if units is not None and not units:
        _invalid("`units` is empty.", "units", "empty")
    triangular = glyph in GLYPHS and GLYPHS[glyph].triangular and graphics is None
    if power_pins and units is None and not triangular:
        _invalid(
            "`power_pins` needs `units`, or an op-amp, buffer or inverter glyph.",
            "power_pins",
            "needs_units",
        )
    builder = _Builder(name_offset, warn)
    if units is not None:
        built = [builder.unit(unit, glyph, f"units[{i}].") for i, unit in enumerate(units)]
    else:
        whole = UnitInput(
            pins=list(pins or []), graphics=None if graphics is None else list(graphics)
        )
        built = [builder.unit(whole, glyph, "")]
    power = builder.power_unit(power_pins)
    if power is not None:
        built.append(power)
    if moved := [p.pin.number for unit in built for p in unit.pins if p.requested]:
        listed = ", ".join(moved[:10]) + (" ..." if len(moved) > 10 else "")
        warn("pins_displaced", f"Pins {listed} are not where they were asked for.")
    return built, len(power.pins) if power else 0
