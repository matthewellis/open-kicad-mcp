# SPDX-License-Identifier: Apache-2.0
"""set_tuning_pattern: length-tuning meanders on existing routing (A-INV-RTE-04, A-INV-RTE-05).

The file route writes KiCad 10's ``(generated (type tuning_pattern) ...)`` object, in the token
form that a sandboxed KiCad 10.0.6 loads and writes back (docs/decision-log.md, 2026-12-18), with
the meander's tracks and arcs as its members. KiCad's API has no tuning-pattern type, so live the
tracks are created in a plain group instead (warning ``generator_not_created``). Live,
``rebuild_all`` selects the generators and runs KiCad's ``regenerateSelected`` action on them, then
reads the patterns back (docs/decision-log.md, 2026-12-19).
"""

from __future__ import annotations

import math
import re
from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Annotated, Any, Literal

from pydantic import Field

from open_kicad_mcp.errors import ErrorKind, OkmError
from open_kicad_mcp.kicad.board import (
    BoardDoc,
    BoardEdit,
    Box,
    Point,
    facts_of,
    item_id,
    read_board,
)
from open_kicad_mcp.kicad.board.access import BoardRead, board_path, edit_board
from open_kicad_mcp.kicad.board.actions import REGENERATE_SELECTED as REGENERATE
from open_kicad_mcp.kicad.board.actions import require_measured, run_on_items
from open_kicad_mcp.kicad.board.contact import (
    CopperMap,
    Shape,
    Stroke,
    gap,
    graphic_shape,
    refuse_contact,
)
from open_kicad_mcp.kicad.board.geometry import snap, snap_point
from open_kicad_mcp.kicad.board.groups import members_of, new_group
from open_kicad_mcp.kicad.board.items import point_of
from open_kicad_mcp.kicad.board.layer_edits import remove_items
from open_kicad_mcp.kicad.board.routing import create
from open_kicad_mcp.kicad.board.schemas import BoardEditInput, BoardEditOutput
from open_kicad_mcp.kicad.custom_rules import Constraint, parse_rules
from open_kicad_mcp.kicad.documents import new_uuid
from open_kicad_mcp.kicad.netclasses import NetClasses
from open_kicad_mcp.kicad.sexpr import Node, build, sym
from open_kicad_mcp.server import ToolContext
from open_kicad_mcp.toolsets import Record, ToolInput

from . import meander as mm
from .common import Row, bad, length_of
from .net_lengths import Measure

Kind = Literal["single", "diff_pair", "skew"]
MODES: dict[str, Kind] = {"single": "single", "diff_pair": "diff_pair", "diff_pair_skew": "skew"}
MODE_OF = {kind: mode for mode, kind in MODES.items()}
#: Suffixes of the two nets of a differential pair, positive first.
PAIRS = (("_P", "_N"), ("+", "-"), ("P", "N"))
GROUP_NAME = "Tuning Pattern"
Positive = Annotated[float, Field(gt=0, allow_inf_nan=False)]


class Target(ToolInput):
    length: Annotated[Positive | None, Field(description="Total net length, mm.")] = None
    delay: Annotated[
        Positive | None, Field(description="Total net delay, ps; KiCad 10 and a tuning profile.")
    ] = None
    skew: Annotated[
        float | None, Field(ge=0, description="Tuned member minus its partner, mm.")
    ] = None
    skew_delay: Annotated[float | None, Field(ge=0, description="The same in ps.")] = None


class SetTuningPatternInput(BoardEditInput):
    action: Literal["create", "update", "delete", "rebuild_all"]
    kind: Kind = "single"
    uuid: Annotated[str | None, Field(description="The pattern, for update and delete.")] = None
    track: Annotated[
        str | None,
        Field(description="create single or skew: the straight segment to meander."),
    ] = None
    pair_tracks: Annotated[
        list[str] | None,
        Field(min_length=2, max_length=2, description="create diff_pair: the P and N segments."),
    ] = None
    target: Annotated[
        Target | None, Field(description="Default: the custom rules' length, skew or delay.")
    ] = None
    tolerance: Annotated[
        float | None, Field(ge=0, description="Default 0.1 mm, or 1 ps for delay targets.")
    ] = None
    spacing: Annotated[
        Positive | None,
        Field(description="Pitch of the parallel runs, mm. Default 3 x the width (of the pair)."),
    ] = None
    min_amplitude: Annotated[Positive | None, Field(description="mm, default 0.2")] = None
    max_amplitude: Annotated[Positive | None, Field(description="mm, default 2")] = None
    corner_style: Literal["chamfer", "round"] | None = None
    corner_radius_ratio: Annotated[
        float | None, Field(ge=0, le=1, description="Fraction of the spacing; default 1.")
    ] = None
    single_sided: Annotated[bool | None, Field(description="Default false, but true for skew.")] = (
        None
    )
    side: Literal["left", "right", "auto"] | None = None
    override_rules: bool = False
    require_generator: Annotated[
        bool, Field(description="Refuse rather than make plain grouped tracks live.")
    ] = False


class Pattern(Record):
    uuid: str | None
    kind: Kind
    nets: list[str]
    target: Row
    achieved_length: float | None = None
    achieved_delay: float | None = None
    achieved_skew: float | None = None
    error: float | None
    status: Literal["tuned", "too_short", "too_long", "blocked"]
    meander_count: int
    amplitude: float
    bbox: Row | None = None


class SetTuningPatternOutput(BoardEditOutput):
    pattern: Pattern | None = None
    rebuilt: list[Pattern] | None = None


# What is tuned --------------------------------------------------------------------------------


@dataclass(frozen=True)
class Line:
    start: Point
    end: Point
    width: float
    layer: str
    net: str


@dataclass
class Settings:
    """The pattern's parameters, from the input or the pattern that is updated."""

    kind: Kind
    target: Row  # one of length, delay, skew, skew_delay; empty for the rule target
    tolerance: float | None
    spacing: float | None
    min_amplitude: float
    max_amplitude: float
    rounded: bool
    ratio: float
    single_sided: bool
    side: str
    override_rules: bool


@dataclass
class Job:
    lines: list[Line]  # the tuned member first; for a pair P then N
    remove: list[Node]
    settings: Settings
    uuid: str | None = None
    partner: str | None = None  # the other net of a skew job


