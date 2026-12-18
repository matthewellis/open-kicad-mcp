# SPDX-License-Identifier: Apache-2.0
"""replicate_layout: KiCad's Repeat Layout for multichannel designs (A-INV-PLC-01)."""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, field
from typing import Annotated, Any, Literal

from pydantic import Field, model_validator

from open_kicad_mcp.kicad.board import BoardDoc, BoardEdit, Facts, Point, facts_of, item_id
from open_kicad_mcp.kicad.board.footprint_model import flip_layer
from open_kicad_mcp.kicad.board.footprints import flip_footprint, require_flip
from open_kicad_mcp.kicad.board.items import is_locked
from open_kicad_mcp.kicad.board.routing import ZONE, create
from open_kicad_mcp.kicad.board.schemas import ExpectedRevision
from open_kicad_mcp.kicad.libraries import natural_key
from open_kicad_mcp.kicad.placement.channels import (
    COPPER,
    GRAPHICS,
    TEXT,
    Channel,
    Match,
    MatchMode,
    Transform,
    area_channel,
    inside,
    items_in,
    match_parts,
    moved_copy,
    net_map,
    net_mismatches,
    node_points,
    sheet_channel,
    sibling_sheets,
    zone_is_rule_area,
)
from open_kicad_mcp.kicad.placement.parts import Layout, Part
from open_kicad_mcp.server import ToolContext
from open_kicad_mcp.toolsets import Record, ToolInput

from .common import (
    BlockingReason,
    Plan,
    PlannerInput,
    ScoredPlan,
    bad,
    finish_plan,
    pick,
    run_planner,
)

Side = Literal["F", "B"]
CopyKind = Literal["placement", "routing", "zones", "graphics", "text", "rule_areas"]
_SAME_MM = 0.001
_EDGE = "Edge.Cuts"


class ChannelInput(ToolInput):
    """One of sheet, rule_area or references."""

    sheet: str | None = Field(None, min_length=1, description="A sheet instance path, as /ch1/.")
    rule_area: str | None = Field(None, min_length=1, description="A rule area's name or UUID.")
    references: Annotated[list[str] | None, Field(min_length=1)] = None

    @model_validator(mode="after")
    def _one(self) -> ChannelInput:
        given = [v for v in (self.sheet, self.rule_area, self.references) if v is not None]
        if len(given) != 1:
            raise ValueError("give exactly one of sheet, rule_area and references")
        return self


class Anchor(ToolInput):
    source_reference: str = Field(min_length=1)
    target_reference: str = Field(min_length=1)


class ReplicateLayoutInput(PlannerInput):
    source: ChannelInput
    targets: Annotated[
        list[ChannelInput] | None,
        Field(min_length=1, description="Default: every other instance of the source's sheet."),
    ] = None
    copying: Annotated[list[CopyKind], Field(alias="copy", min_length=1)] = ["placement", "routing"]
    anchor: Anchor | None = Field(
        None, description="Default: the source's lowest reference and its counterpart."
    )
    match: MatchMode = "sheet_path_then_topology"
    other_items: Literal["keep", "remove"] = Field(
        "keep", description="What else is in a target's area: its tracks of other nets, drawings."
    )
    include_locked_targets: bool = False
    net_check: bool = True
    expected_revision: ExpectedRevision = None


class Matched(Record):
    source_ref: str
    target_ref: str
    method: Literal["sheet_path", "topology"]


class TargetMove(Record):
    reference: str
    x: float
    y: float
    rotation: float
    side: Side


class Counts(Record):
    tracks: int = 0
    arcs: int = 0
    vias: int = 0
    zones: int = 0
    graphics: int = 0
    text: int = 0
    rule_areas: int = 0


class RemovedItem(Record):
    uuid: str
    type: str
    net: str | None
    layer: str | None


class Conflict(Record):
    code: str
    detail: str
    net: str | None = None


class TargetPlan(Record):
    target: str
    matched: list[Matched]
    unmatched_source: list[str]
    unmatched_target: list[str]
    moves: list[TargetMove]
    skipped_locked: list[str]
    added: Counts
    removed: Counts
    removed_items: list[RemovedItem]
    net_map: dict[str, str]
    conflicts: list[Conflict]


class ReplicatePlan(Record):
    source: str
    targets: list[TargetPlan]


class ReplicateLayoutOutput(ScoredPlan):
    plan: ReplicatePlan


# Channels ---------------------------------------------------------------------------------------


