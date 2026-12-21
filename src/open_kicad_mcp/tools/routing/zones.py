# SPDX-License-Identifier: Apache-2.0
"""Copper zones and rule areas."""

from __future__ import annotations

from typing import Annotated, Any, Literal

from pydantic import Field

from open_kicad_mcp.errors import ErrorKind, OkmError
from open_kicad_mcp.kicad.board import (
    BoardDoc,
    BoardEdit,
    Box,
    Facts,
    edit_board,
    facts_of,
    item_id,
    read_board,
)
from open_kicad_mcp.kicad.board.access import LiveBoard, board_path, route_board
from open_kicad_mcp.kicad.board.actions import ZONE_FILL, require_measured, run_on_items
from open_kicad_mcp.kicad.board.contact import reference_of
from open_kicad_mcp.kicad.board.routing import (
    HATCH,
    ZONE_DEFAULTS,
    copper_layer,
    create,
    resolve_net,
    update,
)
from open_kicad_mcp.kicad.board.schemas import (
    XY,
    BoardEditInput,
    BoardEditOutput,
    BoardReadInput,
    BoardReadOutput,
    Millimetres,
    PositiveMm,
    xy,
)
from open_kicad_mcp.kicad.board.zones import (
    board_loops,
    filled_area,
    filled_copy,
    filled_regions,
    refill_live,
    simple_polygon,
    simplify,
    take_fills,
)
from open_kicad_mcp.kicad.ipc import outcome_uncertain
from open_kicad_mcp.kicad.netclasses import read_project
from open_kicad_mcp.kicad.schematic.hierarchy import walk_hierarchy
from open_kicad_mcp.kicad.sexpr import Node
from open_kicad_mcp.server import ToolContext
from open_kicad_mcp.toolsets import ToolInput

from .common import Bounds, Row, Uuids, bad, by_uuid, carry_out, only, refill
from .nets import corners_of
from .tracks import CopperLayer, NetName

NotNegative = Annotated[float, Field(ge=0, allow_inf_nan=False)]
Outline = Annotated[
    list[XY], Field(min_length=3, description="Corners in mm. The last is joined to the first.")
]
_REFILL = "Let KiCad refill the zones afterwards. Only while the board is open there."


def zone_row(node: Node, owner: str | None = None) -> Row:
    """Everything about a zone but its geometry."""
    facts = facts_of(node)
    rule_area = facts["keepouts"] is not None
    kept = {k: v for k, v in facts.items() if k not in ("type", "outline", "cutouts", "filled")}
    area = filled_area(node)
    return {
        "uuid": item_id(node),
        "zone_kind": "rule_area" if rule_area else "copper",
        **kept,
        "net": facts["net"] or "",
        "outline_point_count": len(facts["outline"]),
        "bbox": corners_of(Box.around(facts["outline"])),
        "is_filled": area is not None,
        "filled_area": None if area is None else round(area, 6),
        "layer_overrides": {
            layer: {"hatch_offset": xy(v["hatch_offset"])}
            for layer, v in facts["layer_overrides"].items()
        },
        "footprint": owner,
    }


async def _refill(
    ctx: ToolContext, args: BoardEditInput, wanted: bool, fields: Row
) -> BoardDoc | None:
    """Refill after a live change. A failure is only a warning, because the zone is there."""
    if fields["source"] != "live":
        ctx.warn(
            "zone_unfilled",
            "Zone fills in the file are missing or out of date. Run refill_zones, or refill the "
            "zones in KiCad.",
        )
        return None
    return await refill(ctx, args.board, fields) if wanted else None


# add_zone ---------------------------------------------------------------------------------------


class Hatch(ToolInput):
    orientation: Annotated[Millimetres, Field(description="Degrees.")] = 0
    width: PositiveMm = 1
    gap: PositiveMm = 1.5
    smoothing_level: Annotated[int, Field(ge=0, le=3)] = 0
    smoothing_ratio: Annotated[float, Field(ge=0, le=1)] = 0.1
    min_hole_area: Annotated[
        NotNegative, Field(description="The smallest hole to keep, as a share of a whole hole.")
    ] = 0.3
    border: Annotated[
        Literal["hatch", "solid"],
        Field(description="Width of the border: hatch is the line width, solid is min_width."),
    ] = "hatch"