@dataclass
class Aim:
    """The target as a length of the tuned metric, and how to report it."""

    length: float
    tolerance: float
    shown: Row
    base: list[float]  # length of each member's net without its tuned run
    rate: float | None = None  # ps/mm, for delay targets
    base_delay: float | None = None
    partner: float | None = None


@dataclass
class Shaped:
    paths: list[list[mm.Piece]]  # board coordinates, one per member
    lengths: list[float]
    count: int
    amplitude: float
    limited: bool = False


@dataclass
class Outcome:
    pattern: Pattern
    created: list[str] = field(default_factory=list[str])


def _settings(args: SetTuningPatternInput, kind: Kind, stored: Row | None = None) -> Settings:
    old = stored or {}

    def pick(name: str, default: Any) -> Any:
        given = getattr(args, name)
        return given if given is not None else old.get(name, default)

    target = args.target.model_dump(exclude_none=True) if args.target else old.get("target", {})
    if len(target) > 1:
        raise bad("target", "one_target", "Give one of length, delay, skew or skew_delay.")
    if target and (("skew" in target or "skew_delay" in target) != (kind == "skew")):
        raise bad("target", "kind_mismatch", "skew targets go with kind skew, and only they.")
    style = args.corner_style or ("round" if old.get("rounded", True) else "chamfer")
    settings = Settings(
        kind=kind,
        target=target,
        tolerance=pick("tolerance", None),
        spacing=pick("spacing", None),
        min_amplitude=pick("min_amplitude", 0.2),
        max_amplitude=pick("max_amplitude", 2.0),
        rounded=style == "round",
        ratio=pick("corner_radius_ratio", 1.0),
        single_sided=pick("single_sided", kind == "skew"),
        side=pick("side", "auto"),
        override_rules=args.override_rules or bool(old.get("override_rules")),
    )
    if settings.min_amplitude > settings.max_amplitude:
        raise bad("min_amplitude", "out_of_range", "min_amplitude is above max_amplitude.")
    return settings


def _straight(board: BoardDoc, uuid: str, field_name: str) -> tuple[Node, Line]:
    node = board.item(uuid)
    if node is None or node.head not in ("segment", "arc"):
        if node is None:
            raise OkmError(
                ErrorKind.NOT_FOUND, f"There is no track {uuid}.", what="track", uuid=uuid
            )
        raise bad(field_name, "not_a_track", f"{uuid} is a {node.head}, not a track.")
    if node.head == "arc":
        raise bad(field_name, "track_not_straight", "Only a straight segment can be meandered.")
    net = board.net_of(node)
    if not net:
        raise bad(field_name, "no_net", "The segment has no net to tune.")
    line = Line(
        point_of(node, "start"),
        point_of(node, "end"),
        float(node.value_of("width") or 0.25),
        node.value_of("layer") or "",
        net,
    )
    if math.dist(line.start, line.end) <= 1e-6:
        raise bad(field_name, "track_too_short", "The segment has no length.")
    return node, line


def partner_of(board: BoardDoc, net: str) -> str | None:
    """The other net of a differential pair, by KiCad's name suffixes."""
    names = board.net_names()
    for plus, minus in PAIRS:
        for mine, other in ((plus, minus), (minus, plus)):
            if net.endswith(mine) and (found := net[: -len(mine)] + other) in names:
                return found
    return None


def _positive_first(lines: list[Line]) -> list[Line]:
    a, b = lines
    for plus, minus in PAIRS:
        if b.net.endswith(plus) and a.net.endswith(minus):
            return [b, a]
    return lines


def _aligned(a: Line, b: Line) -> Line:
    """``b`` running the same way as ``a``."""
    if math.dist(a.start, b.start) + math.dist(a.end, b.end) > math.dist(
        a.start, b.end
    ) + math.dist(a.end, b.start):
        return replace(b, start=b.end, end=b.start)
    return b


def _create_job(board: BoardDoc, args: SetTuningPatternInput) -> Job:
    settings = _settings(args, args.kind)
    if args.kind == "diff_pair":
        if not args.pair_tracks:
            raise bad("pair_tracks", "required", "A diff_pair pattern needs pair_tracks.")
        found = [_straight(board, uuid, "pair_tracks") for uuid in args.pair_tracks]
        (pn, p), (nn, n) = found
        n = _aligned(p, n)
        if p.net == n.net:
            raise bad("pair_tracks", "same_net", "The two segments of a pair need two nets.")
        if p.layer != n.layer:
            raise bad("pair_tracks", "not_parallel", "The two segments are on different layers.")
        dp, dn = mm.unit(mm.sub(p.end, p.start)), mm.unit(mm.sub(n.end, n.start))
        if abs(mm.cross(dp, dn)) > math.sin(math.radians(1)):
            raise bad("pair_tracks", "not_parallel", "The two segments are not parallel.")
        return Job(_positive_first([p, n]), [pn, nn], settings)
    if not args.track:
        raise bad("track", "required", f"A {args.kind} pattern needs track.")
    node, line = _straight(board, args.track, "track")
    job = Job([line], [node], settings)
    if args.kind == "skew":
        job.partner = partner_of(board, line.net)
        if job.partner is None:
            raise bad("track", "no_pair_partner", f"{line.net} is not one net of a pair.")
    return job


# Reading a pattern back ---------------------------------------------------------------------


def _members(board: BoardDoc, holder: Node) -> list[Node]:
    found = [board.item(uuid) for uuid in members_of(holder)]
    return [n for n in found if n is not None and n.head in ("segment", "arc")]


def _key(p: Point) -> tuple[int, int]:
    return round(p[0] * 1e4), round(p[1] * 1e4)


def _ends(board: BoardDoc, nodes: Sequence[Node], origin: Point | None) -> list[Line]:
    """The straight run between the free ends of each net's members."""
    lines: list[Line] = []
    for net in dict.fromkeys(board.net_of(n) or "" for n in nodes):
        mine = [n for n in nodes if (board.net_of(n) or "") == net]
        seen: Counter[tuple[int, int]] = Counter()
        where: dict[tuple[int, int], Point] = {}
        for node in mine:
            for head in ("start", "end"):
                p = point_of(node, head)
                seen[_key(p)] += 1
                where[_key(p)] = p
        free = [where[k] for k, count in seen.items() if count == 1]
        if len(free) != 2:
            raise bad("uuid", "pattern_broken", "The pattern's tracks are not one chain.")
        a, b = free
        if origin is not None and math.dist(b, origin) < math.dist(a, origin):
            a, b = b, a
        first = mine[0]
        width = float(first.value_of("width") or 0.25)
        lines.append(Line(a, b, width, first.value_of("layer") or "", net))
    if len(lines) == 2:
        lines = _positive_first([lines[0], _aligned(lines[0], lines[1])])
    return lines


