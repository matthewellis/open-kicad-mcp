# SPDX-License-Identifier: Apache-2.0
"""edit_zone: change one copper zone in place (A-INV-RTE-09)."""

from __future__ import annotations

from typing import Annotated, Literal

from pydantic import Field

from open_kicad_mcp.kicad.board import BoardEdit, Facts, facts_of, item_id
from open_kicad_mcp.kicad.board.items import differences
from open_kicad_mcp.kicad.board.routing import (
    HATCH,
    Warn,
    copper_layer,
    resolve_net,
    update,
)
from open_kicad_mcp.kicad.board.schemas import BoardEditInput, BoardEditOutput, PositiveMm
from open_kicad_mcp.kicad.board.zones import ring_inside
from open_kicad_mcp.kicad.sexpr import Node
from open_kicad_mcp.server import ToolContext

from .common import Row, bad, by_uuid, carry_out, only
from .zones import (
    _REFILL,  # pyright: ignore[reportPrivateUsage]
    Hatch,
    LayerOverride,
    NotNegative,
    Outline,
    _corners,  # pyright: ignore[reportPrivateUsage]
    _layers,  # pyright: ignore[reportPrivateUsage]
    _needs,  # pyright: ignore[reportPrivateUsage]
    _refill,  # pyright: ignore[reportPrivateUsage]
    zone_row,
)

#: The fields that change the zone, in the order they are checked.
_PROPERTIES = (
    *("outline", "layers", "net", "name", "priority", "clearance", "min_width"),
    *("pad_connection", "thermal_gap", "spoke_width", "island_removal", "min_island_area"),
    *("fill_mode", "hatch", "corner_smoothing", "corner_radius", "layer_overrides", "locked"),
)
#: Fields copied as they are.
_PLAIN = (
    *("name", "priority", "clearance", "min_width", "pad_connection", "thermal_gap"),
    *("spoke_width", "island_removal", "min_island_area", "corner_smoothing", "corner_radius"),
)


class EditZoneInput(BoardEditInput):
    uuid: Annotated[str, Field(description="A copper zone. Rule areas are refused.")]
    outline: Annotated[
        Outline | None,
        Field(description="A new outer outline. Its cut-outs must still lie inside it."),
    ] = None
    layers: Annotated[list[str] | None, Field(min_length=1)] = None
    net: Annotated[str | None, Field(description='A net of the board; "" for no net.')] = None
    name: str | None = None
    priority: Annotated[int | None, Field(ge=0, description="Higher zones fill first.")] = None
    clearance: NotNegative | None = None
    min_width: PositiveMm | None = None
    pad_connection: Literal["solid", "thermal", "thermal_tht_only", "none"] | None = None
    thermal_gap: NotNegative | None = None
    spoke_width: PositiveMm | None = None
    island_removal: Literal["always", "never", "below_area"] | None = None
    min_island_area: Annotated[
        PositiveMm | None, Field(description="mm², needed with below_area.")
    ] = None
    fill_mode: Literal["solid", "hatch"] | None = None
    hatch: Annotated[Hatch | None, Field(description="With fill_mode hatch.")] = None
    corner_smoothing: Literal["none", "chamfer", "fillet"] | None = None
    corner_radius: NotNegative | None = None
    layer_overrides: Annotated[
        dict[str, LayerOverride] | None,
        Field(description="KiCad 10: hatch offset by layer. Replaces the zone's overrides."),
    ] = None
    locked: bool | None = None
    refill: Annotated[bool, Field(description=_REFILL)] = True


class EditZoneOutput(BoardEditOutput):
    zone: Row
    refilled: bool


def _zone(board_items: list[Node]) -> Node:
    only(board_items, ["zone"], "not_a_zone", "Give the UUID of a copper zone.")
    zone = board_items[0]
    if zone.find("keepout") is not None or zone.find("placement") is not None:
        raise bad(
            "uuid",
            "is_rule_area",
            "This is a rule area. Use add_rule_area and delete_zones for rule areas.",
        )
    return zone


def _taking_away(old: Facts, new: Facts) -> Facts:
    """``new``, with None for each layer it leaves out, so that the change shows as one."""
    return {**dict.fromkeys(old), **new}


