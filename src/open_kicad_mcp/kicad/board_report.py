# SPDX-License-Identifier: Apache-2.0
"""Board reports that KiCad writes only from its GUI (A-INV-EXP-01, A-INV-EXP-03).

The footprint report (``.rpt``), the footprint association file (``.cmp``) and a HyperLynx board
(``.hyp``). Each writer reads the saved board and nothing else, and gives the same bytes for the
same board and options: no dates are written, the board's revision names the input instead.
"""

from __future__ import annotations

import itertools
import math
import re
from collections import Counter
from collections.abc import Iterator
from dataclasses import dataclass, field
from typing import Literal

from .board.footprint_model import reference_of, rotation_of, to_board, words_of
from .board.geometry import Point, arc_center
from .board.items import point_of
from .board.model import BoardDoc
from .board.stackup import read_stackup
from .sexpr import Node

Units = Literal["mm", "in"]


@dataclass
class Report:
    text: str
    footprint_count: int
    net_count: int | None = None
    #: Kind of object to how many were left out or approximated, and why.
    omitted: dict[tuple[str, str], int] = field(default_factory=dict[tuple[str, str], int])

    def omit(self, kind: str, reason: str, count: int = 1) -> None:
        self.omitted[kind, reason] = self.omitted.get((kind, reason), 0) + count


def _natural(text: str) -> list[object]:
    return [int(p) if p.isdigit() else p for p in re.split(r"(\d+)", text)]


def footprints_in_order(board: BoardDoc) -> list[Node]:
    return sorted(board.footprints(), key=lambda f: (_natural(reference_of(f)), f.get(0) or ""))


def _value(footprint: Node) -> str:
    for node in footprint.find_all("property"):
        if node.get(0) == "Value":
            return node.get(1) or ""
    for node in footprint.find_all("fp_text"):
        if node.get(0) == "value":
            return node.get(1) or ""
    return ""


def _side(footprint: Node) -> str:
    return "bottom" if (footprint.value_of("layer") or "F.Cu") == "B.Cu" else "top"


# .cmp -------------------------------------------------------------------------------------------


def _cmp_text(text: str) -> str:
    """A value on one line, without the ``;`` that ends a field."""
    return re.sub(r"[\r\n]+", " ", text).replace(";", ",")


def write_cmp(board: BoardDoc) -> Report:
    lines = [f"Cmp-Mod V01 Created by open-kicad-mcp  board revision = {board.revision}", ""]
    parts = footprints_in_order(board)
    for footprint in parts:
        lines += [
            "BeginCmp",
            f"TimeStamp = {_cmp_text(footprint.value_of('path') or '')};",
            f"Reference = {_cmp_text(reference_of(footprint))};",
            f"ValeurCmp = {_cmp_text(_value(footprint))};",
            f"IdModule  = {_cmp_text(footprint.get(0) or '')};",
            "EndCmp",
            "",
        ]
    lines.append("EndListe")
    return Report("\n".join(lines) + "\n", len(parts))


def read_cmp(text: str) -> list[dict[str, str]]:
    """The blocks of a ``.cmp`` file, for checks and for reading one back."""
    blocks: list[dict[str, str]] = []
    current: dict[str, str] | None = None
    for raw in text.splitlines():
        line = raw.strip()
        if line == "BeginCmp":
            current = {}
        elif line == "EndCmp" and current is not None:
            blocks.append(current)
            current = None
        elif current is not None and "=" in line:
            key, _, value = line.partition("=")
            current[key.strip()] = value.strip().removesuffix(";").strip()
    return blocks


# .rpt -------------------------------------------------------------------------------------------


def _number(mm: float, units: Units) -> str:
    return f"{mm / 25.4:.5f}" if units == "in" else f"{mm:.4f}"


def _pair(point: Point, units: Units) -> str:
    return f"{_number(point[0], units)} {_number(point[1], units)}"


