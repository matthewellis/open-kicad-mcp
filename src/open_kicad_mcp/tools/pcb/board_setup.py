# SPDX-License-Identifier: Apache-2.0
"""Tools that change the board setup: layers, stackup and origins."""

from __future__ import annotations

from typing import Annotated, Any, Literal

from kipy.board import Board
from kipy.geometry import Vector2
from kipy.proto.board.board_commands_pb2 import BoardOriginType
from pydantic import BaseModel, ConfigDict, Field

from open_kicad_mcp.errors import ErrorKind, OkmError
from open_kicad_mcp.kicad.board import (
    LAYER_IDS,
    ORIGINS,
    BoardDoc,
    BoardEdit,
    edit_board,
    is_copper,
    open_live_board,
)
from open_kicad_mcp.kicad.board.geometry import Point, snap_point, to_nm
from open_kicad_mcp.kicad.board.layers import (
    LIVE_LAYERS,
    NOT_UNDOABLE,
    layer_from_ipc,
    layer_names,
    layer_to_ipc,
    live_layers_refused,
    send_layers,
)
from open_kicad_mcp.kicad.board.planned import PlannedInput, PlannedOutput, edit_planned
from open_kicad_mcp.kicad.board.schemas import (
    BoardEditInput,
    BoardEditOutput,
    BoardPath,
    Millimetres,
    PositiveMm,
)
from open_kicad_mcp.kicad.board.stackup import (
    OZ_MM,
    DielectricChange,
    Ply,
    Row,
    Stackup,
    StackupChange,
    add_default_stackup,
    apply_stackup,
    enable_layer,
    general_thickness,
    read_stackup,
    require_stackup,
    set_row,
)
from open_kicad_mcp.kicad.sexpr import build
from open_kicad_mcp.server import ToolContext
from open_kicad_mcp.toolsets import Record, ToolInput, ToolOutput

from .board_info import LayerRow, StackupRow, layer_row, origins


def _bad(field: str, reason: str, message: str, hint: str | None = None) -> OkmError:
    return OkmError(ErrorKind.INVALID_ARGUMENT, message, field=field, reason=reason, hint=hint)


# add_layer --------------------------------------------------------------------------------------


class AddLayerInput(BoardEditInput):
    layer: Annotated[
        str,
        Field(description="Canonical name: In1.Cu to In30.Cu, User.1 to User.45 or F.Adhes."),
    ]
    user_name: Annotated[str | None, Field(min_length=1)] = None
    type: Annotated[
        Literal["signal", "power", "mixed", "jumper"] | None,
        Field(description="Copper layers only. Default: signal."),
    ] = None


class AddLayerOutput(BoardEditOutput):
    added_layers: list[LayerRow]
    copper_layer_count: int
    already_enabled: bool
    stackup_rows_added: int


async def add_layer(args: AddLayerInput, ctx: ToolContext) -> AddLayerOutput:
    name = args.layer
    if name not in LAYER_IDS:
        raise _bad(
            "layer",
            "non_canonical_layer",
            f"{name!r} is not one of KiCad's layer names.",
            "Pass a name such as In1.Cu or User.1, and your own name as user_name.",
        )
    if args.type is not None and not is_copper(name):
        raise _bad("type", "not_a_copper_layer", "Only copper layers have a type.")

    def plan(edit: BoardEdit) -> tuple[list[str], list[str], bool]:
        layers = edit.board.layers
        taken = {n for row in layers if row.name != name for n in (row.name, row.user_name)}
        if args.user_name is not None and (
            args.user_name in taken or (args.user_name in LAYER_IDS and args.user_name != name)
        ):
            raise _bad(
                "user_name", "duplicate_name", f"The board has a layer {args.user_name!r} already."
            )
        if edit.live and (args.user_name is not None or args.type not in (None, "signal")):
            raise live_layers_refused(
                "KiCad's API cannot name a layer or give it a type while the board is open."
            )
        outcome: list[tuple[list[str], list[str]]] = []

        def change(board: BoardDoc) -> None:
            outcome.append(enable_layer(board.root, name, args.type, args.user_name))
            if edit.live and outcome[0][1]:
                raise live_layers_refused(
                    "The board has a stackup, and KiCad's API adds layers without stackup rows."
                )

        edit.set(
            change,
            read=(lambda board: layer_names(board.layers))
            if edit.live
            else lambda b: list(b.layers),
            send=send_layers(lambda: edit.board.layers),
            capability=LIVE_LAYERS,
        )
        return *outcome[0], name in layers

    result = await edit_board(
        ctx,
        args.board,
        plan,
        operation="add_layer",
        expected_revision=args.expected_revision,
    )
    added, rows, already = result.value
    if result.source == "live" and result.changed:
        ctx.warn(*NOT_UNDOABLE)
    if rows:
        ctx.warn(
            "stackup_defaults_inserted",
            "The new stackup rows hold KiCad's default values, and the board thickness follows "
            "them. Set the real values with set_stackup_layer or in Board Setup.",
        )
    layers = result.board.layers
    return AddLayerOutput(
        added_layers=[layer_row(layer) for layer in layers if layer.name in added],
        copper_layer_count=len(layers.copper),
        already_enabled=already,
        stackup_rows_added=len(rows),
        **result.fields(),
    )