class LayerOverride(ToolInput):
    hatch_offset: XY


class AddZoneInput(BoardEditInput):
    net: NetName
    layer: Annotated[CopperLayer | None, Field(description="Or give layers.")] = None
    layers: Annotated[
        list[str] | None, Field(min_length=1, description="A zone on several copper layers.")
    ] = None
    outline: Annotated[
        Outline | None, Field(description="Corners in mm. Default: the outline of the board.")
    ] = None
    clearance: NotNegative = 0.5
    min_width: PositiveMm = 0.25
    priority: Annotated[int, Field(ge=0, description="Higher zones fill first.")] = 0
    name: str = ""
    pad_connection: Literal["thermal", "solid", "none", "thermal_tht_only"] = "thermal"
    thermal_gap: NotNegative = 0.5
    spoke_width: PositiveMm = 0.5
    island_removal: Annotated[
        Literal["always", "never", "below_area"], Field(description="Unconnected fill to remove.")
    ] = "always"
    min_island_area: Annotated[
        PositiveMm | None, Field(description="mm², required with below_area.")
    ] = None
    fill_mode: Literal["solid", "hatch", "hatched"] = "solid"
    hatch: Annotated[Hatch | None, Field(description="With fill_mode hatch.")] = None
    corner_smoothing: Literal["none", "chamfer", "fillet"] = "none"
    corner_radius: NotNegative = 0
    layer_overrides: Annotated[
        dict[str, LayerOverride] | None, Field(description="KiCad 10: hatch offset by layer.")
    ] = None
    refill: Annotated[bool, Field(description=_REFILL)] = True


class AddZoneOutput(BoardEditOutput):
    zone: Row
    refilled: bool


def _corners(outline: list[XY]) -> list[Any]:
    return simple_polygon([p.point for p in outline])


def _needs(board: BoardDoc, capability: str, what: str) -> None:
    if not board.info.supports(capability):
        raise OkmError(
            ErrorKind.UNSUPPORTED_CAPABILITY,
            f"KiCad 9 boards cannot hold {what}.",
            capability=capability,
            required_version="10",
        )


def _layers(board: BoardDoc, names: list[str]) -> list[str]:
    layers = [copper_layer(board, raw, field="layers") for raw in names]
    if len(set(layers)) != len(layers):
        raise bad("layers", "duplicate_layer", "A layer is given twice.")
    return [layer for layer in board.layers.copper if layer in layers]


def _hatch(args: AddZoneInput) -> Facts | None:
    if args.fill_mode == "solid":
        if args.hatch is not None:
            raise bad("hatch", "not_hatched", "hatch needs fill_mode: hatch.")
        return None
    given = (args.hatch or Hatch()).model_dump()
    if args.hatch is not None and given["width"] < args.min_width:
        raise bad("hatch", "hatch_too_thin", "The hatch width cannot be below min_width.")
    return {**{name: float(given[name]) for name in HATCH}, "border": given["border"]}


