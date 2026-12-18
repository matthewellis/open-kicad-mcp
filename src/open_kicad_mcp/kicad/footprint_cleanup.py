# SPDX-License-Identifier: Apache-2.0
"""Cleanup of a footprint's drawing on one layer, as KiCad's "Cleanup Graphics" does."""

from __future__ import annotations

import math
from collections.abc import Callable, Hashable, Iterator
from dataclasses import dataclass, field
from typing import Any

import pyclipper

from .board.geometry import Box, Point, rotate, snap_point, to_nm
from .footprint_edit import AFTER_GRAPHICS, FootprintFile, graphics_on, item_id
from .footprint_items import points_node, stroke_node, uuid_node
from .libraries import point
from .sexpr import Node, build, sym


@dataclass
class Cleanup:
    removed: int = 0
    rectangles_created: int = 0
    duplicates_removed: int = 0
    zero_length_removed: int = 0
    merged_into_pads: int = 0
    added: list[Node] = field(default_factory=list[Node])


def clean(
    file: FootprintFile, layer: str, merge_into_pads: bool, warn: Callable[[str, str], None]
) -> Cleanup:
    done = Cleanup()
    grouped = file.grouped()
    shapes = [n for n in graphics_on(file.root, layer) if item_id(n) not in grouped]
    doomed = [n for n in shapes if _is_empty(n)]
    done.zero_length_removed = len(doomed)

    seen = set[Hashable]()
    kept = list[Node]()
    for node in shapes:
        if node in doomed:
            continue
        key = _identity(node)
        if key in seen:
            doomed.append(node)
            done.duplicates_removed += 1
        else:
            seen.add(key)
            kept.append(node)

    for lines, box in list(_rectangles(kept)):
        doomed += lines
        kept = [n for n in kept if n not in lines]
        done.added.append(
            build(
                "fp_rect",
                build("start", box.x_min, box.y_min),
                build("end", box.x_max, box.y_max),
                stroke_node(_width(lines[0])),
                build("fill", False),
                build("layer", layer),
                uuid_node(),
            )
        )
    done.rectangles_created = len(done.added)
    if merge_into_pads and layer.endswith(".Cu"):
        merged = _merge(file, layer, kept, warn)
        done.merged_into_pads = len(merged)
        doomed += merged
    file.remove(doomed)
    file.add(done.added, before=AFTER_GRAPHICS)
    done.removed = len(doomed)
    return done


def _width(node: Node) -> float:
    stroke = node.find("stroke")
    width = (stroke if stroke is not None else node).find("width")
    return (width.get_float(0, 0) or 0) if width is not None else 0


def _filled(node: Node) -> bool:
    return node.value_of("fill") in {"yes", "solid"}


def _corners(node: Node) -> list[Point]:
    """The points that define a shape, in file order."""
    if (pts := node.find("pts")) is not None:
        return [(n.get_float(0, 0) or 0, n.get_float(1, 0) or 0) for n in pts.find_all("xy")]
    found = (point(node, head) for head in ("start", "mid", "center", "end"))
    return [p for p in found if p is not None]


def _is_empty(node: Node) -> bool:
    return node.head != "fp_poly" and len(set(map(snap_point, _corners(node)))) < 2


def _style(node: Node) -> tuple[int, str | None]:
    stroke = node.find("stroke")
    return to_nm(_width(node)), stroke.value_of("type") if stroke is not None else None


def _identity(node: Node) -> Hashable:
    """Equal for two shapes that draw the same."""
    corners = [(to_nm(x), to_nm(y)) for x, y in _corners(node)]
    shape: Hashable = tuple(corners)
    if node.head == "fp_line":
        shape = frozenset(corners)
    elif node.head == "fp_rect" and len(corners) == 2:
        (x1, y1), (x2, y2) = corners
        shape = (frozenset((x1, x2)), frozenset((y1, y2)))
    elif node.head == "fp_arc" and len(corners) == 3:
        shape = (frozenset((corners[0], corners[2])), corners[1])
    elif node.head == "fp_circle" and len(corners) == 2:
        shape = (corners[0], to_nm(math.dist(*_corners(node))))
    if (pts := node.find("pts")) is not None and any(n.head != "xy" for n in pts.nodes()):
        shape = id(node)  # an outline with arcs is never compared
    return node.head, shape, _style(node), _filled(node)


def _rectangles(shapes: list[Node]) -> Iterator[tuple[list[Node], Box]]:
    """Groups of four lines of one style that form an upright rectangle."""
    lines = dict[Hashable, Node]()
    levels = dict[Hashable, list[float]]()  # y of the horizontal lines over the same x range
    for node in shapes:
        if node.head == "fp_line":
            a, b = sorted(map(snap_point, _corners(node)))
            lines[_style(node), a, b] = node
            if a[1] == b[1]:
                levels.setdefault((_style(node), a[0], b[0]), []).append(a[1])
    for node in shapes:
        if node.head != "fp_line":
            continue
        style, (a, b) = _style(node), sorted(map(snap_point, _corners(node)))
        (x1, top), (x2, _) = a, b
        for bottom in sorted(levels.get((style, x1, x2), [])) if a[1] == b[1] else ():
            if bottom <= top:
                continue
            low, high = (x1, bottom), (x2, bottom)
            keys = [(style, a, b), (style, b, high), (style, low, high), (style, a, low)]
            if all(key in lines for key in keys):
                yield [lines.pop(key) for key in keys], Box(x1, top, x2, bottom)
                break