def write_rpt(board: BoardDoc, units: Units) -> Report:
    box = board.outline_box()
    lines = [
        "## Footprint report - open-kicad-mcp",
        f"## Board revision {board.revision}",
        f"## Unit = {units}, Angle = deg.",
        "",
        "$BeginDESCRIPTION",
    ]
    if box is not None:
        lines += [
            f"upper_left_corner {_pair((box.x_min, box.y_min), units)}",
            f"lower_right_corner {_pair((box.x_max, box.y_max), units)}",
        ]
    lines += ["$EndDESCRIPTION", ""]
    parts = footprints_in_order(board)
    for footprint in parts:
        reference = reference_of(footprint)
        attributes = words_of(footprint.find("attr")) or ["none"]
        lines += [
            f"$MODULE {reference}",
            f"reference {reference}",
            f"value {_quoted(_value(footprint))}",
            f"footprint {_quoted(footprint.get(0) or '')}",
            f"attribut {' '.join(attributes)}",
            (
                f"position {_pair(point_of(footprint, 'at'), units)} "
                f"orientation {rotation_of(footprint) % 360:.2f}"
            ),
            f"layer {_side(footprint)}",
        ]
        for pad in footprint.find_all("pad"):
            lines += [f'$PAD "{pad.get(0) or ""}"', *_pad_lines(board, footprint, pad, units)]
            lines.append("$EndPAD")
        lines += [f"$EndMODULE {reference}", ""]
    lines.append("$EndDESCRIPTION")
    return Report("\n".join(lines) + "\n", len(parts))


def _quoted(text: str) -> str:
    return '"' + text.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n") + '"'


def _pad_lines(board: BoardDoc, footprint: Node, pad: Node, units: Units) -> list[str]:
    size = pad.find("size")
    width = size.get_float(0) or 0.0 if size is not None else 0.0
    height = size.get_float(1, width) or 0.0 if size is not None else 0.0
    lines = [
        f"type {pad.get(1) or ''}",
        f"shape {pad.get(2) or ''}",
        f"position {_pair(to_board(footprint, point_of(pad, 'at')), units)}",
        f"size {_pair((width, height), units)}",
        f"orientation {(rotation_of(pad)) % 360:.2f}",
    ]
    drill = pad.find("drill")
    if drill is not None:
        sizes = [float(w) for w in words_of(drill) if w != "oval"]
        if sizes:
            shape = "oval" if "oval" in words_of(drill) else "circle"
            first = sizes[0]
            lines.append(f"drill {shape} {_pair((first, sizes[-1]), units)}")
    lines.append(f"layers {' '.join(words_of(pad.find('layers')))}")
    lines.append(f"net {_quoted(board.net_of(pad) or '')}")
    return lines


# HyperLynx --------------------------------------------------------------------------------------

#: Shapes a HyperLynx padstack knows: round, rectangular and oblong.
_HYP_SHAPES = {"circle": 0, "oval": 2, "rect": 1, "roundrect": 1, "trapezoid": 1}


def _m(mm: float) -> str:
    """Metres, which ``UNITS=METRIC LENGTH`` means."""
    return f"{mm / 1000:.9g}"


def _y(mm: float) -> str:
    return _m(-mm)  # HyperLynx counts y upwards


def _hyp_name(text: str) -> str:
    if re.search(r"[\s{}()=\"]", text) or not text:
        return '"' + text.replace('"', "'") + '"'
    return text


@dataclass(frozen=True)
class HyperlynxOptions:
    include_zones: bool = True
    arc_segments: int = 16
    unrouted_nets: bool = False


