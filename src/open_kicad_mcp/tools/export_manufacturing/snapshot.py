# SPDX-License-Identifier: Apache-2.0
"""The open board in KiCad, captured once, with pad-centroid positions (A-EXP-11)."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass

from kipy.board import Board
from kipy.proto.common.commands import editor_commands_pb2
from kipy.proto.common.types import base_types_pb2

from open_kicad_mcp.errors import ErrorKind, OkmError
from open_kicad_mcp.kicad.board.access import LiveBoard
from open_kicad_mcp.kicad.board.footprint_model import reference_of, rotation_of, words_of
from open_kicad_mcp.kicad.board.items import item_id, point_of
from open_kicad_mcp.kicad.board.model import BoardDoc
from open_kicad_mcp.kicad.netlist import natural_key
from open_kicad_mcp.kicad.sexpr import Node

from .cpl import Placement

NM = 1_000_000  # nanometres in a millimetre


@dataclass(frozen=True)
class Part:
    footprint: Node
    designator: str
    lib_id: str
    bottom: bool
    rotation: float
    anchor: tuple[float, float]
    flags: frozenset[str]

    @property
    def placed(self) -> bool:
        return "exclude_from_pos_files" not in self.flags and "dnp" not in self.flags


def parts_of(board: BoardDoc) -> list[Part]:
    found: list[Part] = []
    for footprint in board.footprints():
        layer = footprint.value_of("layer") or "F.Cu"
        found.append(
            Part(
                footprint=footprint,
                designator=reference_of(footprint),
                lib_id=footprint.get(0) or "",
                bottom=layer == "B.Cu",
                rotation=rotation_of(footprint),
                anchor=point_of(footprint, "at"),
                flags=frozenset(words_of(footprint.find("attr"))),
            )
        )
    return found


def to_place(board: BoardDoc, variant_dnp: set[str]) -> list[Part]:
    """The parts the CPL lists. Placeholder references are fine on skipped artwork."""
    parts = [p for p in parts_of(board) if p.placed and p.designator not in variant_dnp]
    names = [p.designator for p in parts]
    twice = sorted({n for n in names if names.count(n) > 1}, key=natural_key)
    if twice:
        raise OkmError(
            ErrorKind.PLAN_BLOCKED,
            "Parts to place share a designator: " + ", ".join(twice),
            reasons=[f"duplicate_designator:{n}" for n in twice],
            designators=twice,
        )
    return parts


Boxes = dict[str, tuple[int, int, int, int]]


def _ask_boxes(ids: Sequence[str]) -> Callable[[Board], Boxes]:
    def ask(board: Board) -> Boxes:
        command = editor_commands_pb2.GetBoundingBox()
        command.header.document.CopyFrom(board._doc)  # pyright: ignore[reportPrivateUsage]
        command.mode = editor_commands_pb2.BoundingBoxMode.BBM_ITEM_ONLY
        command.items.extend(base_types_pb2.KIID(value=i) for i in ids)
        reply = board._kicad.send(command, editor_commands_pb2.GetBoundingBoxResponse)  # pyright: ignore[reportPrivateUsage]
        boxes: Boxes = {}
        for item, box in zip(reply.items, reply.boxes, strict=False):
            x, y = box.position.x_nm, box.position.y_nm
            boxes[item.value] = (x, y, x + box.size.x_nm, y + box.size.y_nm)
        return boxes

    return ask


@dataclass
class Capture:
    text: str
    board: BoardDoc
    placements: list[Placement]


async def capture(live: LiveBoard, variant_dnp: set[str]) -> Capture:
    """Snapshot A, the pad boxes of every placed part, then a check that nothing moved."""
    first = await live.query(lambda b: b.get_as_string(), capability="ipc_board_snapshot")
    board = live.parse(first)
    parts = to_place(board, variant_dnp)
    pads = {
        p.designator: [i for pad in p.footprint.find_all("pad") if (i := item_id(pad))]
        for p in parts
    }
    wanted = [i for ids in pads.values() for i in ids]
    boxes: Boxes = {}
    if wanted:
        boxes = await live.query(_ask_boxes(wanted), capability="ipc_bounding_box")
    second = await live.query(lambda b: b.get_as_string(), capability="ipc_board_snapshot")
    if second != first:
        raise OkmError(
            ErrorKind.STALE_TARGET,
            "The board changed in KiCad while it was being captured. Try again.",
            reason="board_changed_during_capture",
        )
    placements: list[Placement] = []
    for part in parts:
        found = [boxes[i] for i in pads[part.designator] if i in boxes]
        if pads[part.designator] and len(found) != len(pads[part.designator]):
            raise OkmError(
                ErrorKind.UNSUPPORTED_CAPABILITY,
                f"KiCad gave no bounding box for some pads of {part.designator}.",
                capability="ipc_bounding_box",
            )
        if found:
            # Integer nanometres until the end, so no rounding builds up.
            left = min(b[0] for b in found)
            top = min(b[1] for b in found)
            right = max(b[2] for b in found)
            bottom = max(b[3] for b in found)
            centroid = ((left + right) / 2 / NM, (top + bottom) / 2 / NM)
            method = "pad_bbox_union"
        else:
            centroid, method = part.anchor, "anchor_no_pads"
        placements.append(
            Placement(
                designator=part.designator,
                footprint=part.lib_id,
                bottom=part.bottom,
                rotation=part.rotation,
                anchor=part.anchor,
                centroid=centroid,
                method=method,
            )
        )
    return Capture(first, board, placements)
