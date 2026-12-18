# SPDX-License-Identifier: Apache-2.0
"""Lines, circles, arcs, curves and rule areas on a sheet (A-INV-SCH-02)."""

from __future__ import annotations

from collections.abc import Mapping, Sequence

from ..documents import new_uuid
from ..formats import FormatInfo
from ..sexpr import Node, build, sym
from .connectivity import Label, SheetGraph, strictly_inside
from .symbols import Point, node_point

#: What a rule area can say about the symbols in it, and what holds without it.
AREA_FLAGS = {"exclude_from_sim": False, "in_bom": True, "on_board": True, "dnp": False}

Pair = tuple[float, float]


def points_node(points: Sequence[Pair]) -> Node:
    return build("pts", *(build("xy", *p) for p in points))


def new_shape(head: str, *geometry: Node) -> Node:
    return build(
        head,
        *geometry,
        build("stroke", build("width", 0), build("type", sym("solid"))),
        build("fill", build("type", sym("none"))),
        build("uuid", new_uuid()),
    )


def new_rule_area(points: Sequence[Pair], info: FormatInfo) -> Node:
    """The outline closes by itself. KiCad 9 refuses a file with the flags."""
    supported = info.supports("fmt_rule_area_flags")
    flags = AREA_FLAGS.items() if supported else ()
    outline = new_shape("polyline", points_node(points))
    return build("rule_area", *(build(name, value) for name, value in flags), outline)


def area_flags(area: Node) -> dict[str, bool]:
    return {
        name: default if (found := area.find(name)) is None else found.get(0, "yes") != "no"
        for name, default in AREA_FLAGS.items()
    }


def set_area_flags(area: Node, flags: Mapping[str, bool], info: FormatInfo) -> None:
    info.require("fmt_rule_area_flags")
    line = area.find("polyline")
    assert line is not None
    for name, value in (area_flags(area) | dict(flags)).items():
        if (old := area.find(name)) is not None:
            area.replace(old, build(name, value))
        else:
            area.insert_before(line, build(name, value))


def corners_of(area: Node) -> list[Point]:
    line = area.find("polyline")
    pts = line.find("pts") if line is not None else None
    return [node_point(p) for p in pts.find_all("xy")] if pts is not None else []


def contained_references(graph: SheetGraph, corners: Sequence[Point]) -> list[str]:
    """The components whose origin lies in the area or on its outline."""
    found = [s.stored_reference for s in graph.symbols if not s.is_power and _in(corners, s.at)]
    return list(dict.fromkeys(found))


def directives_on(graph: SheetGraph, corners: Sequence[Point]) -> list[Label]:
    """The directive labels on the outline. They give the area net or component classes."""
    return [i for i in graph.labels if i.type == "directive" and _on(corners, i.at)]


def _edges(corners: Sequence[Point]) -> list[tuple[Point, Point]]:
    return list(zip(corners, [*corners[1:], *corners[:1]], strict=True))


def _on(corners: Sequence[Point], point: Point) -> bool:
    return point in corners or any(strictly_inside(point, a, b) for a, b in _edges(corners))


def _in(corners: Sequence[Point], point: Point) -> bool:
    if _on(corners, point):
        return True
    x, y = point
    within = False
    for (ax, ay), (bx, by) in _edges(corners):
        if (ay > y) != (by > y) and x < (bx - ax) * (y - ay) / (by - ay) + ax:
            within = not within
    return within
