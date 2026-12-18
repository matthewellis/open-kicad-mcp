# SPDX-License-Identifier: Apache-2.0
"""Land patterns from package dimensions: IPC-7351B equations (A-INV-LIB-01), BGA and
through-hole rules, QR codes (A-INV-LIB-02) and names (A-INV-LIB-04).

The fillet goals are data in ``data/standards/ipc7351b_land.json``; a family that the table does
not hold is refused rather than guessed.
"""

from __future__ import annotations

import math
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from typing import Any, Literal

from ..errors import ErrorKind, OkmError
from .board.geometry import Point

Density = Literal["most", "nominal", "least"]
LEVEL = {"most": 0, "nominal": 1, "least": 2}
SUFFIX = {"most": "M", "nominal": "N", "least": "L"}
#: Rows of a ball grid: A, B, ... without I, O, Q, S, X and Z, then AA, AB, ...
BGA_LETTERS = [c for c in "ABCDEFGHIJKLMNOPQRSTUVWXYZ" if c not in "IOQSXZ"]
OPPOSING_GAP_MM = 0.2
NEIGHBOUR_GAP_MM = 0.1
#: Through holes: allowance over the lead by density, and the smallest ring (IPC-2221B class 2).
HOLE_ALLOWANCE = {"most": 0.2, "nominal": 0.25, "least": 0.3}
MIN_RING_MM = 0.25


def invalid(message: str, field: str, reason: str = "invalid_value", **more: Any) -> OkmError:
    return OkmError(ErrorKind.INVALID_ARGUMENT, message, field=field, reason=reason, **more)


@dataclass(frozen=True)
class Goals:
    toe: float
    heel: float
    side: float


@dataclass(frozen=True)
class Range:
    min: float
    max: float


@dataclass(frozen=True)
class Land:
    """The computed values of one pair of opposing rows."""

    z_max: float
    g_min: float
    x_max: float
    goals: Goals

    @property
    def length(self) -> float:
        return round((self.z_max - self.g_min) / 2, 6)

    @property
    def centre(self) -> float:
        return round((self.z_max + self.g_min) / 4, 6)


@dataclass
class Pad:
    number: str
    x: float
    y: float
    width: float
    height: float
    kind: Literal["smd", "thru_hole", "np_thru_hole"] = "smd"
    shape: str = "roundrect"
    drill: float | None = None
    layers: list[str] | None = None


@dataclass
class Pattern:
    pads: list[Pad] = field(default_factory=list[Pad])
    land: Land | None = None
    warnings: list[tuple[str, str]] = field(default_factory=list[tuple[str, str]])


def goals_for(table: dict[str, Any] | None, family: str, density: Density) -> Goals:
    families = (table or {}).get("families", {})
    entry = families.get(family) if isinstance(families, dict) else None
    if not isinstance(entry, dict):
        known = sorted(families) if isinstance(families, dict) else []
        raise invalid(
            f"The land pattern table has no fillet goals for {family.replace('_', ' ')} "
            "parts, so no footprint is computed for them.",
            "kind",
            "fillet_table_missing",
            family=family,
            families_available=known,
            hint="Put a checked ipc7351b_land.json with this family into <data_dir>/standards/.",
        )
    level = LEVEL[density]
    try:
        return Goals(*(float(entry[name][level]) for name in ("toe", "heel", "side")))
    except (KeyError, IndexError, TypeError, ValueError) as exc:
        raise invalid(
            f"The fillet goals of {family} are incomplete in the land pattern table.",
            "kind",
            "fillet_table_missing",
            family=family,
        ) from exc


def _up(value: float, grid: float) -> float:
    return round(math.ceil(value / grid - 1e-9) * grid, 6)


def _down(value: float, grid: float) -> float:
    return round(math.floor(value / grid + 1e-9) * grid, 6)


