# SPDX-License-Identifier: Apache-2.0
"""Tools that change the layer set of a board and move items between layers."""

from __future__ import annotations

from collections.abc import Iterable
from typing import Annotated, Any, Literal

from pydantic import Field

from open_kicad_mcp.errors import ErrorKind, OkmError
from open_kicad_mcp.kicad.board import LAYER_IDS, LAYER_ORDER, BoardEdit, LayerTable, is_copper
from open_kicad_mcp.kicad.board.layer_edits import clear_layers, items_on, move_items
from open_kicad_mcp.kicad.board.layers import (
    LIVE_LAYERS,
    NOT_UNDOABLE,
    layer_names,
    live_layers_refused,
    send_layers,
)
from open_kicad_mcp.kicad.board.planned import Plan, PlannedInput, PlannedOutput, edit_planned
from open_kicad_mcp.kicad.board.stackup import (
    disable_layers,
    enable_layer,
    read_stackup,
    set_layer,
)
from open_kicad_mcp.server import ToolContext
from open_kicad_mcp.toolsets import Record, ToolInput

from .board_info import LayerRow, layer_row


def _bad(field: str, reason: str, message: str) -> OkmError:
    return OkmError(ErrorKind.INVALID_ARGUMENT, message, field=field, reason=reason)


# set_board_layers ---------------------------------------------------------------------------------


class PairedLayers(ToolInput):
    front: str
    back: str


class OffBoardLayer(ToolInput):
    layer: str
    side: Literal["front", "back"]


class SetBoardLayersInput(PlannedInput):
    copper_count: Annotated[int | None, Field(ge=2, le=32, description="Even.")] = None
    enable: Annotated[
        list[str], Field(description="Layers other than copper, such as F.Adhes or User.3.")
    ] = []
    disable: Annotated[
        list[str], Field(description="Layers other than copper. Use copper_count for those.")
    ] = []
    rename: Annotated[
        dict[str, str], Field(description='Canonical name to your own name; "" removes yours.')
    ] = {}
    types: Annotated[
        dict[str, Literal["signal", "power", "mixed", "jumper"]],
        Field(description="Copper layers. jumper only for inner layers."),
    ] = {}
    user_layer_count: Annotated[
        int | None, Field(ge=0, le=45, description="Enable User.1 to User.n and no others.")
    ] = None
    paired_user_layers: Annotated[
        list[PairedLayers], Field(description="User layers that swap when an item is flipped.")
    ] = []
    off_board_user_layers: list[OffBoardLayer] = []
    delete_items: Annotated[
        bool, Field(description="Delete the items on the layers that are disabled.")
    ] = False


class LayerChange(Record):
    layer: str
    before: str | None
    after: str | None


class LayersPlan(Record):
    layers_added: list[str]
    layers_removed: list[str]
    renamed: list[LayerChange]
    retyped: list[LayerChange]
    items_to_delete: dict[str, int]
    stackup_rows_added: list[str]
    stackup_rows_removed: list[str]
    stackup_thickness: Annotated[
        float | None, Field(description="Sum of the stackup after the change, in mm.")
    ]


class SetBoardLayersOutput(PlannedOutput):
    plan: LayersPlan
    layers: Annotated[list[LayerRow] | None, Field(description="Null on a dry run.")]


def _canonical(names: list[str], field: str, *, user: bool = False) -> None:
    for name in names:
        if name not in LAYER_IDS:
            raise _bad(field, "unknown_layer", f"{name!r} is not one of KiCad's layer names.")
        if is_copper(name):
            raise _bad(field, "copper_layer", "Use copper_count to add or remove copper layers.")
        if user and not name.startswith("User."):
            raise _bad(field, "not_a_user_layer", f"{name} is not one of User.1 to User.45.")


def _user_types(args: SetBoardLayersInput) -> dict[str, str]:
    """The layers with a side of the board, and that side."""
    sides = [(p.front, "front") for p in args.paired_user_layers]
    sides += [(p.back, "back") for p in args.paired_user_layers]
    paired = len(sides)
    sides += [(o.layer, o.side) for o in args.off_board_user_layers]
    for i, (name, _) in enumerate(sides):
        field = "paired_user_layers" if i < paired else "off_board_user_layers"
        _canonical([name], field, user=True)
        if name in dict(sides[:i]):
            raise _bad(field, "layer_used_twice", f"{name} is given twice.")
    return dict(sides)