def _stored(gen: Node) -> Row:
    def num(head: str) -> float | None:
        value = gen.value_of(head)
        return None if value is None else float(value)

    def yes(head: str) -> bool:
        return gen.value_of(head) == "yes"

    mode = MODES.get(gen.value_of("tuning_mode") or "single", "single")
    if mode == "skew":
        target: Row = {"skew": num("target_skew") or 0.0}
        spread = ((num("target_skew_max") or 0) - (num("target_skew_min") or 0)) / 2
    elif yes("is_time_domain"):
        target = {"delay": num("target_delay") or 0.0}
        spread = ((num("target_delay_max") or 0) - (num("target_delay_min") or 0)) / 2
    else:
        target = {"length": num("target_length") or 0.0}
        spread = ((num("target_length_max") or 0) - (num("target_length_min") or 0)) / 2
    side = gen.value_of("initial_side") or "default"
    return {
        "kind": mode,
        "target": target,
        "tolerance": round(spread, 6) if spread > 0 else None,
        "spacing": num("min_spacing"),
        "min_amplitude": num("min_amplitude"),
        "max_amplitude": num("max_amplitude"),
        "rounded": gen.value_of("rounded") != "no",
        "corner_radius_ratio": (num("corner_radius_percent") or 100) / 100,
        "single_sided": yes("single_sided"),
        "side": side if side in ("left", "right") else "auto",
        "override_rules": yes("override_custom_rules"),
    }


def _held_job(board: BoardDoc, holder: Node, args: SetTuningPatternInput) -> Job:
    """The job that remakes a pattern: a generator, or a group made live."""
    members = _members(board, holder)
    if not members:
        raise bad("uuid", "pattern_broken", "The pattern has no tracks.")
    generated = holder.head == "generated"
    stored = _stored(holder) if generated else {}
    origin = _origin(holder) if generated else None
    lines = _ends(board, members, origin)
    kind: Kind = stored.get("kind", "diff_pair" if len(lines) == 2 else "single")
    if (kind == "diff_pair") != (len(lines) == 2):
        raise bad("uuid", "pattern_broken", "The pattern's tracks do not match its kind.")
    job = Job(lines, [*members, holder], _settings(args, kind, stored), item_id(holder))
    if kind == "skew":
        job.partner = partner_of(board, lines[0].net)
    return job


def _origin(gen: Node) -> Point | None:
    node = gen.find("origin")
    xy = node.find("xy") if node is not None else None
    if xy is None:
        return None
    return xy.get_float(0) or 0.0, xy.get_float(1) or 0.0


def _holder(board: BoardDoc, uuid: str | None) -> Node:
    if not uuid:
        raise bad("uuid", "required", "Give the uuid of the pattern.")
    node = board.item(uuid)
    if node is None or node.head not in ("generated", "group"):
        raise OkmError(
            ErrorKind.NOT_FOUND,
            f"There is no tuning pattern {uuid}.",
            what="tuning_pattern",
            uuid=uuid,
        )
    if node.head == "generated" and node.value_of("type") != "tuning_pattern":
        raise bad("uuid", "not_a_tuning_pattern", "That generated object is not a tuning pattern.")
    return node


# Targets --------------------------------------------------------------------------------------


@dataclass
class Context:
    """What the board's project says: net classes, rules, profiles and clearances."""

    classes: NetClasses
    rules: list[tuple[str | None, list[Constraint]]]
    edge_clearance: float | None
    major: int

    @classmethod
    def of(cls, path: Path, board: BoardDoc) -> Context:
        classes = NetClasses.of_board(path)
        dru = path.with_suffix(".kicad_dru")
        rules: list[tuple[str | None, list[Constraint]]] = []
        if dru.exists():
            parsed = parse_rules(dru.read_text(encoding="utf-8", errors="replace"))
            rules = [(r.condition, r.constraints) for r in parsed.rules]
        design = (classes.project.get("board") or {}).get("design_settings") or {}
        edge = (design.get("rules") or {}).get("min_copper_edge_clearance")
        edge_mm = float(edge) if isinstance(edge, int | float) else None
        return cls(classes, rules, edge_mm, board.info.major or 10)

    def clearance(self, net: str) -> float:
        return self.classes.setting(net, "clearance").value

    def profile(self, net: str) -> Row | None:
        names = [c.get("tuning_profile") for c in self.classes.classes_of(net)]
        default = self.classes.get("Default") or {}
        wanted = next((n for n in [*names, default.get("tuning_profile")] if n), None)
        listed = (self.classes.project.get("tuning_profiles") or {}).get(
            "tuning_profiles_impedance_geometric"
        )
        for row in listed if isinstance(listed, list) else []:
            if isinstance(row, dict) and row.get("profile_name") == wanted:
                return row  # pyright: ignore[reportUnknownVariableType]
        return None

    def rule_target(self, net: str, kind: Kind) -> tuple[str, float, float | None] | None:
        """The last custom rule's length, skew or delay for the net, like KiCad's."""
        names = [str(c.get("name")) for c in self.classes.classes_of(net)]
        found: tuple[str, float, float | None] | None = None
        for condition, constraints in self.rules:
            if condition is not None and not _applies(condition, net, names):
                continue
            for c in constraints:
                if c.type not in ("length", "skew"):
                    continue
                if (c.type == "skew") != (kind == "skew"):
                    continue
                low, opt, high = (q.value if q else None for q in (c.min, c.opt, c.max))
                value = opt if opt is not None else _middle(low, high)
                if value is None:
                    continue
                spread = (high - low) / 2 if high is not None and low is not None else None
                unit = c.unit
                name = (
                    "skew_delay"
                    if c.type == "skew" and unit == "ps"
                    else "skew"
                    if c.type == "skew"
                    else "delay"
                    if unit == "ps"
                    else "length"
                )
                found = (name, value, spread)
        return found


