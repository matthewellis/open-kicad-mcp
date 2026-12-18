# SPDX-License-Identifier: Apache-2.0
"""``batch_add_and_connect``: place parts and put their pins on nets in one write."""

from __future__ import annotations

from typing import Annotated, Any

from pydantic import Field

from open_kicad_mcp.kicad.schematic.connectivity import Pin
from open_kicad_mcp.kicad.schematic.edit import SheetEdit, edit_schematic
from open_kicad_mcp.kicad.schematic.instances import is_annotated
from open_kicad_mcp.server import ToolContext

from ..common import Outcome, ProjectArg, SheetEditInput, SheetOutput
from ..placing import Bounds, PlacedItem, SymbolInput, place_items
from .args import Mm, run_items
from .connect import (
    ConnectedPin,
    KindArg,
    ReuseFacing,
    StubLength,
    connect_all,
    lone_pin,
    make_request,
)


class ConnectedSymbolInput(SymbolInput):
    nets: Annotated[
        dict[str, Annotated[str, Field(min_length=1)]] | None,
        Field(description="Net of each pin to connect, by pin number or unique pin name."),
    ] = None


class AddAndConnectInput(SheetEditInput):
    items: Annotated[list[ConnectedSymbolInput], Field(min_length=1, max_length=500)]
    origin_x: Annotated[Mm, Field(description="Added to every x.")] = 0
    origin_y: Annotated[Mm, Field(description="Added to every y.")] = 0
    auto_position_fields: Annotated[
        bool, Field(description="Move Reference and Value clear of the body.")
    ] = False
    label_type: KindArg = "auto"
    stub_length: StubLength = 0
    reuse_facing_labels: ReuseFacing = False
    project: ProjectArg = None


class AddAndConnectOutput(SheetOutput):
    placed: list[PlacedItem]
    connected: Annotated[
        list[ConnectedPin], Field(description="index is the item that asked for the net.")
    ]
    placement_bbox: Bounds
    outcome: Outcome


async def batch_add_and_connect(args: AddAndConnectInput, ctx: ToolContext) -> AddAndConnectOutput:
    def plan(edit: SheetEdit) -> dict[str, Any]:
        batch = place_items(
            edit,
            args.items,
            origin=(args.origin_x, args.origin_y),
            auto_position_fields=args.auto_position_fields,
        )
        # Joins the new pins to the wires they landed on, before anything is connected.
        graph = edit.settle().graph
        placed = batch.records(edit.root)
        references = {item.index: item.reference for item in placed}

        def pins_of(index: int) -> list[Pin]:
            """The pins of an item, and of the other units that were placed with it."""
            reference = references[index]
            same = {
                uuid
                for i, uuid in batch.uuids.items()
                if i == index or (references[i] == reference and is_annotated(reference))
            }
            return [p for p in graph.pins if p.symbol.uuid in same]

        wanted = [
            (index, pin, net)
            for index, item in enumerate(args.items)
            for pin, net in (item.nets or {}).items()
        ]
        owners = [index for index, _, _ in wanted]

        def prepare(_: int, entry: tuple[int, str, str]) -> Any:
            index, name, net = entry
            pin = lone_pin(graph, references[index], name, pins=pins_of(index))
            return make_request(
                net,
                pin.at,
                pin,
                direction="auto",
                stub_length=args.stub_length,
                label_type=args.label_type,
                shape=None,
                reuse_facing=args.reuse_facing_labels,
            )

        requests, _ = run_items(wanted, prepare, indices=owners)
        made = connect_all(ctx, edit, requests, indices=owners)
        boxes = [item.body_bbox for item in placed]
        return {
            "placed": placed,
            "connected": made["connected"],
            "placement_bbox": Bounds(
                x_min=min(b.x_min for b in boxes),
                y_min=min(b.y_min for b in boxes),
                x_max=max(b.x_max for b in boxes),
                y_max=max(b.y_max for b in boxes),
            ),
            "outcome": Outcome.of(len(args.items)),
        }

    result = await edit_schematic(
        ctx,
        args.schematic,
        plan,
        expected_revision=args.expected_revision,
        project=args.project,
    )
    return AddAndConnectOutput(**result.value, **result.fields())
