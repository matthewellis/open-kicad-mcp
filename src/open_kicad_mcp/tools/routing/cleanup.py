# SPDX-License-Identifier: Apache-2.0
"""cleanup_tracks: find and remove routing debris (A-INV-RTE-01)."""

from __future__ import annotations

import math
from collections import Counter
from collections.abc import Iterator
from typing import Annotated, Literal

from pydantic import Field

from open_kicad_mcp.kicad.board import BoardDoc, BoardEdit, facts_of, is_locked, item_id
from open_kicad_mcp.kicad.board.connectivity import islands
from open_kicad_mcp.kicad.board.contact import (
    TOUCH_MM,
    Copper,
    CopperMap,
    Shape,
    Stroke,
    gap,
    inside,
    point_segment_distance,
)
from open_kicad_mcp.kicad.board.geometry import Box, Point
from open_kicad_mcp.kicad.board.routing import create, resolve_net, update
from open_kicad_mcp.kicad.board.schemas import BoardEditOutput
from open_kicad_mcp.kicad.sexpr import Node
from open_kicad_mcp.server import ToolContext
from open_kicad_mcp.toolsets import Record

from .common import TRACKS, PlanInput, Row, carry_out_plan, row_of

Check = Literal[
    "shorts", "redundant_vias", "dangling_tracks", "zero_length", "track_in_pad", "merge_collinear"
]
CHECKS: tuple[Check, ...] = (
    "shorts",
    "redundant_vias",
    "dangling_tracks",
    "zero_length",
    "track_in_pad",
    "merge_collinear",
)
_NM = 1e-6
_PARALLEL_RAD = 1e-6


class CleanupTracksInput(PlanInput):
    checks: Annotated[
        list[Check] | None,
        Field(description="What to look for. Default: all except shorts."),
    ] = None
    nets: Annotated[list[str] | None, Field(description="Only these nets. Default: all.")] = None
    include_locked: Annotated[
        bool, Field(description="Also remove locked items; otherwise they are only reported.")
    ] = False


class CleanupPlan(Record):
    findings: Annotated[
        list[Row],
        Field(description="{check, uuids, net, layer, position, action: delete|merge|keep_locked}"),
    ]
    counts: Annotated[dict[str, int], Field(description="Findings per check.")]


class CleanupTracksOutput(BoardEditOutput):
    dry_run: bool
    plan: CleanupPlan
    plan_revision: str
    deleted: list[Row]
    merged: Annotated[list[Row], Field(description="{removed_uuids, new_uuid}")]


def _key(p: Point) -> tuple[int, int]:
    return round(p[0] / _NM), round(p[1] / _NM)


def _depth(stroke: Stroke, p: Point) -> float:
    """How far ``p`` lies inside ``stroke``; negative outside."""
    edge = min(point_segment_distance(p, a, b) for a, b in stroke.sides)
    if stroke.filled and len(stroke.points) > 2 and inside(p, stroke.points):
        return stroke.radius + edge
    return stroke.radius - edge


def _within(ends: tuple[Point, Point], half: float, shape: Shape) -> bool:
    """Whether the capsule of a straight track lies inside one (convex) stroke of ``shape``."""
    return any(all(_depth(s, p) >= half - _NM for p in ends) for s in shape)


