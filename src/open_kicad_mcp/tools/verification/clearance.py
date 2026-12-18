# SPDX-License-Identifier: Apache-2.0
"""``check_clearance``: the space between two items, and what decides it (A-VER-12, A-INV-VER-01).

The order of precedence was found with kicad-cli 9.0.6 and 10.0.6:

1. the clearance of a pad, or of its footprint when the pad has none, before everything else;
2. then the last custom rule that applies, even when it asks for less than the rest;
3. then the largest of the net classes and the clearance of a zone.

The board minimum is a floor for 1 and 3, but not for 2.
"""

from __future__ import annotations

import math
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from pydantic import Field

from open_kicad_mcp.errors import ErrorKind, OkmError
from open_kicad_mcp.kicad.board import BoardDoc, item_id, read_board
from open_kicad_mcp.kicad.board.contact import (
    Shape,
    Stroke,
    copper_of,
    graphic_shape,
    path_of,
    reference_of,
)
from open_kicad_mcp.kicad.board.geometry import Box, rotate
from open_kicad_mcp.kicad.board.items import point_of
from open_kicad_mcp.kicad.board.layers import LAYER_ORDER, is_back
from open_kicad_mcp.kicad.board.outline import classify_outline
from open_kicad_mcp.kicad.board.schemas import BoardReadInput, BoardReadOutput
from open_kicad_mcp.kicad.custom_rules import RulesFile, parse_rules
from open_kicad_mcp.kicad.design_rules import section
from open_kicad_mcp.kicad.netclasses import DEFAULT, SETTINGS, NetClasses, read_project
from open_kicad_mcp.kicad.rule_conditions import RuleItem, Unknown, evaluate
from open_kicad_mcp.kicad.sexpr import Node, build, read_bytes
from open_kicad_mcp.server import ToolContext
from open_kicad_mcp.toolsets import Record, ToolInput

from .common import Point
from .measure_copper import closest_points

Source = Literal[
    "board_minimum", "netclass", "custom_rule", "footprint_override", "pad_override", "zone"
]


class ItemSelector(ToolInput):
    """A footprint by reference, a pad by reference and pin, or any item by UUID."""

    reference: str | None = None
    pin: str | None = None
    uuid: str | None = Field(None, description="Of a track, arc, via, pad, zone or footprint.")


class CheckClearanceInput(BoardReadInput):
    item1: ItemSelector
    item2: ItemSelector
    mode: Literal["anchor", "courtyard", "copper"] = Field(
        "anchor",
        description="anchor: between footprint positions. courtyard: between the boxes of two "
        "footprints. copper: the real gap between two conductors.",
    )
    layer: str | None = Field(None, description="copper mode: measure only on this layer.")
    explain_rules: bool = Field(
        False, description="copper mode: also say which setting decides the required clearance."
    )


class CourtyardGeometry(Record):
    bbox: dict[str, float]
    rotation: float


class Candidate(Record):
    source: Source
    name: str
    value: float
    applies: Literal["true", "false", "unknown"]
    reason: str


class Unevaluated(Record):
    rule: str
    reason: Literal["unsupported_function", "needs_kicad_geometry"]


class Resolution(Record):
    required_clearance: float
    winning_source: Source
    winning_rule: str | None
    candidates: list[Candidate]
    unevaluated: list[Unevaluated]
    complete: bool = Field(description="False: KiCad may require something else.")
    reason: str | None = None


class CheckClearanceOutput(BoardReadOutput):
    mode: Literal["anchor", "courtyard", "copper"]
    item1: str
    item2: str
    pos1: Point | None = None
    pos2: Point | None = None
    anchor_distance: float | None = None
    available: bool | None = None
    applicable: bool | None = None
    courtyard_clearance: float | None = None
    overlaps: bool | None = None
    side1: Literal["front", "back"] | None = None
    side2: Literal["front", "back"] | None = None
    geometry1: CourtyardGeometry | None = None
    geometry2: CourtyardGeometry | None = None
    reason_code: Literal["no_courtyard", "malformed_courtyard", "opposite_sides"] | None = None
    unavailable_reference: str | None = None
    distance: float | None = None
    closest_points: list[Point] | None = None
    layer: str | None = None
    required_clearance: float | None = None
    required_source: str | None = None
    meets_requirement: bool | None = Field(
        None, description="Null: same net, or not certain. run_drc has the last word."
    )
    same_net: bool | None = None
    resolution: Resolution | None = None
    note: str | None = None


