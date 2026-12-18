# SPDX-License-Identifier: Apache-2.0
"""Editing one pad of a placed footprint."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Annotated, Any, Literal

from pydantic import Field

from open_kicad_mcp.errors import ErrorKind, OkmError
from open_kicad_mcp.kicad.board import item_id, refuse_locked
from open_kicad_mcp.kicad.board.contact import PlacedPad, pads_of
from open_kicad_mcp.kicad.board.footprint_model import copper_shapes, reference_of, rotation_of
from open_kicad_mcp.kicad.board.items import is_locked
from open_kicad_mcp.kicad.board.placed_pads import Joined, describe_joined, read_pad, same_pads
from open_kicad_mcp.kicad.board.routing import resolve_net
from open_kicad_mcp.kicad.board.schemas import BoardEditInput, BoardEditOutput
from open_kicad_mcp.kicad.footprint_items import (
    WH,
    XY,
    Angle,
    Backdrill,
    Chamfer,
    Coord,
    CustomShape,
    FabricationProperty,
    Hole,
    Item,
    Length,
    Machining,
    PadOverrides,
    PadShapeName,
    Padstack,
    PostMachining,
    Ratio,
    StackLayer,
    Width,
)
from open_kicad_mcp.kicad.footprint_pads import PadChanges, apply_changes
from open_kicad_mcp.kicad.formats import FormatInfo
from open_kicad_mcp.kicad.sexpr import Node, build
from open_kicad_mcp.server import ToolContext
from open_kicad_mcp.toolsets import Record

from .footprint_common import (
    Changes,
    Name,
    Reference,
    Uuid,
    bad,
    edit_footprints,
    pick,
    unrepresentable,
)
from .footprint_query import PadInfo, Size, describe_pad

_TYPES = {"pth": "thru_hole", "npth": "np_thru_hole", "connector": "connect"}
#: Edits that change no copper, hole or mask, so a lock does not forbid them.
_LOOSE = frozenset({"net", "swap_net_with", "zone_connection", "thermal", "die_length"}) | {
    "die_delay",
    "teardrop",
    "overrides",
    "fabrication_property",
}
_NET = frozenset({"net", "swap_net_with"})


class PadLayerShape(Item):
    shape: Literal["rect", "oval", "circle", "roundrect"]
    size: XY
    offset: XY | None = None
    roundrect_ratio: Ratio | None = None


class PadLayers(Item):
    mode: Literal["normal", "front_inner_back", "custom"]
    layers: Annotated[
        dict[str, PadLayerShape],
        Field(
            description="front_inner_back: F.Cu, inner, B.Cu; custom: any copper layer. Without "
            "F.Cu the front keeps its shape; other layers left out copy the front."
        ),
    ] = {}


class PadHole(Item):
    shape: Literal["circle", "oval"] = "circle"
    size: XY
    plated: bool | None = None


class Thermal(Item):
    """Null removes a value."""

    gap: Width | None = None
    spoke_width: Width | None = None
    spoke_angle: Angle | None = None


class LocalOverrides(Item):
    """Null removes an override."""

    clearance: Width | None = None
    solder_mask_margin: Coord | None = None
    paste_margin: Coord | None = None
    paste_ratio: Annotated[float, Field(ge=-1, le=1)] | None = None


class Teardrop(Item):
    enabled: bool = True
    best_length_ratio: Annotated[float, Field(gt=0, le=2)] = 0.5
    max_length: Length = 1
    best_width_ratio: Annotated[float, Field(gt=0, le=2)] = 1
    max_width: Length = 2
    curve_points: Annotated[
        int, Field(ge=0, description="0: straight edges. KiCad keeps only curved or not.")
    ] = 0
    prefer_zone_connection: bool = True
    allow_two_segments: bool = True


class MachiningMode(Machining):
    mode: Literal["none", "counterbore", "countersink"]  # type: ignore[assignment]
    diameter: Length | None = None  # type: ignore[assignment]


class BothSides(Item):
    front: MachiningMode | None = None
    back: MachiningMode | None = None


class EditPlacedPadInput(BoardEditInput):
    reference: Reference = None
    uuid: Uuid = None
    pad: Annotated[Name, Field(description="Pad number, such as 1 or A1.")]
    pad_uuid: Annotated[
        str | None, Field(min_length=1, description="When several pads have that number.")
    ] = None
    type: Annotated[
        Literal["smd", "pth", "npth", "connector", "aperture"] | None,
        Field(description="aperture: solder paste only."),
    ] = None
    shape: PadShapeName | None = None
    size: XY | None = None
    offset: Annotated[XY | None, Field(description="Of the shape from the hole.")] = None
    rotation: Annotated[Angle | None, Field(description="Relative to the footprint.")] = None
    roundrect_ratio: Ratio | None = None
    chamfer: Chamfer | None = None
    trapezoid_delta: XY | None = None
    custom_shape: CustomShape | None = None
    padstack: PadLayers | None = None
    hole: PadHole | None = None
    fabrication_property: FabricationProperty | None = None
    die_length: Annotated[float, Field(ge=0, le=2000)] | None = None
    die_delay: Annotated[
        float | None, Field(ge=0, le=1e9, description="Picoseconds. KiCad 10.")
    ] = None
    zone_connection: Literal["inherit", "solid", "thermal", "none"] | None = None
    thermal: Thermal | None = None
    overrides: LocalOverrides | None = None
    teardrop: Teardrop | None = None
    post_machining: Annotated[BothSides | None, Field(description="KiCad 10.")] = None
    backdrill: Annotated[Backdrill | None, Field(description="KiCad 10.")] = None
    unconnected_layer_removal: (
        Literal["keep_all", "remove_except_start_end", "remove_all_unconnected"] | None
    ) = None
    net: Annotated[str | None, Field(description='"" for no net.')] = None
    swap_net_with: Annotated[
        Name | None, Field(description="Number of another pad of this footprint.")
    ] = None
    allow_routed_change: Annotated[
        bool, Field(description="Change the net even if tracks, vias or zones touch the pad.")
    ] = False


class HoleInfo(Record):
    shape: str
    size: Size
    plated: bool


class PadDetail(PadInfo):
    offset: Size
    roundrect_ratio: float | None
    chamfer: dict[str, Any] | None
    trapezoid_delta: Size | None
    hole: HoleInfo | None
    zone_connection: str
    thermal: dict[str, float | None]
    overrides: dict[str, float | None]
    teardrop: dict[str, Any] | None
    post_machining: dict[str, Any] | None
    backdrill: dict[str, Any] | None
    unconnected_layer_removal: str


class SwappedPad(Record):
    number: str
    uuid: str
    net: str


class JoinedCopper(Record):
    kind: str
    uuid: str


class EditPlacedPadOutput(BoardEditOutput):
    pad: PadDetail
    swapped_with: SwappedPad | None
    routed_copper_affected: list[JoinedCopper]


# Choosing ---------------------------------------------------------------------------------------


def _choose(pads: Sequence[PlacedPad], args: EditPlacedPadInput) -> PlacedPad:
    reference = reference_of(pads[0].footprint) if pads else "The footprint"
    found = [p for p in pads if p.number == args.pad]
    if args.pad_uuid is not None:
        found = [p for p in found if item_id(p.node) == args.pad_uuid]
    if not found:
        numbers = list(dict.fromkeys(p.number for p in pads if p.number))
        raise OkmError(
            ErrorKind.NOT_FOUND,
            f"{reference} has no such pad {args.pad}.",
            what="pad",
            name=args.pad,
            available=numbers,
        )
    if len(found) > 1:
        raise OkmError(
            ErrorKind.AMBIGUOUS_TARGET,
            f"{reference} has {len(found)} pads numbered {args.pad}.",
            hint="Choose one by pad_uuid.",
            candidates=[
                {"pad_uuid": item_id(p.node), "x": p.position[0], "y": p.position[1]} for p in found
            ],
        )
    return found[0]


# Settings ---------------------------------------------------------------------------------------


def _changes(args: EditPlacedPadInput, footprint: Node) -> PadChanges:
    """The same request in the terms of a library pad."""
    given: dict[str, Any] = {
        name: getattr(args, name)
        for name in (
            "shape",
            "chamfer",
            "trapezoid_delta",
            "custom_shape",
            "fabrication_property",
            "die_length",
            "die_delay",
            "backdrill",
        )
    }
    given["roundrect_rratio"] = args.roundrect_ratio
    if args.type is not None:
        given["pad_type"] = _TYPES.get(args.type, args.type)
    size = args.size
    if args.padstack is not None:
        layers = dict(args.padstack.layers)
        if (front := layers.pop("F.Cu", None)) is not None:
            if args.shape or args.size or args.roundrect_ratio is not None:
                raise bad("padstack", "conflict", "Give the front shape once, in padstack or not.")
            given["shape"], given["roundrect_rratio"] = front.shape, front.roundrect_ratio
            size = front.size
        given["padstack"] = Padstack(
            mode=args.padstack.mode,
            layers={
                name: StackLayer(
                    shape=layer.shape,
                    width=layer.size.x,
                    height=layer.size.y,
                    roundrect_rratio=layer.roundrect_ratio,
                    offset=layer.offset,
                )
                for name, layer in layers.items()
            },
        )
    if size is not None:
        lengths = WH(w=size.x, h=size.y)
        given["width"], given["height"] = lengths.w, lengths.h
    if args.rotation is not None:
        given["rotation"] = (args.rotation + rotation_of(footprint)) % 360
    if (hole := args.hole) is not None:
        given["hole"] = Hole(
            shape=hole.shape, width=hole.size.x, height=hole.size.y, plated=hole.plated
        )
    if args.zone_connection is not None:
        inherit = args.zone_connection == "inherit"
        given["zone_connect"] = "inherited" if inherit else args.zone_connection
    overrides: dict[str, Any] = {}
    if args.overrides is not None:
        overrides |= args.overrides.model_dump(exclude_unset=True)
    if args.thermal is not None:
        thermal = args.thermal.model_dump(exclude_unset=True)
        overrides |= {f"thermal_{name}": value for name, value in thermal.items()}
    if overrides:
        given["overrides"] = PadOverrides(**overrides)
    if args.post_machining is not None:
        given["post_machining"] = PostMachining(**_machining(args.post_machining))
    return PadChanges(**{name: value for name, value in given.items() if value is not None})


def _machining(sides: BothSides) -> dict[str, Machining | None]:
    found: dict[str, Machining | None] = {}
    for side in sides.model_fields_set:
        wanted: MachiningMode | None = getattr(sides, side)
        if wanted is None or wanted.mode == "none":
            found[side] = None
        elif wanted.diameter is None:
            raise bad(f"post_machining.{side}.diameter", "missing", "Give the diameter.")
        else:
            found[side] = Machining(**wanted.model_dump())
    return found


#: The library's names of the arguments, for its error messages.
_ARGUMENTS = {"drill": "hole", "roundrect_rratio": "roundrect_ratio", "hole.height": "hole.size"}


def _apply(args: EditPlacedPadInput, footprint: Node, pad: Node, info: FormatInfo) -> None:
    if args.post_machining is not None:
        info.require("fmt_via_post_machining")
    before = read_pad(pad)
    try:
        apply_changes(pad, _changes(args, footprint), info)
    except OkmError as exc:
        if (name := exc.fields.get("field")) in _ARGUMENTS:
            exc.fields["field"] = _ARGUMENTS[name]
        raise
    layers = pad.find("layers")
    moved = read_pad(pad)["layers"] != before["layers"]
    if layers is not None and moved and footprint.value_of("layer") == "B.Cu":
        swap = {"F": "B", "B": "F"}  # new layers are those of a footprint on the front
        for i, atom in enumerate(layers.atoms()):
            side, _, rest = atom.value.partition(".")
            layers.set(i, f"{swap.get(side, side)}.{rest}")
    if args.offset is not None:
        drill = pad.find("drill")
        if drill is None:
            layers = pad.find("layers")
            assert layers is not None
            drill = pad.insert_before(layers, build("drill"))
        drill.set_child("offset", *args.offset.point)
    if (removal := args.unconnected_layer_removal) is not None:
        if pad.get(1) != "thru_hole":
            raise bad("unconnected_layer_removal", "no_hole", "Only a plated hole has this.")
        keep = removal != "remove_all_unconnected"
        for head in ("remove_unused_layers", "keep_end_layers"):
            if (old := pad.find(head)) is not None:
                pad.remove(old)
        flags = [build("remove_unused_layers", removal != "keep_all")]
        flags += [build("keep_end_layers", keep)] if removal != "keep_all" else []
        for flag in flags:
            pad.insert_before(_after_layers(pad), flag)
    if (drop := args.teardrop) is not None:
        if (old := pad.find("teardrops")) is not None:
            pad.remove(old)
        pad.insert_before(_last(pad), _teardrop_node(drop))
    _check(args, pad)


def _last(pad: Node) -> Node:
    return pad.find("uuid") or list(pad.nodes())[-1]


def _after_layers(pad: Node) -> Node:
    nodes = list(pad.nodes())
    heads = [n.head for n in nodes]
    place = heads.index("layers") + 1 if "layers" in heads else len(nodes) - 1
    return nodes[min(place, len(nodes) - 1)]


def _teardrop_node(drop: Teardrop) -> Node:
    return build(
        "teardrops",
        build("best_length_ratio", drop.best_length_ratio),
        build("max_length", drop.max_length),
        build("best_width_ratio", drop.best_width_ratio),
        build("max_width", drop.max_width),
        build("curved_edges", drop.curve_points > 0),
        build("filter_ratio", 0.9),
        build("enabled", drop.enabled),
        build("allow_two_segments", drop.allow_two_segments),
        build("prefer_zone_connections", drop.prefer_zone_connection),
    )


def _check(args: EditPlacedPadInput, pad: Node) -> None:
    facts = read_pad(pad)
    shapes = copper_shapes(pad).values()
    for shape in shapes:
        width, height = shape["size"]
        if shape["shape"] == "circle" and width != height:
            raise bad("size", "not_round", "A circle is as high as it is wide.")
    hole = facts["hole"]
    if pad.get(1) == "thru_hole" and hole is not None and (args.hole or args.size or args.type):
        wide, high = hole["size"]
        if any(
            s["shape"] != "custom" and (wide >= s["size"][0] or high >= s["size"][1])
            for s in shapes
        ):
            raise bad("hole", "hole_larger_than_pad", "The hole leaves no copper around it.")


# Nets -------------------------------------------------------------------------------------------


def _set_net(changes: Changes, pad: Node, name: str) -> None:
    old = pad.find("net")
    if not name:
        if old is not None:
            pad.remove(old)
        return
    node = changes.board.net_node(name, pad=True)
    pad.replace(old, node) if old is not None else pad.insert_before(_last(pad), node)


async def edit_placed_pad(args: EditPlacedPadInput, ctx: ToolContext) -> EditPlacedPadOutput:
    target = {"board", "expected_revision", "reference", "uuid", "pad", "pad_uuid"}
    given = {
        name
        for name in args.model_fields_set - target - {"allow_routed_change"}
        if getattr(args, name) is not None
    }
    if not given:
        raise bad("pad", "no_value", "Give at least one thing to change.")
    if given >= _NET:
        raise bad("net", "one_of", "Give net or swap_net_with, not both.")
    if args.swap_net_with == args.pad:
        raise bad("swap_net_with", "same_pad", "A pad cannot swap nets with itself.")

    def plan(changes: Changes) -> tuple[Node, str | None, int, list[Node]]:
        board = changes.board
        footprint = pick(board, args.reference, args.uuid)
        pads = pads_of(footprint, board.layers.copper)
        pad = _choose(pads, args)
        nets: list[tuple[PlacedPad, str]] = []
        own = board.net_of(pad.node) or ""
        if args.net is not None:
            nets = [(pad, resolve_net(board, args.net, ctx.warn) if args.net else "")]
        if args.swap_net_with is not None:
            others = [p for p in pads if p.number == args.swap_net_with]
            theirs = {board.net_of(p.node) or "" for p in others}
            if not others:
                raise OkmError(
                    ErrorKind.NOT_FOUND,
                    f"{pad.reference} has no pad {args.swap_net_with}.",
                    what="pad",
                    name=args.swap_net_with,
                    field="swap_net_with",
                )
            if len(theirs) > 1:
                message = f"The pads {args.swap_net_with} are on different nets."
                raise bad("swap_net_with", "several_nets", message)
            nets = [(pad, theirs.pop()), *((p, own) for p in others)]
        nets = [(p, name) for p, name in nets if (board.net_of(p.node) or "") != name]
        if any(name for p, name in nets if p.node.get(1) == "np_thru_hole"):
            raise bad("net", "npth_net", "A hole without plating has no net.")
        joined = Joined(board) if nets else None
        affected = {
            item_id(n): n for p, _ in nets for n in (joined.to(p) if joined is not None else ())
        }
        if affected and not args.allow_routed_change:
            raise _routed(pad, list(affected.values()))
        if is_locked(footprint) and given - _LOOSE:
            refuse_locked([footprint], "changed")
        if args.teardrop is not None and changes.edit.live:
            raise unrepresentable(footprint, "the teardrop settings of its pads")
        index = list(footprint.find_all("pad")).index(pad.node)

        def change() -> None:
            _apply(args, footprint, pad.node, board.info)
            for p, name in nets:
                _set_net(changes, p.node, name)
            if pad.node.get(1) == "np_thru_hole":
                _set_net(changes, pad.node, "")

        changes.rebuild(footprint, change, same_pads)
        return footprint, item_id(pad.node), index, list(affected.values())

    result = await edit_footprints(ctx, args, plan, "edit_placed_pad")
    planned, pad_id, index, affected = result.value
    footprint = result.item(planned)
    board = result.board
    pads = pads_of(footprint, board.layers.copper)
    node = list(planned.find_all("pad"))[index]
    found = next((p for p in pads if item_id(p.node) == pad_id), None) or next(
        p for p in pads if p.number == args.pad and read_pad(p.node)["net"] == read_pad(node)["net"]
    )
    swapped = next((p for p in pads if p.number == args.swap_net_with), None)
    if result.changed and given - _NET:
        ctx.warn(
            "pad_differs_from_library",
            "The pad no longer follows the library. update_footprints_from_library would undo "
            "this change.",
        )
    return EditPlacedPadOutput(
        pad=PadDetail(**describe_pad(board, found), **_detail(found.node)),
        swapped_with=None
        if swapped is None
        else SwappedPad(
            number=swapped.number,
            uuid=item_id(swapped.node) or "",
            net=board.net_of(swapped.node) or "",
        ),
        routed_copper_affected=[JoinedCopper(**describe_joined(n)) for n in affected],
        **result.fields(),
    )


def _routed(pad: PlacedPad, copper: list[Node]) -> OkmError:
    items = [describe_joined(n) for n in copper]
    return OkmError(
        ErrorKind.PLAN_BLOCKED,
        f"{len(items)} routed item(s) touch pad {pad.number} of {pad.reference}, so changing its "
        "net could make a short circuit. Nothing was changed.",
        reason="routed_pad_net_change",
        hint="Reroute first, or pass allow_routed_change.",
        operation="edit_placed_pad",
        reasons=[
            {"code": "routed_pad_net_change", "message": f"A {i['kind']} touches the pad.", **i}
            for i in items[:50]
        ],
    )


def _detail(pad: Node) -> dict[str, Any]:
    facts = read_pad(pad)
    front = facts["copper"]["F.Cu"]
    hole, overrides = facts["hole"], facts["overrides"]
    delta = front.get("trapezoid_delta")
    thermal = {n.removeprefix("thermal_"): v for n, v in overrides.items() if "thermal" in n}
    return {
        "offset": _size(front["offset"]),
        "roundrect_ratio": front.get("roundrect_ratio"),
        "chamfer": front.get("chamfer"),
        "trapezoid_delta": None if delta is None else _size(delta),
        "hole": None if hole is None else HoleInfo(**{**hole, "size": _size(hole["size"])}),
        "thermal": thermal,
        "overrides": {n: v for n, v in overrides.items() if "thermal" not in n},
        **{
            name: facts[name]
            for name in (
                "zone_connection",
                "teardrop",
                "post_machining",
                "backdrill",
                "unconnected_layer_removal",
            )
        },
    }


def _size(point: tuple[float, float]) -> Size:
    return Size(x=point[0], y=point[1])
