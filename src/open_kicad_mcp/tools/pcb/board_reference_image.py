# SPDX-License-Identifier: Apache-2.0
"""``set_board_reference_image``: place, change or delete a reference image on a board."""

from __future__ import annotations

from typing import Annotated, Any, Literal

from pydantic import Field

from open_kicad_mcp.errors import ErrorKind, OkmError
from open_kicad_mcp.kicad.board import BoardEdit, Facts, edit_board, facts_of
from open_kicad_mcp.kicad.board.annotations import require_live_10
from open_kicad_mcp.kicad.board.images import (
    data_of,
    describe,
    encode,
    kicad_scale,
    load_picture,
    picture_facts,
    png_of,
)
from open_kicad_mcp.kicad.board.schemas import BoardEditInput, BoardEditOutput, Millimetres
from open_kicad_mcp.kicad.sexpr import Node
from open_kicad_mcp.server import ToolContext
from open_kicad_mcp.settings import resolve_path
from open_kicad_mcp.toolsets import Record


class SetBoardReferenceImageInput(BoardEditInput):
    uuid: Annotated[str | None, Field(description="The image to change; absent: create one.")] = (
        None
    )
    image: Annotated[
        str | None,
        Field(description="PNG, JPEG or BMP file, embedded as PNG. Needed to create."),
    ] = None
    x: Annotated[Millimetres | None, Field(description="Where the reference point goes.")] = None
    y: Millimetres | None = None
    layer: Annotated[str | None, Field(description="Default Dwgs.User when creating.")] = None
    scale: Annotated[
        float | None,
        Field(
            gt=0,
            le=1000,
            allow_inf_nan=False,
            description="Relative to the picture's own resolution, 96 dpi when it has none.",
        ),
    ] = None
    opacity: Annotated[
        float | None,
        Field(
            ge=0,
            le=1,
            allow_inf_nan=False,
            description="Put in the picture's alpha channel, so it needs image. Default 1.",
        ),
    ] = None
    reference_point: Annotated[
        Literal["center", "top_left"], Field(description="What x and y position.")
    ] = "center"
    locked: bool | None = None
    delete: bool = False


class Size(Record):
    width: float
    height: float


class Position(Record):
    x: float
    y: float


class SetBoardReferenceImageOutput(BoardEditOutput):
    uuid: str
    deleted: bool
    size: Annotated[Size, Field(description="On the board, scale included, mm.")]
    position: Annotated[Position, Field(description="The picture's centre, mm.")]
    layer: str
    scale: float
    opacity: Annotated[float, Field(description="The strongest alpha of the embedded picture.")]
    locked: bool


def _bad(field: str, reason: str, message: str) -> OkmError:
    return OkmError(ErrorKind.INVALID_ARGUMENT, message, field=field, reason=reason)


def _check(args: SetBoardReferenceImageInput) -> None:
    if args.delete:
        if args.uuid is None:
            raise _bad("uuid", "missing_uuid", "Give the uuid of the image to delete.")
        given = [
            name
            for name in ("image", "x", "y", "layer", "scale", "opacity", "locked")
            if getattr(args, name) is not None
        ]
        if given:
            raise _bad(given[0], "conflicting_fields", "A delete takes only the uuid.")
        return
    if args.uuid is None:
        for name in ("image", "x", "y"):
            if getattr(args, name) is None:
                raise _bad(name, f"missing_{name}", f"Creating an image needs {name}.")
    if (args.x is None) != (args.y is None):
        raise _bad("y" if args.y is None else "x", "missing_coordinate", "Give both x and y.")
    if args.opacity is not None and args.image is None:
        raise _bad(
            "opacity",
            "opacity_needs_image",
            "KiCad keeps no opacity of its own for an image, so OKM puts it in the picture's "
            "alpha channel. Give the image again with the opacity you want.",
        )


def describe_scale(facts: Facts) -> float:
    """The scale a caller meant for an image, from its stored facts."""
    return facts["scale"] / picture_facts(png_of(facts))["ratio"]


def _find(edit: BoardEdit, uuid: str) -> Node:
    node = edit.board.item(uuid)
    if node is None or node.head != "image":
        raise OkmError(
            ErrorKind.NOT_FOUND,
            f"The board has no reference image with the UUID {uuid}.",
            what="reference_image",
            name=uuid,
        )
    return node


async def set_board_reference_image(
    args: SetBoardReferenceImageInput, ctx: ToolContext
) -> SetBoardReferenceImageOutput:
    _check(args)
    png = None
    if args.image is not None:
        picture, dpi = load_picture(resolve_path(args.image, ctx.settings))
        png = encode(picture, dpi, 1.0 if args.opacity is None else args.opacity)

    def plan(edit: BoardEdit) -> tuple[Node, dict[str, Any] | None]:
        # KiCad 9's API answers "could not unpack PCB_REFERENCE_IMAGE" for any of them.
        require_live_10(edit, "ipc_reference_image", "or change reference images")
        if args.delete:
            assert args.uuid is not None
            node = _find(edit, args.uuid)
            gone = describe(node)
            edit.delete([node])
            return node, gone
        before: Facts = {} if args.uuid is None else facts_of(_find(edit, args.uuid))
        wanted: Facts = {}
        if png is not None:
            wanted["data"] = data_of(png)
        if args.layer is not None or not before:
            wanted["layer"] = edit.board.layers.resolve(args.layer or "Dwgs.User")
        # KiCad stores the scale relative to the resolution it reads from the PNG.
        picture = picture_facts(png if png is not None else png_of(before))
        if args.scale is not None or png is not None or not before:
            meant = args.scale
            if meant is None:
                meant = describe_scale(before) if before else 1.0
            wanted["scale"] = kicad_scale(meant * picture["ratio"])
        if args.locked is not None:
            wanted["locked"] = args.locked
        if args.x is not None and args.y is not None:
            x, y = args.x, args.y
            if args.reference_point == "top_left":
                scale = wanted.get("scale", before.get("scale", 1.0))
                x, y = x + picture["width"] * scale / 2, y + picture["height"] * scale / 2
            wanted["position"] = (x, y)
        if not before:
            return edit.create("image", wanted), None
        if not wanted:
            raise _bad("uuid", "no_value", "Give at least one property to change.")
        assert args.uuid is not None
        node = _find(edit, args.uuid)
        edit.update(node, wanted)
        return node, None

    result = await edit_board(
        ctx,
        args.board,
        plan,
        operation="set_board_reference_image",
        expected_revision=args.expected_revision,
    )
    node, gone = result.value
    report = gone if gone is not None else describe(result.item(node))
    return SetBoardReferenceImageOutput(deleted=gone is not None, **report, **result.fields())
