# SPDX-License-Identifier: Apache-2.0
"""Power symbols, no-connect flags and junctions."""

from __future__ import annotations

from typing import Annotated, Any, Literal

from pydantic import Field

from open_kicad_mcp.errors import ErrorKind, OkmError
from open_kicad_mcp.kicad.schematic.checks import needs_junction, point_dict, refuse, touched
from open_kicad_mcp.kicad.schematic.connect import embed_power, place_power
from open_kicad_mcp.kicad.schematic.connectivity import (
    Junction,
    NoConnect,
    Pin,
    SheetGraph,
    distance,
)
from open_kicad_mcp.kicad.schematic.edit import SheetEdit, edit_schematic
from open_kicad_mcp.kicad.schematic.hierarchy import node_property
from open_kicad_mcp.kicad.schematic.instances import is_annotated, references
from open_kicad_mcp.kicad.schematic.placement import Mirror, NewSymbol, Placer, snap_point
from open_kicad_mcp.kicad.schematic.symbols import Point, mm, node_point, to_units
from open_kicad_mcp.kicad.schematic.wiring import item_dict, junction_node
from open_kicad_mcp.kicad.sexpr import build
from open_kicad_mcp.server import ToolContext
from open_kicad_mcp.toolsets import Record

from ..common import XY, Outcome, ProjectArg, Rotation, SheetEditInput, SheetOutput
from .args import (
    NEAR,
    AllowNetMerge,
    Mm,
    PinRef,
    PointInput,
    TargetInput,
    bad_argument,
    describe_mm,
    locate,
    one_form,
    run_items,
)

# add_power_symbol -----------------------------------------------------------------------------

PowerScope = Annotated[
    Literal["global", "local"],
    Field(description="local: a KiCad 10 symbol whose net stays on its sheet; needs lib_id."),
]
Designator = Annotated[
    str | None,
    Field(
        description="The symbol's own reference, such as #PWR03, kept as given; the next free "
        "one by default. (reference names the part whose pin it goes on.)"
    ),
]
PowerMirror = Annotated[
    Mirror, Field(description="x flips about the horizontal axis, y about the vertical one.")
]


class PowerSymbolInput(TargetInput):
    net: Annotated[str, Field(min_length=1, description="Power net name, such as GND or +3V3.")]
    rotation: Rotation = 0
    lib_id: Annotated[
        str | None, Field(description="Any symbol with the power flag; power:<net> by default.")
    ] = None
    power_scope: PowerScope | None = None
    designator: Designator = None
    mirror: PowerMirror = "none"


class AddPowerSymbolInput(SheetEditInput, TargetInput):
    net: Annotated[
        str | None, Field(min_length=1, description="Power net name, such as GND or +3V3.")
    ] = None
    rotation: Rotation = 0
    lib_id: Annotated[
        str | None, Field(description="Any symbol with the power flag; power:<net> by default.")
    ] = None
    power_scope: PowerScope = "global"
    designator: Designator = None
    mirror: PowerMirror = "none"
    symbols: Annotated[
        list[PowerSymbolInput] | None, Field(min_length=1, description="Several at once.")
    ] = None
    allow_net_merge: AllowNetMerge = False
    project: ProjectArg = None


class PowerSymbolInfo(Record):
    index: int
    reference: str
    lib_id: str
    value: str
    uuid: str
    x: float
    y: float
    rotation: int
    mirror: Mirror
    power_scope: Literal["global", "local"]


class AddPowerSymbolOutput(SheetOutput):
    added: list[PowerSymbolInfo]
    added_count: int
    junctions_added: list[XY]
    wires_split: int
    outcome: Outcome


