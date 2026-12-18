# SPDX-License-Identifier: Apache-2.0
"""Exchanging and refreshing the library symbols behind placed ones."""

from __future__ import annotations

import hashlib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Annotated, Literal

from pydantic import Field

from open_kicad_mcp.errors import ErrorKind, OkmError
from open_kicad_mcp.handles import plan_revision
from open_kicad_mcp.kicad.libraries import nearest, split_lib_id
from open_kicad_mcp.kicad.schematic import Hierarchy, walk_hierarchy
from open_kicad_mcp.kicad.schematic.edit import (
    DesignEdit,
    SheetEdit,
    edit_design,
    edit_schematic,
    sheet_path,
)
from open_kicad_mcp.kicad.schematic.embedding import (
    cache,
    embedded,
    find_property,
    insert_head,
    new_property,
    set_hidden,
)
from open_kicad_mcp.kicad.schematic.fields import definition_of, require_units, unit_number
from open_kicad_mcp.kicad.schematic.hierarchy import node_property
from open_kicad_mcp.kicad.schematic.pins import PinChange, PinMoves
from open_kicad_mcp.kicad.schematic.swapping import (
    Refreshed,
    Swap,
    Swapped,
    refresh_definitions,
    relabel,
    remap,
    swap_symbols,
)
from open_kicad_mcp.kicad.sexpr import Node
from open_kicad_mcp.projects import resolve_project
from open_kicad_mcp.server import ToolContext
from open_kicad_mcp.toolsets import Record, ToolInput, ToolOutput

from ..arguments import Millimetres, Reference, UnitNumber
from ..common import XY, Rotation, SheetEditInput, SheetOutput
from ..readback import FromTo, Unit, WiringChange, by_uuid, describe
from .move import FlagMove, flag_move

AllowPinMoves = Annotated[
    bool,
    Field(description="Go on when connected pins move or vanish. Their wires stay where they are."),
]
DryRun = Annotated[bool, Field(description="Report what would change without writing.")]


class PinShift(FromTo):
    reference: str
    pin: str
    unit: int
    from_: XY | None = Field(alias="from")
    to: XY | None
    connected: bool


class BrokenConnection(Record):
    reference: str
    pin: str
    unit: int
    at: XY | None


def _shift(change: PinChange) -> PinShift:
    ends = {
        "from": XY.of(change.old) if change.old else None,
        "to": XY.of(change.new) if change.new else None,
    }
    return PinShift(
        reference=change.reference,
        pin=change.number,
        unit=change.unit,
        connected=change.connected,
        **ends,
    )


def _broken(moves: PinMoves) -> list[BrokenConnection]:
    return [
        BrokenConnection(
            reference=c.reference,
            pin=c.number,
            unit=c.unit,
            at=XY.of(c.old) if c.old else None,
        )
        for c in moves.broken
    ]


# Another symbol ---------------------------------------------------------------------------------


class ReplaceSymbolInput(SheetEditInput):
    reference: Reference
    new_lib_id: Annotated[str, Field(description="Library:Symbol.")]
    unit: Annotated[
        UnitNumber | None,
        Field(description="Unit of the new symbol, when only one unit is placed."),
    ] = None
    rotation: Annotated[Rotation | None, Field(description="Kept if omitted.")] = None
    allow_pin_moves: AllowPinMoves = False
    dry_run: DryRun = False


class ReplaceSymbolOutput(SheetOutput):
    reference: str
    old_lib_id: str
    new_lib_id: str
    units_replaced: int
    fields_taken_from_library: list[str]
    pin_changes: list[PinShift]
    broken_connections: list[BrokenConnection]
    no_connects_moved: list[FlagMove]
    junctions_added: list[XY]
    junctions_removed: list[XY]
    dry_run: bool
    lib_id: str
    fields: dict[str, str]
    units: list[Unit]