def land(
    span: Range,
    terminal: Range,
    width: Range,
    goals: Goals,
    *,
    pitch: float | None,
    fabrication: float,
    placement: float,
    warn: Callable[[str, str], None],
) -> Land:
    """Z_max, G_min and X_max for one pair of rows (A-INV-LIB-01)."""
    s_min = span.min - 2 * terminal.max
    s_max = span.max - 2 * terminal.min
    c_l, c_s, c_w = span.max - span.min, s_max - s_min, width.max - width.min
    tol = fabrication**2 + placement**2
    z = span.min + 2 * goals.toe + math.sqrt(c_l**2 + tol)
    g = s_max - 2 * goals.heel - math.sqrt(c_s**2 + tol)
    x = width.min + 2 * goals.side + math.sqrt(c_w**2 + tol)
    grid = 0.01 if pitch is not None and pitch < 0.5 else 0.05
    z, g, x = _up(z, grid), _down(g, grid), _up(x, grid)
    if g < OPPOSING_GAP_MM:
        warn(
            "pad_gap_below_min",
            f"The gap between opposing pads, {g:g} mm, was widened to {OPPOSING_GAP_MM} mm.",
        )
        g = OPPOSING_GAP_MM
    if pitch is not None and pitch - x < NEIGHBOUR_GAP_MM:
        narrower = _down(pitch - NEIGHBOUR_GAP_MM, 0.01)
        warn(
            "pad_gap_below_min",
            f"The pad width, {x:g} mm, was narrowed to {narrower:g} mm to leave "
            f"{NEIGHBOUR_GAP_MM} mm between neighbours.",
        )
        x = narrower
    if z <= g:
        raise invalid("The terminals leave no room for a pad.", "package", "inconsistent")
    return Land(z, g, x, goals)


def row(count: int, pitch: float) -> list[float]:
    """Positions of ``count`` items at ``pitch``, centred on 0."""
    return [round((i - (count - 1) / 2) * pitch, 6) for i in range(count)]


