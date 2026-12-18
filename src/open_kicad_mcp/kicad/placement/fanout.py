# SPDX-License-Identifier: Apache-2.0
"""An escape pattern for a ball-grid footprint: a via and a short track per inner pad (A-PLC-04)."""

from __future__ import annotations

import itertools
import math
from dataclasses import dataclass
from typing import Literal

from ...errors import ErrorKind, OkmError
from ..board import BoardDoc, BoardEdit, Point
from ..board.contact import CopperMap, contacts, copper_of, gap
from ..board.routing import create
from ..libraries import natural_key
from ..sexpr import Node
from .parts import Area, Part

Strategy = Literal["dogbone", "inline"]
_MERGE_MM = 0.02


@dataclass
class Escape:
    pad: str
    net: str
    start: Point
    via: Point


@dataclass
class Fanout:
    pitch: float
    layer: str
    pads_total: int
    outer_ring: int
    no_net: int
    escapes: list[Escape]


def _bad(message: str, reason: str) -> OkmError:
    return OkmError(ErrorKind.INVALID_ARGUMENT, message, reason=reason, field="reference")


def _levels(values: list[float]) -> list[float]:
    """Distinct coordinates, merging those closer than 0.02 mm."""
    found: list[float] = []
    for value in sorted(values):
        if not found or value - found[-1] > _MERGE_MM:
            found.append(value)
    return found


def _pitch(levels: list[float]) -> float | None:
    steps = [b - a for a, b in itertools.pairwise(levels)]
    if not steps:
        return None
    pitch = min(steps)
    if pitch <= 0 or any(abs(s / pitch - round(s / pitch)) > 0.05 for s in steps):
        return None
    return pitch


def plan_fanout(part: Part, strategy: Strategy) -> Fanout:
    pads = [(pad, net) for pad, net in zip(part.pads, part.nets, strict=True) if pad.number]
    if not pads:
        raise _bad(f"{part.reference} has no pads.", "no_pads")
    xs = _levels([pad.position[0] for pad, _ in pads])
    ys = _levels([pad.position[1] for pad, _ in pads])
    px, py = _pitch(xs), _pitch(ys)
    if px is None or py is None or abs(px - py) > 0.05:
        raise _bad(f"The pads of {part.reference} are not on a regular grid.", "not_a_grid")
    pitch = round((px + py) / 2, 4)
    middle = (
        sum(pad.position[0] for pad, _ in pads) / len(pads),
        sum(pad.position[1] for pad, _ in pads) / len(pads),
    )
    escapes: list[Escape] = []
    outer = no_net = 0
    for pad, net in sorted(pads, key=lambda p: natural_key(p[0].number)):
        x, y = pad.position
        column = min(range(len(xs)), key=lambda i: abs(xs[i] - x))
        row = min(range(len(ys)), key=lambda i: abs(ys[i] - y))
        if column in (0, len(xs) - 1) or row in (0, len(ys) - 1):
            outer += 1
            continue
        if not net:
            no_net += 1
            continue
        sx = 1.0 if x - middle[0] >= -1e-9 else -1.0
        sy = 1.0 if y - middle[1] >= -1e-9 else -1.0
        if strategy == "dogbone":
            step = 0.55 * pitch / math.sqrt(2)
            via = (x + sx * step, y + sy * step)
        else:
            via = (x + sx * pitch, y)
        escapes.append(Escape(pad.number, net, (x, y), (round(via[0], 6), round(via[1], 6))))
    layer = "B.Cu" if part.side == "B" else "F.Cu"
    return Fanout(pitch, layer, len(pads), outer, no_net, escapes)


def add_fanout(
    edit: BoardEdit, fanout: Fanout, width: float, diameter: float, drill: float
) -> list[Node]:
    """Add the tracks and vias to a board."""
    made: list[Node] = []
    for escape in fanout.escapes:
        net = {"net": escape.net}
        track = {"start": escape.start, "end": escape.via, "width": width, "layer": fanout.layer}
        made.append(create(edit, "track", {**track, **net}))
        via = {"position": escape.via, "diameter": diameter, "drill": drill}
        ends = {"start_layer": "F.Cu", "end_layer": "B.Cu"}
        made.append(create(edit, "via", {**via, **ends, **net}))
    return made


@dataclass
class Conflict:
    code: str
    detail: str
    pad: str | None


def conflicts(board: BoardDoc, made: list[Node], areas: list[Area]) -> list[Conflict]:
    """Where the new copper touches another net or enters a rule area that forbids it."""
    found: list[Conflict] = []
    for reason in contacts(board, made):
        if reason["kind"] == "pad":
            code = "via_hits_other_net_pad"
        elif reason["kind"] == "via":
            code = "via_hits_other_net_via"
        else:
            code = "hits_other_net_copper"
        found.append(Conflict(code, reason["message"], reason.get("pad")))
    for node in made:
        for item in copper_of(board, node, board.layers.copper):
            kind = "vias" if node.head == "via" else "tracks"
            for area in areas:
                if kind in area.forbids and area.meets_copper(item):
                    name = f" {area.name}" if area.name else ""
                    found.append(
                        Conflict("in_keepout", f"A new {kind[:-1]} is in rule area{name}.", None)
                    )
    return found


def smallest_gap(board: BoardDoc, made: list[Node]) -> float | None:
    """The smallest distance from the new copper to copper of another net."""
    everything = CopperMap(board)
    best = math.inf
    for node in made:
        for item in copper_of(board, node, everything.copper):
            for other in everything.near(item.box.grown(2)):
                if other.node is item.node or other.nets & item.nets:
                    continue
                for layer in item.shapes.keys() & other.shapes.keys():
                    best = min(best, gap(item.shapes[layer], other.shapes[layer], 2))
    return round(best, 4) if math.isfinite(best) else None