async def add_zone(args: AddZoneInput, ctx: ToolContext) -> AddZoneOutput:
    if (args.layer is None) == (args.layers is None):
        raise bad("layer", "one_of_layer_layers", "Give either layer or layers.")
    if (args.island_removal == "below_area") != (args.min_island_area is not None):
        raise bad("min_island_area", "min_island_area", "min_island_area goes with below_area.")
    if args.corner_smoothing != "none" and not args.corner_radius:
        raise bad("corner_radius", "corner_radius_required", "Corner smoothing needs a radius.")
    outline = None if args.outline is None else _corners(args.outline)
    hatch = _hatch(args)
    plain = ("name", "clearance", "min_width", "priority", "pad_connection", "thermal_gap")
    plain += ("spoke_width", "island_removal", "min_island_area")
    plain += ("corner_smoothing", "corner_radius")

    def plan(edit: BoardEdit) -> Node:
        board = edit.board
        net = resolve_net(board, args.net, ctx.warn)
        layers = _layers(board, args.layers or [args.layer or ""])
        overrides: Facts = {}
        for raw, override in (args.layer_overrides or {}).items():
            _needs(board, "fmt_zone_layer_override", "settings for one layer of a zone")
            layer = copper_layer(board, raw, field="layer_overrides")
            if layer not in layers:
                raise bad("layer_overrides", "layer_not_in_zone", f"The zone is not on {raw}.")
            overrides[layer] = {"hatch_offset": override.hatch_offset.point}
        facts = {
            **ZONE_DEFAULTS,
            **{name: getattr(args, name) for name in plain},
            "net": net,
            "layers": layers,
            "outline": outline or simple_polygon(board_loops(board)[0]),
            "fill_mode": "solid" if hatch is None else "hatch",
            "hatch": hatch,
            "layer_overrides": overrides,
        }
        return create(edit, "zone", facts, ctx.warn)

    done = await carry_out(ctx, args, plan, "add_zone")
    filled = await _refill(ctx, args, args.refill, done.fields)
    node = (filled or done.board).item(item_id(done.value) or "") or done.value
    return AddZoneOutput(zone=zone_row(node), refilled=filled is not None, **done.fields)


# add_rule_area ----------------------------------------------------------------------------------


class KeepOut(ToolInput):
    """What may not be in the area."""

    copper_fill: bool = False
    tracks: bool = False
    vias: bool = False
    pads: bool = False
    footprints: bool = False


class Placement(ToolInput):
    source_type: Literal["sheet", "component_class", "group"]
    source: Annotated[
        str, Field(min_length=1, description="Sheet path such as /power/, class or group name.")
    ]


class AddRuleAreaInput(BoardEditInput):
    name: Annotated[str, Field(min_length=1)]
    layers: Annotated[list[str], Field(min_length=1)]
    outline: Outline
    keep_out: Annotated[
        KeepOut | None, Field(description="Default: only copper_fill, or nothing with placement.")
    ] = None
    placement: Annotated[
        Placement | None, Field(description="Make the area the place for these footprints.")
    ] = None
    refill: Annotated[bool, Field(description=_REFILL)] = True


class AddRuleAreaOutput(BoardEditOutput):
    zone: Row
    verified: Annotated[bool, Field(description="The area was read back as it was asked for.")]
    refilled: bool


def _sources(board: BoardDoc, args: AddRuleAreaInput, ctx: ToolContext) -> set[str]:
    """The names that a placement area can refer to."""
    assert args.placement is not None
    path = board_path(ctx, args.board)
    if args.placement.source_type == "group":
        return {n.get(0) or "" for n in board.root.find_all("group")} - {""}
    if args.placement.source_type == "sheet":
        found = {f.value_of("sheetname") or "" for f in board.footprints()}
        root = path.with_suffix(".kicad_sch")
        if root.is_file():
            design = walk_hierarchy(root, allowed_roots=ctx.settings.allowed_roots)
            found |= {sheet.sheet_path for sheet in design.instances}
        return found - {""}
    rows = [f.find("component_classes") for f in board.footprints()]
    found = {c.get(0) or "" for row in rows if row for c in row.find_all("class")}
    try:
        project: Any = read_project(path.with_suffix(".kicad_pro"))[0]
    except OkmError:
        return found
    stored: Any = project.get("component_class_settings") or {}
    return found | {row.get("component_class") for row in stored.get("assignments") or []}