def two_rows(count: int, pitch: float, found: Land, shape: str) -> list[Pad]:
    """Pins down the left side, then up the right side; pin 1 top left."""
    if count % 2:
        raise invalid("A part with two rows of pins has an even number of pins.", "package.pins")
    ys = row(count // 2, pitch)
    left = [
        Pad(str(i + 1), -found.centre, y, found.length, found.x_max, shape=shape)
        for i, y in enumerate(ys)
    ]
    right = [
        Pad(str(count // 2 + i + 1), found.centre, y, found.length, found.x_max, shape=shape)
        for i, y in enumerate(reversed(ys))
    ]
    return left + right


def four_rows(
    per_side: tuple[int, int], pitch: float, lands: tuple[Land, Land], shape: str
) -> list[Pad]:
    """Counter-clockwise from the top of the left side (A-INV-LIB-01)."""
    vertical, horizontal = per_side
    across_x, across_y = lands
    pads: list[Pad] = []

    def add(x: float, y: float, w: float, h: float) -> None:
        pads.append(Pad(str(len(pads) + 1), x, y, w, h, shape=shape))

    for y in row(vertical, pitch):
        add(-across_x.centre, y, across_x.length, across_x.x_max)
    for x in row(horizontal, pitch):
        add(x, across_y.centre, across_y.x_max, across_y.length)
    for y in reversed(row(vertical, pitch)):
        add(across_x.centre, y, across_x.length, across_x.x_max)
    for x in reversed(row(horizontal, pitch)):
        add(x, -across_y.centre, across_y.x_max, across_y.length)
    return pads


def exposed_pad(
    number: str,
    size: tuple[float, float],
    ratio: float,
    grid: tuple[int, int],
    vias: tuple[int, int, float] | None,
) -> list[Pad]:
    """The pad, its paste windows (area = pad area × ratio, equal gaps) and thermal vias."""
    length, width = size
    pads = [Pad(number, 0, 0, length, width, shape="rect", layers=["F.Cu", "F.Mask"])]
    rows, cols = grid
    scale = math.sqrt(ratio)
    w, h = length * scale / cols, width * scale / rows
    gap_x, gap_y = (length - cols * w) / cols, (width - rows * h) / rows
    for r in range(rows):
        for c in range(cols):
            x = -length / 2 + gap_x / 2 + w / 2 + c * (w + gap_x)
            y = -width / 2 + gap_y / 2 + h / 2 + r * (h + gap_y)
            pads.append(
                Pad(
                    "",
                    round(x, 6),
                    round(y, 6),
                    round(w, 6),
                    round(h, 6),
                    shape="rect",
                    layers=["F.Paste"],
                )
            )
    if vias is not None:
        v_rows, v_cols, drill = vias
        size_ = round(drill + 0.3, 6)
        pads.extend(
            Pad(number, x, y, size_, size_, "thru_hole", "circle", drill, ["*.Cu"])
            for y in row(v_rows, width / v_rows)
            for x in row(v_cols, length / v_cols)
        )
    return pads


def bga_name(row_index: int, column: int) -> str:
    text, index = "", row_index + 1
    while index:
        index, digit = divmod(index - 1, len(BGA_LETTERS))
        text = BGA_LETTERS[digit] + text
    return f"{text}{column + 1}"


def bga_land(table: dict[str, Any] | None, ball: float) -> float:
    rows = (table or {}).get("bga_lands", [])
    for entry in rows if isinstance(rows, list) else []:
        if isinstance(entry, dict) and abs(float(entry.get("ball", -1)) - ball) < 1e-6:
            return float(entry["land"])
    raise invalid(
        f"The land pattern table has no land size for {ball:g} mm balls.",
        "package.ball_diameter",
        "fillet_table_missing",
        family="bga",
        hint="Put a checked ipc7351b_land.json with bga_lands into <data_dir>/standards/.",
    )


def through_hole(
    lead: float, density: Density, drill: float | None, diameter: float | None
) -> tuple[float, float]:
    """Finished hole and pad diameter for a round lead (A-INV-LIB-01)."""
    hole = drill if drill is not None else _up(lead + HOLE_ALLOWANCE[density], 0.05)
    pad = diameter if diameter is not None else _up(hole + 2 * MIN_RING_MM, 0.05)
    if pad <= hole:
        raise invalid("The pad must be larger than its hole.", "package.pad_diameter")
    return hole, pad


def hundredths(value: float) -> str:
    """A dimension in hundredths of a millimetre, as IPC-7351B names use."""
    return f"{round(value * 100):d}"


def qr_rectangles(matrix: Sequence[Sequence[int]], module: float) -> list[list[Point]]:
    """Each run of dark modules in a row as one rectangle, centred on the origin."""
    size = len(matrix)
    half = size * module / 2
    shapes: list[list[Point]] = []
    for r, line in enumerate(matrix):
        c = 0
        while c < size:
            if not line[c]:
                c += 1
                continue
            start = c
            while c < size and line[c]:
                c += 1
            x1, x2 = start * module - half, c * module - half
            y1, y2 = r * module - half, (r + 1) * module - half
            shapes.append(
                [
                    (round(x1, 6), round(y1, 6)),
                    (round(x2, 6), round(y1, 6)),
                    (round(x2, 6), round(y2, 6)),
                    (round(x1, 6), round(y2, 6)),
                ]
            )
    return shapes


#: Version 40 capacities (ISO/IEC 18004 table 7), by mode and error correction level.
QR_CAPACITY = {
    "numeric": {"L": 7089, "M": 5596, "Q": 3993, "H": 3057},
    "alphanumeric": {"L": 4296, "M": 3391, "Q": 2420, "H": 1852},
    "byte": {"L": 2953, "M": 2331, "Q": 1663, "H": 1273},
}
_ALPHANUMERIC = set("0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZ $%*+-./:")


def qr_mode(text: str) -> tuple[str, int]:
    """The most compact mode for the whole text and the length it counts."""
    if text.isdigit() and text.isascii():
        return "numeric", len(text)
    if set(text) <= _ALPHANUMERIC:
        return "alphanumeric", len(text)
    return "byte", len(text.encode("utf-8"))