def _wanted(args: SetBoardLayersInput, layers: LayerTable) -> tuple[list[str], list[str]]:
    """The layers to enable and to disable."""
    _canonical(args.enable, "enable")
    _canonical(args.disable, "disable")
    if "Edge.Cuts" in args.disable:
        raise _bad("disable", "layer_required", "A board needs Edge.Cuts for its outline.")
    sided = _user_types(args)
    on, off = {*args.enable, *sided}, set(args.disable)
    if both := sorted(on & off):
        raise _bad("disable", "contradiction", f"{both[0]} is to be enabled and disabled.")
    if args.copper_count is not None:
        if args.copper_count % 2:
            raise _bad("copper_count", "odd_copper_count", "The copper layer count must be even.")
        inner = {f"In{n}.Cu" for n in range(1, args.copper_count - 1)}
        on |= inner
        off |= {n for n in layers.copper if n not in ("F.Cu", "B.Cu")} - inner
    if args.user_layer_count is not None:
        users = {f"User.{n}" for n in range(1, args.user_layer_count + 1)}
        others = {layer.name for layer in layers if layer.name.startswith("User.")} - users
        if clash := sorted(users & off):
            raise _bad("disable", "contradiction", f"user_layer_count enables {clash[0]}.")
        on |= users
        off |= others - on
    return (
        sorted((n for n in on if n not in layers), key=LAYER_ORDER.__getitem__),
        sorted((n for n in off if n in layers), key=LAYER_ORDER.__getitem__),
    )


def _check_names(args: SetBoardLayersInput, layers: LayerTable, present: set[str]) -> None:
    names = {layer.name: layer.user_name for layer in layers if layer.name in present}
    for field, given in (("rename", args.rename), ("types", args.types)):
        for name in given:
            if name not in LAYER_IDS:
                raise _bad(field, "unknown_layer", f"{name!r} is not one of KiCad's layer names.")
            if name not in present:
                raise _bad(field, "layer_not_enabled", f"{name} is not enabled after the change.")
    for name, kind in args.types.items():
        if not is_copper(name):
            raise _bad("types", "not_a_copper_layer", f"{name} is not a copper layer.")
        if kind == "jumper" and name in ("F.Cu", "B.Cu"):
            raise _bad("types", "outer_jumper", "Only an inner copper layer can be a jumper.")
    names |= {name: own or None for name, own in args.rename.items()}
    for name, own in args.rename.items():
        others = {own_name for other, own_name in names.items() if other != name}
        if own and own != name and (own in others or own in LAYER_IDS):
            raise _bad("rename", "duplicate_name", f"Another layer is called {own!r} already.")


async def set_board_layers(args: SetBoardLayersInput, ctx: ToolContext) -> SetBoardLayersOutput:
    given = args.model_fields_set - PlannedInput.model_fields.keys() - {"delete_items"}
    if not given:
        raise _bad("copper_count", "no_value", "Give at least one change to the layers.")

    def plan(edit: BoardEdit) -> Plan:
        board = edit.board
        before = {layer.name: layer for layer in board.layers}
        add, drop = _wanted(args, board.layers)
        present = (before.keys() | set(add)) - set(drop)
        _check_names(args, board.layers, present)
        if edit.live and (drop or args.rename or args.types or _user_types(args)):
            raise live_layers_refused(
                "While the board is open, KiCad's API can only add layers: it cannot remove, "
                "name or type them, or give user layers a side."
            )
        counts = items_on(board, drop)
        if counts and not args.delete_items:
            raise OkmError(
                ErrorKind.PLAN_BLOCKED,
                "These layers still have items: "
                + ", ".join(f"{name} ({count})" for name, count in counts.items())
                + ".",
                reason="layer_has_items",
                hint="Move or delete the items, or pass delete_items: true to delete them.",
                operation="set_board_layers",
                counts=counts,
                reasons=[
                    {"code": "layer_has_items", "layer": name, "count": count}
                    for name, count in counts.items()
                ],
            )
        if drop:
            clear_layers(edit, drop)
        types = {**_user_types(args), **args.types}
        rows: dict[str, list[str]] = {"removed": [], "added": []}

        def change(_: Any) -> None:
            rows["removed"] = disable_layers(board.root, drop)
            # From the innermost: each copper layer brings those above it.
            for name in sorted(add, key=LAYER_ORDER.__getitem__, reverse=True):
                rows["added"] += enable_layer(board.root, name, None, None)[1]
            for name in present:
                own = args.rename.get(name)
                set_layer(board.root, name, types.get(name), name if own == "" else own)
            if edit.live and rows["added"]:
                raise live_layers_refused(
                    "The board has a stackup, and KiCad's API adds layers without stackup rows."
                )

        edit.set(
            change,
            read=(lambda b: layer_names(b.layers))
            if edit.live
            else lambda b: (
                [(x.name, x.type, x.user_name) for x in b.layers],
                [r.to_dict() for r in s.rows] if (s := read_stackup(b.root)) else None,
            ),
            send=send_layers(lambda: board.layers),
            capability=LIVE_LAYERS,
        )
        after = {layer.name: layer for layer in board.layers}
        stackup = read_stackup(board.root)

        def changes(attribute: str, named: Iterable[str]) -> list[dict[str, Any]]:
            found: list[dict[str, Any]] = []
            for name in (n for n in after if n in named):
                old = getattr(before.get(name), attribute, None)
                new = getattr(after[name], attribute)
                if old != new:
                    found.append({"layer": name, "before": old, "after": new})
            return found

        return {
            "layers_added": [n for n in after if n not in before],
            "layers_removed": drop,
            "renamed": changes("user_name", args.rename),
            "retyped": changes("type", types),
            "items_to_delete": counts,
            "stackup_rows_added": rows["added"],
            "stackup_rows_removed": rows["removed"],
            "stackup_thickness": stackup.thickness if stackup else None,
        }

    done = await edit_planned(ctx, args, plan, operation="set_board_layers")
    fields = done.fields()
    if fields["source"] == "live" and fields["changed"]:
        ctx.warn(*NOT_UNDOABLE)
    if done.plan["stackup_rows_added"]:
        ctx.warn(
            "stackup_defaults_inserted",
            "The new stackup rows hold default values, and the board thickness follows them. "
            "Set the real values with set_stackup_layer or in Board Setup.",
        )
    return SetBoardLayersOutput(
        plan=LayersPlan(**done.plan),
        layers=None if args.dry_run else [layer_row(layer) for layer in done.board.layers],
        **fields,
    )