async def replace_schematic_symbol(
    args: ReplaceSymbolInput, ctx: ToolContext
) -> ReplaceSymbolOutput:
    def plan(edit: SheetEdit) -> tuple[str, int, Swapped]:
        units = require_units(edit.root, args.reference)
        if args.unit is not None and len(units) > 1:
            raise OkmError(
                ErrorKind.INVALID_ARGUMENT,
                f"{args.reference} has {len(units)} placed units, so unit cannot be changed.",
                field="unit",
                reason="several_units",
                placed_units=sorted(unit_number(u) for u in units),
            )
        old = units[0].value_of("lib_id") or ""
        swaps = [Swap(u, args.new_lib_id, args.unit, args.rotation) for u in units]
        swapped = swap_symbols(edit, swaps, allow_pin_moves=args.allow_pin_moves, take_fields=True)
        return old, len(units), swapped

    result = await edit_schematic(
        ctx,
        args.schematic,
        plan,
        expected_revision=args.expected_revision,
        dry_run=args.dry_run,
    )
    old, count, swapped = result.value
    now = describe(result.root, args.reference)
    wiring = WiringChange.of(swapped.settled)
    return ReplaceSymbolOutput(
        **result.fields(),
        reference=args.reference,
        old_lib_id=old,
        new_lib_id=args.new_lib_id,
        units_replaced=count,
        fields_taken_from_library=swapped.fields_taken,
        pin_changes=[_shift(c) for c in swapped.moves.changes],
        broken_connections=_broken(swapped.moves),
        no_connects_moved=[flag_move(*f) for f in swapped.flags_moved],
        junctions_added=wiring.junctions_added,
        junctions_removed=wiring.junctions_removed,
        dry_run=args.dry_run,
        lib_id=now.lib_id,
        fields=now.fields,
        units=now.units,
    )


# Other library ids ------------------------------------------------------------------------------


class RemapInput(SheetEditInput):
    mapping: Annotated[
        dict[str, str],
        Field(min_length=1, description="New library id for each old one, as Library:Symbol."),
    ]
    source_library: Annotated[str | None, Field(description="Only symbols of this library.")] = None
    mirror_suffix_rotation: Annotated[
        bool,
        Field(
            description="Turn symbols whose old name ends in __m90 and the like by that angle, "
            "which undoes the turned copies that some importers make."
        ),
    ] = True
    embed_definitions: Annotated[
        bool, Field(description="Copy the new symbols from their libraries into the sheet.")
    ] = True
    allow_pin_moves: AllowPinMoves = False
    dry_run: DryRun = False


class Remapped(Record):
    reference: str
    unit: int
    old_lib_id: str
    new_lib_id: str
    rotation: int


class RemapOutput(SheetOutput):
    replaced: list[Remapped]
    replaced_count: int
    remaining: int
    pin_changes: list[PinShift]
    broken_connections: list[BrokenConnection]
    embedded: list[str]
    dry_run: bool


@dataclass
class _Remap:
    #: The old library id by UUID.
    old: dict[str, str] = field(default_factory=dict[str, str])
    embedded: list[str] = field(default_factory=list[str])
    moves: PinMoves = field(default_factory=PinMoves)


async def remap_symbol_lib_ids(args: RemapInput, ctx: ToolContext) -> RemapOutput:
    for lib_id in (*args.mapping, *args.mapping.values()):
        if split_lib_id(lib_id) is None:
            raise OkmError(
                ErrorKind.INVALID_ARGUMENT,
                f"{lib_id!r} is not of the form Library:Symbol.",
                field="mapping",
                reason="malformed_lib_id",
            )

    def plan(edit: SheetEdit) -> _Remap:
        done = _Remap()
        swaps = remap(
            edit,
            args.mapping,
            source_library=args.source_library,
            turn=args.mirror_suffix_rotation,
        )
        new_ids = dict.fromkeys(s.lib_id for s in swaps)
        missing = [lib_id for lib_id in new_ids if embedded(edit.root, lib_id) is None]
        unknown = {
            s.symbol.value_of("lib_id") or ""
            for s in swaps
            if definition_of(edit.root, s.symbol) is None
        }
        for swap in swaps:
            done.old[swap.symbol.value_of("uuid") or ""] = swap.symbol.value_of("lib_id") or ""
        if not args.embed_definitions:
            for swap in swaps:
                relabel(swap)
            if missing:
                ctx.warn(
                    "definition_missing",
                    f"The sheet has no definition of {', '.join(missing)}. "
                    "Run update_symbols_from_library.",
                )
            return done
        if unknown:
            ctx.warn(
                "old_definition_missing",
                f"The sheet had no definition of {', '.join(sorted(unknown))}, so it is not "
                "known whether their pins moved.",
            )
        if swaps:
            swapped = swap_symbols(
                edit, swaps, allow_pin_moves=args.allow_pin_moves, take_fields=False
            )
            done.embedded, done.moves = missing, swapped.moves
        return done

    result = await edit_schematic(
        ctx,
        args.schematic,
        plan,
        expected_revision=args.expected_revision,
        dry_run=args.dry_run,
    )
    done = result.value
    symbols = by_uuid(result.root)
    replaced = [
        Remapped(
            reference=symbols[uuid].stored_reference,
            unit=symbols[uuid].unit,
            old_lib_id=old,
            new_lib_id=symbols[uuid].lib_id,
            rotation=symbols[uuid].rotation,
        )
        for uuid, old in done.old.items()
    ]
    source = args.source_library
    return RemapOutput(
        **result.fields(),
        replaced=replaced,
        replaced_count=len(replaced),
        remaining=sum(s.lib_id.partition(":")[0] == source for s in symbols.values()),
        pin_changes=[_shift(c) for c in done.moves.changes],
        broken_connections=_broken(done.moves),
        embedded=done.embedded,
        dry_run=args.dry_run,
    )