@dataclass
class _Item:
    """One thing that was asked for, with its copper."""

    label: str
    node: Node
    kind: str
    net: str | None
    shapes: dict[str, Shape]
    footprint: Node | None = None


def _invalid(field: str, message: str, reason: str) -> OkmError:
    return OkmError(ErrorKind.INVALID_ARGUMENT, message, field=field, reason=reason)


# Finding items --------------------------------------------------------------------------------


def _zone_shapes(board: BoardDoc, zone: Node) -> dict[str, Shape]:
    """The filled copper of a zone. Before KiCad 10 a file may say that its outline has width."""
    thick = zone.value_of("filled_areas_thickness")
    legacy = (board.info.major or 10) <= 9 and thick != "no"
    radius = float(zone.value_of("min_thickness") or 0) / 2 if legacy else 0.0
    shapes: dict[str, Shape] = {}
    for fill in zone.find_all("filled_polygon"):
        layer = fill.value_of("layer") or zone.value_of("layer") or ""
        ring = path_of(fill)
        if len(ring) > 2:
            shapes[layer] = (*shapes.get(layer, ()), Stroke(tuple(ring), radius, True))
    return shapes


def _conductors(board: BoardDoc, node: Node) -> list[_Item]:
    copper = board.layers.copper
    if node.head == "zone":
        net = board.net_of(node)
        return [_Item(f"zone on net {net or 'none'}", node, "zone", net, _zone_shapes(board, node))]
    return [
        _Item(
            c.describe(),
            c.node,
            c.kind,
            c.net,
            c.shapes,
            node if node.head == "footprint" else None,
        )
        for c in copper_of(board, node, copper)
    ]


def _missing(field: str, what: str) -> OkmError:
    return OkmError(ErrorKind.NOT_FOUND, f"The board has no {what}.", what="item", field=field)


def _find(board: BoardDoc, wanted: ItemSelector, field: str) -> tuple[Node, list[_Item]]:
    """The top-level node and the conductors meant: several only for pads with one number."""
    if (wanted.uuid is None) == (wanted.reference is None) or (wanted.uuid and wanted.pin):
        raise _invalid(field, "Give uuid, or reference, or reference and pin.", "one_of")
    if wanted.uuid is not None:
        for node in board.root.nodes():
            if item_id(node) == wanted.uuid:
                return node, [] if node.head == "footprint" else _conductors(board, node)
            if node.head == "footprint":
                pads = [p for p in node.find_all("pad") if item_id(p) == wanted.uuid]
                if pads:
                    return node, [c for c in _conductors(board, node) if c.node is pads[0]]
        raise _missing(field, f"item {wanted.uuid}")
    parts = [f for f in board.footprints() if reference_of(f) == wanted.reference]
    if not parts:
        raise _missing(field, f"footprint {wanted.reference}")
    if len(parts) > 1:
        raise OkmError(
            ErrorKind.AMBIGUOUS_TARGET,
            f"{len(parts)} footprints are called {wanted.reference}.",
            target=wanted.reference,
            candidates=[item_id(p) for p in parts],
            field=field,
        )
    if wanted.pin is None:
        return parts[0], []
    found = [
        c
        for c in _conductors(board, parts[0])
        if c.kind == "pad" and (c.node.get(0) or "") == wanted.pin
    ]
    if not found:
        raise _missing(field, f"pad {wanted.pin} on {wanted.reference}")
    return parts[0], found


# Footprints -----------------------------------------------------------------------------------