def _middle(low: float | None, high: float | None) -> float | None:
    if low is not None and high is not None:
        return (low + high) / 2
    return low if high is None else high


def _applies(condition: str, net: str, classes: list[str]) -> bool:
    names = re.findall(r"A\.Net(?:Name)?\s*==\s*'([^']*)'", condition)
    names += re.findall(r'A\.Net(?:Name)?\s*==\s*"([^"]*)"', condition)
    wanted = re.findall(r"A\.(?:NetClass\s*==\s*|hasNetclass\(\s*)'([^']*)'", condition)
    if not names and not wanted:
        return False
    return net in names or any(c in classes for c in wanted)


def _rate(ctx: Context, measure: Measure, line: Line) -> tuple[float, Row]:
    """ps/mm of the tuned run, from the net class's tuning profile."""
    if ctx.major < 10:
        raise OkmError(
            ErrorKind.UNSUPPORTED_CAPABILITY,
            "Delay targets need KiCad 10's tuning profiles; this is a KiCad 9 board.",
            capability="fmt_tuning_profile",
            required_version="10",
        )
    profile = ctx.profile(line.net)
    if profile is None:
        raise bad(
            "target",
            "no_tuning_profile",
            f"Net {line.net} has no tuning profile, so a delay cannot be tuned.",
            hint="Make one with set_tuning_profile and give it to the net class.",
        )
    return _layer_rate(profile, measure, line.layer, line.width), profile


def _layer_rate(profile: Row, measure: Measure, layer: str, width: float) -> float:
    for entry in profile.get("layer_entries") or []:
        if entry.get("signal_layer") == layer and (entry.get("delay") or 0) > 0:
            return float(entry["delay"]) / 1e6
    found = measure.layers.delay_per_mm(layer, width) if measure.layers is not None else None
    if found is None:
        raise bad("target", "delay_unknown", f"There is no delay per mm for {layer}.")
    return found


def _net_length(measure: Measure, net: str) -> float:
    return sum(measure.weight(p) for p in measure.graph.map.items if p.net == net)


def _net_delay(measure: Measure, net: str, profile: Row) -> float:
    total = 0.0
    for part in measure.graph.map.items:
        if part.net != net:
            continue
        if part.kind in ("track", "arc"):
            (layer,) = part.shapes
            width = float(part.node.value_of("width") or 0.25)
            total += measure.track(part) * _layer_rate(profile, measure, layer, width)
        elif part.kind == "via":
            length = measure.via(part)
            per_mm = float(profile.get("via_prop_delay") or 0) / 1e6
            found = length * per_mm if per_mm > 0 else measure.via_delay(part, length)
            if found is None:
                raise bad("target", "delay_unknown", "A via's delay is unknown.")
            total += found
    return total


def _aim(ctx: Context, measure: Measure, job: Job, tool: ToolContext) -> Aim:
    settings, lines = job.settings, job.lines
    board = measure.board

    def edit_net(node: Node) -> str | None:
        return board.net_of(node) if node.head in ("segment", "arc") else None

    tuned = [
        sum(length_of(facts_of(n)) for n in job.remove if edit_net(n) == line.net) for line in lines
    ]
    base = [_net_length(measure, line.net) - run for line, run in zip(lines, tuned, strict=True)]
    target = dict(settings.target)
    rule = ctx.rule_target(lines[0].net, settings.kind)
    tolerance = settings.tolerance
    if rule is not None and (not target or not settings.override_rules):
        name, value, spread = rule
        if target and target != {name: value}:
            tool.warn("target_from_rule", "A custom rule sets the target; override_rules is off.")
        elif not target:
            tool.warn("target_from_rule", "The target comes from the custom rules.")
        target = {name: value}
        if tolerance is None and spread:
            tolerance = spread
    if not target:
        raise bad("target", "required", "Give a target: no net class or custom rule sets one.")
    ((name, value),) = target.items()
    timed = name in ("delay", "skew_delay")
    tol = tolerance if tolerance is not None else (1.0 if timed else 0.1)
    shown = {name: value, "tolerance": tol}
    if settings.kind == "skew":
        assert job.partner is not None
        partner = _net_length(measure, job.partner)
        if name == "skew_delay":
            rate, _ = _rate(ctx, measure, lines[0])
            return Aim(partner + value / rate, tol / rate, shown, base, rate, None, partner)
        return Aim(partner + value, tol, shown, base, partner=partner)
    if name == "delay":
        rate, profile = _rate(ctx, measure, lines[0])
        delays = [
            _net_delay(measure, line.net, profile) - run * rate
            for line, run in zip(lines, tuned, strict=True)
        ]
        base_delay, base_len = sum(delays) / len(delays), sum(base) / len(base)
        length = base_len + (value - base_delay) / rate
        return Aim(length, tol / rate, shown, base, rate, base_delay)
    return Aim(float(value), tol, shown, base)


# Shaping --------------------------------------------------------------------------------------


@dataclass
class Frame:
    origin: Point
    u: mm.Vec
    n: mm.Vec  # to the left of u, as KiCad's screen shows it
    length: float

    @classmethod
    def of(cls, a: Point, b: Point) -> Frame:
        u = mm.unit(mm.sub(b, a))
        return cls(a, u, (u[1], -u[0]), math.dist(a, b))

    def at(self, p: mm.Vec) -> Point:
        x, y = p
        return (
            self.origin[0] + self.u[0] * x + self.n[0] * y,
            self.origin[1] + self.u[1] * x + self.n[1] * y,
        )

    def local(self, p: Point) -> mm.Vec:
        d = mm.sub(p, self.origin)
        return d[0] * self.u[0] + d[1] * self.u[1], d[0] * self.n[0] + d[1] * self.n[1]