def _channel(layout: Layout, spec: ChannelInput, field_name: str) -> Channel:
    if spec.sheet is not None:
        found = sheet_channel(layout, spec.sheet)
        if found is None:
            raise bad(f"{field_name}.sheet", "unknown_sheet", f"No footprints in {spec.sheet}.")
        return found
    if spec.rule_area is not None:
        zone = _rule_area(layout.board, spec.rule_area, field_name)
        facts = ZONE.read(zone)
        return area_channel(layout, facts["outline"], facts["name"] or item_id(zone) or "")
    assert spec.references is not None
    parts = pick(layout, spec.references, f"{field_name}.references")
    return Channel(",".join(spec.references), parts)


def _rule_area(board: BoardDoc, name: str, field_name: str) -> Any:
    zones = [z for z in board.root.find_all("zone") if zone_is_rule_area(z)]
    found = [z for z in zones if name in (ZONE.read(z)["name"], item_id(z))]
    if len(found) != 1:
        why = "No" if not found else "More than one"
        raise bad(f"{field_name}.rule_area", "unknown_rule_area", f"{why} rule area {name!r}.")
    return found[0]


def _targets(layout: Layout, args: ReplicateLayoutInput, source: Channel) -> list[Channel]:
    if args.targets is not None:
        return [_channel(layout, t, f"targets.{i}") for i, t in enumerate(args.targets)]
    sheet = args.source.sheet
    if args.source.rule_area is not None:
        zone = _rule_area(layout.board, args.source.rule_area, "source")
        placement = ZONE.read(zone)["placement"] or {}
        sheet = placement.get("source") if placement.get("source_type") == "sheet" else None
    if sheet is None:
        raise bad("targets", "targets_required", "Name the targets of this source.")
    others = sibling_sheets(layout, sheet)
    if not others:
        raise bad("source", "sheet_not_reused", f"No other instance of the sheet of {sheet}.")
    found = [sheet_channel(layout, name) for name in others]
    return [c for c in found if c is not None and c.parts != source.parts]


# Planning ---------------------------------------------------------------------------------------


@dataclass
class _Target:
    """One target's plan, with what apply needs."""

    channel: Channel
    matches: list[Match]
    carry: Transform | None
    nets: dict[str, str]
    moves: list[tuple[Part, Point, float, Side]] = field(default_factory=list[Any])
    locked: list[str] = field(default_factory=list[str])
    unmatched_source: list[str] = field(default_factory=list[str])
    add: list[tuple[str, Any]] = field(default_factory=list[Any])
    remove: list[Any] = field(default_factory=list[Any])
    conflicts: list[Conflict] = field(default_factory=list[Conflict])
    blocking: list[BlockingReason] = field(default_factory=list[BlockingReason])


def _signature(facts: Facts) -> tuple[object, ...]:
    points = sorted(
        (round(p[0], 3), round(p[1], 3))
        for name in ("start", "mid", "end", "position")
        if (p := facts.get(name)) is not None
    )
    sizes = tuple(facts.get(n) for n in ("layer", "start_layer", "end_layer", "width", "diameter"))
    return facts["type"], facts.get("net"), sizes, tuple(points)


def _moved_facts(facts: Facts, carry: Transform, net: str | None, inner: int) -> Facts:
    change = {k: carry.point(facts[k]) for k in ("start", "mid", "end", "position") if k in facts}
    result = {**facts, **change, "net": net, "locked": False}
    if carry.mirror:
        for name in ("layer", "start_layer", "end_layer"):
            if name in result:
                result[name] = flip_layer(result[name], inner)
        if "start_layer" in result:
            result["start_layer"], result["end_layer"] = result["end_layer"], result["start_layer"]
    return result


def _plan_target(
    board: BoardDoc,
    args: ReplicateLayoutInput,
    source: Channel,
    target: Channel,
) -> _Target:
    matches = match_parts(source, target, args.match)
    nets, clashing = net_map(matches)
    result = _Target(target, matches, None, nets)
    result.conflicts += [
        Conflict(code="unmapped_net", detail=f"{n} meets several nets in {target.name}.", net=n)
        for n in clashing
    ]
    anchor = _anchor(args, source, target, matches)
    if anchor is None:
        detail = f"No footprint of {source.name} has a counterpart in {target.name}."
        result.blocking.append(
            BlockingReason(code="unmatched_footprints", references=[], detail=detail)
        )
        return result
    carry = result.carry = Transform.between(*anchor)
    copying = set(args.copying)
    for m in matches:
        if "placement" not in copying:
            break
        if m.target.locked and not args.include_locked_targets:
            result.locked.append(m.target.reference)
            continue
        position = carry.point(m.source.position)
        result.moves.append(
            (m.target, position, carry.rotation(m.source.rotation), carry.side(m.source.side))
        )
    unmatched = result.unmatched_source = _unmatched(source.parts, [m.source for m in matches])
    if "routing" in copying and unmatched:
        detail = f"No counterpart in {target.name} for {', '.join(unmatched)}."
        result.blocking.append(
            BlockingReason(code="unmatched_footprints", references=unmatched, detail=detail)
        )
    _plan_items(board, args, source, result)
    return result