def _changes(args: EditZoneInput, edit: BoardEdit, zone: Node, warn: Warn) -> Facts:
    """The new facts, each checked alone and then together with the zone's other facts."""
    board, old = edit.board, facts_of(zone)
    new: Facts = {name: getattr(args, name) for name in _PLAIN if getattr(args, name) is not None}
    if args.net is not None:
        new["net"] = resolve_net(board, args.net, warn) if args.net else None
    if args.layers is not None:
        new["layers"] = _layers(board, args.layers)
    if args.outline is not None:
        outline = _corners(args.outline)
        if any(not ring_inside(hole, outline) for hole in old["cutouts"]):
            raise bad(
                "outline",
                "cutout_outside_outline",
                "A cut-out of the zone would not lie inside the new outline.",
            )
        new["outline"] = outline
    if args.locked is not None:
        new["locked"] = args.locked
    f = old | new
    layers = f["layers"]
    if args.layer_overrides is not None:
        if args.layer_overrides:
            _needs(board, "fmt_zone_layer_override", "settings for one layer of a zone")
        overrides: Facts = {}
        for raw, override in args.layer_overrides.items():
            layer = copper_layer(board, raw, field="layer_overrides")
            if layer not in layers:
                raise bad("layer_overrides", "layer_not_in_zone", f"The zone is not on {raw}.")
            overrides[layer] = {"hatch_offset": override.hatch_offset.point}
        new["layer_overrides"] = _taking_away(old["layer_overrides"], overrides)
    elif gone := sorted(set(old["layer_overrides"]) - set(layers)):
        kept = {k: v for k, v in old["layer_overrides"].items() if k in layers}
        new["layer_overrides"] = _taking_away(old["layer_overrides"], kept)
        warn(
            "layer_override_dropped",
            f"The zone left {', '.join(gone)}, so its settings for those layers were dropped.",
        )
    if args.fill_mode is not None or args.hatch is not None:
        mode = args.fill_mode or f["fill_mode"]
        if mode == "solid":
            if args.hatch is not None:
                raise bad("hatch", "not_hatched", "hatch needs fill_mode: hatch.")
            new |= {"fill_mode": "solid", "hatch": None}
        else:
            given = (args.hatch or Hatch()).model_dump()
            hatch = f["hatch"] if args.hatch is None and f["hatch"] else given
            if args.hatch is not None and given["width"] < f["min_width"]:
                raise bad("hatch", "hatch_too_thin", "The hatch width cannot be below min_width.")
            new |= {"fill_mode": "hatch", "hatch": {n: hatch[n] for n in (*HATCH, "border")}}
    f = old | new
    if args.min_island_area is not None and f["island_removal"] != "below_area":
        raise bad("min_island_area", "min_island_area", "min_island_area goes with below_area.")
    if f["island_removal"] == "below_area" and not f["min_island_area"]:
        raise bad("min_island_area", "min_island_area", "below_area needs min_island_area.")
    if f["island_removal"] != "below_area" and old["min_island_area"] is not None:
        new["min_island_area"] = None
    if f["corner_smoothing"] != "none" and not f["corner_radius"]:
        raise bad("corner_radius", "corner_radius_required", "Corner smoothing needs a radius.")
    return new


async def edit_zone(args: EditZoneInput, ctx: ToolContext) -> EditZoneOutput:
    if all(getattr(args, name) is None for name in _PROPERTIES):
        raise bad("uuid", "nothing_to_change", "Give at least one property of the zone to change.")

    def plan(edit: BoardEdit) -> Node:
        zone = _zone(by_uuid(edit.board, args.uuid))
        new = _changes(args, edit, zone, ctx.warn)
        if new.get("locked") is False:  # unlock first, so the other changes are allowed
            update(edit, zone, {"locked": False}, ctx.warn)
        if differences(new, facts_of(zone)):  # the same values again keep the fill
            update(edit, zone, new | {"filled": False}, ctx.warn)
        return zone

    done = await carry_out(ctx, args, plan, "edit_zone")
    filled = await _refill(ctx, args, args.refill, done.fields)
    node = (filled or done.board).item(item_id(done.value) or "") or done.value
    return EditZoneOutput(zone=zone_row(node), refilled=filled is not None, **done.fields)