def _courtyard(footprint: Node) -> Box | str:
    """The box of the courtyard in board coordinates, or why there is none."""
    layer = "B.CrtYd" if is_back(footprint.value_of("layer") or "") else "F.CrtYd"
    drawn = [
        n for n in footprint.nodes() if n.head.startswith("fp_") and n.value_of("layer") == layer
    ]
    if not drawn:
        return "no_courtyard"
    # The outline check knows board graphics, which are written the same way.
    renamed = [build("gr_" + n.head[3:], *(c.copy() for c in n.nodes())) for n in drawn]
    outline = classify_outline(renamed)
    if not outline.loops or outline.open_pieces:
        return "malformed_courtyard"
    at = footprint.find("at")
    turn = (at.get_float(2) if at is not None else None) or 0.0
    x, y = point_of(footprint, "at")
    points: list[tuple[float, float]] = []
    for node in outline.geometry:
        for stroke in graphic_shape(node):
            # The line has a width, but KiCad's courtyard ends in its middle.
            grow = stroke.radius if len(stroke.points) == 1 else 0.0
            for p in stroke.points:
                px, py = rotate(p, turn)
                points += [(x + px - grow, y + py - grow), (x + px + grow, y + py + grow)]
    return Box.around(points) or "malformed_courtyard"


def _compare_courtyards(a: Node, b: Node) -> dict[str, Any]:
    sides = ["back" if is_back(f.value_of("layer") or "") else "front" for f in (a, b)]
    facts: dict[str, Any] = {"side1": sides[0], "side2": sides[1], "applicable": True}
    boxes: list[Box] = []
    for i, footprint in enumerate((a, b), 1):
        box = _courtyard(footprint)
        if isinstance(box, str):
            return {
                **facts,
                "available": False,
                "reason_code": box,
                "unavailable_reference": reference_of(footprint),
            }
        at = footprint.find("at")
        turn = (at.get_float(2) if at is not None else None) or 0.0
        sizes = {k: round(getattr(box, k), 6) for k in ("x_min", "y_min", "x_max", "y_max")}
        facts[f"geometry{i}"] = CourtyardGeometry(bbox=sizes, rotation=turn)
        boxes.append(box)
    facts["available"] = True
    if sides[0] != sides[1]:
        return {**facts, "applicable": False, "reason_code": "opposite_sides"}
    one, two = boxes
    gx = max(one.x_min - two.x_max, two.x_min - one.x_max)
    gy = max(one.y_min - two.y_max, two.y_min - one.y_max)
    return {
        **facts,
        "overlaps": gx < 0 and gy < 0,
        "courtyard_clearance": round(math.hypot(max(gx, 0.0), max(gy, 0.0)), 6),
    }


# The required clearance -----------------------------------------------------------------------


class _Project:
    """The saved settings beside the board. KiCad reads the same files."""

    def __init__(self, board: Path) -> None:
        self.reason: str | None = None
        self.data: dict[str, Any] = {}
        try:
            if (path := board.with_suffix(".kicad_pro")).is_file():
                self.data = read_project(path)[0]
            rules = section(self.data, "board", "design_settings", "rules")
        except OkmError:
            self.data, rules, self.reason = {}, {}, "project_unreadable"
        self.classes = NetClasses(self.data)
        minimum = rules.get("min_clearance")
        self.minimum = float(minimum) if isinstance(minimum, int | float) else 0.0
        path = board.with_suffix(".kicad_dru")
        text = read_bytes(path).decode("utf-8", "replace") if path.is_file() else ""
        self.rules: RulesFile = parse_rules(text)

    def class_clearance(self, net: str | None) -> tuple[str, float]:
        default = self.classes.get(DEFAULT) or {}
        for row in [*self.classes.classes_of(net or ""), default]:
            value = row.get("clearance")
            if isinstance(value, int | float):
                return str(row.get("name")), float(value)
        return DEFAULT, SETTINGS["clearance"]


def _override(item: _Item) -> Candidate | None:
    """The clearance that a pad or its footprint brings along. 0 means none."""
    places: tuple[tuple[Node | None, Source], ...] = (
        (item.node, "pad_override"),
        (item.footprint, "footprint_override"),
    )
    for node, source in places:
        if node is None or item.kind != "pad":
            continue
        value = float(node.value_of("clearance") or 0)
        if value > 0:
            return Candidate(
                source=source, name=item.label, value=value, applies="true", reason="Set on it."
            )
    return None