# set_stackup_layer ------------------------------------------------------------------------------


class SetStackupLayerInput(BoardEditInput):
    index: Annotated[int | None, Field(ge=0, description="Row of get_board_stackup.")] = None
    layer: Annotated[
        str | None, Field(description="Canonical or user name, or a label such as dielectric 1.")
    ] = None
    sublayer: Annotated[int, Field(ge=0)] = 0
    thickness: PositiveMm | None = None
    epsilon_r: Annotated[
        float | None, Field(gt=0, allow_inf_nan=False, description="Dielectrics only.")
    ] = None
    loss_tangent: Annotated[
        float | None, Field(ge=0, allow_inf_nan=False, description="Dielectrics only.")
    ] = None
    material: Annotated[str | None, Field(min_length=1, description="Dielectrics only.")] = None
    create_stackup: Annotated[
        bool,
        Field(
            description="When the board has no stackup yet, first write the one KiCad would. "
            "Alone, only that."
        ),
    ] = False


class SetStackupLayerOutput(BoardEditOutput):
    layer: StackupRow
    general_thickness: float | None


def _stackup_rows(board: BoardDoc) -> list[dict[str, Any]] | None:
    stackup = read_stackup(board.root)
    return None if stackup is None else [r.to_dict() for r in stackup.rows]


async def set_stackup_layer(args: SetStackupLayerInput, ctx: ToolContext) -> SetStackupLayerOutput:
    given = {
        name: value
        for name in ("thickness", "material", "epsilon_r", "loss_tangent")
        if (value := getattr(args, name)) is not None
    }
    if not given and not args.create_stackup:
        raise _bad(
            "thickness", "no_value", "Give a thickness, epsilon_r, loss_tangent or material."
        )

    def plan(edit: BoardEdit) -> int:
        if args.create_stackup and read_stackup(edit.board.root) is None:
            edit.set(lambda board: add_default_stackup(board.root), read=_stackup_rows)
        if not given:
            return 0
        row = require_stackup(edit.board.root).find(args.index, args.layer)
        if row is None:
            wanted = args.layer if args.layer is not None else f"row {args.index}"
            raise OkmError(
                ErrorKind.NOT_FOUND,
                f"The stackup has no {wanted}.",
                what="stackup_row",
                name=wanted,
            )
        if row.type != "dielectric" and (wrong := sorted(given.keys() - {"thickness"})):
            raise _bad(wrong[0], "not_a_dielectric", f"{row.name} is not a dielectric.")
        if row.type in ("silkscreen", "solderpaste"):
            raise _bad("thickness", "no_thickness", f"KiCad keeps no thickness for {row.name}.")
        if args.sublayer >= len(row.plies):
            raise _bad("sublayer", "out_of_range", f"{row.name} has {len(row.plies)} sub-layer(s).")
        edit.set(
            lambda board: set_row(board.root, row, args.sublayer, given),
            read=lambda board: (
                [r.to_dict() for r in require_stackup(board.root).rows],
                general_thickness(board.root),
            ),
        )
        return row.index

    result = await edit_board(
        ctx,
        args.board,
        plan,
        operation="set_stackup_layer",
        expected_revision=args.expected_revision,
        file_only=True,
    )
    row = require_stackup(result.board.root).rows[result.value]
    return SetStackupLayerOutput(
        layer=StackupRow(**row.to_dict()),
        general_thickness=general_thickness(result.board.root),
        **result.fields(),
    )


# set_board_stackup ------------------------------------------------------------------------------


class _Closed(BaseModel):
    model_config = ConfigDict(extra="forbid")


Constant = Annotated[float, Field(gt=0, allow_inf_nan=False)]
Loss = Annotated[float, Field(ge=0, allow_inf_nan=False)]
Material = Annotated[str, Field(min_length=1)]


class StackupPly(_Closed):
    thickness: PositiveMm
    material: Annotated[Material | None, Field(description="Default: the row's first ply.")] = None
    epsilon_r: Annotated[Constant | None, Field(description="Default: the row's first ply.")] = None
    loss_tangent: Annotated[Loss | None, Field(description="Default: the row's first ply.")] = None


