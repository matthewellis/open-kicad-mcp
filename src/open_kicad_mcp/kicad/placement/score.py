# SPDX-License-Identifier: Apache-2.0
"""The placement score (A-PLC-01): hard failures, deductions and what could not be settled."""

from __future__ import annotations

import math
import re
from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass, field
from typing import Literal

from ..board import Box
from ..board.geometry import Point
from ..libraries import natural_key
from .parts import Layout, Part, area, overlaps

Verdict = Literal["hard_fail", "needs_evidence", "outline_missing", "outline_unproven", "pass"]
Pair = frozenset[str]
OutlineShape = Literal["rectangular", "unproven", "missing"]

#: Points per finding, and the most that one kind can cost.
_COSTS = {
    "courtyard_overlap": (20, 40),
    "outside_outline": (20, 40),
    "connector_edge": (15, 30),
    "decoupling": (15, 30),
}
_CONNECTOR_EDGE_MM = 10.0
#: Nets with more parts than this say nothing about which IC a capacitor serves.
MAX_FANOUT = 8
_LIMITS_MM = {100.0: 2.5, 1000.0: 5.0, 10_000.0: 10.0}  # by nanofarads


def prefix_of(reference: str) -> str:
    return re.match(r"[A-Za-z]*", reference).group()  # type: ignore[union-attr]


def is_ground(net: str) -> bool:
    name = re.sub(r"[-_]", "", net.strip().removeprefix("/").upper())
    return name in ("0", "0V") or name.startswith(("GND", "VSS")) or name.endswith("GND")


def is_unconnected(net: str) -> bool:
    return not net or net.upper() == "NC" or net.lower().startswith("unconnected")


def decoupling_limit(value: str) -> float | None:
    """How far from its IC a capacitor of this value may be."""
    text = value.strip().lower().replace("µ", "u").replace("μ", "u")
    match = re.match(r"(\d*\.?\d+)\s*([nu])f?(?![a-z0-9.])", text)
    if match is None:
        return None
    return _LIMITS_MM.get(round(float(match[1]) * (1000 if match[2] == "u" else 1), 6))


@dataclass
class DrcEvidence:
    """What KiCad's DRC reported about this content, by reference."""

    overlaps: set[Pair]
    edge: set[str]


@dataclass
class Finding:
    kind: str
    references: list[str]
    detail: str
    evidence: Literal["drc", "geometry"] | None = None


@dataclass
class Association:
    reference: str
    value: str
    ic: str
    qualifying_net: str
    net_reference_count: int
    distance: float
    limit: float
    status: Literal["within_limit", "interface_filter", "too_far"]


@dataclass
class Score:
    verdict: Verdict
    score: int
    outline_shape: OutlineShape
    hard_failures: list[Finding] = field(default_factory=list[Finding])
    deductions: list[tuple[int, Finding]] = field(default_factory=list[tuple[int, Finding]])
    cleared: list[tuple[list[str], float]] = field(default_factory=list[tuple[list[str], float]])
    needs_evidence: list[Finding] = field(default_factory=list[Finding])
    connector_edges: list[tuple[str, float]] = field(default_factory=list[tuple[str, float]])
    associations: list[Association] = field(default_factory=list[Association])
    #: Reference, value and reason.
    unproven_caps: list[tuple[str, str, str]] = field(default_factory=list[tuple[str, str, str]])
    #: Reference, value, connector, its distance and the limit.
    filter_caps: list[tuple[str, str, str, float, float]] = field(
        default_factory=list[tuple[str, str, str, float, float]]
    )


def box_distance(box: Box, p: Point) -> float:
    """From a point to a box; 0 inside it."""
    dx = max(box.x_min - p[0], 0, p[0] - box.x_max)
    dy = max(box.y_min - p[1], 0, p[1] - box.y_max)
    return math.hypot(dx, dy)


