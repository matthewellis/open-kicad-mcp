# SPDX-License-Identifier: Apache-2.0
"""Bitmap images on a sheet (A-INV-SCH-02)."""

from __future__ import annotations

from typing import Annotated

from pydantic import Field

from open_kicad_mcp.errors import ErrorKind, OkmError
from open_kicad_mcp.kicad.schematic.edit import SheetEdit, edit_schematic
from open_kicad_mcp.kicad.schematic.images import (
    DEFAULT_DPI,
    Picture,
    check_length,
    data_node,
    image_node,
    load_picture,
    scale_of,
    stored_picture,
)
from open_kicad_mcp.kicad.schematic.items import find_item
from open_kicad_mcp.kicad.schematic.symbols import mm, node_point
from open_kicad_mcp.kicad.sexpr import Node, build
from open_kicad_mcp.server import ToolContext
from open_kicad_mcp.settings import resolve_path
from open_kicad_mcp.toolsets import Record

from ..arguments import Millimetres
from ..common import SheetEditInput, SheetOutput
from .styles import check_target, invalid, require


class SetImageInput(SheetEditInput):
    uuid: Annotated[
        str | None, Field(description="The image to change. Omit it to place a new one.")
    ] = None
    image: Annotated[
        str | None, Field(description="Path of a PNG, JPEG, BMP, GIF or TIFF file.")
    ] = None
    x: Annotated[Millimetres | None, Field(description="Centre of the image, in mm.")] = None
    y: Millimetres | None = None
    scale: Annotated[float, Field(gt=0, le=1000, allow_inf_nan=False)] = 1.0
    width: Annotated[
        float | None,
        Field(gt=0, le=100_000, description="Width in mm, instead of scale."),
    ] = None
    greyscale: Annotated[bool, Field(description="Store the image without colour.")] = False
    delete: bool = False


class Millimetre(Record):
    width: float
    height: float


class Pixels(Record):
    width: int
    height: int


class SetImageOutput(SheetOutput):
    uuid: str
    x: float
    y: float
    scale: float
    size_mm: Millimetre
    pixels: Pixels
    bytes_embedded: int
    deleted: bool


async def set_schematic_image(args: SetImageInput, ctx: ToolContext) -> SetImageOutput:
    check_target(args, args.uuid, args.delete)
    if args.width is not None and "scale" in args.model_fields_set:
        raise invalid("width", "Give scale or width, not both.", "conflicting_arguments")
    if args.uuid is None:
        require(args, "image", "image", "x", "y")

    def plan(edit: SheetEdit) -> tuple[str, Node]:
        picture = _load(ctx, args) if args.image is not None else None
        if args.uuid is None:
            assert picture is not None
            assert args.x is not None
            assert args.y is not None
            node = edit.add(image_node(picture, args.x, args.y, _scale(args, picture)))
            return node.value_of("uuid") or "", node
        node = find_item(edit.root, args.uuid, "image")
        if node.head != "image":
            raise invalid("uuid", f"That item is a {node.head}, not an image.", "kind_mismatch")
        if args.delete:
            edit.remove(node)
        else:
            _change(node, args, picture)
        return args.uuid, node

    result = await edit_schematic(
        ctx, args.schematic, plan, expected_revision=args.expected_revision
    )
    uuid, node = result.value
    if not args.delete:
        node = find_item(result.root, uuid)
    picture = stored_picture(node) or Picture(b"", 0, 0, DEFAULT_DPI)
    x, y = node_point(node.find("at"))
    width, height = picture.size(scale_of(node))
    return SetImageOutput(
        **result.fields(),
        uuid=uuid,
        x=mm(x),
        y=mm(y),
        scale=scale_of(node),
        size_mm=Millimetre(width=width, height=height),
        pixels=Pixels(width=picture.width, height=picture.height),
        bytes_embedded=len(picture.png),
        deleted=args.delete,
    )


def _load(ctx: ToolContext, args: SetImageInput) -> Picture:
    path = resolve_path(args.image or "", ctx.settings)
    if not path.is_file():
        raise OkmError(
            ErrorKind.NOT_FOUND,
            f"There is no image {path.name}.",
            what="image",
            name=path.name,
            path=str(path),
        )
    check_length(path.stat().st_size)
    picture = load_picture(path.read_bytes(), grey=args.greyscale)
    if picture.assumed:
        ctx.warn("dpi_assumed", f"The image does not give its resolution; used {DEFAULT_DPI} DPI.")
    return picture


def _change(node: Node, args: SetImageInput, picture: Picture | None) -> None:
    if picture is None and args.greyscale and (old := stored_picture(node)) is not None:
        picture = load_picture(old.png, grey=True)
    if picture is not None:
        new = data_node(picture.png)
        old_data = node.find("data")
        node.append(new) if old_data is None else node.replace(old_data, new)
    x, y = (mm(v) for v in node_point(node.find("at")))
    if args.x is not None or args.y is not None:
        node.set_child("at", x if args.x is None else args.x, y if args.y is None else args.y)
    if args.width is None and "scale" not in args.model_fields_set:
        return
    shown = picture or stored_picture(node)
    if shown is None:
        raise invalid("width", "The stored image is damaged; give it a new one.", "damaged_item")
    scale = _scale(args, shown)
    if (holder := node.find("scale")) is not None:
        holder.set(0, scale)
    elif (at := node.find("at")) is not None:
        node.insert_after(at, build("scale", scale))


def _scale(args: SetImageInput, picture: Picture) -> float:
    if args.width is None:
        return args.scale
    return round(args.width / (picture.width * 25.4 / picture.dpi), 6)