def _resolve(a: _Item, b: _Item, layer: str, project: _Project, board: BoardDoc) -> Resolution:
    floor = project.minimum
    rows = [
        Candidate(
            source="board_minimum",
            name="min_clearance",
            value=floor,
            applies="true",
            reason="The smallest that the board allows, except by a custom rule.",
        )
    ]
    for item in (a, b):
        name, value = project.class_clearance(item.net)
        reason = f"Class of {item.label}."
        rows.append(
            Candidate(source="netclass", name=name, value=value, applies="true", reason=reason)
        )
        pads = item.node.find("connect_pads") if item.kind == "zone" else None
        if pads is not None:
            value = float(pads.value_of("clearance") or 0)
            rows.append(
                Candidate(
                    source="zone", name=item.label, value=value, applies="true", reason="Set on it."
                )
            )
    usual = max(rows, key=lambda c: c.value)
    overrides = [c for c in map(_override, (a, b)) if c]

    names = {x.name: x.user_name for x in board.layers if x.user_name}
    first, second = (
        RuleItem(
            i.node,
            i.kind,
            i.net,
            frozenset(i.shapes),
            i.footprint,
            reference_of(i.footprint) if i.footprint is not None else None,
            names,
        )
        for i in (a, b)
    )
    unevaluated: list[Unevaluated] = []
    reason = project.reason
    if project.rules.faults:
        reason = "rules_file_unparseable"
    rules: list[Candidate] = []
    for rule in project.rules.rules:
        for constraint in rule.constraints:
            if constraint.type != "clearance":
                continue
            applies, why = _applies(rule.layer, layer, names), "The layer does not match."
            if applies is True:
                why = "It has no condition." if rule.condition is None else rule.condition
                if rule.condition is not None:
                    applies = evaluate(rule.condition, first, second, layer, project.classes)
            if isinstance(applies, Unknown):
                unevaluated.append(Unevaluated(rule=rule.name, reason=applies.reason))
                why = f"This cannot be judged here: {why}"
            value = constraint.min.value if constraint.min else None
            if rule.severity == "ignore":
                applies, why = False, "KiCad skips rules with the severity ignore."
            if value is None:
                reason, value, applies = "value_not_readable", 0.0, Unknown("unsupported_function")
            known = {True: "true", False: "false"}
            rules.append(
                Candidate(
                    source="custom_rule",
                    name=rule.name,
                    value=value,
                    applies=known[applies] if isinstance(applies, bool) else "unknown",  # pyright: ignore[reportArgumentType]
                    reason=why,
                )
            )
    if overrides:
        winner = max(overrides, key=lambda c: c.value)
        winner = rows[0] if floor > winner.value else winner
        possible: list[Candidate] = []
    else:
        sure = [i for i, c in enumerate(rules) if c.applies == "true"]
        winner = rules[sure[-1]] if sure else usual
        # A later rule that may apply could replace the winner; an earlier one could not.
        later = rules[sure[-1] + 1 :] if sure else rules
        possible = [c for c in later if c.applies == "unknown"]
    largest = max([winner, *possible], key=lambda c: c.value)
    return Resolution(
        required_clearance=largest.value,
        winning_source=largest.source,
        winning_rule=largest.name if largest.source == "custom_rule" else None,
        candidates=[*rows, *overrides, *rules],
        unevaluated=unevaluated,
        complete=not possible and reason is None,
        reason=reason,
    )


def _applies(wanted: str | None, layer: str, names: dict[str, str]) -> bool | Unknown:
    if wanted is None or wanted in (layer, names.get(layer)):
        return True
    if wanted in ("outer", "inner"):
        return (layer in ("F.Cu", "B.Cu")) == (wanted == "outer")
    return Unknown("unsupported_function") if "*" in wanted or "?" in wanted else False


# The tool -------------------------------------------------------------------------------------


def _measure(
    ones: Iterable[_Item], twos: Iterable[_Item], layer: str | None
) -> tuple[float, str, _Item, _Item, list[Point]]:
    best: tuple[float, str, _Item, _Item, list[Point]] | None = None
    for a in ones:
        for b in twos:
            shared = sorted(a.shapes.keys() & b.shapes.keys(), key=lambda n: LAYER_ORDER.get(n, 99))
            for name in shared if layer is None else [n for n in shared if n == layer]:
                found, p, q = closest_points(a.shapes[name], b.shapes[name])
                if best is None or found < best[0]:
                    places = [Point(x=round(x, 6), y=round(y, 6)) for x, y in (p, q)]
                    best = found, name, a, b, places
    if best is None:
        where = "a copper layer" if layer is None else layer
        raise _invalid("layer", f"The two items do not share {where}.", "no_shared_layer")
    return best