class Shaper:
    """Finds the loops that reach the aim without coming near other copper."""

    def __init__(self, board: BoardDoc, ctx: Context, job: Job, aim: Aim) -> None:
        self.job, self.aim = job, aim
        lines, settings = job.lines, job.settings
        if len(lines) == 2:
            p, n = lines
            a = mm.mul(mm.add(p.start, n.start), 0.5)
            b = mm.mul(mm.add(p.end, n.end), 0.5)
            self.frame = Frame.of(a, b)
            self.offsets = [self.frame.local(p.start)[1], self.frame.local(n.start)[1]]
            span = abs(self.offsets[0] - self.offsets[1])
            self.extent = span / 2 + max(p.width, n.width) / 2
            pair = span + max(p.width, n.width)
        else:
            self.frame = Frame.of(lines[0].start, lines[0].end)
            self.offsets = [0.0]
            self.extent = lines[0].width / 2
            pair = lines[0].width
        half = abs(self.offsets[0] - self.offsets[-1]) / 2
        spacing = settings.spacing or 3 * pair
        clearance = ctx.clearance(lines[0].net)
        if spacing - pair < min(clearance, 0.05):
            raise bad(
                "spacing",
                "too_small",
                f"A spacing of {spacing} mm leaves the meander's runs touching.",
            )
        radius = settings.ratio * spacing / 2
        if len(lines) == 2 and settings.rounded:
            radius = max(radius, half)
        self.style = mm.Style(spacing, settings.rounded, radius, settings.single_sided, 1)
        self.floor = 2 * half + 1e-3
        self.low = max(settings.min_amplitude, self.floor)
        self.high = settings.max_amplitude
        self.lead = max(spacing, radius + half)
        self._obstacles(board, ctx, clearance)

    def _obstacles(self, board: BoardDoc, ctx: Context, clearance: float) -> None:
        layer, nets = self.job.lines[0].layer, {line.net for line in self.job.lines}
        base: Shape = tuple(
            Stroke((line.start, line.end), line.width / 2) for line in self.job.lines
        )
        reach = self.high + self.extent + max(clearance, ctx.edge_clearance or 0) + 1
        ends = [self.frame.origin, self.frame.at((self.frame.length, 0))]
        area = Box.around(ends)
        assert area is not None
        area = area.grown(reach)
        found: list[tuple[Shape, float]] = []
        for item in CopperMap(board).near(area):
            if layer not in item.shapes or item.nets & nets:  # pyright: ignore[reportOperatorIssue]
                continue
            shape = item.shapes[layer]
            found.append((shape, min(clearance, gap(base, shape, clearance + 1)) - 1e-6))
        edge = ctx.edge_clearance if ctx.edge_clearance is not None else clearance
        for node in board.root.nodes():
            if node.head.startswith("gr_") and node.value_of("layer") == "Edge.Cuts":
                shape = graphic_shape(node)
                if shape:
                    found.append((shape, min(edge, gap(base, shape, edge + 1)) - 1e-6))
        self.obstacles = found

    def _room(self, x0: float, a: float, side: int) -> bool:
        s = self.style.spacing
        if self.style.single_sided:
            corners = [(x0, 0.0), (x0 + s, 0.0), (x0 + s, side * a), (x0, side * a)]
        else:
            corners = [(x0, -a), (x0 + 2 * s, -a), (x0 + 2 * s, a), (x0, a)]
        region: Shape = (Stroke(tuple(self.frame.at(c) for c in corners), self.extent, True),)
        return all(gap(region, shape, limit + 1) >= limit for shape, limit in self.obstacles)

    def _cap(self, x0: float, side: int, floor: float) -> float:
        if self._room(x0, self.high, side):
            return self.high
        if not self._room(x0, floor, side):
            return 0.0
        lo, hi = floor, self.high
        for _ in range(24):
            mid = (lo + hi) / 2
            lo, hi = (mid, hi) if self._room(x0, mid, side) else (lo, mid)
        return lo

    def _shape(self, loops: Sequence[tuple[float, float]], style: mm.Style) -> Shaped:
        points = mm.centre_line(self.frame.length, style, loops)
        paths: list[list[mm.Piece]] = []
        lengths: list[float] = []
        for line, offset, base in zip(self.job.lines, self.offsets, self.aim.base, strict=True):
            local = mm.pieces(points, style, offset)
            moved = [p.moved(self.frame.at) for p in local]
            moved[0] = replace(moved[0], start=line.start)
            moved[-1] = replace(moved[-1], end=line.end)
            paths.append(moved)
            lengths.append(base + sum(p.length for p in moved))
        used = [a for _, a in loops if a > mm.EPS]
        return Shaped(paths, lengths, len(used), max(used, default=0.0))

    def metric(self, shaped: Shaped) -> float:
        if self.job.settings.kind == "diff_pair":
            return sum(shaped.lengths) / len(shaped.lengths)
        return shaped.lengths[0]

    def solve(self) -> tuple[Shaped, str]:
        """The shape, and ``tuned``, ``too_short``, ``too_long`` or ``blocked``."""
        straight = self._shape([], self.style)
        now, goal, tol = self.metric(straight), self.aim.length, self.aim.tolerance
        if now > goal + tol:
            return straight, "too_long"
        if now >= goal - tol:
            return straight, "tuned"
        most = mm.most_loops(self.frame.length, self.style, self.lead)
        sides = [self._side(most)] if most else [1]
        style = replace(self.style, side=sides[0])
        best: Shaped | None = None
        limited = False
        for n in range(most, 0, -1):
            # One loop may be smaller than min_amplitude: what is missing is less than a loop.
            floor = self.low if n > 1 else self.floor
            starts = mm.slots(self.frame.length, style, n)
            caps = [self._cap(x0, style.side, floor) for x0 in starts]
            limited = limited or any(c < self.high for c in caps)
            usable = [c >= floor for c in caps]
            if not any(usable):
                continue

            def at(
                a: float,
                starts: list[float] = starts,
                caps: list[float] = caps,
                floor: float = floor,
            ) -> Shaped:
                loops = [
                    (x0, min(a, c) if c >= floor else 0.0)
                    for x0, c in zip(starts, caps, strict=True)
                ]
                return self._shape(loops, style)

            low, high = at(floor), at(self.high)
            if best is None:
                best = high
            if self.metric(low) > goal + tol:
                continue  # fewer loops
            if self.metric(high) < goal - tol:
                break
            lo, hi = floor, self.high
            for _ in range(60):
                mid = (lo + hi) / 2
                lo, hi = (mid, hi) if self.metric(at(mid)) < goal else (lo, mid)
            chosen = (lo + hi) / 2
            found = at(chosen)
            found.limited = not all(usable) or any(c < chosen for c in caps)
            return found, "tuned"
        if best is None or limited:
            raise OkmError(
                ErrorKind.PLAN_BLOCKED,
                "Other copper leaves no room for a meander that reaches the target. "
                "Nothing was changed.",
                reason="no_room",
                hint="Move the copper nearby, lower min_amplitude or choose another segment.",
                reasons=[
                    {
                        "code": "no_room",
                        "message": "Even the smallest loops would come too close to other copper.",
                        "nets": [line.net for line in self.job.lines],
                    }
                ],
            )
        if self.metric(best) < goal - tol:
            return best, "too_short"
        return straight, "blocked"

    def _side(self, n: int) -> int:
        side = self.job.settings.side
        if side in ("left", "right"):
            return 1 if side == "left" else -1
        if not self.style.single_sided:
            return 1
        room = {}
        for k in (1, -1):
            style = replace(self.style, side=k)
            room[k] = sum(
                self._cap(x0, k, self.low) for x0 in mm.slots(self.frame.length, style, n)
            )
        return 1 if room[1] >= room[-1] else -1