# Copper shapes into pads


def _polygon(node: Node) -> list[Point] | None:
    """The outline of a closed shape; None for anything else."""
    corners = _corners(node)
    if node.head == "fp_rect":
        box = Box.around(corners)
        return list(box.corners()) if box is not None else None
    if node.head == "fp_circle":
        (cx, cy), radius = corners[0], math.dist(*corners)
        turns = (math.tau * i / 64 for i in range(64))
        return [(cx + radius * math.cos(a), cy + radius * math.sin(a)) for a in turns]
    pts = node.find("pts")
    if node.head != "fp_poly" or pts is None or any(n.head != "xy" for n in pts.nodes()):
        return None
    return corners


def _overlap(a: list[Point], b: list[Point]) -> bool:
    lib: Any = pyclipper  # it has no type information
    clipper = lib.Pyclipper()
    for path, role in ((a, lib.PT_SUBJECT), (b, lib.PT_CLIP)):
        try:
            clipper.AddPath([(to_nm(x), to_nm(y)) for x, y in path], role, True)
        except lib.ClipperException:  # no area
            return False
    return bool(clipper.Execute(lib.CT_INTERSECTION))


def _on_layer(pad: Node, layer: str) -> bool:
    layers = pad.find("layers")
    return layers is not None and any(a.value in (layer, "*.Cu") for a in layers.atoms())


def _merge(
    file: FootprintFile, layer: str, shapes: list[Node], warn: Callable[[str, str], None]
) -> list[Node]:
    """Move closed shapes into the custom shape of the one pad they overlap."""
    pads = [(pad, _pad_outline(pad)) for pad in file.pads if _on_layer(pad, layer)]
    merged = list[Node]()
    for node in shapes:
        area = _polygon(node)
        hit = [pad for pad, outline in pads if area is not None and _overlap(area, outline)]
        if area is None or not hit:
            continue
        name = f"The {node.head} {item_id(node) or ''}".strip()
        if len(hit) > 1:
            warn("not_merged", f"{name} overlaps several pads.")
        elif not _is_mergeable(hit[0]):
            warn("not_merged", f"{name} overlaps the pad {hit[0].get(0)}, whose shape cannot grow.")
        else:
            _add_primitive(hit[0], node, area)
            merged.append(node)
    return merged


def _pad_place(pad: Node) -> tuple[Point, float]:
    at = pad.find("at")
    return point(pad, "at") or (0, 0), (at.get_float(2, 0) or 0) if at is not None else 0


def _pad_outline(pad: Node) -> list[Point]:
    (x, y), angle = _pad_place(pad)
    width, height = point(pad, "size") or (0, 0)
    if pad.get(2) == "circle":
        turns = (math.tau * i / 64 for i in range(64))
        return [(x + width / 2 * math.cos(a), y + width / 2 * math.sin(a)) for a in turns]
    corners = Box(-width / 2, -height / 2, width / 2, height / 2).corners()
    return [(x + dx, y + dy) for dx, dy in (rotate(c, angle) for c in corners)]


def _is_mergeable(pad: Node) -> bool:
    """Only these shapes can be the anchor of a custom pad without changing the pad."""
    drill = pad.find("drill")
    shifted = drill is not None and any(point(drill, "offset") or ())
    return pad.get(2) in {"rect", "circle", "custom"} and not shifted and not pad.find("padstack")


def _add_primitive(pad: Node, shape: Node, area: list[Point]) -> None:
    (x, y), angle = _pad_place(pad)

    def local(p: Point) -> Point:
        return rotate((p[0] - x, p[1] - y), -angle)

    if shape.head == "fp_circle":
        center, rim = map(local, _corners(shape))
        geometry = [build("center", *center), build("end", *rim)]
    else:
        geometry = [points_node(map(local, area))]
    head = "gr_circle" if shape.head == "fp_circle" else "gr_poly"
    width = build("width", _width(shape))
    primitive = build(head, *geometry, width, build("fill", _filled(shape)))
    existing = pad.find("primitives")
    if existing is not None:
        existing.append(primitive)
        return
    anchor = build("anchor", sym(pad.get(2) or "rect"))
    pad.set(2, "custom")
    place = pad.find("layers")
    assert place is not None  # _on_layer found the pad by it
    pad.insert_after(place, build("primitives", primitive))
    pad.insert_after(place, build("options", build("clearance", sym("outline")), anchor))