async def add_power_symbol(args: AddPowerSymbolInput, ctx: ToolContext) -> AddPowerSymbolOutput:
    batch = args.symbols is not None
    if batch:
        single = ("net", "x", "y", "reference", "pin", "lib_id", "designator")
        if any(getattr(args, name) is not None for name in single) or args.mirror != "none":
            bad_argument("Give either symbols or one symbol.", "symbols", "one_form_required")
        items = args.symbols or []
    elif args.net is None:
        bad_argument("Give net or symbols.", "net", "missing")
    else:
        items = [
            PowerSymbolInput(
                net=args.net,
                x=args.x,
                y=args.y,
                reference=args.reference,
                pin=args.pin,
                rotation=args.rotation,
                lib_id=args.lib_id,
                designator=args.designator,
                mirror=args.mirror,
            )
        ]

    def plan(edit: SheetEdit) -> dict[str, Any]:
        placer = Placer(edit)
        taken = set(references(edit.hierarchy))

        def place(index: int, item: PowerSymbolInput) -> PowerSymbolInfo:
            at = f"symbols[{index}]." if batch else ""
            where, _ = locate(edit.before, item, at=at)
            if item.reference is None:
                where = snap_point(item.x or 0, item.y or 0)
            scope = item.power_scope or args.power_scope
            if scope == "local":
                edit.info.require("fmt_local_power")
            lib_id = item.lib_id or f"power:{item.net}"
            try:
                embed_power(edit, lib_id, "local" if scope == "local" else None)
            except OkmError as exc:
                if exc.kind is ErrorKind.NOT_FOUND and item.lib_id is None and exc.hint is None:
                    exc.hint = "For a rail without a power symbol, use a global label."
                raise
            designator = _designator(item.designator, taken, f"{at}designator")
            if item.reference is None:
                # The origin is what is snapped, wherever the symbol has its pin.
                new = NewSymbol(
                    lib_id,
                    where,
                    reference=designator,
                    value=item.net,
                    rotation=item.rotation,
                    mirror=item.mirror,
                )
                node = placer.place(new)
            else:
                node = place_power(
                    placer,
                    lib_id,
                    item.net,
                    where,
                    item.rotation,
                    mirror=item.mirror,
                    reference=designator,
                )
            x, y = node_point(node.find("at"))
            return PowerSymbolInfo(
                index=index,
                reference=node_property(node, "Reference"),
                lib_id=lib_id,
                value=node_property(node, "Value"),
                uuid=node.value_of("uuid") or "",
                x=mm(x),
                y=mm(y),
                rotation=item.rotation,
                mirror=item.mirror,
                power_scope=scope,
            )

        added, _ = run_items(items, place, batch=batch)
        settled = edit.settle()
        return {
            "added": added,
            "added_count": len(added),
            "junctions_added": [XY.of(p) for p in settled.junctions_added],
            "wires_split": settled.wires_split,
            "outcome": Outcome.of(len(items)),
        }

    result = await edit_schematic(
        ctx,
        args.schematic,
        plan,
        expected_revision=args.expected_revision,
        project=args.project,
        allow_net_merge=args.allow_net_merge,
    )
    return AddPowerSymbolOutput(**result.value, **result.fields())


def _designator(given: str | None, taken: set[str], field: str) -> str | None:
    """A reference to keep: an annotated power one that the project does not use yet."""
    if given is None:
        return None
    if not given.startswith("#") or not is_annotated(given):
        bad_argument(
            f"{given!r} is not a power reference: give one such as #PWR03 or #FLG01.",
            field,
            "bad_reference",
        )
    if given in taken:
        raise OkmError(
            ErrorKind.CONFLICT,
            f"{given} is in use in the project already.",
            field=field,
            reason="reference_in_use",
            hint="Leave designator out for the next free number.",
            references=[given],
        )
    taken.add(given)
    return given


# No-connect flags -----------------------------------------------------------------------------


class AddNoConnectInput(SheetEditInput, TargetInput):
    pass


class AddNoConnectOutput(SheetOutput):
    uuid: str
    x: float
    y: float
    pin: PinRef


class FlagInfo(Record):
    index: int
    uuid: str
    x: float
    y: float
    reference: str
    pin: str