def _unmatched(parts: list[Part], matched: list[Part]) -> list[str]:
    seen = {id(p) for p in matched}
    return sorted((p.reference for p in parts if id(p) not in seen), key=natural_key)


def _anchor(
    args: ReplicateLayoutInput, source: Channel, target: Channel, matches: list[Match]
) -> tuple[Part, Part] | None:
    if args.anchor is None:
        if not matches:
            return None
        first = min(matches, key=lambda m: natural_key(m.source.reference))
        return first.source, first.target
    pair = []
    for channel, reference, name in (
        (source, args.anchor.source_reference, "source_reference"),
        (target, args.anchor.target_reference, "target_reference"),
    ):
        found = [p for p in channel.parts if p.reference == reference]
        if not found:
            raise bad(f"anchor.{name}", "not_in_channel", f"{reference} is not in {channel.name}.")
        pair.append(found[0])
    return pair[0], pair[1]


def _plan_items(
    board: BoardDoc, args: ReplicateLayoutInput, source: Channel, plan: _Target
) -> None:
    carry = plan.carry
    assert carry is not None
    inner = len(board.layers.copper) - 2
    here, there = source.region(), [carry.point(p) for p in source.region()]
    copying = set(args.copying)
    wanted: list[tuple[str, Any]] = []
    if "routing" in copying:
        bad_nets = {c.net for c in plan.conflicts}
        for node in items_in(board, COPPER, here):
            facts = facts_of(node)
            net = facts.get("net")
            if net in bad_nets or (net and net not in plan.nets):
                continue
            wanted.append(("copper", _moved_facts(facts, carry, plan.nets.get(net or ""), inner)))
        if args.net_check:
            copied = {f["net"] for _, f in wanted}
            wrong = [n for n in net_mismatches(plan.matches, plan.nets) if plan.nets[n] in copied]
            if wrong:
                detail = (
                    f"These nets connect other pads in {plan.channel.name}: {', '.join(wrong)}."
                )
                plan.blocking.append(
                    BlockingReason(code="net_mismatch", references=[], detail=detail)
                )
    zones = [z for z in board.root.find_all("zone") if inside(node_points(z), here)]
    for zone in sorted(zones, key=lambda z: item_id(z) or ""):
        facts = ZONE.read(zone)
        kind = "rule_areas" if facts["keepouts"] is not None else "zones"
        if kind not in copying or facts["placement"]:
            continue
        net = facts["net"]
        if net and net not in plan.nets:
            continue
        moved = {
            **{k: v for k, v in facts.items() if k not in ("type", "filled")},
            "outline": [carry.point(p) for p in facts["outline"]],
            "cutouts": [[carry.point(p) for p in ring] for ring in facts["cutouts"]],
            "net": plan.nets.get(net) if net else None,
            "locked": False,
        }
        if carry.mirror:
            moved["layers"] = sorted({flip_layer(n, inner) for n in facts["layers"]})
        wanted.append((kind, moved))
    for kind, heads in (("graphics", GRAPHICS), ("text", TEXT)):
        if kind not in copying:
            continue
        for node in items_in(board, heads, here):
            if node.value_of("layer") == _EDGE:
                continue
            if carry.mirror:
                plan.conflicts.append(
                    Conflict(
                        code="mirrored_not_copied",
                        detail=f"A {node.head} is not mirrored to the other side.",
                    )
                )
                continue
            if node.head == "gr_rect" and round(carry.turn) % 90:
                plan.conflicts.append(
                    Conflict(code="not_turnable", detail="A rectangle cannot turn by this angle.")
                )
                continue
            key = f"{board.revision}/{item_id(node)}/{plan.channel.name}"
            wanted.append((kind, moved_copy(node, carry, key=key, inner=inner)))
    _settle(board, args, plan, wanted, there)


def _settle(
    board: BoardDoc,
    args: ReplicateLayoutInput,
    plan: _Target,
    wanted: list[tuple[str, Any]],
    there: list[Point],
) -> None:
    """Keep what is already in place, remove the target's old copper, add the rest."""
    copper_wanted = [f for kind, f in wanted if kind == "copper"]
    signatures = Counter(_signature(f) for f in copper_wanted)
    target_nets = {n for p in plan.channel.parts for n in p.nets if n}
    replaced = set(plan.nets.values()) if "routing" in args.copying else set()
    for node in items_in(board, COPPER, there):
        facts = facts_of(node)
        key = _signature(facts)
        if signatures[key]:
            signatures[key] -= 1  # already there: neither removed nor added
            continue
        net = facts.get("net")
        if net in replaced or (args.other_items == "remove" and net not in target_nets):
            plan.remove.append(node)
    if args.other_items == "remove":
        for node in items_in(board, (*GRAPHICS, *TEXT), there):
            if node.value_of("layer") != _EDGE:
                plan.remove.append(node)
    kept = Counter(_signature(f) for f in copper_wanted) - signatures
    for kind, item in wanted:
        if kind == "copper" and kept[_signature(item)]:
            kept[_signature(item)] -= 1
            continue
        plan.add.append((kind, item))
    locked = [n for n in plan.remove if is_locked(n)]
    if locked:
        detail = f"{len(locked)} items in {plan.channel.name} that would be replaced are locked."
        plan.blocking.append(BlockingReason(code="locked_item", references=[], detail=detail))


