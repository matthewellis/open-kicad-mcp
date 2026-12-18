# SPDX-License-Identifier: Apache-2.0
"""Symbol and footprint checker rules (A-INV-LIB-03).

The rules follow the categories of KiCad's symbol and footprint checkers; the thresholds are
open-kicad-mcp's own. Symbols are read with +Y up, footprints in their own frame with +Y down.
"""

from __future__ import annotations

import math
import re
from collections import defaultdict
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from itertools import combinations
from typing import Any, Literal, cast

import pyclipper as _pyclipper

from ..errors import OkmError
from .board.contact import PlacedPad, Shape, gap, pads_of
from .board.footprint_geometry import outline_of, pad_box
from .board.outline import classify_outline
from .libraries import Pin, Symbol, natural_key
from .sexpr import Node, sym
from .symbol_pins import expand

pyclipper = cast(Any, _pyclipper)  # it has no type information
Severity = Literal["error", "warning", "info"]
#: Tolerance for grid checks: 1 nm.
GRID_TOLERANCE_MM = 1e-6
PAD_GRID_MM = 0.01
OVERLAP_MM = 0.0005
COPPER = ("F.Cu", *(f"In{i}.Cu" for i in range(1, 31)), "B.Cu")
_SCALE = 1e6

SYMBOL_RULES: dict[str, Severity] = {
    "pin_off_grid": "warning",
    "duplicate_pin_number": "error",
    "overlapping_pins": "warning",
    "pin_missing_number": "error",
    "pin_missing_name": "warning",
    "invalid_reference_prefix": "error",
    "power_symbol_pin_count": "error",
    "power_symbol_pin_visible": "warning",
    "hidden_power_input": "warning",
    "unit_without_pins": "warning",
    "graphic_outside_units": "warning",
    "stacked_pin_overlap": "error",
    "field_missing": "warning",
}
FOOTPRINT_RULES: dict[str, Severity] = {
    "courtyard_missing": "error",
    "courtyard_not_closed": "error",
    "pads_overlap": "error",
    "hole_larger_than_pad": "error",
    "npth_with_copper": "warning",
    "smd_pad_on_inner_layer": "warning",
    "mask_paste_mismatch": "warning",
    "duplicate_pad_number": "warning",
    "net_tie_pad_missing": "error",
    "missing_fab_reference": "warning",
    "missing_silk_reference": "warning",
    "pad_off_grid": "info",
    "graphic_on_copper_without_pad": "warning",
}


@dataclass
class Finding:
    item: str
    rule: str
    message: str
    severity: Severity
    location: tuple[float, float] | None = None
    members: list[str] = field(default_factory=list[str])


class _Report:
    def __init__(self, item: str, rules: dict[str, Severity], wanted: set[str]) -> None:
        self.item = item
        self.rules = rules
        self.wanted = wanted
        self.found: list[Finding] = []

    def __call__(
        self,
        rule: str,
        message: str,
        location: tuple[float, float] | None = None,
        members: Iterable[str] = (),
        severity: Severity | None = None,
    ) -> None:
        if rule in self.wanted:
            where = None if location is None else (round(location[0], 6), round(location[1], 6))
            level = severity or self.rules[rule]
            self.found.append(Finding(self.item, rule, message, level, where, list(members)))


# Symbols


def _off_grid(value: float, grid: float) -> bool:
    steps = value / grid
    return abs(steps - round(steps)) * grid > GRID_TOLERANCE_MM


def _numbers(pin: Pin) -> list[str]:
    try:
        return expand(pin.number)
    except OkmError:  # a malformed stacked number counts as written
        return [pin.number]


def _placements(pins: Sequence[Pin], units: int, styles: int) -> dict[tuple[int, int], list[Pin]]:
    """The pins of each unit and body style; pins of unit or style 0 belong to all."""
    found: dict[tuple[int, int], list[Pin]] = defaultdict(list)
    for pin in pins:
        for unit in [pin.unit] if pin.unit else range(1, units + 1):
            for style in [pin.body_style] if pin.body_style else range(1, styles + 1):
                found[unit, style].append(pin)
    return found


def _jumpers(base: Node) -> list[set[str]]:
    groups = base.find("jumper_pin_groups")
    if groups is None:
        return []
    return [{a.value for a in group.atoms()} for group in groups.nodes()]


def _flag(node: Node, head: str) -> bool:
    found = node.find(head)
    return found is not None and (found.get(0) in (None, "yes"))