def write_hyperlynx(board: BoardDoc, options: HyperlynxOptions) -> Report:
    report = Report("", len(board.footprints()))
    copper = board.layers.copper
    out = [
        "{VERSION=2.14}",
        "{DATA_MODE=DETAILED}",
        "{UNITS=METRIC LENGTH}",
        f"{{BOARD_FILE}} * board revision {board.revision}",
        "",
        "{BOARD",
        *_perimeter(board, report),
        "}",
        "",
        "{STACKUP",
        *_stackup(board, copper),
        "}",
        "",
        "{DEVICES",
    ]
    for footprint in footprints_in_order(board):
        name = _hyp_name(_value(footprint) or footprint.get(0) or "")
        layer = footprint.value_of("layer") or "F.Cu"
        out.append(f"  (? REF={_hyp_name(reference_of(footprint))} NAME={name} L={layer})")
    out += ["}", ""]
    stacks: dict[tuple[object, ...], str] = {}
    nets: dict[str, list[str]] = {}

    def padstack(key: tuple[object, ...], lines: list[str]) -> str:
        if key not in stacks:
            stacks[key] = f"PS{len(stacks) + 1}"
            out.extend([f"{{PADSTACK={stacks[key]}, {key[0]}", *lines, "}"])
        return stacks[key]

    for footprint in board.footprints():
        for pad in footprint.find_all("pad"):
            name = board.net_of(pad)
            if name is None:
                continue
            stack = padstack(*_pad_stack(pad, copper, report))
            at = to_board(footprint, point_of(pad, "at"))
            pin = f"{_hyp_name(reference_of(footprint))}.{_hyp_name(pad.get(0) or '')}"
            nets.setdefault(name, []).append(
                f"  (PIN X={_m(at[0])} Y={_y(at[1])} R={pin} P={stack})"
            )
    for item in board.root.nodes():
        name = board.net_of(item) if item.head in ("segment", "arc", "via", "zone") else None
        if name is None:
            continue
        if item.head == "via":
            stack = padstack(*_via_stack(item, copper))
            x, y = point_of(item, "at")
            nets.setdefault(name, []).append(f"  (VIA X={_m(x)} Y={_y(y)} P={stack})")
        elif item.head == "segment":
            (x1, y1), (x2, y2) = point_of(item, "start"), point_of(item, "end")
            width, layer = item.value_of("width") or "0", item.value_of("layer") or ""
            nets.setdefault(name, []).append(
                f"  (SEG X1={_m(x1)} Y1={_y(y1)} X2={_m(x2)} Y2={_y(y2)} "
                f"W={_m(float(width))} L={layer})"
            )
        elif item.head == "arc":
            nets.setdefault(name, []).append(_arc_record(item, report))
        elif options.include_zones:
            nets.setdefault(name, []).extend(_pours(item, len(nets.get(name, [])), report))
    routed = {name for name, rows in nets.items() if any("(PIN" not in r for r in rows)}
    kept = sorted(nets if options.unrouted_nets else routed, key=_natural)
    if dropped := len(nets) - len(kept):
        report.omit("net", "only pins, and unrouted_nets is off", dropped)
    for name in kept:
        out += [f"{{NET={_hyp_name(name)}", *nets[name], "}"]
    out += ["{END}", ""]
    for head, reason in (
        ("backdrill", "HyperLynx has no back-drilling"),
        ("tenting", "via protection is not written"),
        ("barcode", "barcodes are not written"),
    ):
        if count := sum(1 for node in board.root.walk() if node.head == head):
            report.omit(head, reason, count)
    report.text = "\n".join(out)
    report.net_count = len(kept)
    return report