# Writing --------------------------------------------------------------------------------------


def _nodes(edit: BoardEdit, shaped: Shaped, job: Job, tool: ToolContext) -> list[Node]:
    made: list[Node] = []
    for line, path in zip(job.lines, shaped.paths, strict=True):
        common = {"net": line.net, "layer": line.layer, "width": line.width, "locked": False}
        for piece in path:
            start, end = snap_point(piece.start), snap_point(piece.end)
            if piece.mid is None:
                if math.dist(start, end) < 1e-6:
                    continue
                facts = {"start": start, "end": end, **common}
                made.append(create(edit, "track", facts, tool.warn))
            else:
                facts = {"start": start, "mid": snap_point(piece.mid), "end": end, **common}
                made.append(create(edit, "arc_track", facts, tool.warn))
    return made


def _yes(flag: bool) -> Any:
    return sym("yes" if flag else "no")


def _xy(p: Point) -> Node:
    return build("xy", *snap_point(p))


def _generator(job: Job, aim: Aim, shaped: Shaped, status: str, members: list[str]) -> Node:
    settings, first = job.settings, job.lines[0]
    ((name, value),) = ((k, v) for k, v in aim.shown.items() if k != "tolerance")
    tol = aim.shown["tolerance"]
    timed = name in ("delay", "skew_delay")
    length = aim.length
    skew = value if name.startswith("skew") else 0.0
    width = first.width
    coupled = None
    gap_mm = 0.0
    if len(job.lines) == 2:
        second = job.lines[1]
        coupled = build("base_line_coupled", build("pts", _xy(second.start), _xy(second.end)))
        span = math.dist(first.start, second.start)
        gap_mm = snap(max(0.0, span - width))
    side = {"left": "left", "right": "right"}.get(settings.side, "default")
    rows: list[Node | None] = [
        build("uuid", new_uuid()),
        build("type", sym("tuning_pattern")),
        build("name", GROUP_NAME),
        build("layer", first.layer),
        build("base_line", build("pts", _xy(first.start), _xy(first.end))),
        coupled,
        build("corner_radius_percent", round(settings.ratio * 100)),
        build("end", _xy(first.end)),
        build("initial_side", side),
        build("is_time_domain", _yes(timed)),
        build("last_diff_pair_gap", gap_mm),
        build("last_netname", first.net),
        build("last_status", {"too_short": "too short"}.get(status, status)),
        build("last_track_width", width),
        build("last_tuning_length", snap(shaped.lengths[0])),
        build("max_amplitude", snap(settings.max_amplitude)),
        build("min_amplitude", snap(settings.min_amplitude)),
        build("min_spacing", snap(settings.spacing or 0)),
        build("origin", _xy(first.start)),
        build("override_custom_rules", _yes(settings.override_rules)),
        build("rounded", _yes(settings.rounded)),
        build("single_sided", _yes(settings.single_sided)),
    ]
    if name == "delay":
        rows += [
            build("target_delay", snap(value)),
            build("target_delay_max", snap(value + tol)),
            build("target_delay_min", snap(max(0.0, value - tol))),
        ]
    rows += [
        build("target_length", snap(length)),
        build("target_length_max", snap(length + aim.tolerance)),
        build("target_length_min", snap(max(0.0, length - aim.tolerance))),
        build("target_skew", snap(skew)),
        build("target_skew_max", snap(skew + (tol if name.startswith("skew") else 0))),
        build("target_skew_min", snap(max(0.0, skew - (tol if name.startswith("skew") else 0)))),
        build("tuning_mode", MODE_OF[settings.kind]),
        build("members", *members),
    ]
    return build("generated", *rows)


def _box(shaped: Shaped) -> Row | None:
    points = [p for path in shaped.paths for piece in path for p in (piece.start, piece.end)]
    box = Box.around(points)
    return None if box is None else box.to_dict()


def _pattern(job: Job, aim: Aim, shaped: Shaped, status: str, uuid: str | None) -> Pattern:
    metric = (
        sum(shaped.lengths) / len(shaped.lengths)
        if job.settings.kind == "diff_pair"
        else shaped.lengths[0]
    )
    name = next(k for k in aim.shown if k != "tolerance")
    row: Row = {}
    if name == "delay" and aim.rate is not None and aim.base_delay is not None:
        base = sum(aim.base) / len(aim.base)
        achieved = aim.base_delay + (metric - base) * aim.rate
        row["achieved_delay"] = round(achieved, 3)
        error = achieved - aim.shown[name]
    elif name.startswith("skew") and aim.partner is not None:
        skew = metric - aim.partner
        row["achieved_skew"] = round(skew if name == "skew" else skew * (aim.rate or 1), 6)
        error = row["achieved_skew"] - aim.shown[name]
    else:
        error = metric - aim.length
    row["achieved_length"] = round(metric, 6)
    return Pattern(
        uuid=uuid,
        kind=job.settings.kind,
        nets=[line.net for line in job.lines],
        target=aim.shown,
        error=round(error, 6),
        status=status,  # pyright: ignore[reportArgumentType]
        meander_count=shaped.count,
        amplitude=round(shaped.amplitude, 6),
        bbox=_box(shaped) if shaped.count else None,
        **row,
    )


