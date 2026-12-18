# SPDX-License-Identifier: Apache-2.0
"""Finding footprints, and reading their properties, extents and pads."""

from __future__ import annotations

from collections.abc import Callable
from fnmatch import fnmatchcase
from typing import Annotated, Any, Literal

from pydantic import Field

from open_kicad_mcp.errors import ErrorKind, OkmError
from open_kicad_mcp.kicad.board import BoardDoc, Box, facts_of, is_copper, item_id, read_board
from open_kicad_mcp.kicad.board.contact import PlacedPad, pads_of
from open_kicad_mcp.kicad.board.footprint_geometry import (
    Presence,
    extents_of,
    natural_pads,
    outline_of,
    pad_box,
    pad_layers,
    region_has,
)
from open_kicad_mcp.kicad.board.footprint_model import (
    copper_shapes,
    number_of,
    reference_of,
    words_of,
)
from open_kicad_mcp.kicad.board.groups import group_by_member
from open_kicad_mcp.kicad.board.placed_pads import fabrication_property
from open_kicad_mcp.kicad.board.schemas import (
    XY,
    BoardReadInput,
    BoardReadOutput,
    Millimetres,
    xy,
)
from open_kicad_mcp.kicad.libraries import natural_key
from open_kicad_mcp.kicad.sexpr import Node
from open_kicad_mcp.server import ToolContext
from open_kicad_mcp.toolsets import Record, ToolInput

from .footprint_common import (
    Bounds,
    Name,
    Reference,
    Side,
    Summary,
    Uuid,
    bad,
    bounds,
    pick,
    pick_some,
    summary,
)

# find_footprint ---------------------------------------------------------------------------------


class FindFootprintInput(BoardReadInput):
    reference: Name | None = None
    value: Name | None = None
    footprint: Annotated[
        Name | None, Field(description="Library id, or the name without the library.")
    ] = None
    match: Annotated[
        Literal["exact", "contains", "glob"],
        Field(description="exact is case-sensitive; the others are not."),
    ] = "exact"


class FindFootprintOutput(BoardReadOutput):
    match_count: int
    matches: list[Summary]


def _matcher(wanted: str, how: str) -> Callable[[str], bool]:
    low = wanted.lower()
    return {
        "exact": lambda text: text == wanted,
        "contains": lambda text: low in text.lower(),
        "glob": lambda text: fnmatchcase(text.lower(), low),
    }[how]


async def find_footprint(args: FindFootprintInput, ctx: ToolContext) -> FindFootprintOutput:
    criteria = {
        name: _matcher(wanted, args.match)
        for name in ("reference", "value", "footprint")
        if (wanted := getattr(args, name)) is not None
    }
    if not criteria:
        raise bad("reference", "missing_filter", "Give reference, value or footprint.")

    def fits(found: dict[str, Any]) -> bool:
        return all(
            test(found[name]) or (name == "footprint" and test(found[name].rpartition(":")[2]))
            for name, test in criteria.items()
        )

    read = await read_board(ctx, args.board, args.board_source)
    matches = [s for n in _sorted(read.board.footprints()) if fits(s := summary(n))]
    return FindFootprintOutput(
        match_count=len(matches), matches=[Summary(**m) for m in matches], **read.fields()
    )


def _sorted(footprints: list[Node]) -> list[Node]:
    return sorted(footprints, key=lambda n: natural_key(reference_of(n)))


# list_footprints --------------------------------------------------------------------------------


class Region(ToolInput):
    x1: Millimetres
    y1: Millimetres
    x2: Millimetres
    y2: Millimetres


class ListFootprintsInput(BoardReadInput):
    layer: Annotated[Side | None, Field(description="Only this side.")] = None
    region: Annotated[
        Region | None, Field(description="Only footprints whose anchor is in this rectangle.")
    ] = None
    match_pad_centers: Annotated[
        bool, Field(description="With region: also keep a footprint with a pad centre inside.")
    ] = False
    include_pads: bool = False


class PadPlace(Record):
    number: str
    net: str | None
    x: float
    y: float


class ListedFootprint(Summary):
    dnp: bool
    board_only: bool
    symbol_path: str | None
    bbox: Bounds | None
    pads: list[PadPlace] | None = None