def _perimeter(board: BoardDoc, report: Report) -> list[str]:
    rows: list[str] = []
    for piece in board.outline.geometry:
        layer = "Edge.Cuts"
        if piece.head in ("gr_line", "line"):
            (x1, y1), (x2, y2) = point_of(piece, "start"), point_of(piece, "end")
            rows.append(
                f"  (PERIMETER_SEGMENT X1={_m(x1)} Y1={_y(y1)} X2={_m(x2)} Y2={_y(y2)} "
                f"W=0 L={layer})"
            )
        elif piece.head in ("gr_arc", "arc"):
            rows.append("  " + _arc_record(piece, report, "PERIMETER_ARC").strip())
        elif piece.head in ("gr_rect", "rect"):
            (x1, y1), (x2, y2) = point_of(piece, "start"), point_of(piece, "end")
            corners = [(x1, y1), (x2, y1), (x2, y2), (x1, y2), (x1, y1)]
            for a, b in itertools.pairwise(corners):
                rows.append(
                    f"  (PERIMETER_SEGMENT X1={_m(a[0])} Y1={_y(a[1])} X2={_m(b[0])} "
                    f"Y2={_y(b[1])} W=0 L={layer})"
                )
        elif piece.head in ("gr_circle", "circle"):
            (cx, cy), (ex, ey) = point_of(piece, "center"), point_of(piece, "end")
            radius = math.dist((cx, cy), (ex, ey))
            rows.append(
                f"  (PERIMETER_ARC X1={_m(cx + radius)} Y1={_y(cy)} X2={_m(cx + radius)} "
                f"Y2={_y(cy)} XC={_m(cx)} YC={_y(cy)} R={_m(radius)} W=0 L={layer})"
            )
        else:
            report.omit(piece.head, "an outline shape that HyperLynx cannot draw")
    if not rows:
        report.omit("outline", "the board has no closed outline")
    return rows


def _arc_record(item: Node, report: Report, head: str = "ARC") -> str:
    start, mid, end = (point_of(item, h) for h in ("start", "mid", "end"))
    centre = arc_center(start, mid, end)
    stroke = item.find("stroke")
    width = item.value_of("width") or (stroke.value_of("width") if stroke is not None else None)
    layer = item.value_of("layer") or ""
    if centre is None:
        report.omit("arc", "a straight arc was written as a segment")
        return (
            f"  (SEG X1={_m(start[0])} Y1={_y(start[1])} X2={_m(end[0])} Y2={_y(end[1])} "
            f"W={_m(float(width or 0))} L={layer})"
        )
    # HyperLynx draws an arc counter-clockwise from the first point to the second. Y is
    # mirrored, so KiCad's clockwise-on-screen arc runs the other way: from end to start when the
    # middle point lies to the right.
    cross = (mid[0] - start[0]) * (end[1] - start[1]) - (mid[1] - start[1]) * (end[0] - start[0])
    first, second = (start, end) if cross > 0 else (end, start)
    radius = math.dist(centre, start)
    return (
        f"  ({head} X1={_m(first[0])} Y1={_y(first[1])} X2={_m(second[0])} "
        f"Y2={_y(second[1])} XC={_m(centre[0])} YC={_y(centre[1])} R={_m(radius)} "
        f"W={_m(float(width or 0))} L={layer})"
    )


def _stackup(board: BoardDoc, copper: list[str]) -> list[str]:
    stackup = read_stackup(board.root)
    rows: list[str] = []
    if stackup is not None:
        for row in stackup.rows:
            thickness = row.thickness or 0.0
            if row.type == "copper":
                rows.append(f"  (SIGNAL T={_m(thickness)} L={row.name})")
            elif row.type == "dielectric":
                er = next((p.epsilon_r for p in row.plies if p.epsilon_r), 4.5)
                rows.append(f"  (DIELECTRIC T={_m(thickness)} C={er:g} L={_hyp_name(row.name)})")
        if any("SIGNAL" in r for r in rows):
            return rows
    # Without a stackup: KiCad's default of 1.6 mm, split evenly between the copper layers.
    gap = 1.6 / max(len(copper) - 1, 1)
    for index, name in enumerate(copper):
        rows.append(f"  (SIGNAL T={_m(0.035)} L={name})")
        if index < len(copper) - 1:
            rows.append(f"  (DIELECTRIC T={_m(gap)} C=4.5 L=dielectric{index + 1})")
    return rows