def inside(outer: Box, inner: Box) -> bool:
    grown = outer.grown(1e-6)
    return (
        inner.x_min >= grown.x_min
        and inner.y_min >= grown.y_min
        and inner.x_max <= grown.x_max
        and inner.y_max <= grown.y_max
    )


def board_region(layout: Layout) -> tuple[Box | None, OutlineShape]:
    """The outline as a box when it is proven to be one, and what it looks like."""
    shape = layout.board.outline.shape
    return (layout.board.outline_box() if shape == "rectangular" else None), shape


def has_open_question(layout: Layout) -> bool:
    """Whether the boxes alone leave something that DRC can settle."""
    region, _ = board_region(layout)
    return any(overlaps(layout.parts)) or any(
        region is not None and not p.is_point and not inside(region, p.box) for p in layout.parts
    )


def score_layout(layout: Layout, drc: DrcEvidence | None = None) -> Score:
    region, shape = board_region(layout)
    result = Score("pass", 100, shape)
    failures = _overlap_findings(layout, drc, result)
    if region is not None:
        failures += _outside_findings(layout, region, drc, result)
    result.hard_failures = failures
    found = list(failures)
    if region is not None:
        found += _connector_findings(layout, region, result)
    found += _decoupling_findings(layout, result)

    spent: dict[str, int] = defaultdict(int)
    for finding in found:
        points, most = _COSTS[finding.kind]
        points = min(points, most - spent[finding.kind])
        spent[finding.kind] += points
        result.deductions.append((points, finding))
    result.score = max(0, 100 - sum(spent.values()))
    if failures:
        result.verdict = "hard_fail"
    elif result.needs_evidence:
        result.verdict = "needs_evidence"
    elif region is None:
        result.verdict = "outline_missing" if shape == "missing" else "outline_unproven"
    return result


def _ordered(references: Iterable[str]) -> list[str]:
    return sorted(references, key=natural_key)


def _overlap_findings(layout: Layout, drc: DrcEvidence | None, result: Score) -> list[Finding]:
    found: list[Finding] = []
    left = set(drc.overlaps) if drc is not None else set[Pair]()
    for a, b, shared in overlaps(layout.parts):
        names = [a.reference, b.reference]
        size = round(area(shared), 4)
        pair = frozenset(names)
        if drc is not None and pair not in drc.overlaps:
            result.cleared.append((names, size))
            continue
        left.discard(pair)
        detail = f"The courtyard boxes of {a.reference} and {b.reference} share {size} mm²."
        evidence = "geometry" if drc is None else "drc"
        found.append(Finding("courtyard_overlap", names, detail, evidence))
    for pair in sorted(map(_ordered, left)):
        detail = (
            f"DRC reports the courtyards of {' and '.join(pair)} although their boxes are free."
        )
        found.append(Finding("courtyard_overlap", pair, detail, "drc"))
    return found


def _outside_findings(
    layout: Layout, region: Box, drc: DrcEvidence | None, result: Score
) -> list[Finding]:
    found: list[Finding] = []
    for part in layout.parts:
        if part.is_point or inside(region, part.box):
            continue
        name = part.reference
        pads = part.pad_box
        if pads is not None and not inside(region, pads):
            # DRC does not report a pad that is wholly off the board, so this needs no proof.
            found.append(
                Finding("outside_outline", [name], f"{name} has pads off the board.", "geometry")
            )
        elif drc is None:
            detail = f"The courtyard of {name} passes the board edge, but its pads do not."
            result.needs_evidence.append(Finding("outside_outline", [name], detail))
        elif name in drc.edge:
            found.append(
                Finding("outside_outline", [name], f"DRC reports {name} at the edge.", "drc")
            )
    return found