async def add_rule_area(args: AddRuleAreaInput, ctx: ToolContext) -> AddRuleAreaOutput:
    keep_out = args.keep_out or KeepOut(copper_fill=args.placement is None)
    flags = keep_out.model_dump()
    if not any(flags.values()) and args.placement is None:
        raise bad("keep_out", "nothing_kept_out", "At least one keep_out flag must be true.")
    outline = _corners(args.outline)

    def plan(edit: BoardEdit) -> Node:
        board = edit.board
        placement = None
        if args.placement is not None:
            if args.placement.source_type == "group":
                _needs(board, "fmt_zone_group_placement", "a placement area for a group")
            known = _sources(board, args, ctx)
            if args.placement.source not in known:
                what = args.placement.source_type
                raise OkmError(
                    ErrorKind.NOT_FOUND,
                    f"There is no {what.replace('_', ' ')} {args.placement.source!r}.",
                    what=what,
                    name=args.placement.source,
                    candidates=sorted(known)[:20],
                )
            placement = args.placement.model_dump()
        facts = {
            "name": args.name,
            "net": None,
            "layers": _layers(board, args.layers),
            "outline": outline,
            "clearance": 0.0,
            "keepouts": flags,
            "placement": placement,
        }
        node = create(edit, "zone", facts, ctx.warn)
        made.append(item_id(node) or "")
        return node

    made: list[str] = []
    try:
        done = await carry_out(ctx, args, plan, "add_rule_area")
    except OkmError as exc:
        if exc.kind is ErrorKind.READBACK_MISMATCH and made:
            await _take_back(ctx, args.board, made[-1], exc)
        raise
    filled = await _refill(ctx, args, args.refill, done.fields)
    node = done.board.item(item_id(done.value) or "") or done.value
    return AddRuleAreaOutput(
        zone=zone_row(node),
        verified=True,  # or the edit would have failed with readback_mismatch
        refilled=filled is not None,
        **done.fields,
    )


async def _take_back(ctx: ToolContext, board: str, uuid: str, exc: OkmError) -> None:
    """Delete a rule area that KiCad did not make as asked (A-RTE-08), and say so in ``exc``."""

    def drop(edit: BoardEdit) -> bool:
        node = edit.board.item(uuid)
        if node is not None:
            edit.delete([node])
        return node is not None

    try:
        result = await edit_board(ctx, board, drop, operation="add_rule_area")
    except OkmError as undo:
        raise OkmError(
            ErrorKind.OUTCOME_UNCERTAIN,
            f"{exc.message} Deleting the new rule area failed too: {undo.message}",
            reason="compensation_failed",
            operation="add_rule_area",
            uuid=uuid,
            details=exc.fields.get("details"),
        ) from undo
    exc.fields["compensated"] = result.value
    if result.value:
        exc.message = f"{exc.message} The new rule area {uuid} was deleted again."


# list_zones -------------------------------------------------------------------------------------


class ListZonesInput(BoardReadInput):
    net: NetName | None = None
    layer: CopperLayer | None = None
    bbox: Annotated[Bounds | None, Field(description="Zones whose extent meets this box.")] = None
    zone_kind: Literal["copper", "rule_area", "all"] = "all"
    include_fill: Annotated[bool, Field(description="Return the filled polygons.")] = False
    fill_simplify_tolerance: Annotated[
        NotNegative, Field(description="Leave out points of the fill that matter less, mm.")
    ] = 0
    max_fill_points: Annotated[int, Field(ge=1)] = 50_000


class ListZonesOutput(BoardReadOutput):
    count: int
    zones: list[Row]
    fill_truncated: Annotated[bool, Field(description="Some fills were left out.")]


def all_zones(board: BoardDoc) -> list[tuple[Node, str | None]]:
    """Every zone with the reference of the footprint that owns it."""
    found: list[tuple[Node, str | None]] = []
    for node in board.items():
        if node.head == "zone":
            found.append((node, None))
        elif node.head == "footprint":
            found += [(zone, reference_of(node)) for zone in node.find_all("zone")]
    return found