def _pad_stack(
    pad: Node, copper: list[str], report: Report
) -> tuple[tuple[object, ...], list[str]]:
    size = pad.find("size")
    width = size.get_float(0) or 0.0 if size is not None else 0.0
    height = size.get_float(1, width) or 0.0 if size is not None else 0.0
    shape = pad.get(2) or "circle"
    if shape not in _HYP_SHAPES:
        report.omit("pad", f"{shape} pads are written as their bounding rectangle")
    code = _HYP_SHAPES.get(shape, 1)
    drill = pad.find("drill")
    sizes = [float(w) for w in words_of(drill) if w != "oval"] if drill is not None else []
    angle = (rotation_of(pad)) % 360
    layers = words_of(pad.find("layers"))
    on = copper if any(x == "*.Cu" for x in layers) else [x for x in copper if x in layers]
    if pad.get(1) == "np_thru_hole":
        on = []
    hole = _m(sizes[0]) if sizes else "0"
    rows = [f"  ({layer}, {code}, {_m(width)}, {_m(height)}, {angle:g})" for layer in on]
    key = (hole, code, round(width, 6), round(height, 6), angle, tuple(on))
    return key, rows


def _via_stack(via: Node, copper: list[str]) -> tuple[tuple[object, ...], list[str]]:
    size = float(via.value_of("size") or 0)
    drill = float(via.value_of("drill") or 0)
    layers = words_of(via.find("layers"))
    if len(layers) == 2 and layers[0] in copper and layers[1] in copper:
        first, last = copper.index(layers[0]), copper.index(layers[1])
        on = copper[min(first, last) : max(first, last) + 1]
    else:
        on = copper
    rows = [f"  ({layer}, 0, {_m(size)}, {_m(size)}, 0)" for layer in on]
    return (_m(drill), 0, size, size, 0, tuple(on)), rows


def _pours(zone: Node, start: int, report: Report) -> Iterator[str]:
    filled = list(zone.find_all("filled_polygon"))
    shapes = filled or list(zone.find_all("polygon"))
    if not filled:
        report.omit("zone", "not filled: its outline was written")
    layers = [zone.value_of("layer")] if zone.value_of("layer") else words_of(zone.find("layers"))
    for number, shape in enumerate(shapes, start + 1):
        layer = shape.value_of("layer") or (layers[0] if layers else "")
        pts = shape.find("pts")
        corners = pts.find_all("xy") if pts is not None else ()
        points = [(p.get_float(0) or 0.0, p.get_float(1) or 0.0) for p in corners]
        if pts is not None and any(p.head == "arc" for p in pts.nodes()):
            report.omit("zone", "arcs in a zone outline were left out")
        if len(points) < 3:
            continue
        x, y = points[0]
        yield f"  {{POLYGON L={layer} T=POUR W=0 ID={number} X={_m(x)} Y={_y(y)}"
        for px, py in points[1:]:
            yield f"    (LINE X={_m(px)} Y={_y(py)})"
        yield "  }"


# Reading a HyperLynx file back ------------------------------------------------------------------


def read_hyperlynx(text: str) -> Counter[str]:
    """Counts of each record, after checking that braces and parentheses balance.

    Raises ``ValueError`` for a file that a HyperLynx reader would refuse.
    """
    depth: list[str] = []
    counts: Counter[str] = Counter()
    quoted = False
    for index, char in enumerate(text):
        if char == '"':
            quoted = not quoted
        elif quoted:
            continue
        elif char in "{(":
            depth.append(char)
            word = re.match(r"[A-Z_?]+(?=[\s=})])", text[index + 1 : index + 40])
            if word:
                counts[word[0]] += 1
        elif char in "})" and (not depth or "{(".index(depth.pop()) != "})".index(char)):
            raise ValueError(f"unbalanced {char!r} at {index}")
    if depth or quoted:
        raise ValueError("the file ends inside a record")
    # In a PIN record R= names the pin (``R1.2``); everywhere else it is a radius.
    numeric = re.sub(r"\(PIN [^)]*\)", lambda m: re.sub(r"\bR=\S+", "", m[0]), text)
    layers = " ".join(re.findall(r"\((?:SIGNAL|DIELECTRIC|PLANE) [^)]*\)", text))
    numbers = re.findall(r"\b[XYWR]\d?C?=(\S+?)[\s)]", numeric)
    for number in numbers + re.findall(r"\b[TC]=(\S+?)[\s)]", layers):
        float(number)
    return counts