def _count(items: list[tuple[str, Any]]) -> Counts:
    found = Counter[str]()
    for kind, item in items:
        if kind == "copper":
            found[{"track": "tracks", "arc": "arcs", "via": "vias"}[item["type"]]] += 1
        else:
            found[kind] += 1
    return Counts(**found)


def _removed_counts(nodes: list[Any]) -> Counts:
    names = {"segment": "tracks", "arc": "arcs", "via": "vias"}
    found = Counter[str]()
    for node in nodes:
        found[names.get(node.head, "text" if node.head in TEXT else "graphics")] += 1
    return Counts(**found)


async def replicate_layout(args: ReplicateLayoutInput, ctx: ToolContext) -> ReplicateLayoutOutput:
    if args.source.references is not None and args.targets is None:
        raise bad("targets", "targets_required", "A references source needs its targets.")
    planned: list[list[_Target]] = []

    def planner(board: BoardDoc) -> Plan:
        layout = Layout.read(board)
        source = _channel(layout, args.source, "source")
        targets = _targets(layout, args, source)
        mine = {id(p) for p in source.parts}
        for target in targets:
            if any(id(p) in mine for p in target.parts):
                raise bad(
                    "targets",
                    "target_is_source",
                    f"{target.name} shares footprints with the source.",
                )
        plans = [_plan_target(board, args, source, t) for t in targets]
        planned.append(plans)
        moves = {p.uuid: (position, turn) for t in plans for p, position, turn, _ in t.moves}
        blocking = [b for t in plans for b in t.blocking]
        details = {"source": source.name, "targets": [_record(t) for t in plans]}
        return finish_plan(layout, moves, blocking, details)

    def apply(_: ToolContext, edit: BoardEdit, __: Plan) -> None:
        flips = [p for t in planned[-1] for p, _, _, side in t.moves if side != p.side]
        if flips and edit.live:
            require_flip(edit.version)
        for part in flips:
            flip_footprint(edit, part.node)
        edit.delete([n for t in planned[-1] for n in t.remove])
        for target in planned[-1]:
            for part, position, turn, _side in target.moves:
                locked = is_locked(part.node)
                if locked:
                    edit.update(part.node, {"locked": False})
                edit.update(part.node, {"position": position, "rotation": turn})
                if locked:
                    edit.update(part.node, {"locked": True})
            for kind, item in target.add:
                if kind in ("graphics", "text"):
                    edit.add(item)
                else:
                    name = "zone" if kind in ("zones", "rule_areas") else item["type"]
                    facts = {k: v for k, v in item.items() if k != "type"}
                    create(edit, name, facts, ctx.warn)

    settings = args.model_dump(
        exclude={"dry_run", "expected_plan_revision", "expected_revision", "board_source"}
    )
    plan, fields, _ = await run_planner(ctx, args, "replicate_layout", settings, planner, apply)
    result = ReplicatePlan(source=plan.details["source"], targets=plan.details["targets"])
    return ReplicateLayoutOutput(plan=result, **fields)


def _record(t: _Target) -> TargetPlan:
    return TargetPlan(
        target=t.channel.name,
        matched=[
            Matched(source_ref=m.source.reference, target_ref=m.target.reference, method=m.method)
            for m in t.matches
        ],
        unmatched_source=t.unmatched_source,
        unmatched_target=_unmatched(t.channel.parts, [m.target for m in t.matches]),
        moves=[
            TargetMove(
                reference=p.reference, x=round(x, 4), y=round(y, 4), rotation=round(r, 3), side=side
            )  # type: ignore[arg-type]
            for p, (x, y), r, side in t.moves
        ],
        skipped_locked=t.locked,
        added=_count(t.add),
        removed=_removed_counts(t.remove),
        removed_items=[
            RemovedItem(
                uuid=item_id(n) or "",
                type=n.head,
                net=facts_of(n).get("net") if n.head in ("segment", "arc", "via") else None,
                layer=n.value_of("layer"),
            )
            for n in t.remove
        ],
        net_map=dict(sorted(t.nets.items(), key=lambda row: natural_key(row[0]))),
        conflicts=t.conflicts,
    )