def _flag(
    edit: SheetEdit, graph: SheetGraph, target: TargetInput, *, at: str = "", lone: bool = False
) -> tuple[Pin, str, bool]:
    """Flag a pin. Returns the pin, the UUID of the flag and whether it is new."""
    point, pin = _pin_of(graph, target, at, lone)
    if pin is None and lone:
        name = describe_mm(point)
        raise OkmError(ErrorKind.NOT_FOUND, f"There is no pin at {name}.", what="pin", name=name)
    if pin is None:
        refuse([_reason("not_a_pin", f"There is no pin at {describe_mm(point)}.", point)])
        raise AssertionError
    found = next((i for i in graph.at(pin.at) if isinstance(i, NoConnect)), None)
    if found is not None:
        return pin, found.uuid, False
    name = f"Pin {pin.pin.number} of {pin.symbol.stored_reference}"
    if pin.symbol.is_power:
        text = f"{name} belongs to a power symbol."
        refuse([_reason("power_symbol_pin", text, point, pin)])
    if touched(graph, pin):
        refuse([_reason("pin_connected", f"{name} is connected.", point, pin)])
    node = edit.add(build("no_connect", build("at", mm(pin.at[0]), mm(pin.at[1]))))
    return pin, node.value_of("uuid") or "", True


def _pin_of(
    graph: SheetGraph, target: TargetInput, at: str, lone: bool
) -> tuple[Point, Pin | None]:
    try:
        return locate(graph, target, at=at)
    except OkmError as exc:
        pins = [p for p in graph.pins if p.symbol.stored_reference == target.reference]
        if lone and exc.kind is ErrorKind.NOT_FOUND and len(pins) == 1:
            return pins[0].at, pins[0]
        raise


def _reason(code: str, message: str, at: Point, pin: Pin | None = None) -> dict[str, Any]:
    item = {"item": item_dict(pin)} if pin else {}
    return {"code": code, "message": message, "at": point_dict(at), **item}


async def add_no_connect(args: AddNoConnectInput, ctx: ToolContext) -> AddNoConnectOutput:
    def plan(edit: SheetEdit) -> dict[str, Any]:
        pin, uuid, _ = _flag(edit, edit.before, args)
        return {"uuid": uuid, "pin": PinRef.of(pin), **point_dict(pin.at)}

    result = await edit_schematic(
        ctx, args.schematic, plan, expected_revision=args.expected_revision
    )
    return AddNoConnectOutput(**result.value, **result.fields())


class BatchAddNoConnectsInput(SheetEditInput):
    items: Annotated[list[TargetInput], Field(min_length=1)]
    atomic: Annotated[
        bool, Field(description="true: one bad item refuses all. false: flag the valid ones.")
    ] = False


class BatchAddNoConnectsOutput(SheetOutput):
    added: list[FlagInfo]
    added_count: int
    already_present: Annotated[list[int], Field(description="Indices of items.")]
    outcome: Outcome


async def batch_add_no_connects(
    args: BatchAddNoConnectsInput, ctx: ToolContext
) -> BatchAddNoConnectsOutput:
    def plan(edit: SheetEdit) -> dict[str, Any]:
        present: list[int] = []
        flagged: dict[Point, str] = {}

        def flag(index: int, item: TargetInput) -> FlagInfo | None:
            place = f"items[{index}]."
            point, pin = _pin_of(edit.before, item, place, True)
            if pin is not None and point in flagged:
                present.append(index)
                return None
            pin, uuid, new = _flag(edit, edit.before, item, at=place, lone=True)
            if not new:
                present.append(index)
                return None
            flagged[pin.at] = uuid
            ref = PinRef.of(pin)
            return FlagInfo(index=index, uuid=uuid, **point_dict(pin.at), **ref.model_dump())

        done, failed = run_items(args.items, flag, atomic=args.atomic)
        added = [info for info in done if info is not None]
        return {
            "added": added,
            "added_count": len(added),
            "already_present": present,
            "outcome": Outcome.of(len(args.items), failed),
        }

    result = await edit_schematic(
        ctx, args.schematic, plan, expected_revision=args.expected_revision
    )
    return BatchAddNoConnectsOutput(**result.value, **result.fields())


class FlagTarget(TargetInput):
    uuid: str | None = None


class DeleteNoConnectInput(SheetEditInput, FlagTarget):
    items: Annotated[list[FlagTarget] | None, Field(min_length=1)] = None
    atomic: Annotated[
        bool, Field(description="false: report what is missing and delete the others.")
    ] = True


class DeletedFlag(Record):
    uuid: str
    x: float
    y: float


class DeleteNoConnectOutput(SheetOutput):
    deleted: list[DeletedFlag]
    deleted_count: int
    not_found: Annotated[list[int], Field(description="Indices of items without a flag.")]