def check_symbol(symbol: Symbol, grid: float, wanted: set[str], item: str) -> list[Finding]:
    report = _Report(item, SYMBOL_RULES, wanted)
    base = symbol.base
    pins = symbol.pins()
    units = max([1, *(p.unit for p in pins)])
    styles = symbol.body_styles
    properties = {p.name: p.value for p in symbol.properties}
    jumpers = _jumpers(base)
    all_jumpers = _flag(base, "duplicate_pin_numbers_are_jumpers")

    for name in ("Reference", "Value"):
        if not properties.get(name, "").strip():
            report("field_missing", f"The {name} field is missing or empty.")
    prefix = properties.get("Reference", "")
    if prefix and (prefix[-1].isdigit() or re.search(r"[?:\s]", prefix)):
        report("invalid_reference_prefix", f"The reference prefix {prefix!r} is not valid.")
    elif "Reference" in properties and not prefix:
        report("invalid_reference_prefix", "The reference prefix is empty.")

    for pin in pins:
        where = (pin.x, pin.y)
        label = pin.number or pin.name or "?"
        if _off_grid(pin.x, grid) or _off_grid(pin.y, grid):
            report("pin_off_grid", f"Pin {label} is not on the {grid} mm grid.", where, [label])
        if not pin.number.strip():
            report("pin_missing_number", f"Pin {pin.name or '?'} has no number.", where)
        if pin.type != "passive" and pin.name.strip() in ("", "~"):
            report("pin_missing_name", f"Pin {label} has no name.", where, [label])
        if pin.type == "power_in" and pin.hidden and not symbol.is_power:
            report(
                "hidden_power_input",
                f"Pin {label} is a hidden power input, which connects to the net {pin.name} "
                "by name.",
                where,
                [label],
            )

    if symbol.is_power:
        drawn = {(p.number, p.unit, p.body_style) for p in pins}
        if len(drawn) != 1 or any(p.type != "power_in" for p in pins):
            report(
                "power_symbol_pin_count",
                f"A power symbol needs exactly one power input pin; it has {len(drawn)} pins.",
                members=sorted({p.number for p in pins}, key=natural_key),
            )
        elif any(not p.hidden for p in pins):
            report("power_symbol_pin_visible", "The pin of a power symbol should be hidden.")

    placed = _placements(pins, units, styles)
    for unit in range(1, units + 1):
        if not any(placed.get((unit, style)) for style in range(1, styles + 1)):
            report("unit_without_pins", f"Unit {unit} has no pins.")
    for unit, _, holder in symbol.units():
        if unit > units and holder is not base and any(n.head != "pin" for n in holder.nodes()):
            report(
                "graphic_outside_units",
                f"Unit {unit} has graphics but the symbol has no pins there.",
            )

    reported: set[frozenset[str]] = set()
    for (unit, style), members in sorted(placed.items()):
        _pairs(report, members, unit, style, jumpers, all_jumpers, reported)
    return report.found


def _pairs(
    report: _Report,
    members: list[Pin],
    unit: int,
    style: int,
    jumpers: list[set[str]],
    all_jumpers: bool,
    reported: set[frozenset[str]],
) -> None:
    where = f"unit {unit}, body style {style}"
    for a, b in _candidates(members):
        shared = set(_numbers(a)) & set(_numbers(b))
        if shared and a.number.strip():
            pair = frozenset({f"{a.number}@{a.x},{a.y}", f"{b.number}@{b.x},{b.y}", "dup"})
            if pair in reported:
                continue
            reported.add(pair)
            numbers = sorted(shared, key=natural_key)
            stacked = a.number.startswith("[") or b.number.startswith("[")
            if all_jumpers or any(shared <= group for group in jumpers):
                continue
            if stacked:
                report(
                    "stacked_pin_overlap",
                    f"The stacked pins {a.number} and {b.number} share {', '.join(numbers)} "
                    f"({where}).",
                    (b.x, b.y),
                    numbers,
                )
                continue
            stack = a.type == b.type == "power_in" and a.hidden and b.hidden and a.name == b.name
            report(
                "duplicate_pin_number",
                f"Two pins are numbered {numbers[0]} ({where})."
                + (" Both are hidden power inputs of one name." if stack else ""),
                (b.x, b.y),
                numbers,
                "warning" if stack else None,
            )
        elif (a.x, a.y) == (b.x, b.y) and a.number != b.number:
            if a.hidden or b.hidden:
                continue  # hidden pins stacked under a visible one on purpose
            pair = frozenset({f"{a.number}@{a.x},{a.y}", f"{b.number}@{b.x},{b.y}", "at"})
            if pair in reported:
                continue
            reported.add(pair)
            numbers = sorted([a.number, b.number], key=natural_key)
            report(
                "overlapping_pins",
                f"Pins {numbers[0]} and {numbers[1]} meet at one point ({where}).",
                (a.x, a.y),
                numbers,
            )