class _Survey:
    """The board's copper with what the plan has already removed."""

    def __init__(self, board: BoardDoc) -> None:
        self.board = board
        self.map = CopperMap(board)
        self.islands, unfilled = islands(board)
        self.unfilled = [facts_of(z) for z in unfilled]
        self.gone: set[int] = set()
        self.own: dict[int, list[Copper]] = {}
        for item in self.map.items:
            self.own.setdefault(id(item.node), []).append(item)

    def near(
        self, box: Box, net: str | None, skip: Node, any_net: bool = False
    ) -> Iterator[Copper]:
        for other in self.map.near(box.grown(TOUCH_MM)):
            if other.node is skip or id(other.node) in self.gone:
                continue
            if any_net or net in other.nets:
                yield other

    def joined(
        self, shape: Shape, layer: str, net: str | None, skip: Node, any_net: bool = False
    ) -> bool:
        """Whether copper of ``net`` (or any) other than ``skip`` touches ``shape`` on ``layer``."""
        box = Box.union(s.box for s in shape)
        assert box is not None
        for other in self.near(box, net, skip, any_net):
            if layer in other.shapes and gap(shape, other.shapes[layer], 1) <= TOUCH_MM:
                return True
        for island in self.islands:
            if (any_net or island.net == net) and island.layer == layer and island.touches(shape):
                return True
        point = shape[0].points[0]
        return any(
            (any_net or z["net"] == net) and layer in z["layers"] and inside(point, z["outline"])
            for z in self.unfilled
        )


class _Plan:
    def __init__(self, edit: BoardEdit, args: CleanupTracksInput) -> None:
        self.edit = edit
        self.args = args
        board = edit.board
        self.nets = (
            None if args.nets is None else {resolve_net(board, n, field="nets") for n in args.nets}
        )
        self.survey = _Survey(board)
        self.findings: list[Row] = []
        self.reported: set[int] = set()
        self.tracks = [n for n in board.items() if n.head in TRACKS and self.mine(n)]
        self.vias = [n for n in board.items() if n.head == "via" and self.mine(n)]

    def mine(self, node: Node) -> bool:
        return self.nets is None or self.edit.board.net_of(node) in self.nets

    def live(self, nodes: list[Node]) -> list[Node]:
        return [n for n in nodes if id(n) not in self.survey.gone and id(n) not in self.reported]

    def find(self, check: str, nodes: list[Node], position: Point, **more: object) -> bool:
        """Record a finding; whether its items go."""
        locked = any(is_locked(n) for n in nodes) and not self.args.include_locked
        facts = facts_of(nodes[0])
        action = "keep_locked" if locked else ("merge" if check == "merge_collinear" else "delete")
        self.findings.append(
            {
                "check": check,
                "uuids": [item_id(n) for n in nodes],
                "net": self.edit.board.net_of(nodes[0]),
                "layer": facts.get("layer"),
                "position": {"x": round(position[0], 6), "y": round(position[1], 6)},
                "action": action,
                **more,
            }
        )
        for node in nodes:
            (self.survey.gone if not locked else self.reported).add(id(node))
        return not locked

    # Checks -------------------------------------------------------------------------------------

    def zero_length(self) -> None:
        for node in self.live(self.tracks):
            f = facts_of(node)
            points = [f["start"], f["end"], *([f["mid"]] if "mid" in f else [])]
            if len({_key(p) for p in points}) == 1:  # 1 nm is a length (B19)
                self.find("zero_length", [node], f["start"])

    def track_in_pad(self) -> None:
        survey = self.survey
        for node in self.live([n for n in self.tracks if n.head == "segment"]):
            f = facts_of(node)
            ends, half, layer = (f["start"], f["end"]), f["width"] / 2, f["layer"]
            box = Box.around(ends)
            assert box is not None
            for other in survey.near(box, f["net"], node):
                shape = other.shapes.get(layer)
                if other.kind == "pad" and shape and _within(ends, half, shape):
                    self.find("track_in_pad", [node], f["start"], pad=other.describe())
                    break

    def shorts(self) -> None:
        survey = self.survey
        for node in self.live(self.tracks):
            net = self.edit.board.net_of(node)
            if net is None:
                continue
            others: set[str] = set()
            for item in survey.own.get(id(node), []):
                for other, _ in survey.map.touching(item):
                    if id(other.node) not in survey.gone:
                        others |= {n for n in other.nets if n is not None}
                for layer, shape in item.shapes.items():
                    others |= {
                        i.net
                        for i in survey.islands
                        if i.layer == layer and i.net not in (None, net) and i.touches(shape)
                    }
            if others - {net}:
                start = facts_of(node)["start"]
                self.find("shorts", [node], start, other_nets=sorted(others - {net}))

    def dangling(self) -> bool:
        """One round: tracks with an end that touches nothing; whether any went.

        An end on copper of another net is not dangling: that is a short.
        """
        survey = self.survey
        went = False
        for node in self.live(self.tracks):
            f = facts_of(node)
            for end in (f["start"], f["end"]):
                if not survey.joined((Stroke((end,), 0.0),), f["layer"], f["net"], node, True):
                    went |= self.find("dangling_tracks", [node], end)
                    break
        return went

    def duplicate_vias(self) -> None:
        copper = self.edit.board.layers.copper
        groups: dict[tuple[object, ...], list[Node]] = {}
        for node in self.live(self.vias):
            f = facts_of(node)
            groups.setdefault((f["net"], *_key(f["position"])), []).append(node)
        for nodes in groups.values():

            def span(node: Node) -> tuple[int, int]:
                f = facts_of(node)
                return copper.index(f["start_layer"]), copper.index(f["end_layer"])

            def rank(node: Node) -> tuple[float, float, str]:
                first, last = span(node)
                return (-(last - first), -facts_of(node)["diameter"], item_id(node) or "")

            nodes.sort(key=rank)
            kept = [nodes[0]]
            for node in nodes[1:]:
                first, last = span(node)
                if any(first <= span(k)[1] and span(k)[0] <= last for k in kept):
                    self.find("redundant_vias", [node], facts_of(node)["position"], duplicate=True)
                else:
                    kept.append(node)

    def single_layer_vias(self) -> bool:
        survey = self.survey
        went = False
        for node in self.live(self.vias):
            f = facts_of(node)
            if f["free"]:
                continue
            (item,) = survey.own[id(node)]
            layers = {
                layer
                for layer, shape in item.shapes.items()
                if survey.joined(shape, layer, f["net"], node)
            }
            if len(layers) <= 1:
                went |= self.find("redundant_vias", [node], f["position"], duplicate=False)
        return went

    def collinear(self) -> list[list[Node]]:
        """Chains of straight segments that can become one."""
        survey = self.survey
        ends: dict[tuple[object, ...], list[Node]] = {}
        segments = [n for n in self.live(self.tracks) if n.head == "segment"]
        for node in segments:
            f = facts_of(node)
            for p in (f["start"], f["end"]):
                ends.setdefault((f["layer"], *_key(p)), []).append(node)
        links: dict[int, list[Node]] = {}
        for (layer, *_), pair in ends.items():
            if len(pair) != 2 or not _joins(*pair):
                continue
            a, b = pair
            p = _meeting(a, b)
            dot = (Stroke((p,), 0.0),)
            assert isinstance(layer, str)
            if _third(survey, dot, layer, a, b):
                continue
            links.setdefault(id(a), []).append(b)
            links.setdefault(id(b), []).append(a)
        chains: list[list[Node]] = []
        seen: set[int] = set()
        for node in segments:
            if id(node) in seen or id(node) not in links or len(links[id(node)]) != 1:
                continue
            chain = [node]
            seen.add(id(node))
            while nxt := [n for n in links[id(chain[-1])] if id(n) not in seen]:
                chain.append(nxt[0])
                seen.add(id(nxt[0]))
            chains.append(chain)
        return chains