def _tune(edit: BoardEdit, ctx: Context, job: Job, tool: ToolContext) -> Outcome:
    """Plan one pattern on ``edit``: measure, shape, then replace the straight run."""
    measure = Measure(edit.board, tool)
    aim = _aim(ctx, measure, job, tool)
    shaper = Shaper(edit.board, ctx, job, aim)
    job.settings.spacing = shaper.style.spacing
    shaped, status = shaper.solve()
    if shaped.limited:
        tool.warn("clearance_limited", "Some loops were made smaller to keep clear of copper.")
    if status in ("too_long", "blocked") or (status == "tuned" and not shaped.count):
        if status == "blocked":
            tool.warn(
                "target_below_minimum_loop",
                "The length missing is less than the smallest loop adds; nothing was changed.",
            )
        return Outcome(_pattern(job, aim, shaped, status, job.uuid))
    remove_items(edit, job.remove)
    made = _nodes(edit, shaped, job, tool)
    refuse_contact(edit.board, made, "set_tuning_pattern")
    members = [item_id(n) or "" for n in made]
    uuid = None  # an update makes a new pattern: KiCad must not see a deleted id come back
    if not edit.live:
        uuid = item_id(edit.add(_generator(job, aim, shaped, status, members)))
    return Outcome(_pattern(job, aim, shaped, status, uuid), members)


# Deleting -------------------------------------------------------------------------------------


def _restore(edit: BoardEdit, job: Job, tool: ToolContext) -> list[Node]:
    remove_items(edit, job.remove)
    made = []
    for line in job.lines:
        facts = {
            "start": snap_point(line.start),
            "end": snap_point(line.end),
            "net": line.net,
            "layer": line.layer,
            "width": line.width,
            "locked": False,
        }
        made.append(create(edit, "track", facts, tool.warn))
    return made


# The tool -------------------------------------------------------------------------------------


async def set_tuning_pattern(
    args: SetTuningPatternInput, ctx: ToolContext
) -> SetTuningPatternOutput:
    path = board_path(ctx, args.board)
    if args.action == "rebuild_all":
        return await _rebuild_all(args, ctx, path)
    read = await read_board(ctx, args.board)
    live = read.source == "live"
    if live and args.require_generator and args.action != "delete":
        raise OkmError(
            ErrorKind.NOT_PERMITTED,
            f"KiCad has {path.name} open, and its API cannot make tuning-pattern generators.",
            reason="file_open_in_kicad",
            hint=f"Close {path.name} in KiCad and retry, or leave require_generator off.",
            path=str(path),
        )
    context = Context.of(path, read.board)

    def plan(edit: BoardEdit) -> Outcome:
        board = edit.board
        if args.action == "create":
            return _tune(edit, context, _create_job(board, args), ctx)
        holder = _holder(board, args.uuid)
        job = _held_job(board, holder, args)
        if args.action == "delete":
            made = _restore(edit, job, ctx)
            gone = Pattern(
                uuid=job.uuid,
                kind=job.settings.kind,
                nets=[line.net for line in job.lines],
                target=job.settings.target,
                error=None,
                status="tuned",
                meander_count=0,
                amplitude=0,
                achieved_length=None,
            )
            return Outcome(gone, [item_id(n) or "" for n in made])
        return _tune(edit, context, job, ctx)

    result = await edit_board(
        ctx,
        args.board,
        plan,
        operation="set_tuning_pattern",
        expected_revision=args.expected_revision,
    )
    outcome, fields = result.value, result.fields()
    if fields.get("source") == "live" and args.action != "delete" and outcome.created:
        ctx.warn(
            "generator_not_created",
            "KiCad's API cannot make a tuning-pattern generator, so the meander is plain "
            "tracks in a group.",
        )
        members = outcome.created

        def gather(edit: BoardEdit) -> str | None:
            return item_id(edit.add(new_group(GROUP_NAME, members)))

        grouped = await edit_board(ctx, args.board, gather, operation="set_tuning_pattern")
        outcome.pattern.uuid = grouped.value
        fields["revision"] = grouped.board.revision
    return SetTuningPatternOutput(pattern=outcome.pattern, **fields)


async def _rebuild_all(
    args: SetTuningPatternInput, ctx: ToolContext, path: Path
) -> SetTuningPatternOutput:
    read = await read_board(ctx, args.board)
    if read.source == "live":
        return await _regenerate_live(ctx, args, read)
    context = Context.of(path, read.board)

    def plan(edit: BoardEdit) -> list[Pattern]:
        done: list[Pattern] = []
        for gen in list(edit.board.root.find_all("generated")):
            if gen.value_of("type") != "tuning_pattern":
                continue
            try:
                job = _held_job(edit.board, gen, args.model_copy(update={"target": None}))
                done.append(_tune(edit, context, job, ctx).pattern)
            except OkmError as exc:
                if exc.kind not in (ErrorKind.PLAN_BLOCKED, ErrorKind.INVALID_ARGUMENT):
                    raise
                ctx.warn("pattern_skipped", f"{item_id(gen)}: {exc.message}")
                done.append(_skipped(gen))
        return done

    result = await edit_board(
        ctx,
        args.board,
        plan,
        operation="set_tuning_pattern",
        expected_revision=args.expected_revision,
    )
    return SetTuningPatternOutput(rebuilt=result.value, **result.fields())


def _skipped(gen: Node) -> Pattern:
    stored = _stored(gen)
    return Pattern(
        uuid=item_id(gen),
        kind=stored["kind"],
        nets=[gen.value_of("last_netname") or ""],
        target=stored["target"],
        error=None,
        status="blocked",
        meander_count=0,
        amplitude=0,
    )