class StackupDielectric(_Closed):
    type: Literal["core", "prepreg"] | None = None
    thickness: Annotated[
        PositiveMm | Literal["remainder"] | None,
        Field(
            description='mm. "remainder" (one dielectric, with board_thickness) takes what the '
            "other rows leave."
        ),
    ] = None
    material: Material | None = None
    epsilon_r: Constant | None = None
    loss_tangent: Loss | None = None
    plies: Annotated[
        list[StackupPly] | None,
        Field(min_length=1, max_length=10, description="Replaces the row's plies."),
    ] = None


class SetBoardStackupInput(PlannedInput):
    copper_oz: Annotated[
        dict[str, Constant] | None,
        Field(
            description="Copper weight per layer in oz (1 oz = 0.035 mm). Keys: a copper layer, "
            "or outer, inner or all; a named layer beats outer/inner, which beat all."
        ),
    ] = None
    copper_thickness: Annotated[
        dict[str, PositiveMm] | None,
        Field(description="Copper thickness per layer in mm, keyed like copper_oz."),
    ] = None
    dielectrics: Annotated[
        list[StackupDielectric] | None,
        Field(description="One per dielectric, top to bottom; {} keeps one as it is."),
    ] = None
    soldermask_thickness: Annotated[
        PositiveMm | None, Field(description="Both solder masks, mm.")
    ] = None
    finish: Annotated[
        str | None, Field(min_length=1, description="Copper finish, such as ENIG or HAL lead-free.")
    ] = None
    impedance_controlled: bool | None = None
    edge_connector: Literal["no", "yes", "bevelled"] | None = None
    edge_plating: bool | None = None
    board_thickness: Annotated[
        PositiveMm | None,
        Field(description="mm. The rows must add up to it, or one dielectric takes the remainder."),
    ] = None


class StackupPlanChange(Record):
    index: int | None
    name: str | None
    field: str
    before: Any
    after: Any


class StackupPlan(Record):
    stackup_created: bool
    changes: list[StackupPlanChange]
    board_thickness_before: float | None
    board_thickness_after: float | None


class SetBoardStackupOutput(PlannedOutput):
    plan: StackupPlan
    layers: Annotated[list[StackupRow], Field(description="The stackup after the change.")]
    finish: str | None
    impedance_controlled: bool | None
    edge_connector: str | None
    edge_plating: bool | None
    board_thickness: float | None


_SETTINGS = ("finish", "impedance_controlled", "edge_connector", "edge_plating")
_COMPARED = ("dielectric_type", "thickness", "material", "epsilon_r", "loss_tangent", "sublayers")


def _stackup_change(args: SetBoardStackupInput) -> StackupChange:
    copper: dict[str, float] = {}
    for key, oz in (args.copper_oz or {}).items():
        copper[key] = oz * OZ_MM
    for key, mm in (args.copper_thickness or {}).items():
        if key in copper:
            raise _bad(
                "copper_thickness",
                "given_twice",
                f"{key} is in both copper_oz and copper_thickness.",
            )
        copper[key] = mm
    dielectrics = None
    if args.dielectrics is not None:
        dielectrics = [
            DielectricChange(
                d.type,
                d.thickness,
                d.material,
                d.epsilon_r,
                d.loss_tangent,
                None
                if d.plies is None
                else [
                    Ply(p.thickness, False, p.material, p.epsilon_r, p.loss_tangent)
                    for p in d.plies
                ],
            )
            for d in args.dielectrics
        ]
    return StackupChange(
        copper,
        dielectrics,
        args.soldermask_thickness,
        args.finish,
        args.impedance_controlled,
        args.edge_connector,
        args.edge_plating,
        args.board_thickness,
    )


def _differences(before: Stackup, after: Stackup) -> list[dict[str, Any]]:
    def change(row: Row | None, name: str, old: Any, new: Any) -> dict[str, Any]:
        index, label = (row.index, row.name) if row else (None, None)
        return {"index": index, "name": label, "field": name, "before": old, "after": new}

    found = [
        change(new, name, a[name], b[name])
        for old, new in zip(before.rows, after.rows, strict=True)
        for a, b in [(old.to_dict(), new.to_dict())]
        for name in _COMPARED
        if a[name] != b[name]
    ]
    found += [
        change(None, name, getattr(before, name), getattr(after, name))
        for name in _SETTINGS
        if getattr(before, name) != getattr(after, name)
    ]
    return found