# swap_board_layers --------------------------------------------------------------------------------

MovedKind = Literal[
    "tracks",
    "arcs",
    "vias",
    "zones",
    "graphics",
    "text",
    "dimensions",
    "footprint_items",
    "footprints",
]
_ALL: tuple[MovedKind, ...] = (
    "tracks",
    "arcs",
    "vias",
    "zones",
    "graphics",
    "text",
    "dimensions",
    "footprint_items",
    "footprints",
)


class SwapBoardLayersInput(PlannedInput):
    map: Annotated[
        dict[str, str],
        Field(
            min_length=1,
            description="From layer to layer. Give a pair both ways to swap it. Copper only to "
            "copper.",
        ),
    ]
    kinds: Annotated[
        list[MovedKind] | None,
        Field(
            min_length=1,
            description="Default: all. footprint_items: graphics and fields of footprints, not "
            "their pads. footprints: turned over when F.Cu goes to B.Cu or back.",
        ),
    ] = None
    include_locked: Annotated[
        bool,
        Field(description="Select locked items too. A lock that forbids the move then blocks it."),
    ] = False


class SwapPlan(Record):
    moves: Annotated[
        dict[str, dict[str, int]], Field(description="from→to, then the number of items by kind.")
    ]
    skipped_locked: list[str]
    blind_vias_affected: list[str]
    not_moved: Annotated[
        list[dict[str, Any]], Field(description="Items that this server cannot move.")
    ]


class SwapBoardLayersOutput(PlannedOutput):
    plan: SwapPlan


async def swap_board_layers(args: SwapBoardLayersInput, ctx: ToolContext) -> SwapBoardLayersOutput:
    zones: list[int] = []

    def plan(edit: BoardEdit) -> Plan:
        layers = edit.board.layers
        where: dict[str, str] = {}
        for raw, target in args.map.items():
            old, new = layers.resolve(raw, field="map"), layers.resolve(target, field="map")
            if is_copper(old) != is_copper(new):
                raise _bad("map", "class_mismatch", f"{raw} and {target} are not alike.")
            if old in where or new in where.values():
                raise _bad("map", "layer_used_twice", f"{old} or {new} is used twice.")
            where[old] = new
        where = {old: new for old, new in where.items() if old != new}
        moves = move_items(edit, where, args.kinds or _ALL, args.include_locked)
        zones.append(moves.zones)
        return {
            "moves": {pair: dict(sorted(kinds.items())) for pair, kinds in moves.counts.items()},
            "skipped_locked": moves.skipped_locked,
            "blind_vias_affected": moves.blind_vias,
            "not_moved": moves.not_moved,
        }

    done = await edit_planned(ctx, args, plan, operation="swap_board_layers")
    if zones[-1]:
        ctx.warn(
            "zones_need_refill",
            f"{zones[-1]} zone(s) change layer and lose their fill. Fill the zones again.",
        )
    return SwapBoardLayersOutput(plan=SwapPlan(**done.plan), **done.fields())