def _candidates(members: list[Pin]) -> Iterable[tuple[Pin, Pin]]:
    """Pairs of pins that share a number or a point; others cannot clash."""
    groups: dict[object, list[int]] = defaultdict(list)
    for index, pin in enumerate(members):
        for number in _numbers(pin):
            groups["n", number].append(index)
        groups["at", pin.x, pin.y].append(index)
    pairs = {pair for group in groups.values() for pair in combinations(group, 2)}
    return ((members[i], members[j]) for i, j in sorted(pairs))


# Footprints


def _layers(node: Node) -> list[str]:
    row = node.find("layers")
    if row is not None:
        return [a.value for a in row.atoms()]
    one = node.value_of("layer")
    return [one] if one else []


def _on(layers: list[str], wanted: str) -> bool:
    """Whether a layer list includes ``wanted``, counting *.X and F&B.X wildcards."""
    side, _, kind = wanted.partition(".")
    return any(
        name == wanted or name == f"*.{kind}" or (name == f"F&B.{kind}" and side in ("F", "B"))
        for name in layers
    )


def _groups(root: Node, head: str) -> list[set[str]]:
    node = root.find(head)
    if node is None:
        return []
    if head == "net_tie_pad_groups":
        return [{n.strip() for n in a.value.split(",") if n.strip()} for a in node.atoms()]
    return [{a.value for a in group.atoms()} for group in node.nodes()]


def _attributes(root: Node) -> set[str]:
    node = root.find("attr")
    return {a.value for a in node.atoms()} if node is not None else set()


def _hole(pad: Node) -> tuple[float, float] | None:
    drill = pad.find("drill")
    if drill is None:
        return None
    numbers = [a.value for a in drill.atoms() if a.value != "oval"]
    try:
        sizes = [float(n) for n in numbers[:2]]
    except ValueError:
        return None
    if not sizes or sizes[0] <= 0:
        return None
    return sizes[0], sizes[1] if len(sizes) > 1 else sizes[0]


def _hole_ring(pad: PlacedPad, size: tuple[float, float]) -> list[tuple[int, int]]:
    """The hole as a polygon in clipper units, around the pad's own position."""
    w, h = size
    radius = min(w, h) / 2
    length = (max(w, h) - min(w, h)) / 2
    points: list[tuple[float, float]] = []
    for half in (0, 1):
        for step in range(19):
            a = math.pi * (half + step / 18) + (math.pi / 2 if w >= h else 0)
            cx = (length if w >= h else 0) * (-1 if half == 0 else 1)
            cy = (length if h > w else 0) * (-1 if half == 0 else 1)
            points.append((cx + radius * math.cos(a), cy + radius * math.sin(a)))
    turn = math.radians(-pad.rotation)
    x0, y0 = pad.position
    placed = [
        (
            x0 + x * math.cos(turn) - y * math.sin(turn),
            y0 + x * math.sin(turn) + y * math.cos(turn),
        )
        for x, y in points
    ]
    return [(round(x * _SCALE), round(y * _SCALE)) for x, y in placed]


def _outside(hole: list[tuple[int, int]], copper: Shape) -> float:
    """The area of the hole that the copper does not cover, in mm²."""
    ring = outline_of(copper)
    if len(ring) < 3:
        return math.inf
    clip = pyclipper.Pyclipper()
    clip.AddPath(hole, pyclipper.PT_SUBJECT, True)
    clip.AddPath([(round(x * _SCALE), round(y * _SCALE)) for x, y in ring], pyclipper.PT_CLIP, True)
    rest = clip.Execute(pyclipper.CT_DIFFERENCE, pyclipper.PFT_NONZERO, pyclipper.PFT_NONZERO)
    return sum(abs(pyclipper.Area(r)) for r in rest) / _SCALE**2