async def set_board_stackup(args: SetBoardStackupInput, ctx: ToolContext) -> SetBoardStackupOutput:
    given = args.model_fields_set - PlannedInput.model_fields.keys()
    if not given:
        raise _bad("copper_oz", "no_value", "Give at least one change to the stackup.")
    change = _stackup_change(args)

    def plan(edit: BoardEdit) -> dict[str, Any]:
        root = edit.board.root
        created = read_stackup(root) is None
        if created:
            edit.set(lambda board: add_default_stackup(board.root), read=_stackup_rows)
        before = require_stackup(root)
        thickness_before = general_thickness(root) if not created else None
        edit.set(
            lambda board: apply_stackup(board.root, change),
            read=lambda board: (
                _stackup_rows(board),
                [getattr(read_stackup(board.root), n) for n in _SETTINGS],
                general_thickness(board.root),
            ),
        )
        after = require_stackup(root)
        return {
            "stackup_created": created,
            "changes": _differences(before, after),
            "board_thickness_before": thickness_before,
            "board_thickness_after": general_thickness(root),
        }

    done = await edit_planned(ctx, args, plan, operation="set_board_stackup", file_only=True)
    if done.plan["stackup_created"]:
        ctx.warn(
            "stackup_created",
            "The board had no stackup, so KiCad's default one was written first and then changed.",
        )
    stackup = require_stackup(done.board.root)
    return SetBoardStackupOutput(
        plan=StackupPlan(**done.plan),
        layers=[StackupRow(**r.to_dict()) for r in stackup.rows],
        finish=stackup.finish,
        impedance_controlled=stackup.impedance_controlled,
        edge_connector=stackup.edge_connector,
        edge_plating=stackup.edge_plating,
        board_thickness=general_thickness(done.board.root),
        **done.fields(),
    )


# set_board_origin -------------------------------------------------------------------------------


class SetBoardOriginInput(BoardEditInput):
    type: Literal["drill", "grid", "both"] = "drill"
    x: Millimetres
    y: Millimetres


class SetBoardOriginOutput(BoardEditOutput):
    drill_origin: dict[str, float]
    grid_origin: dict[str, float]


def _write_origin(board: BoardDoc, kind: str, point: Point) -> None:
    """KiCad leaves an origin at 0, 0 out of the file."""
    head = ORIGINS[kind]
    setup = board.root.find("setup")
    if setup is None:
        table = board.root.find("layers")
        assert table is not None
        setup = board.root.insert_after(table, build("setup"))
    old = setup.find(head)
    if point == (0, 0):
        if old is not None:
            setup.remove(old)
    elif old is None and (plot := setup.find("pcbplotparams")) is not None:
        setup.insert_before(plot, build(head, *point))
    else:
        setup.set_child(head, *point)


async def set_board_origin(args: SetBoardOriginInput, ctx: ToolContext) -> SetBoardOriginOutput:
    point = snap_point((args.x, args.y))
    kinds = ("drill", "grid") if args.type == "both" else (args.type,)

    def plan(edit: BoardEdit) -> None:
        for kind in kinds:

            def send(board: Board, kind: str = kind) -> None:
                where = Vector2.from_xy(to_nm(point[0]), to_nm(point[1]))
                board.set_origin(BoardOriginType.Value(f"BOT_{kind.upper()}"), where)

            edit.set(
                lambda board, kind=kind: _write_origin(board, kind, point),
                read=lambda board, kind=kind: board.origin(kind),
                send=send,
                capability="ipc_board_origin",
            )

    result = await edit_board(
        ctx,
        args.board,
        plan,
        operation="set_board_origin",
        expected_revision=args.expected_revision,
    )
    return SetBoardOriginOutput(**origins(result.board), **result.fields())


# set_active_layer -------------------------------------------------------------------------------


class SetActiveLayerInput(ToolInput):
    board: BoardPath
    layer: str


class SetActiveLayerOutput(ToolOutput):
    layer: str
    display_name: str
    previous_layer: str | None


async def set_active_layer(args: SetActiveLayerInput, ctx: ToolContext) -> SetActiveLayerOutput:
    live = await open_live_board(ctx, args.board)
    layers = (await live.snapshot()).layers
    name = layers.resolve(args.layer)
    layer = layers.get(name)
    assert layer is not None

    async def active() -> str:
        answer: Any = await live.query(
            lambda b: b.get_active_layer(), capability="set_active_layer"
        )
        return layer_from_ipc(answer)

    previous = await active()
    if previous != name:
        await live.command(
            lambda b: b.set_active_layer(layer_to_ipc(name)),
            operation="set_active_layer",
            capability="set_active_layer",
        )
        if (now := await active()) != name:
            raise OkmError(
                ErrorKind.READBACK_MISMATCH,
                f"KiCad's active layer is {now}, not {name}.",
                operation="set_active_layer",
                details=[now],
            )
    return SetActiveLayerOutput(
        layer=name, display_name=layer.display_name, previous_layer=previous
    )
