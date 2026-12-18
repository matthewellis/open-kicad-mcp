# SPDX-License-Identifier: Apache-2.0
"""Swapping positions, labels on pins, pins and units (A-INV-SCH-08)."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Annotated, Literal

from pydantic import Field

from open_kicad_mcp.errors import ErrorKind, OkmError
from open_kicad_mcp.kicad.schematic.arranging import shift_items
from open_kicad_mcp.kicad.schematic.connectivity import Pin, SheetGraph
from open_kicad_mcp.kicad.schematic.edit import SheetEdit, edit_schematic
from open_kicad_mcp.kicad.schematic.exchange import (
    both_ways,
    check_partition,
    exchange_names,
    exchange_units,
    key_of,
    locked_units,
    naming_of,
    net_names,
    not_allowed,
    require_naming,
    same_role,
    swap_connections,
    unconstrained_allowed,
    unit_pins,
    units_alike,
)
from open_kicad_mcp.kicad.schematic.fields import require_units
from open_kicad_mcp.kicad.schematic.items import anchor_of, find_item, item_uuid
from open_kicad_mcp.kicad.schematic.symbols import PlacedSymbol, read_definitions
from open_kicad_mcp.kicad.schematic.wiring import find_pin
from open_kicad_mcp.kicad.sexpr import Node
from open_kicad_mcp.server import ToolContext
from open_kicad_mcp.toolsets import Record, ToolInput

from ..arguments import UnitNumber
from ..common import SheetEditInput, SheetOutput
from .styles import invalid

SwapKind = Literal["positions", "pin_labels", "unit_labels", "pins", "units"]


class Side(ToolInput):
    uuid: str | None = None
    reference: str | None = None
    unit: UnitNumber | None = None
    pin: Annotated[str | None, Field(description="Number, or a name only one pin has.")] = None


class SwapInput(SheetEditInput):
    kind: SwapKind
    a: Annotated[
        Side,
        Field(
            description="positions: uuid, or reference and unit. pin_labels and pins: "
            "reference and pin. unit_labels and units: reference and unit."
        ),
    ]
    b: Side
    allow_unconstrained: Annotated[
        bool,
        Field(
            description="pins and units: also swap ones that are not alike. Needs KiCad 10's "
            "preference input.allow_unconstrained_pin_swaps (set_kicad_settings)."
        ),
    ] = False
    dry_run: bool = False


class Swapped(Record):
    a: str
    b: str


class NetChange(Record):
    reference: str
    pin: str
    net_before: str | None
    net_after: str | None


class SwapOutput(SheetOutput):
    kind: SwapKind
    swapped: list[Swapped]
    net_changes: list[NetChange]
    dry_run: bool


@dataclass
class _Done:
    swapped: list[Swapped] = field(default_factory=list[Swapped])
    changes: list[NetChange] = field(default_factory=list[NetChange])


async def swap_schematic_items(args: SwapInput, ctx: ToolContext) -> SwapOutput:
    _check(args)
    cli = ctx.kicad.cli().path

    def plan(edit: SheetEdit) -> _Done:
        edit.allow_net_merge = True
        done = _Done()
        before = net_names(edit.before)
        match args.kind:
            case "positions":
                _positions(edit, args, done)
            case "pin_labels" | "unit_labels":
                _labels(edit, args, done)
            case "pins":
                _pins(edit, args, done, str(cli) if cli else None)
            case "units":
                _units(edit, args, done, str(cli) if cli else None)
        after = net_names(edit.graph())
        done.changes = [
            NetChange(reference=k[0], pin=k[1], net_before=before.get(k), net_after=net)
            for k, net in sorted(after.items())
            if before.get(k) != net
        ]
        return done

    result = await edit_schematic(
        ctx,
        args.schematic,
        plan,
        expected_revision=args.expected_revision,
        dry_run=args.dry_run,
    )
    return SwapOutput(
        **result.fields(),
        kind=args.kind,
        swapped=result.value.swapped,
        net_changes=result.value.changes,
        dry_run=args.dry_run,
    )


def _check(args: SwapInput) -> None:
    needs = {
        "positions": set[str](),
        "pin_labels": {"reference", "pin"},
        "pins": {"reference", "pin"},
        "unit_labels": {"reference", "unit"},
        "units": {"reference", "unit"},
    }[args.kind]
    for name, side in (("a", args.a), ("b", args.b)):
        given = side.model_fields_set
        if args.kind == "positions":
            if (side.uuid is None) == (side.reference is None) or side.pin is not None:
                raise invalid(name, "Give a uuid, or a reference and maybe a unit.", "bad_side")
        elif given != needs:
            raise invalid(name, f"{args.kind} takes {' and '.join(sorted(needs))}.", "bad_side")
    if args.kind in ("pins", "unit_labels", "units") and args.a.reference != args.b.reference:
        raise invalid("b", f"{args.kind} swaps within one component.", "mismatched_references")
    if args.a == args.b:
        raise invalid("b", "a and b are the same.", "same_item")
    if args.allow_unconstrained and args.kind not in ("pins", "units"):
        raise invalid("allow_unconstrained", "Only for pins and units.", "not_applicable")


def _node(edit: SheetEdit, side: Side) -> Node:
    if side.uuid is not None:
        return find_item(edit.root, side.uuid)
    units = require_units(edit.root, side.reference or "", side.unit)
    if len(units) > 1:
        raise invalid("unit", f"{side.reference} has several units here; give one.", "ambiguous")
    return units[0]


def _positions(edit: SheetEdit, args: SwapInput, done: _Done) -> None:
    a, b = _node(edit, args.a), _node(edit, args.b)
    if a is b:
        raise invalid("b", "a and b are the same.", "same_item")
    (ax, ay), (bx, by) = anchor_of(a), anchor_of(b)
    shift_items(edit, {item_uuid(a): (bx - ax, by - ay), item_uuid(b): (ax - bx, ay - by)})
    check_partition(edit, {})
    done.swapped.append(Swapped(a=_name(args.a), b=_name(args.b)))


def _name(side: Side) -> str:
    if side.uuid is not None:
        return side.uuid
    return f"{side.reference}" + (f":{side.unit}" if side.unit else "")


def _labels(edit: SheetEdit, args: SwapInput, done: _Done) -> None:
    graph = edit.graph()
    if args.kind == "pin_labels":
        pairs = [(_pin(graph, args.a), _pin(graph, args.b))]
    else:
        pairs = _unit_pairs(edit, graph, args)
    names: list[tuple[Pin, Pin]] = []
    for a, b in pairs:
        first, second = require_naming(graph, a), require_naming(graph, b)
        if first.item is second.item:
            raise invalid("b", "Both pins have the same label.", "same_item")
        exchange_names(first, second)
        names.append((a, b))
        done.swapped.append(
            Swapped(
                a=f"{a.symbol.stored_reference}:{a.pin.number} {first.describe()}",
                b=f"{b.symbol.stored_reference}:{b.pin.number} {second.describe()}",
            )
        )
    edit.settle()
    check_partition(edit, both_ways((key_of(a), key_of(b)) for a, b in names))


def _pin(graph: SheetGraph, side: Side) -> Pin:
    return find_pin(graph, side.reference or "", side.pin or "")


def _unit_pairs(edit: SheetEdit, graph: SheetGraph, args: SwapInput) -> list[tuple[Pin, Pin]]:
    """Pins of two units by their place in the library unit. Pins without labels are left."""
    a, b = (_unit_symbol(edit, graph, side) for side in (args.a, args.b))
    first = [p for p in graph.pins if p.symbol is a and _own(p, a.unit)]
    second = [p for p in graph.pins if p.symbol is b and _own(p, b.unit)]
    if len(first) != len(second):
        raise invalid("b", "The two units have different numbers of pins.", "units_differ")
    pairs = list(zip(first, second, strict=True))
    return [(p, q) for p, q in pairs if naming_of(graph, p) or naming_of(graph, q)]


def _own(pin: Pin, unit: int) -> bool:
    definition = pin.symbol.definition
    return definition is not None and any(
        p.number == pin.pin.number and p.unit == unit for p in definition.pins
    )


def _unit_symbol(edit: SheetEdit, graph: SheetGraph, side: Side) -> PlacedSymbol:
    node = require_units(edit.root, side.reference or "", side.unit)[0]
    return next(s for s in graph.symbols if s.node is node)


def _refuse_unconstrained(edit: SheetEdit, args: SwapInput, cli: str | None, what: str) -> None:
    if not args.allow_unconstrained:
        raise not_allowed(what, "Set allow_unconstrained to swap them anyway.")
    edit.info.require("fmt_pin_swap_setting")
    if not unconstrained_allowed(cli):
        raise not_allowed(
            f"{what} KiCad's preference for unconstrained swaps is off.",
            "Turn on input.allow_unconstrained_pin_swaps in file eeschema with "
            "set_kicad_settings, and retry.",
        )


def _pins(edit: SheetEdit, args: SwapInput, done: _Done, cli: str | None) -> None:
    graph = edit.graph()
    a, b = _pin(graph, args.a), _pin(graph, args.b)
    if a.at == b.at:
        raise invalid("b", "The two pins are at one place.", "same_item")
    if not same_role(a, b):
        what = (
            f"Pins {a.pin.number} ({a.pin.name}, {a.pin.type}) and {b.pin.number} "
            f"({b.pin.name}, {b.pin.type}) of {args.a.reference} are not alike."
        )
        _refuse_unconstrained(edit, args, cli, what)
    left = swap_connections(edit, a, b)
    for uuid in left:
        edit.ctx.warn("diagonal_wire", f"The wire {uuid} is left diagonal.")
    edit.settle()
    check_partition(edit, both_ways([(key_of(a), key_of(b))]))
    done.swapped.append(Swapped(a=f"{args.a.reference}:{a.pin.number}", b=f"{b.pin.number}"))


def _units(edit: SheetEdit, args: SwapInput, done: _Done, cli: str | None) -> None:
    a, b = (require_units(edit.root, args.a.reference or "", s.unit)[0] for s in (args.a, args.b))
    definitions = read_definitions(edit.root)
    lib = definitions.get(a.value_of("lib_name") or a.value_of("lib_id") or "")
    if lib is None:
        raise OkmError(
            ErrorKind.NOT_FOUND,
            f"The sheet has no definition of {args.a.reference}.",
            what="definition",
            name=args.a.reference,
        )
    first = unit_pins(a, args.a.unit or 1, lib.pins)
    second = unit_pins(b, args.b.unit or 1, lib.pins)
    placed, kind = units_alike(first, second)
    if not placed:
        raise OkmError(
            ErrorKind.PLAN_BLOCKED,
            "The pins of these units are not in the same places, so their wiring would come "
            "off. Nothing was written.",
            reason="unit_geometry_differs",
            reasons=[{"code": "unit_geometry_differs", "message": "Pins in other places."}],
        )
    if not kind or locked_units(edit.root, a):
        what = f"Units {args.a.unit} and {args.b.unit} of {args.a.reference} are not alike."
        _refuse_unconstrained(edit, args, cli, what)
    exchange_units(a, b)
    reference = args.a.reference or ""
    pairs = [
        ((reference, p.number), (reference, q.number)) for p, q in zip(first, second, strict=True)
    ]
    check_partition(edit, both_ways(pairs))
    done.swapped.append(Swapped(a=f"{reference}:{args.a.unit}", b=f"{reference}:{args.b.unit}"))