def _courtyard(report: _Report, root: Node) -> None:
    shapes = [
        n
        for n in root.nodes()
        if n.head.startswith("fp_") and n.value_of("layer") in ("F.CrtYd", "B.CrtYd")
    ]
    if not shapes:
        if "allow_missing_courtyard" not in _attributes(root):
            report("courtyard_missing", "The footprint has no courtyard.")
        return
    for layer in ("F.CrtYd", "B.CrtYd"):
        mine = [n.copy() for n in shapes if n.value_of("layer") == layer]
        for node in mine:
            node.replace(node.children[0], sym("gr_" + node.head[3:]))
        outline = classify_outline(mine)
        if outline.open_pieces:
            ends = outline.open_pieces[0].find("start")
            at = (ends.get_float(0) or 0, ends.get_float(1) or 0) if ends is not None else None
            report("courtyard_not_closed", f"The courtyard on {layer} is not closed.", at)


def _without_thermal_vias(same: list[PlacedPad]) -> list[PlacedPad]:
    """Drop holes inside a larger pad of the same number: thermal vias of an exposed pad."""
    boxes = [(pad, pad_box(pad)) for pad in same]
    kept: list[PlacedPad] = []
    for pad, box in boxes:
        hole = (pad.node.get(1) or "") == "thru_hole"
        x, y = pad.position
        inside = (
            hole
            and box is not None
            and any(
                other is not pad
                and outer is not None
                and (outer.x_max - outer.x_min) * (outer.y_max - outer.y_min)
                > (box.x_max - box.x_min) * (box.y_max - box.y_min)
                and outer.x_min <= x <= outer.x_max
                and outer.y_min <= y <= outer.y_max
                for other, outer in boxes
            )
        )
        if not inside:
            kept.append(pad)
    return kept


def check_footprint(root: Node, wanted: set[str], item: str) -> list[Finding]:
    report = _Report(item, FOOTPRINT_RULES, wanted)
    _courtyard(report, root)
    pads = sorted(pads_of(root, COPPER), key=lambda p: natural_key(p.number))
    ties = _groups(root, "net_tie_pad_groups")
    jumpers = _groups(root, "jumper_pad_groups")
    all_jumpers = _flag(root, "duplicate_pad_numbers_are_jumpers")
    numbers = {p.number for p in pads}

    for group in ties:
        for number in sorted(group - numbers, key=natural_key):
            report(
                "net_tie_pad_missing",
                f"The net tie group names pad {number}, which is missing.",
                members=[number],
            )

    for pad in pads:
        node, kind = pad.node, pad.node.get(1) or ""
        layers = _layers(node)
        label = pad.number or "(unnumbered)"
        where = pad.position
        local = node.find("at")
        x = local.get_float(0) or 0 if local is not None else 0
        y = local.get_float(1) or 0 if local is not None else 0
        if _off_grid(x, PAD_GRID_MM) or _off_grid(y, PAD_GRID_MM):
            report(
                "pad_off_grid", f"Pad {label} is not on the {PAD_GRID_MM} mm grid.", where, [label]
            )
        if kind == "smd" and any(re.fullmatch(r"In\d+\.Cu", n) for n in layers):
            report(
                "smd_pad_on_inner_layer",
                f"The SMD pad {label} is on an inner layer.",
                where,
                [label],
            )
        if kind == "smd":
            for side in ("F", "B"):
                if _on(layers, f"{side}.Cu") and not _on(layers, f"{side}.Mask"):
                    report(
                        "mask_paste_mismatch",
                        f"The SMD pad {label} has no mask opening on {side}.Mask.",
                        where,
                        [label],
                    )
        if kind == "thru_hole" and (_on(layers, "F.Paste") or _on(layers, "B.Paste")):
            report(
                "mask_paste_mismatch",
                f"The through-hole pad {label} has solder paste.",
                where,
                [label],
            )
        hole = _hole(node)
        if kind == "np_thru_hole" and hole is not None:
            size = node.find("size")
            w = (size.get_float(0) or 0) if size is not None else 0
            h = (size.get_float(1) or w) if size is not None else 0
            if (w > hole[0] + OVERLAP_MM or h > hole[1] + OVERLAP_MM) and any(
                re.fullmatch(r"(\*|F|B|F&B|In\d+)\.Cu", n) for n in layers
            ):
                report(
                    "npth_with_copper",
                    f"The unplated hole {label} has copper around it.",
                    where,
                    [label],
                )
        if kind == "thru_hole" and hole is not None:
            ring = _hole_ring(pad, hole)
            for layer in sorted(pad.layers, key=COPPER.index):
                if _outside(ring, pad.shape(layer)) > 1e-4:
                    report(
                        "hole_larger_than_pad",
                        f"The hole of pad {label} reaches outside its copper on {layer}.",
                        where,
                        [label],
                    )
                    break

    _pad_pairs(report, pads, ties, jumpers, all_jumpers)
    _references(report, root)
    if not _attributes(root) & {"net_tie"} and not ties:
        for node in root.nodes():
            layer = node.value_of("layer") or ""
            if node.head in _GRAPHICS and re.fullmatch(r"(F|B|In\d+)\.Cu", layer):
                report(
                    "graphic_on_copper_without_pad",
                    f"A {node.head[3:]} is drawn on {layer} outside any pad.",
                )
    return report.found