def _third(survey: _Survey, dot: Shape, layer: str, a: Node, b: Node) -> bool:
    """Whether copper other than ``a`` and ``b`` touches their joint: a pad, via or track."""
    box = dot[0].box.grown(TOUCH_MM)
    for other in survey.map.near(box):
        if other.node in (a, b) or id(other.node) in survey.gone or layer not in other.shapes:
            continue
        if gap(dot, other.shapes[layer], 1) <= TOUCH_MM:
            return True
    return False


def _meeting(a: Node, b: Node) -> Point:
    fa, fb = facts_of(a), facts_of(b)
    return next(
        p for p in (fa["start"], fa["end"]) if _key(p) in {_key(fb["start"]), _key(fb["end"])}
    )


def _joins(a: Node, b: Node) -> bool:
    """Same net, width and layer, and pointing the same way through their shared end."""
    fa, fb = facts_of(a), facts_of(b)
    if (fa["net"], fa["layer"]) != (fb["net"], fb["layer"]):
        return False
    if not math.isclose(fa["width"], fb["width"], abs_tol=1e-9):
        return False
    p = _meeting(a, b)
    far_a = fa["end"] if _key(fa["start"]) == _key(p) else fa["start"]
    far_b = fb["end"] if _key(fb["start"]) == _key(p) else fb["start"]
    if math.dist(far_a, p) <= _NM or math.dist(far_b, p) <= _NM:
        return False
    into = math.atan2(p[1] - far_a[1], p[0] - far_a[0])
    out = math.atan2(far_b[1] - p[1], far_b[0] - p[0])
    return abs((out - into + math.pi) % (2 * math.pi) - math.pi) <= _PARALLEL_RAD