class ListFootprintsOutput(BoardReadOutput):
    count: int
    footprints: list[ListedFootprint]


async def list_footprints(args: ListFootprintsInput, ctx: ToolContext) -> ListFootprintsOutput:
    if args.match_pad_centers and args.region is None:
        raise bad("match_pad_centers", "needs_region", "match_pad_centers needs a region.")
    read = await read_board(ctx, args.board, args.board_source)
    board, r = read.board, args.region
    region = Box.around([(r.x1, r.y1), (r.x2, r.y2)]) if r else None
    found: list[ListedFootprint] = []
    for node in _sorted(board.footprints()):
        facts = facts_of(node)
        pads = natural_pads(node, board.layers)
        if args.layer is not None and facts["layer"] != args.layer:
            continue
        points = [facts["position"], *(p.position for p in pads if args.match_pad_centers)]
        if region is not None and not region_has(region, points):
            continue
        listed = [
            PadPlace(number=p.number, net=net_of(board, p.node), **xy(p.position)) for p in pads
        ]
        found.append(
            ListedFootprint(
                **summary(node),
                dnp=facts["attributes"]["dnp"],
                board_only=facts["attributes"]["board_only"],
                symbol_path=facts["symbol_link"][0] or None,
                bbox=bounds(extents_of(node, board.layers).raw),
                pads=listed if args.include_pads else None,
            )
        )
    return ListFootprintsOutput(count=len(found), footprints=found, **read.fields())


# get_footprint_properties -----------------------------------------------------------------------


class GetFootprintPropertiesInput(BoardReadInput):
    reference: Reference = None
    uuid: Uuid = None


class FieldInfo(Record):
    name: str
    value: str
    visible: bool
    layer: str
    x: float
    y: float
    rotation: float


class Attributes(Record):
    mounting_type: str
    exclude_from_pos_files: bool
    exclude_from_bom: bool
    board_only: bool
    dnp: bool
    allow_missing_courtyard: bool


class GroupRef(Record):
    uuid: str
    name: str


class GetFootprintPropertiesOutput(BoardReadOutput):
    reference: str
    uuid: str
    value: str
    footprint: str
    description: str
    x: float
    y: float
    rotation: float
    layer: str
    locked: bool
    attributes: Attributes
    fields: list[FieldInfo]
    symbol_path: str | None
    sheet_name: str | None
    sheet_file: str | None
    group: GroupRef | None
    pad_count: int
    model_count: int
    bbox: Bounds | None
    courtyard_bbox: Bounds | None


async def get_footprint_properties(
    args: GetFootprintPropertiesInput, ctx: ToolContext
) -> GetFootprintPropertiesOutput:
    read = await read_board(ctx, args.board, args.board_source)
    node = pick(read.board, args.reference, args.uuid)
    facts = facts_of(node)
    extents = extents_of(node, read.board.layers)
    group = group_by_member(read.board).get(item_id(node) or "")
    path, sheet_name, sheet_file = (part or None for part in facts["symbol_link"])
    return GetFootprintPropertiesOutput(
        **summary(node),
        description=node.value_of("descr") or "",
        attributes=Attributes(**facts["attributes"]),
        fields=[
            FieldInfo(
                name=name,
                value=f["value"],
                visible=f["visible"],
                layer=f["layer"],
                rotation=f["rotation"],
                **xy(f["position"]),
            )
            for name, f in facts["fields"].items()
        ],
        symbol_path=path,
        sheet_name=sheet_name,
        sheet_file=sheet_file,
        group=GroupRef(uuid=item_id(group) or "", name=group.get(0) or "") if group else None,
        pad_count=len(facts["pads"]),
        model_count=len(list(node.find_all("model"))),
        bbox=bounds(extents.raw),
        courtyard_bbox=bounds(extents.courtyard),
        **read.fields(),
    )


# get_footprint_geometry -------------------------------------------------------------------------


class _SomeFootprints(BoardReadInput):
    reference: Reference = None
    uuid: Uuid = None
    references: Annotated[
        list[str] | None,
        Field(min_length=1, description="Several designators. Without any of the three: all."),
    ] = None


class GetFootprintGeometryInput(_SomeFootprints):
    pass