async def list_zones(args: ListZonesInput, ctx: ToolContext) -> ListZonesOutput:
    read = await read_board(ctx, args.board, args.board_source)
    board = read.board
    net = None if args.net is None else resolve_net(board, args.net, ctx.warn)
    layer = None if args.layer is None else copper_layer(board, args.layer)

    def wanted(row: Row) -> bool:
        if (
            (net is not None and row["net"] != net)
            or (layer is not None and layer not in row["layers"])
            or args.zone_kind not in ("all", row["zone_kind"])
        ):
            return False
        if args.bbox is None or row["bbox"] is None:
            return True
        box, at = args.bbox.box, row["bbox"]
        across = at["x1"] <= box.x_max and at["x2"] >= box.x_min
        return across and at["y1"] <= box.y_max and at["y2"] >= box.y_min

    rows: list[Row] = []
    left, truncated = args.max_fill_points, False
    for node, owner in all_zones(board):
        row = zone_row(node, owner)
        if not wanted(row):
            continue
        rows.append(row)
        if args.include_fill:
            fill, points = _fill(node, args.fill_simplify_tolerance)
            row["fill_truncated"] = points > left
            row["fill"] = {} if points > left else fill
            truncated |= points > left
            left -= min(points, left)
    return ListZonesOutput(count=len(rows), zones=rows, fill_truncated=truncated, **read.fields())


def _fill(zone: Node, tolerance: float) -> tuple[Row, int]:
    count = 0
    fill: dict[str, list[Row]] = {}
    for layer, regions in filled_regions(zone).items():
        for region in regions:
            rings = [simplify(ring, tolerance) for ring in (region[0], *region[1])]
            count += sum(map(len, rings))
            drawn = [[xy(p) for p in ring] for ring in rings]
            fill.setdefault(layer, []).append({"outline": drawn[0], "holes": drawn[1:]})
    return fill, count


# delete_zones -----------------------------------------------------------------------------------


class DeleteZonesInput(BoardEditInput):
    uuids: Uuids
    dry_run: bool = False


class DeleteZonesOutput(BoardEditOutput):
    dry_run: bool
    deleted_count: int
    deleted: list[Row]
    would_delete: list[Row]


def _zones(board: BoardDoc, uuids: Uuids) -> list[Node]:
    wanted = {uuids} if isinstance(uuids, str) else set(uuids)
    for node, owner in all_zones(board):
        if owner is not None and item_id(node) in wanted:
            raise bad(
                "uuids",
                "footprint_owned",
                f"The zone {item_id(node)} belongs to the footprint {owner}.",
            )
    found = by_uuid(board, uuids)
    only(found, ["zone"], "not_a_zone", "Only zones and rule areas can be given here.")
    return found


async def delete_zones(args: DeleteZonesInput, ctx: ToolContext) -> DeleteZonesOutput:
    def plan(edit: BoardEdit) -> list[Row]:
        zones = _zones(edit.board, args.uuids)
        rows = [zone_row(z) for z in zones]
        edit.delete(zones)
        return rows

    done = await carry_out(ctx, args, plan, "delete_zones", dry_run=args.dry_run)
    return DeleteZonesOutput(
        dry_run=args.dry_run,
        deleted_count=0 if args.dry_run else len(done.value),
        deleted=[] if args.dry_run else done.value,
        would_delete=done.value if args.dry_run else [],
        **done.fields,
    )


# refill_zones -----------------------------------------------------------------------------------


class RefillZonesInput(BoardEditInput):
    action: Annotated[
        Literal["fill", "unfill"], Field(description="unfill removes the stored fills.")
    ] = "fill"
    zone_uuids: Annotated[
        list[str] | None,
        Field(
            min_length=1,
            description="Only these zones. To fill, the board must be open in KiCad 10. "
            "Default: all.",
        ),
    ] = None
    timeout_seconds: Annotated[int, Field(ge=10, le=1800)] = 120


class RefillZonesOutput(BoardEditOutput):
    action: Literal["fill", "unfill"]
    method: Literal["ipc", "kicad_cli", "file"]
    zones_refilled: int | None