def _connector_findings(layout: Layout, region: Box, result: Score) -> list[Finding]:
    found: list[Finding] = []
    for part in layout.parts:
        if prefix_of(part.reference) != "J":
            continue
        x, y = part.box.center
        distance = min(
            abs(x - region.x_min),
            abs(region.x_max - x),
            abs(y - region.y_min),
            abs(region.y_max - y),
        )
        distance = round(distance, 3)
        result.connector_edges.append((part.reference, distance))
        if distance > _CONNECTOR_EDGE_MM:
            detail = f"{part.reference} is {distance} mm from the nearest board edge."
            found.append(Finding("connector_edge", [part.reference], detail))
    return found


def _decoupling_findings(layout: Layout, result: Score) -> list[Finding]:
    members: dict[str, dict[str, Part]] = defaultdict(dict)
    both_faces: set[tuple[str, str]] = set()
    for part in layout.parts:
        for pad, net in part.net_pads():
            members[net][part.reference] = part
            if {"F.Cu", "B.Cu"} <= pad.layers:
                both_faces.add((part.reference, net))
    found: list[Finding] = []
    for cap in layout.parts:
        limit = decoupling_limit(cap.value) if prefix_of(cap.reference) == "C" else None
        if limit is None:
            continue
        nets = {net for _, net in cap.net_pads()}
        association = _associate(cap, limit, nets, members)
        if isinstance(association, str):
            result.unproven_caps.append((cap.reference, cap.value, association))
            continue
        result.associations.append(association)
        if association.status == "within_limit":
            continue
        connector = _connector_of(cap, limit, nets, members, both_faces)
        if connector is not None:
            association.status = "interface_filter"
            result.filter_caps.append((cap.reference, cap.value, *connector, limit))
            continue
        detail = (
            f"{cap.reference} ({cap.value}) is {association.distance} mm from {association.ic}; "
            f"the limit is {limit} mm."
        )
        found.append(Finding("decoupling", [cap.reference, association.ic], detail))
    return found


def _associate(
    cap: Part, limit: float, nets: set[str], members: dict[str, dict[str, Part]]
) -> Association | str:
    if not nets:
        return "no_nets"
    live = [net for net in nets if not is_ground(net)]
    if not live:
        return "ground_only"
    qualifying = [net for net in live if len(members[net]) <= MAX_FANOUT]
    if not qualifying:
        return "fanout_exceeded"
    candidates = [
        (len(members[net]), net, part)
        for net in qualifying
        for part in members[net].values()
        if prefix_of(part.reference) == "U"
    ]
    if not candidates:
        return "no_ic_on_net"
    smallest = min((count, net) for count, net, _ in candidates)
    distance, _, ic = min(
        (round(box_distance(part.box, cap.box.center), 3), natural_key(part.reference), i)
        for i, (count, net, part) in enumerate(candidates)
        if (count, net) == smallest
    )
    count, net, part = candidates[ic]
    status = "within_limit" if distance <= limit else "too_far"
    return Association(
        cap.reference, cap.value, part.reference, net, count, distance, limit, status
    )


def _connector_of(
    cap: Part,
    limit: float,
    nets: set[str],
    members: dict[str, dict[str, Part]],
    both_faces: set[tuple[str, str]],
) -> tuple[str, float] | None:
    """The connector whose pins a filter capacitor sits on."""
    found: list[tuple[float, list[tuple[int, int, str]], str]] = []
    for part in members[min(nets)].values():
        name = part.reference
        if prefix_of(name) != "J" or not all(name in members[net] for net in nets):
            continue
        if part.side != cap.side and not all((name, net) in both_faces for net in nets):
            continue
        distance = round(box_distance(part.box, cap.box.center), 3)
        if distance <= limit:
            found.append((distance, natural_key(name), name))
    return (min(found)[2], min(found)[0]) if found else None


def new_failures(before: Score, after: Score) -> list[Finding]:
    """The hard failures that a plan would add."""
    old = {(f.kind, *f.references) for f in before.hard_failures}
    return [f for f in after.hard_failures if (f.kind, *f.references) not in old]