# Refreshed definitions --------------------------------------------------------------------------


class UpdateSymbolsInput(ToolInput):
    schematic: Annotated[str | None, Field(description="One .kicad_sch file.")] = None
    schematics: Annotated[
        list[str] | None, Field(min_length=1, description="Several .kicad_sch files.")
    ] = None
    project: Annotated[str | None, Field(description="Every sheet of this project.")] = None
    library: Annotated[str | None, Field(description="Only symbols of this library.")] = None
    lib_ids: Annotated[list[str] | None, Field(description="Only these symbols.")] = None
    references: Annotated[
        list[str] | None, Field(description="Only symbols that these parts use. One sheet only.")
    ] = None
    allow_pin_moves: Annotated[
        bool, Field(description="Also update symbols whose connected pins moved or vanished.")
    ] = False
    dry_run: Annotated[
        bool, Field(description="Plan only. Apply with false and the plan_revision.")
    ] = True
    expected_plan_revision: str | None = None


class MovedPins(Record):
    lib_id: str
    pins: list[str]


class UnresolvedSymbol(Record):
    lib_id: str
    reason: str


class SheetSymbols(Record):
    schematic: str
    updated: list[str]
    injected: list[str]
    unchanged: list[str]
    pins_moved: list[MovedPins]
    unresolved: list[UnresolvedSymbol]


class UpdateSymbolsOutput(ToolOutput):
    dry_run: bool
    changed: bool
    plan_revision: str
    results: list[SheetSymbols]
    updated_count: int
    injected_count: int
    unchanged_count: int
    pins_moved_count: int
    revisions: dict[str, str]


async def update_symbols_from_library(
    args: UpdateSymbolsInput, ctx: ToolContext
) -> UpdateSymbolsOutput:
    paths, project = _sheets(args, ctx)

    def plan(design: DesignEdit) -> tuple[str, list[SheetSymbols]]:
        results: list[SheetSymbols] = []
        revisions: dict[str, str] = {}
        contents: dict[str, str] = {}
        for path in paths or list(_tree(ctx, project).files):
            edit = design.sheet(path, project=project)
            done = refresh_definitions(
                edit,
                library=args.library,
                lib_ids=args.lib_ids,
                references=args.references,
                allow_pin_moves=args.allow_pin_moves,
            )
            if done.pins_moved and args.allow_pin_moves:
                edit.settle()
            results.append(_sheet_symbols(path, done))
            revisions[str(path)] = edit.revision
            contents[str(path)] = hashlib.sha256(edit.document.to_bytes()).hexdigest()
        inputs = args.model_dump(exclude={"dry_run", "expected_plan_revision"})
        current = plan_revision("update_symbols_from_library", inputs, revisions, contents)
        if not args.dry_run:
            check_plan(args.expected_plan_revision, current)
        return current, results

    result = await edit_design(ctx, plan, dry_run=args.dry_run)
    current, results = result.value
    return UpdateSymbolsOutput(
        dry_run=args.dry_run,
        changed=bool(result.changed),
        plan_revision=current,
        results=results,
        updated_count=sum(len(r.updated) for r in results),
        injected_count=sum(len(r.injected) for r in results),
        unchanged_count=sum(len(r.unchanged) for r in results),
        pins_moved_count=sum(len(r.pins_moved) for r in results),
        revisions={} if args.dry_run else {str(p): f.revision for p, f in result.changed.items()},
    )


def _sheets(args: UpdateSymbolsInput, ctx: ToolContext) -> tuple[list[Path], Path | None]:
    """The sheets that were asked for, or the project file whose sheets are meant."""
    given = [n for n in ("schematic", "schematics", "project") if getattr(args, n) is not None]
    if len(given) != 1:
        raise OkmError(
            ErrorKind.INVALID_ARGUMENT,
            "Give one of schematic, schematics and project.",
            field="schematic",
            reason="exactly_one_of",
        )
    if args.references is not None and args.schematic is None:
        raise OkmError(
            ErrorKind.INVALID_ARGUMENT,
            "references needs schematic, because a designator is looked up on one sheet.",
            field="references",
            reason="conflicting_arguments",
        )
    if args.project is not None:
        return [], resolve_project(args.project, ctx.settings).project_file
    raw = args.schematics or [args.schematic or ""]
    return list(dict.fromkeys(sheet_path(ctx, r) for r in raw)), None