async def _regenerate_live(
    ctx: ToolContext, args: SetTuningPatternInput, read: BoardRead
) -> SetTuningPatternOutput:
    """Let KiCad rebuild every tuning pattern from its stored parameters, then read them back."""
    live = read.live
    assert live is not None
    await require_measured(live, "rebuild tuning patterns")
    before = read.board
    if args.expected_revision not in (None, before.revision):
        raise OkmError(
            ErrorKind.CONFLICT,
            f"{live.path.name} changed since it was read.",
            reason="revision_mismatch",
            expected_revision=args.expected_revision,
            current_revision=before.revision,
        )
    wanted = [g for g in before.root.find_all("generated") if _is_tuning(g)]
    if not wanted:
        return SetTuningPatternOutput(
            rebuilt=[], source="live", revision=before.revision, changed=False
        )
    uuids = [item_id(g) or "" for g in wanted]
    was = {uuid: _signature(before, g) for uuid, g in zip(uuids, wanted, strict=True)}
    stale = [uuid for uuid, g in zip(uuids, wanted, strict=True) if _stale(g)]
    await run_on_items(
        live, uuids, REGENERATE, operation="set_tuning_pattern", warn=ctx.warn, timeout_s=60
    )
    after = await live.snapshot()
    found = {item_id(g): g for g in after.root.find_all("generated") if _is_tuning(g)}
    missing = [uuid for uuid in uuids if uuid not in found]
    same = [uuid for uuid in uuids if uuid in found and _signature(after, found[uuid]) == was[uuid]]
    moved = len(same) + len(missing) < len(uuids)
    if missing or set(stale) & set(same):
        error = OkmError(
            ErrorKind.OUTCOME_UNCERTAIN if moved or missing else ErrorKind.UNSUPPORTED_CAPABILITY,
            "KiCad took the rebuild but left out-of-date tuning patterns as they were."
            if not missing
            else "Tuning patterns are missing from the board after KiCad's rebuild.",
            reason="patterns_missing" if missing else "rebuild_not_applied",
            operation="set_tuning_pattern",
            capability="ipc_run_action",
            board_state="changed" if moved or missing else "unchanged",
            not_rebuilt=sorted(set(stale) & set(same)),
            missing=missing,
            hint=f"Check the patterns in KiCad, or close {live.path.name} and retry so that this "
            "server rebuilds them in the file.",
        )
        raise error
    measure = Measure(after, ctx)
    rebuilt = [_read_back(after, found[uuid], measure) for uuid in uuids]
    changed = len(same) < len(uuids)
    if changed:
        ctx.warn(
            "kicad_drew_pattern",
            "KiCad rebuilt the meanders in its own shape, which can differ from what this "
            "server draws for the same parameters.",
        )
        ctx.warn(
            "redo_loses_pattern",
            "Undo in KiCad takes the rebuild back in one step, but a redo after that loses the "
            "tuning pattern (a KiCad issue): rebuild again instead of redoing.",
        )
    return SetTuningPatternOutput(
        rebuilt=rebuilt, source="live", revision=after.revision, changed=changed
    )


def _is_tuning(gen: Node) -> bool:
    return gen.value_of("type") == "tuning_pattern" and bool(item_id(gen))


def _signature(board: BoardDoc, gen: Node) -> tuple[Any, ...]:
    """What a rebuild can change: the member copper and KiCad's record of the result."""
    pieces = []
    for node in _members(board, gen):
        ends = tuple(_key(point_of(node, h)) for h in ("start", "mid", "end") if node.find(h))
        pieces.append((node.head, node.value_of("layer") or "", board.net_of(node) or "", ends))
    recorded = tuple(gen.value_of(h) for h in ("last_status", "last_tuning_length"))
    return tuple(sorted(pieces)), recorded


def _stale(gen: Node) -> bool:
    """A length pattern that KiCad last recorded as tuned, at a length its target now rules out."""
    if gen.value_of("is_time_domain") == "yes" or gen.value_of("tuning_mode") == "diff_pair_skew":
        return False
    values = [
        gen.value_of(h) for h in ("last_tuning_length", "target_length_min", "target_length_max")
    ]
    try:
        last, low, high = (float(v) for v in values if v is not None)
    except ValueError:
        return False
    return gen.value_of("last_status") == "tuned" and not low - 1e-6 <= last <= high + 1e-6


def _shape(members: Sequence[Node], origin: Point | None, end: Point | None) -> tuple[float, int]:
    """How far the copper strays from the base line, and how many loops reach out from it.

    A loop is counted by its top: the connected pieces that lie in the outer half of the
    amplitude, whatever shape KiCad gave the corners.
    """
    if origin is None or end is None or math.dist(origin, end) == 0:
        return 0.0, 0
    axis = mm.unit(mm.sub(end, origin))

    def off(p: Point) -> float:
        return abs(mm.cross(axis, mm.sub(p, origin)))

    ends = [(point_of(n, "start"), point_of(n, "end")) for n in members]
    amplitude = max((off(p) for pair in ends for p in pair), default=0.0)
    if amplitude <= 0:
        return 0.0, 0
    parent: dict[tuple[int, int], tuple[int, int]] = {}

    def root(k: tuple[int, int]) -> tuple[int, int]:
        while parent.setdefault(k, k) != k:
            k = parent[k]
        return k

    for a, b in ends:
        if min(off(a), off(b)) > amplitude / 2:
            parent[root(_key(a))] = root(_key(b))
    return amplitude, len({root(k) for k in list(parent)})


_STATUS: dict[str, Literal["tuned", "too_short", "too_long"]] = {
    "tuned": "tuned",
    "too_long": "too_long",
    "too long": "too_long",
    "too_short": "too_short",
    "too short": "too_short",
}


def _read_back(board: BoardDoc, gen: Node, measure: Measure) -> Pattern:
    """A pattern as KiCad left it: its stored target, and the copper measured on the board."""
    stored = _stored(gen)
    members = _members(board, gen)
    nets = list(dict.fromkeys(board.net_of(n) or "" for n in members))
    if not nets:
        nets = [gen.value_of("last_netname") or ""]
    achieved = sum(_net_length(measure, n) for n in nets) / len(nets)
    target: Row = stored["target"]
    error = achieved - target["length"] if "length" in target else None
    origin = _origin(gen)
    end_node = gen.find("end")
    end_xy = end_node.find("xy") if end_node is not None else None
    end = (end_xy.get_float(0) or 0.0, end_xy.get_float(1) or 0.0) if end_xy else None
    amplitude, tops = _shape(members, origin, end)
    points = [point_of(n, h) for n in members for h in ("start", "end")]
    box = Box.around(points)
    return Pattern(
        uuid=item_id(gen),
        kind=stored["kind"],
        nets=nets,
        target=target,
        achieved_length=round(achieved, 6),
        error=None if error is None else round(error, 6),
        status=_STATUS.get(gen.value_of("last_status") or "", "blocked"),
        meander_count=tops // len(nets),
        amplitude=round(amplitude, 6),
        bbox=None if box is None else box.to_dict(),
    )
