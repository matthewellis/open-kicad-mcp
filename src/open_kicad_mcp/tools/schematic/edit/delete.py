# SPDX-License-Identifier: Apache-2.0
"""Deleting components and other items."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Annotated

from pydantic import Field

from open_kicad_mcp.errors import ErrorKind, OkmError
from open_kicad_mcp.kicad.schematic.drawing import DELETABLE, Removed, remove_items
from open_kicad_mcp.kicad.schematic.edit import SheetEdit, edit_schematic
from open_kicad_mcp.kicad.schematic.fields import require_units, unit_number
from open_kicad_mcp.kicad.schematic.items import item_uuid
from open_kicad_mcp.kicad.schematic.symbols import mm
from open_kicad_mcp.kicad.schematic.wiring import Settled
from open_kicad_mcp.kicad.sexpr import Node
from open_kicad_mcp.server import ToolContext
from open_kicad_mcp.toolsets import Record

from ..arguments import Reference, References, UnitNumber, one_or_many
from ..common import XY, SheetEditInput, SheetOutput
from ..readback import WiringChange

Atomic = Annotated[
    bool, Field(description="Delete nothing if something is not found. Otherwise skip it.")
]


class Deleted(Record):
    reference: str
    units: list[int]
    uuids: list[str]


class RemovedLabel(Record):
    uuid: str
    net: str
    type: str
    x: float
    y: float


@dataclass
class _Plan:
    components: list[Deleted] = field(default_factory=list[Deleted])
    items: list[tuple[str, str]] = field(default_factory=list[tuple[str, str]])
    missing: list[str] = field(default_factory=list[str])
    removed: Removed = field(default_factory=Removed)
    settled: Settled | None = None


def _find_components(
    edit: SheetEdit, references: list[str], unit: int | None, atomic: bool, plan: _Plan
) -> list[Node]:
    nodes: list[Node] = []
    unknown: list[OkmError] = []
    for reference in references:
        try:
            units = require_units(edit.root, reference, unit)
        except OkmError as exc:
            unknown.append(exc)
            plan.missing.append(reference)
            continue
        nodes += units
        plan.components.append(
            Deleted(
                reference=reference,
                units=sorted(unit_number(n) for n in units),
                uuids=[n.value_of("uuid") or "" for n in units],
            )
        )
    if unknown and atomic:
        unknown[0].fields["not_found"] = plan.missing
        raise unknown[0]
    return nodes


class DeleteComponentInput(SheetEditInput):
    reference: Reference | None = None
    references: References | None = None
    unit: Annotated[
        UnitNumber | None, Field(description="Delete only this unit. With reference only.")
    ] = None
    delete_attached_labels: Annotated[
        bool, Field(description="Also delete labels that are left on nothing at the pins.")
    ] = False
    atomic: Atomic = True


class DeleteComponentOutput(SheetOutput):
    deleted: list[Deleted]
    deleted_count: int
    removed_no_connects: list[str]
    removed_labels: list[RemovedLabel]
    junctions_added: list[XY]
    junctions_removed: list[XY]
    not_found: list[str] | None = None


async def delete_schematic_component(
    args: DeleteComponentInput, ctx: ToolContext
) -> DeleteComponentOutput:
    references = one_or_many(args.reference, args.references)
    if args.unit is not None and args.reference is None:
        raise OkmError(
            ErrorKind.INVALID_ARGUMENT,
            "unit goes with reference, not with references.",
            field="unit",
            reason="conflicting_arguments",
        )

    def plan(edit: SheetEdit) -> _Plan:
        found = _Plan()
        nodes = _find_components(edit, references, args.unit, args.atomic, found)
        if nodes:
            found.removed, found.settled = remove_items(
                edit, nodes, labels_too=args.delete_attached_labels
            )
        return found

    result = await edit_schematic(
        ctx, args.schematic, plan, expected_revision=args.expected_revision
    )
    done = result.value
    wiring = WiringChange.of(done.settled)
    return DeleteComponentOutput(
        **result.fields(),
        deleted=done.components,
        deleted_count=len(done.components),
        removed_no_connects=done.removed.no_connects,
        removed_labels=[
            RemovedLabel(
                uuid=label.uuid,
                net=label.text,
                type=label.type,
                x=mm(label.at[0]),
                y=mm(label.at[1]),
            )
            for label in done.removed.labels
        ],
        junctions_added=wiring.junctions_added,
        junctions_removed=wiring.junctions_removed,
        not_found=None if args.atomic else done.missing,
    )


class DeleteItemsInput(SheetEditInput):
    uuids: Annotated[
        list[str] | None,
        Field(
            min_length=1,
            description="Wires, buses, labels, junctions, no-connect flags, texts, shapes or "
            "single symbol units.",
        ),
    ] = None
    references: Annotated[
        References | None, Field(description="Components to delete with all their units.")
    ] = None
    atomic: Atomic = True


class DeletedItem(Record):
    uuid: str
    type: str


class DeleteItemsOutput(SheetOutput):
    deleted_items: list[DeletedItem]
    deleted_components: list[Deleted]
    deleted_count: int
    removed_no_connects: list[str]
    junctions_added: list[XY]
    junctions_removed: list[XY]
    not_found: list[str] | None = None


async def delete_schematic_items(args: DeleteItemsInput, ctx: ToolContext) -> DeleteItemsOutput:
    if args.uuids is None and args.references is None:
        raise OkmError(
            ErrorKind.INVALID_ARGUMENT,
            "Give uuids, references or both.",
            field="uuids",
            reason="missing_argument",
        )

    def plan(edit: SheetEdit) -> _Plan:
        found = _Plan()
        nodes = _find_items(edit, list(dict.fromkeys(args.uuids or ())), args.atomic, found)
        references = list(dict.fromkeys(args.references or ()))
        nodes += _find_components(edit, references, None, args.atomic, found)
        if nodes:
            found.removed, found.settled = remove_items(edit, nodes)
        return found

    result = await edit_schematic(
        ctx, args.schematic, plan, expected_revision=args.expected_revision
    )
    done = result.value
    wiring = WiringChange.of(done.settled)
    return DeleteItemsOutput(
        **result.fields(),
        deleted_items=[DeletedItem(uuid=uuid, type=kind) for uuid, kind in done.items],
        deleted_components=done.components,
        deleted_count=len(done.items) + len(done.components),
        removed_no_connects=done.removed.no_connects,
        junctions_added=wiring.junctions_added,
        junctions_removed=wiring.junctions_removed,
        not_found=None if args.atomic else done.missing,
    )


def _find_items(edit: SheetEdit, uuids: list[str], atomic: bool, plan: _Plan) -> list[Node]:
    items = {uuid: n for n in edit.root.nodes() if (uuid := item_uuid(n))}
    nodes: list[Node] = []
    for uuid in uuids:
        node = items.get(uuid)
        if node is not None and node.head in DELETABLE:
            nodes.append(node)
            plan.items.append((uuid, node.head))
        elif node is not None and node.head == "sheet":
            raise _not_deletable(uuid, "a sheet. Use delete_hierarchical_sheet for it")
        elif node is not None:
            raise _not_deletable(uuid, f"a {node.head}, which this tool does not delete")
        elif any(n.head == "uuid" and n.get(0) == uuid for n in edit.root.walk()):
            raise _not_deletable(uuid, "part of another item, not an item of the sheet")
        else:
            plan.missing.append(uuid)
    if plan.missing and atomic:
        raise OkmError(
            ErrorKind.NOT_FOUND,
            f"The sheet has no item {plan.missing[0]}.",
            what="item",
            name=plan.missing[0],
            not_found=plan.missing,
        )
    return nodes


def _not_deletable(uuid: str, what: str) -> OkmError:
    return OkmError(
        ErrorKind.INVALID_ARGUMENT,
        f"{uuid} is {what}.",
        field="uuids",
        reason="not_deletable",
        name=uuid,
    )