_GRAPHICS = ("fp_line", "fp_arc", "fp_circle", "fp_rect", "fp_poly", "fp_curve")


def _signature(pad: PlacedPad) -> tuple[Any, ...]:
    node = pad.node
    size = node.find("size")
    return (
        node.get(1),
        node.get(2),
        tuple(a.value for a in size.atoms()) if size is not None else (),
        tuple(_layers(node)),
        _hole(node),
    )


def _pad_pairs(
    report: _Report,
    pads: list[PlacedPad],
    ties: list[set[str]],
    jumpers: list[set[str]],
    all_jumpers: bool,
) -> None:
    def grouped(a: str, b: str) -> bool:
        return any({a, b} <= group for group in (*ties, *jumpers))

    by_number: dict[str, list[PlacedPad]] = defaultdict(list)
    for pad in pads:
        if pad.number and pad.node.get(1) != "np_thru_hole":
            by_number[pad.number].append(pad)
    for number, numbered in by_number.items():
        exempt = all_jumpers or any(number in g for g in jumpers)
        same = _without_thermal_vias(numbered)
        if len(same) > 1 and not exempt and len({_signature(p) for p in same}) > 1:
            report(
                "duplicate_pad_number",
                f"{len(same)} pads are numbered {number} but differ.",
                same[1].position,
                [number],
            )
    # Sweep along X, so that only pads whose boxes meet are compared.
    boxed = sorted(
        ((box, pad) for pad in pads if (box := pad_box(pad)) is not None),
        key=lambda item: item[0].x_min,
    )
    near: list[tuple[PlacedPad, PlacedPad]] = []
    for i, (box, a) in enumerate(boxed):
        for other, b in boxed[i + 1 :]:
            if other.x_min > box.x_max:
                break
            if other.y_min <= box.y_max and box.y_min <= other.y_max:
                near.append((a, b) if natural_key(a.number) <= natural_key(b.number) else (b, a))
    for a, b in near:
        # Pads without a number carry no net, so their copper may join any pad.
        if not a.number or not b.number or a.number == b.number or grouped(a.number, b.number):
            continue
        for layer in sorted(a.layers & b.layers, key=COPPER.index):
            if _overlap(a.shape(layer), b.shape(layer)):
                pair = sorted([a.number or "?", b.number or "?"], key=natural_key)
                report(
                    "pads_overlap",
                    f"Pads {pair[0]} and {pair[1]} overlap on {layer}.",
                    b.position,
                    pair,
                )
                break


def _overlap(a: Shape, b: Shape) -> bool:
    """Whether two copper shapes share area, not only an edge."""
    if gap(a, b, OVERLAP_MM) > 0:
        return False
    rings = [outline_of(a), outline_of(b)]
    if any(len(ring) < 3 for ring in rings):
        return True
    clip = pyclipper.Pyclipper()
    for ring, kind in zip(rings, (pyclipper.PT_SUBJECT, pyclipper.PT_CLIP), strict=True):
        clip.AddPath([(round(x * _SCALE), round(y * _SCALE)) for x, y in ring], kind, True)
    common = clip.Execute(pyclipper.CT_INTERSECTION, pyclipper.PFT_NONZERO, pyclipper.PFT_NONZERO)
    return sum(abs(pyclipper.Area(r)) for r in common) / _SCALE**2 > OVERLAP_MM**2


def _references(report: _Report, root: Node) -> None:
    texts: list[tuple[str, str]] = []
    for node in root.nodes():
        if node.head == "property" and node.get(0) == "Reference":
            texts.append(("${REFERENCE}", node.value_of("layer") or ""))
        elif node.head in ("fp_text", "property") and node.get(0) in ("reference", "user"):
            texts.append((node.get(1) or "", node.value_of("layer") or ""))
    marks = [(text, layer) for text, layer in texts if text in ("${REFERENCE}", "REF**")]
    if not any(layer.endswith(".Fab") for _, layer in marks):
        report("missing_fab_reference", "No reference text on a fabrication layer.")
    if not any(layer.endswith(".SilkS") for _, layer in marks):
        report("missing_silk_reference", "No reference text on a silkscreen layer.")