class FootprintExtents(Record):
    reference: str
    uuid: str
    value: str
    footprint: str
    x: float
    y: float
    rotation: float
    layer: str
    raw_bbox: Bounds | None
    body_bbox: Bounds | None
    body_source: Literal["fab", "pads", "raw"]
    pads_bbox: Bounds | None
    courtyard_bbox: Bounds | None
    keepout_bbox: Bounds | None
    fab_bbox: Bounds | None
    silk_bbox: Bounds | None
    text_bbox: Bounds | None


class GetFootprintGeometryOutput(BoardReadOutput):
    count: int
    geometries: list[FootprintExtents]


def _extents(board: BoardDoc, node: Node) -> FootprintExtents:
    found = extents_of(node, board.layers)
    info = {name: value for name, value in summary(node).items() if name != "locked"}
    names = ("raw", "body", "pads", "courtyard", "keepout", "fab", "silk", "text")
    boxes = {f"{name}_bbox": bounds(getattr(found, name)) for name in names}
    return FootprintExtents(**info, **boxes, body_source=found.body_source)  # type: ignore[arg-type]


async def get_footprint_geometry(
    args: GetFootprintGeometryInput, ctx: ToolContext
) -> GetFootprintGeometryOutput:
    read = await read_board(ctx, args.board, args.board_source)
    nodes = pick_some(read.board, args.reference, args.uuid, args.references, optional=True)
    if args.references is None:
        nodes = _sorted(nodes)
    return GetFootprintGeometryOutput(
        count=len(nodes), geometries=[_extents(read.board, n) for n in nodes], **read.fields()
    )


# Pads -------------------------------------------------------------------------------------------


class Size(Record):
    x: float
    y: float


class CopperLayer(Record):
    layer: str
    shape: str
    size: Size


class PadInfo(Record):
    reference: str
    footprint_uuid: str
    uuid: str
    number: str
    x: float
    y: float
    rotation: float
    pad_type: Literal["smd", "through_hole", "npth", "connector"]
    shape: str
    size: Size
    drill: Size | None
    layers: list[str]
    copper_layers: Annotated[
        list[CopperLayer], Field(description="Only when the copper differs between layers.")
    ]
    net: Annotated[str | None, Field(description='"" without a net; null when unreadable.')]
    bbox: Bounds | None
    padstack_mode: Literal["normal", "front_inner_back", "custom"]
    fabrication_property: str | None
    die_length: float | None
    die_delay: float | None
    polygons: dict[str, list[dict[str, float]]] | None = None
    present_on: list[str] | None = None


_TYPES = {"smd": "smd", "thru_hole": "through_hole", "np_thru_hole": "npth", "connect": "connector"}


def net_of(board: BoardDoc, pad: Node) -> str | None:
    """The net of a pad, "" without one, and None when the file names a net it does not list."""
    if name := board.net_of(pad):
        return name
    net = pad.find("net")
    if net is None or not board.info.supports("net_table") or net.get(1) is not None:
        return ""
    number = net.get(0) or "0"
    return "" if number.isdigit() and int(number) in {0, *board.net_table} else None


def describe_pad(board: BoardDoc, pad: PlacedPad) -> dict[str, Any]:
    node = pad.node
    shapes = copper_shapes(node)
    front = shapes["F.Cu"]
    padstack = node.find("padstack")
    drill = [float(w) for w in words_of(node.find("drill")) if w != "oval"]
    size = {"x": front["size"][0], "y": front["size"][1]}
    return {
        "reference": pad.reference,
        "footprint_uuid": item_id(pad.footprint) or "",
        "uuid": item_id(node) or "",
        "number": pad.number,
        **xy(pad.position),
        "rotation": pad.rotation % 360,
        "pad_type": _TYPES.get(node.get(1) or "", "smd"),
        "shape": front["shape"],
        "size": size,
        "drill": {"x": drill[0], "y": drill[-1]} if drill else None,
        "layers": pad_layers(pad, board.layers.copper),
        "copper_layers": [
            {"layer": n, "shape": s["shape"], "size": {"x": s["size"][0], "y": s["size"][1]}}
            for n, s in shapes.items()
            if len(shapes) > 1
        ],
        "net": net_of(board, node),
        "bbox": bounds(pad_box(pad)),
        "padstack_mode": (padstack.value_of("mode") if padstack is not None else None) or "normal",
        "fabrication_property": fabrication_property(node),
        "die_length": number_of(node, "die_length"),
        "die_delay": number_of(node, "die_delay"),
    }