async def check_clearance(args: CheckClearanceInput, ctx: ToolContext) -> CheckClearanceOutput:
    if args.mode != "copper" and (args.layer is not None or args.explain_rules):
        raise _invalid("mode", "layer and explain_rules are for copper mode.", "wrong_for_mode")
    read = await read_board(ctx, args.board, args.board_source)
    board = read.board
    layer = None
    if args.layer is not None:
        layer = board.layers.resolve(args.layer, allowed=lambda n: n.endswith(".Cu"))
    (node1, items1), (node2, items2) = (
        _find(board, wanted, name)
        for wanted, name in ((args.item1, "item1"), (args.item2, "item2"))
    )
    common: dict[str, Any] = {"mode": args.mode, **read.fields()}

    if args.mode != "copper":
        for node, items, name in ((node1, items1, "item1"), (node2, items2, "item2")):
            if node.head != "footprint" or items:
                message = f"{args.mode} mode measures between footprints."
                raise _invalid(name, message, "needs_footprint")
        common |= {f"item{i}": f"footprint {reference_of(n)}" for i, n in ((1, node1), (2, node2))}
        if args.mode == "courtyard":
            return CheckClearanceOutput(**common, **_compare_courtyards(node1, node2))
        p, q = point_of(node1, "at"), point_of(node2, "at")
        return CheckClearanceOutput(
            **common,
            pos1=Point(x=p[0], y=p[1]),
            pos2=Point(x=q[0], y=q[1]),
            anchor_distance=round(math.dist(p, q), 6),
        )

    for node, items, name in ((node1, items1, "item1"), (node2, items2, "item2")):
        if not items:
            hint = "Name a pad with pin." if node.head == "footprint" else "It has no copper."
            raise _invalid(name, f"copper mode needs a conductor. {hint}", "needs_copper")
        if node.head == "zone" and not items[0].shapes:
            raise _invalid(name, "This zone has no fill. Fill it in KiCad first.", "zone_unfilled")
    if {id(i.node) for i in items1} & {id(i.node) for i in items2}:
        raise _invalid("item2", "Both are the same item.", "same_item")
    distance, on, a, b, places = _measure(items1, items2, layer)
    project = _Project(read.path)
    common["sources"] = {**common["sources"], "rules": "saved_file"}
    resolution = _resolve(a, b, on, project, board)
    same_net = a.net is not None and a.net == b.net

    custom = project.rules.faults or any(r.constrains("clearance") for r in project.rules.rules)
    notes: list[str] = []
    if args.explain_rules:
        required, source = resolution.required_clearance, resolution.winning_source
        certain = resolution.complete
        if not certain:
            notes.append("Not every setting could be judged; the largest that may apply is used.")
    else:
        rows = [c for c in resolution.candidates if c.source in ("board_minimum", "netclass")]
        top = max(rows, key=lambda c: c.value)
        required, source = top.value, top.source
        others = any(c.source not in ("board_minimum", "netclass") for c in resolution.candidates)
        certain = not (custom or others) and project.reason is None
        notes.append("Custom rules were not evaluated.")
        if not certain:
            notes.append("Other settings apply here too; explain_rules weighs them.")
    if source == "netclass":
        names = [
            c.name for c in resolution.candidates if c.source == source and c.value == required
        ]
        source = f"netclass:{names[0]}"
    meets: bool | None = distance >= required - 1e-6
    if same_net:
        meets, notes = None, ["Both items are on the same net."]
    elif meets and not certain and not (args.explain_rules and resolution.reason is None):
        meets = None  # enough for what was weighed, but that is not all there is
    notes.append("run_drc has the last word.")
    return CheckClearanceOutput(
        **common,
        item1=a.label,
        item2=b.label,
        distance=round(distance, 6),
        closest_points=places,
        layer=on,
        required_clearance=required,
        required_source=source,
        meets_requirement=meets,
        same_net=same_net,
        resolution=resolution if args.explain_rules else None,
        note=" ".join(notes),
    )