async def refill_zones(args: RefillZonesInput, ctx: ToolContext) -> RefillZonesOutput:
    if args.action == "unfill":
        return await _unfill(args, ctx)
    path = board_path(ctx, args.board)
    route = await route_board(ctx.kicad.ipc(), path)
    if route.refusal is not None:
        raise route.refusal
    if args.zone_uuids is not None and route.write != "live":
        raise OkmError(
            ErrorKind.UNSUPPORTED_CAPABILITY,
            "Only KiCad 10 with the board open can refill some zones and not others.",
            hint="Leave out zone_uuids, or open the board in KiCad 10.",
            capability="zone_subset_refill",
        )
    read = await read_board(ctx, args.board)
    if args.expected_revision not in (None, read.board.revision):
        raise OkmError(
            ErrorKind.CONFLICT,
            f"{path.name} changed since it was read.",
            reason="revision_mismatch",
            expected_revision=args.expected_revision,
            current_revision=read.board.revision,
        )
    copper = [n for n in read.board.root.find_all("zone") if facts_of(n)["keepouts"] is None]
    if route.write == "live" and args.zone_uuids is not None:
        assert read.live is not None
        return await _refill_some(read.board, read.live, args, ctx)
    if route.write == "live":
        assert read.live is not None
        board = await refill_live(read.live, args.timeout_seconds, "refill_zones")
        return RefillZonesOutput(
            action="fill",
            method="ipc",
            zones_refilled=len(copper),
            source="live",
            revision=board.revision,
            changed=board.revision != read.board.revision,
            saved=False,
        )
    filled = await filled_copy(
        ctx.kicad.cli_runner(), path, read.board, float(args.timeout_seconds)
    )
    result = await edit_board(
        ctx,
        args.board,
        lambda edit: take_fills(edit, filled),
        operation="refill_zones",
        expected_revision=read.board.revision,
    )
    return RefillZonesOutput(
        action="fill",
        method="kicad_cli",
        zones_refilled=len(copper),
        **{**result.fields(), "saved": True},
    )


async def _refill_some(
    before: BoardDoc, live: LiveBoard, args: RefillZonesInput, ctx: ToolContext
) -> RefillZonesOutput:
    """Fill only the named zones: KiCad's zone fill action on them, selected (P3)."""
    try:
        await require_measured(live, "refill some zones and not others")
    except OkmError as exc:
        exc.fields["capability"] = "zone_subset_refill"
        exc.hint = "Leave out zone_uuids to refill every zone."
        raise
    zones = _zones(before, args.zone_uuids or [])
    if rules := [item_id(z) for z in zones if facts_of(z)["keepouts"] is not None]:
        raise bad(
            "zone_uuids", "rule_area", f"Rule areas have no fill: {', '.join(map(str, rules))}."
        )
    uuids = [item_id(z) or "" for z in zones]
    await run_on_items(
        live,
        uuids,
        ZONE_FILL,
        operation="refill_zones",
        warn=ctx.warn,
        timeout_s=args.timeout_seconds,
    )
    after = await live.snapshot()
    found = {item_id(z): z for z in after.root.find_all("zone")}
    if any(u not in found for u in uuids):
        raise outcome_uncertain("refill_zones", "zones_missing")
    empty = [u for u in uuids if not facts_of(found[u])["filled"]]
    changed = after.revision != before.revision
    if empty and not changed:
        raise OkmError(
            ErrorKind.UNSUPPORTED_CAPABILITY,
            "KiCad took the zone fill but left the zones without copper.",
            capability="zone_subset_refill",
            reason="fill_not_applied",
            zones=empty,
            hint="Refill every zone by leaving out zone_uuids.",
        )
    if empty:
        ctx.warn(
            "zone_not_filled",
            f"KiCad left {len(empty)} of the zones without copper (no room for any): "
            + ", ".join(empty),
        )
    return RefillZonesOutput(
        action="fill",
        method="ipc",
        zones_refilled=len(uuids),
        source="live",
        revision=after.revision,
        changed=changed,
        saved=False,
    )


async def _unfill(args: RefillZonesInput, ctx: ToolContext) -> RefillZonesOutput:
    def plan(edit: BoardEdit) -> int:
        board = edit.board
        zones = _zones(board, args.zone_uuids) if args.zone_uuids else board.root.find_all("zone")
        filled = [z for z in zones if facts_of(z)["filled"]]
        for zone in filled:
            update(edit, zone, {"filled": False})
        return len(filled)

    done = await carry_out(ctx, args, plan, "unfill_zones")
    live = done.fields["source"] == "live"
    return RefillZonesOutput(
        action="unfill",
        method="ipc" if live else "file",
        zones_refilled=done.value,
        **{**done.fields, "saved": not live},
    )