class GetFootprintPadsInput(_SomeFootprints):
    include_polygons: Annotated[
        bool, Field(description="Add the outline of each pad's copper per layer.")
    ] = False
    layers: Annotated[
        list[str] | None,
        Field(min_length=1, description="Copper layers for polygons and layer_presence."),
    ] = None
    layer_presence: Annotated[
        bool,
        Field(description="Add the layers that have copper once unused layers are removed."),
    ] = False


class GetFootprintPadsOutput(BoardReadOutput):
    pad_count: int
    pads: list[PadInfo]
    footprint_position: XY | None


async def get_footprint_pads(
    args: GetFootprintPadsInput, ctx: ToolContext
) -> GetFootprintPadsOutput:
    if args.layers is not None and not (args.include_polygons or args.layer_presence):
        raise bad("layers", "not_used", "layers needs include_polygons or layer_presence.")
    read = await read_board(ctx, args.board, args.board_source)
    board = read.board
    nodes = pick_some(board, args.reference, args.uuid, args.references, optional=True)
    wanted = [
        board.layers.resolve(name, allowed=is_copper, field="layers")
        for name in args.layers or board.layers.copper
    ]
    presence = Presence(board)
    pads: list[PadInfo] = []
    for pad in (p for node in _sorted(nodes) for p in natural_pads(node, board.layers)):
        info = describe_pad(board, pad)
        if args.include_polygons:
            info["polygons"] = {
                name: [xy(p) for p in outline_of(pad.shape(name))]
                for name in wanted
                if name in pad.layers
            }
        if args.layer_presence:
            info["present_on"] = [n for n in presence.layers(pad) if n in wanted]
        pads.append(PadInfo(**info))
    single = args.reference is not None or args.uuid is not None or len(args.references or ()) == 1
    position = facts_of(nodes[0])["position"] if single else None
    return GetFootprintPadsOutput(
        pad_count=len(pads),
        pads=pads,
        footprint_position=XY(**xy(position)) if position else None,
        **read.fields(),
    )


class GetPadInput(BoardReadInput):
    reference: Reference = None
    uuid: Uuid = None
    pad: Annotated[Name, Field(description="Pad number, such as 1 or A1.")]


class GetPadOutput(BoardReadOutput):
    pad: PadInfo
    same_number_count: int
    pads: list[PadInfo]


async def get_pad(args: GetPadInput, ctx: ToolContext) -> GetPadOutput:
    read = await read_board(ctx, args.board, args.board_source)
    node = pick(read.board, args.reference, args.uuid)
    everything = natural_pads(node, read.board.layers)
    found = [PadInfo(**describe_pad(read.board, p)) for p in everything if p.number == args.pad]
    if not found:
        numbers = list(dict.fromkeys(p.number for p in everything if p.number))
        raise OkmError(
            ErrorKind.NOT_FOUND,
            f"{reference_of(node)} has no pad {args.pad}. It has: {', '.join(numbers)}.",
            what="pad",
            name=args.pad,
            available=numbers,
        )
    return GetPadOutput(
        pad=found[0],
        same_number_count=len(found),
        pads=found if len(found) > 1 else [],
        **read.fields(),
    )


class GetNetPadsInput(BoardReadInput):
    net: Annotated[Name, Field(description="Exact net name.")]


class GetNetPadsOutput(BoardReadOutput):
    net: str
    pad_count: int
    pads: list[PadInfo]


async def get_net_pads(args: GetNetPadsInput, ctx: ToolContext) -> GetNetPadsOutput:
    read = await read_board(ctx, args.board, args.board_source)
    board = read.board
    found = [
        pad
        for node in _sorted(board.footprints())
        for pad in pads_of(node, board.layers.copper)
        if board.net_of(pad.node) == args.net
    ]
    found.sort(key=lambda p: (natural_key(p.reference), natural_key(p.number)))
    if not found and args.net not in board.net_names():
        ctx.warn("net_has_no_pads", f"Nothing on this board uses the net {args.net}.")
    return GetNetPadsOutput(
        net=args.net,
        pad_count=len(found),
        pads=[PadInfo(**describe_pad(board, p)) for p in found],
        **read.fields(),
    )