async def delete_no_connect(args: DeleteNoConnectInput, ctx: ToolContext) -> DeleteNoConnectOutput:
    forms = (("uuid",), ("x", "y"), ("reference", "pin"))
    if args.items is None:
        one_form(args, *forms)
    elif any(getattr(args, name) is not None for form in forms for name in form):
        bad_argument("Give either items or one flag.", "items", "one_form_required")
    targets: list[FlagTarget] = [args] if args.items is None else args.items

    def plan(edit: SheetEdit) -> dict[str, Any]:
        graph = edit.graph()

        def find(index: int, item: FlagTarget) -> list[NoConnect]:
            at = f"items[{index}]." if args.items else ""
            if one_form(item, *forms, at=at) == ("uuid",):
                found = [f for f in graph.no_connects if f.uuid == item.uuid]
            elif item.reference is not None:
                point, _ = _pin_of(graph, item, at, True)
                found = [f for f in graph.no_connects if f.at == point]
            else:
                point = to_units(item.x or 0), to_units(item.y or 0)
                found = [f for f in graph.no_connects if distance(f.at, point) <= NEAR]
            if not found:
                name = item.uuid or (
                    f"{item.reference}.{item.pin}" if item.reference else f"({item.x}, {item.y})"
                )
                raise OkmError(
                    ErrorKind.NOT_FOUND,
                    f"There is no no-connect flag at {name}.",
                    what="no_connect",
                    name=name,
                )
            return found

        done, failed = run_items(targets, find, atomic=args.atomic, batch=args.items is not None)
        flags = {f.uuid: f for found in done for f in found}
        for flag in flags.values():
            edit.remove(flag.node)
        return {
            "deleted": [DeletedFlag(uuid=f.uuid, **point_dict(f.at)) for f in flags.values()],
            "deleted_count": len(flags),
            "not_found": [f.index for f in failed],
        }

    result = await edit_schematic(
        ctx, args.schematic, plan, expected_revision=args.expected_revision
    )
    return DeleteNoConnectOutput(**result.value, **result.fields())


# add_junction ---------------------------------------------------------------------------------


class AddJunctionInput(SheetEditInput):
    x: Mm | None = None
    y: Mm | None = None
    positions: Annotated[list[PointInput] | None, Field(min_length=1)] = None
    allow_net_merge: AllowNetMerge = False


class JunctionInfo(Record):
    uuid: str
    x: float
    y: float


class AddJunctionOutput(SheetOutput):
    added: list[JunctionInfo]
    already_present: list[XY]
    wires_split: int


async def add_junction(args: AddJunctionInput, ctx: ToolContext) -> AddJunctionOutput:
    if one_form(args, ("x", "y"), ("positions",)) == ("positions",):
        points = [p.units() for p in args.positions or ()]
    else:
        points = [(to_units(args.x or 0), to_units(args.y or 0))]

    def plan(edit: SheetEdit) -> dict[str, Any]:
        present: list[XY] = []
        for point in dict.fromkeys(points):
            if edit.before.junction_at(point):
                present.append(XY.of(point))
            else:
                edit.add(junction_node(point))
        settled = edit.settle()
        old = {j.uuid for j in edit.before.junctions}
        added: list[JunctionInfo] = []
        for dot in settled.graph.junctions:
            if dot.uuid in old:
                continue
            added.append(JunctionInfo(uuid=dot.uuid, **point_dict(dot.at)))
            if not _useful(settled.graph, dot):
                ctx.warn(
                    "junction_not_required",
                    f"Fewer than three connections meet at {describe_mm(dot.at)}.",
                )
        return {"added": added, "already_present": present, "wires_split": settled.wires_split}

    result = await edit_schematic(
        ctx,
        args.schematic,
        plan,
        expected_revision=args.expected_revision,
        allow_net_merge=args.allow_net_merge,
    )
    return AddJunctionOutput(**result.value, **result.fields())


def _useful(graph: SheetGraph, dot: Junction) -> bool:
    buses = sum(bus.ends.count(dot.at) for bus in graph.buses)
    return needs_junction(graph, dot.at) or buses > 2