def _outer(chain: list[Node]) -> tuple[Point, Point]:
    """The free ends of a chain of segments."""
    counts = Counter(_key(p) for n in chain for p in (facts_of(n)["start"], facts_of(n)["end"]))
    first, last = facts_of(chain[0]), facts_of(chain[-1])
    start = next(p for p in (first["start"], first["end"]) if counts[_key(p)] == 1)
    end = next(p for p in (last["start"], last["end"]) if counts[_key(p)] == 1)
    return start, end


async def cleanup_tracks(args: CleanupTracksInput, ctx: ToolContext) -> CleanupTracksOutput:
    checks = set(args.checks if args.checks is not None else CHECKS[1:])

    def plan(edit: BoardEdit) -> tuple[CleanupPlan, list[Row], list[Row]]:
        work = _Plan(edit, args)
        if "zero_length" in checks:
            work.zero_length()
        if "track_in_pad" in checks:
            work.track_in_pad()
        if "shorts" in checks:
            work.shorts()
        if "redundant_vias" in checks:
            work.duplicate_vias()
        # Removing a dangling track can leave a via on one layer, and the other way round.
        for _ in range(len(work.tracks) + len(work.vias) + 1):
            went = "dangling_tracks" in checks and work.dangling()
            went |= "redundant_vias" in checks and work.single_layer_vias()
            if not went:
                break
        chains = work.collinear() if "merge_collinear" in checks else []
        merges = [
            (chain, _outer(chain))
            for chain in chains
            if work.find("merge_collinear", chain, _meeting(chain[0], chain[1]))
        ]
        order = {c: i for i, c in enumerate(CHECKS)}
        work.findings.sort(key=lambda f: (order[f["check"]], f["net"] or "", f["uuids"][0] or ""))
        board = edit.board
        chained = {id(n) for c, _ in merges for n in c}
        doomed = [n for n in board.items() if id(n) in work.survey.gone and id(n) not in chained]
        deleted = [row_of(board, n) for n in doomed]
        merged: list[Row] = []
        for node in [*doomed, *(n for c, _ in merges for n in c)]:
            if is_locked(node):
                update(edit, node, {"locked": False})
        edit.delete(doomed)
        for chain, (start, end) in merges:
            f = facts_of(chain[0])
            edit.delete(chain)
            rest = {k: f[k] for k in ("net", "layer", "width")} | {"locked": False}
            new = create(edit, "track", {"start": start, "end": end, **rest})
            merged.append({"removed_uuids": [item_id(n) for n in chain], "new_uuid": item_id(new)})
        counts = Counter(f["check"] for f in work.findings)
        return CleanupPlan(findings=work.findings, counts=dict(counts)), deleted, merged

    done = await carry_out_plan(ctx, args, plan, "cleanup_tracks")
    found, deleted, merged = done.value
    if args.dry_run:
        deleted, merged = [], []
    return CleanupTracksOutput(
        dry_run=args.dry_run,
        plan=found,
        plan_revision=done.fields.pop("plan_revision"),
        deleted=deleted,
        merged=merged,
        **done.fields,
    )
