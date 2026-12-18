# SPDX-License-Identifier: Apache-2.0
"""inject_drc_marker: a custom DRC marker in the open PCB editor (verification.md, KiCad 10 IPC)."""

from __future__ import annotations

from typing import Annotated, Any, Literal

from kipy.board import Board
from kipy.proto.board import board_commands_pb2
from kipy.proto.common.commands import editor_commands_pb2
from kipy.proto.common.types import enums_pb2
from pydantic import Field, model_validator

from open_kicad_mcp.errors import ErrorKind, OkmError
from open_kicad_mcp.kicad.board import BoardDoc, item_id, open_live_board
from open_kicad_mcp.kicad.board.contact import pads_of, reference_of
from open_kicad_mcp.kicad.board.geometry import Point
from open_kicad_mcp.kicad.board.items import point_of
from open_kicad_mcp.server import ToolContext
from open_kicad_mcp.toolsets import Record, ToolInput, ToolOutput

CAPABILITY = "ipc_inject_drc_error"
_NM = 1_000_000


class XY(Record):
    x: float
    y: float


class MarkerItem(ToolInput):
    uuid: str | None = None
    reference: str | None = None
    pad: str | None = None

    @model_validator(mode="after")
    def _one_way(self) -> MarkerItem:
        if (self.uuid is None) == (self.reference is None) or (self.uuid and self.pad):
            raise ValueError("give either uuid, or reference with an optional pad")
        return self


class InjectDrcMarkerInput(ToolInput):
    board: str = Field(description="A board that KiCad has open.")
    message: Annotated[str, Field(min_length=1, max_length=500)]
    severity: Literal["error", "warning"] = "warning"
    position: XY | None = Field(None, description="mm. Default: the first item's position.")
    items: list[MarkerItem] = Field(
        default_factory=list[MarkerItem],
        max_length=2,
        description="Up to 2 items that KiCad attaches the marker to.",
    )


class Marker(Record):
    uuid: str | None
    position: XY
    severity: Literal["error", "warning"]


class InjectDrcMarkerOutput(ToolOutput):
    marker: Marker
    items: list[str]
    persisted: bool
    listed: bool | None = Field(
        description="Whether KiCad lists one more marker on the board afterwards; null when "
        "it does not say."
    )
    revision: str
    changed: Literal[True]


def _not_found(what: str, **fields: Any) -> OkmError:
    return OkmError(ErrorKind.NOT_FOUND, f"There is no {what} on the board.", **fields)


def _position(node: Any) -> Point | None:
    for head in ("at", "start"):
        if node.find(head) is not None:
            return point_of(node, head)
    polygon = node.find("polygon")
    pts = polygon.find("pts") if polygon is not None else None
    first = next(pts.find_all("xy"), None) if pts is not None else None
    if first is not None:
        return float(first.get(0) or 0), float(first.get(1) or 0)
    return None


def resolve(board: BoardDoc, item: MarkerItem) -> tuple[str, Point | None]:
    """The UUID of an item, and where it is."""
    copper = board.layers.copper
    if item.uuid is not None:
        for footprint in board.footprints():
            if item_id(footprint) == item.uuid:
                return item.uuid, point_of(footprint, "at")
            for pad in pads_of(footprint, copper):
                if item_id(pad.node) == item.uuid:
                    return item.uuid, pad.position
        node = board.item(item.uuid)
        if node is None:
            raise _not_found(f"item {item.uuid}", field="items", uuid=item.uuid)
        return item.uuid, _position(node)
    found = [f for f in board.footprints() if reference_of(f) == item.reference]
    if not found:
        raise _not_found(f"footprint {item.reference}", field="items", reference=item.reference)
    footprint = found[0]
    if item.pad is None:
        return item_id(footprint) or "", point_of(footprint, "at")
    pads = [p for p in pads_of(footprint, copper) if p.number == item.pad]
    if not pads or not item_id(pads[0].node):
        raise _not_found(
            f"pad {item.reference}.{item.pad}", field="items", reference=item.reference
        )
    return item_id(pads[0].node) or "", pads[0].position


async def inject_drc_marker(args: InjectDrcMarkerInput, ctx: ToolContext) -> InjectDrcMarkerOutput:
    live = await open_live_board(ctx, args.board)
    version = await live.version()
    if version is not None and version[0] < 10:
        raise OkmError(
            ErrorKind.UNSUPPORTED_CAPABILITY,
            f"KiCad {'.'.join(map(str, version))} cannot take DRC markers over its API.",
            capability=CAPABILITY,
            required_version="10",
        )
    board = await live.snapshot()
    resolved = [resolve(board, item) for item in args.items]
    if args.position is not None:
        at: Point = (args.position.x, args.position.y)
    elif resolved and resolved[0][1] is not None:
        at = resolved[0][1]  # pyright: ignore[reportAssignmentType]
    else:
        raise OkmError(
            ErrorKind.INVALID_ARGUMENT,
            "Give a position, or an item whose position the marker can take.",
            field="position",
            reason="no_position",
        )
    severity = (
        board_commands_pb2.DrcSeverity.DRS_ERROR
        if args.severity == "error"
        else board_commands_pb2.DrcSeverity.DRS_WARNING
    )
    made: list[str] = []

    def send(b: Board) -> None:
        request = board_commands_pb2.InjectDrcError()
        request.board.CopyFrom(b.document)
        request.severity = severity
        request.message = args.message
        request.position.x_nm = round(at[0] * _NM)
        request.position.y_nm = round(at[1] * _NM)
        for uuid, _ in resolved:
            request.items.add().value = uuid
        reply = b.client.send(request, board_commands_pb2.InjectDrcErrorResponse)
        made.append(reply.marker.value)

    before = await _markers(live)
    await live.command(send, operation="inject_drc_marker", capability=CAPABILITY)
    uuid = made[0] if made and made[0] else None
    now = await _markers(live)
    listed = None if before is None or now is None else now > before
    after = await live.snapshot()
    persisted = uuid is not None and after.item(uuid) is not None
    return InjectDrcMarkerOutput(
        marker=Marker(uuid=uuid, position=XY(x=at[0], y=at[1]), severity=args.severity),
        items=[u for u, _ in resolved],
        persisted=persisted,
        listed=listed,
        revision=after.revision,
        changed=True,
    )


async def _markers(live: Any) -> int | None:
    """How many markers KiCad lists on the board; None when it does not say."""

    def ask(b: Board) -> int:
        request = editor_commands_pb2.GetItems()
        request.header.document.CopyFrom(b.document)
        request.types.append(enums_pb2.KiCadObjectType.KOT_PCB_MARKER)
        return len(b.client.send(request, editor_commands_pb2.GetItemsResponse).items)

    try:
        return await live.query(ask, capability=CAPABILITY)
    except OkmError:
        return None