def _tree(ctx: ToolContext, project: Path | None) -> Hierarchy:
    assert project is not None
    allowed = ctx.settings.allowed_roots
    root = project.with_suffix(".kicad_sch")
    return walk_hierarchy(root, project_file=project, allowed_roots=allowed)


def _sheet_symbols(path: Path, done: Refreshed) -> SheetSymbols:
    return SheetSymbols(
        schematic=str(path),
        updated=done.updated,
        injected=done.injected,
        unchanged=done.unchanged,
        pins_moved=[MovedPins(lib_id=n, pins=p) for n, p in done.pins_moved.items()],
        unresolved=[UnresolvedSymbol(lib_id=n, reason=r) for n, r in done.unresolved.items()],
    )


def check_plan(expected: str | None, current: str) -> None:
    if expected is None:
        raise OkmError(
            ErrorKind.INVALID_ARGUMENT,
            "Applying needs the plan_revision of a dry run.",
            field="expected_plan_revision",
            reason="missing",
        )
    if expected != current:
        raise OkmError(
            ErrorKind.STALE_TARGET,
            "The sheets, the libraries or the request changed since the dry run.",
            reason="plan_revision_mismatch",
            hint="Run the dry run again.",
            expected_plan_revision=expected,
            plan_revision=current,
        )


# A property of a definition ---------------------------------------------------------------------


class SetEmbeddedPropertyInput(SheetEditInput):
    lib_id: Annotated[str, Field(description="The symbol as the sheet embeds it.")]
    name: Annotated[str, Field(pattern=r"\S")]
    value: str
    x: Annotated[Millimetres | None, Field(description="In the frame of the symbol, in mm.")] = None
    y: Annotated[Millimetres | None, Field(description="Upwards, as in the library.")] = None
    hide: bool | None = None


class SetEmbeddedPropertyOutput(SheetOutput):
    lib_id: str
    name: str
    value: str
    action: Literal["created", "updated"]
    instances_without_property: int


async def set_embedded_symbol_property(
    args: SetEmbeddedPropertyInput, ctx: ToolContext
) -> SetEmbeddedPropertyOutput:
    def plan(edit: SheetEdit) -> Literal["created", "updated"]:
        target = embedded(edit.root, args.lib_id)
        if target is None:
            known = [n.get(0) or "" for n in cache(edit.root).find_all("symbol")]
            raise OkmError(
                ErrorKind.NOT_FOUND,
                f"The sheet embeds no symbol {args.lib_id}.",
                what="symbol",
                name=args.lib_id,
                suggestions=nearest(args.lib_id, known),
            )
        old = find_property(target, args.name)
        if old is None:
            at = (args.x or 0, args.y or 0, 0)
            node = new_property(args.name, args.value, at, edit.info, hidden=args.hide or False)
            insert_head(target, node)
            return "created"
        # The name of a private property has the word private in front.
        old.set(len(old.atoms()) - 1, args.value)
        if (spot := old.find("at")) is not None:
            for index, number in enumerate((args.x, args.y)):
                if number is not None:
                    spot.set(index, number)
        if args.hide is not None:
            set_hidden(old, args.hide, edit.info)
        return "updated"

    result = await edit_schematic(
        ctx, args.schematic, plan, expected_revision=args.expected_revision
    )
    lacking = _lacking(result.root, args.lib_id, args.name)
    if lacking:
        ctx.warn(
            "instances_not_updated",
            f"{lacking} placed symbols have no field {args.name}, and KiCad's BOM reads only "
            "those. Add it with set_schematic_component_property.",
        )
    definition = embedded(result.root, args.lib_id)
    assert definition is not None
    return SetEmbeddedPropertyOutput(
        **result.fields(),
        lib_id=args.lib_id,
        name=args.name,
        value=node_property(definition, args.name),
        action=result.value,
        instances_without_property=lacking,
    )


def _lacking(sheet: Node, lib_id: str, name: str) -> int:
    return sum(
        find_property(s, name) is None
        for s in sheet.find_all("symbol")
        if (s.value_of("lib_name") or s.value_of("lib_id")) == lib_id
    )
