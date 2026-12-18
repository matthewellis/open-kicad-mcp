# SPDX-License-Identifier: Apache-2.0
"""Reference images on a board: a bitmap for tracing or alignment that is never plotted.

A board stores one as ``(image (at x y) (layer ...) (scale s) (locked yes) (data ...) (uuid))``,
where ``at`` is the picture's centre and ``data`` is a PNG in base64 lines. KiCad sizes the
picture from the PNG's own resolution, times ``scale``.
"""

from __future__ import annotations

import base64
import binascii
import io
import textwrap
import warnings
from pathlib import Path
from typing import Any

from kipy.proto.board import board_types_pb2
from kipy.proto.common.types import base_types_pb2, enums_pb2
from PIL import Image, ImageOps, PngImagePlugin

from ...errors import ErrorKind, OkmError
from ..sexpr import Node, build
from .geometry import Point, snap, snap_point, to_nm
from .items import GEOMETRY, Facts, ItemKind, item_id, point_of, register_kind
from .layers import layer_to_ipc

#: The largest picture accepted, decoded at four bytes a pixel.
MAX_DECODED_BYTES = 16 * 1024 * 1024
MAX_FILE_BYTES = 64 * 1024 * 1024
#: The resolution assumed for a picture that does not record one.
DEFAULT_DPI = 96.0
FORMATS = ["PNG", "JPEG", "BMP"]
_ORDER = ("at", "layer", "scale", "locked", "data")


def _refuse(message: str, reason: str) -> OkmError:
    return OkmError(ErrorKind.INVALID_ARGUMENT, message, reason=reason, field="image")


def _decode(data: bytes, name: str, formats: list[str]) -> Image.Image:
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")  # the limit below is stricter than Pillow's
            image = Image.open(io.BytesIO(data), formats=formats)
            if image.width * image.height * 4 > MAX_DECODED_BYTES:
                raise _refuse(
                    f"The image has {image.width} x {image.height} pixels, more than 16 MiB "
                    "decoded. Scale it down first.",
                    "image_too_large",
                )
            image.load()
            return image
    except OkmError:
        raise
    except Exception as exc:  # Pillow raises many types for damaged or foreign files
        raise _refuse(
            f"{name} cannot be read as a PNG, JPEG or BMP image: {exc}", "image_decode_failed"
        ) from exc


def _dpi(image: Image.Image) -> float:
    found: Any = image.info.get("dpi")
    try:
        value = float(found[0])
    except (TypeError, ValueError, IndexError):
        return DEFAULT_DPI
    if not 10 <= value <= 100_000:
        return DEFAULT_DPI
    # Files keep pixels per metre, so 96 dpi comes back as 96.012.
    return float(round(value)) if abs(value - round(value)) < 0.02 else round(value, 3)


#: The PNG text key that keeps the resolution the picture was meant to have.
INTENDED_KEY = "OKM-dpi"
#: KiCad's resolution for a picture that does not record one.
KICAD_DEFAULT_DPI = 300


def kicad_dpi(image: Image.Image) -> int:
    """The resolution KiCad draws a picture at.

    A PNG records whole pixels per metre. KiCad reads them as whole pixels per centimetre, cut
    down, and rounds that to whole dots per inch: 96 dpi becomes 94. Measured on KiCad 10.0.6.
    """
    found: Any = image.info.get("dpi")
    try:
        per_metre = round(float(found[0]) / 0.0254)
    except (TypeError, ValueError, IndexError):
        return KICAD_DEFAULT_DPI
    per_cm = per_metre // 100
    return round(per_cm * 2.54) if per_cm > 0 else KICAD_DEFAULT_DPI


def load_picture(path: Path) -> tuple[Image.Image, float]:
    """A PNG, JPEG or BMP file, upright as its EXIF data says, and its resolution in dpi."""
    try:
        with path.open("rb") as stream:
            data = stream.read(MAX_FILE_BYTES + 1)
    except FileNotFoundError as exc:
        raise OkmError(
            ErrorKind.NOT_FOUND, f"No such image: {path}", what="image", path=str(path)
        ) from exc
    except OSError as exc:
        raise _refuse(f"Cannot read {path}: {exc.strerror}.", "image_decode_failed") from exc
    if len(data) > MAX_FILE_BYTES:
        raise _refuse("The image file is larger than 64 MiB.", "image_too_large")
    image = _decode(data, path.name, FORMATS)
    dpi = _dpi(image)
    return ImageOps.exif_transpose(image), dpi


def encode(image: Image.Image, dpi: float, opacity: float = 1.0) -> bytes:
    """The PNG to embed. Opacity below 1 is put in the alpha channel, as KiCad stores no other."""
    if opacity < 1:
        image = image.convert("RGBA")
        alpha = image.getchannel("A").point([round(a * opacity) for a in range(256)])
        image.putalpha(alpha)
    elif image.mode not in ("1", "L", "LA", "P", "RGB", "RGBA", "I;16"):
        image = image.convert("RGBA")
    text = PngImagePlugin.PngInfo()
    text.add_text(INTENDED_KEY, f"{dpi:g}")
    stream = io.BytesIO()
    image.save(stream, "PNG", dpi=(dpi, dpi), optimize=True, pnginfo=text)
    return stream.getvalue()


def png_of(facts: Facts) -> bytes:
    return base64.b64decode(facts.get("data", ""))


def kicad_scale(value: float) -> float:
    """A scale as KiCad keeps it: six significant digits."""
    return float(f"{float(value):.6g}")


def picture_facts(png: bytes) -> dict[str, float]:
    """The picture as KiCad draws it at file scale 1: ``width`` and ``height`` in mm.

    ``ratio`` turns the scale a caller means, relative to the resolution the picture was meant
    to have, into the scale KiCad stores: file scale = scale x ratio. ``opacity`` is the
    strongest alpha.
    """
    image = _decode(png, "The embedded picture", ["PNG", "JPEG", "BMP"])
    dpi = kicad_dpi(image)
    try:
        intended = float(image.info.get(INTENDED_KEY, dpi))
    except (TypeError, ValueError):
        intended = dpi
    if not 10 <= intended <= 100_000:
        intended = dpi
    opacity = 1.0
    if "A" in image.getbands() or "transparency" in image.info:
        alpha = image.convert("RGBA").getchannel("A").getextrema()
        opacity = round(float(alpha[1]) / 255, 2)  # pyright: ignore[reportArgumentType, reportIndexIssue]
    return {
        "width": image.width / dpi * 25.4,
        "height": image.height / dpi * 25.4,
        "ratio": dpi / intended,
        "opacity": opacity,
    }


# The item kind ----------------------------------------------------------------------------------


def _read(node: Node) -> Facts:
    data = node.find("data")
    chunks = [] if data is None else [a.value for a in data.atoms()]
    locked = node.value_of("locked") == "yes" or any(a.raw == "locked" for a in node.atoms())
    return {
        "type": "image",
        "position": point_of(node, "at"),
        "layer": node.value_of("layer") or "",
        "scale": float(node.value_of("scale") or 1),
        "locked": locked,
        "data": "".join(chunks),
    }


def _put(node: Node, head: str, child: Node | None) -> None:
    old = node.find(head)
    if old is not None and child is not None:
        node.replace(old, child)
    elif old is not None:
        node.remove(old)
    elif child is not None:
        later = (node.find(h) for h in (*_ORDER[_ORDER.index(head) + 1 :], "uuid"))
        anchor = next((n for n in later if n is not None), None)
        if anchor is None:
            node.append(child)
        else:
            node.insert_before(anchor, child)


def _write(node: Node, facts: Facts) -> None:
    if "position" in facts:
        _put(node, "at", build("at", *snap_point(facts["position"])))
    if "layer" in facts:
        _put(node, "layer", build("layer", facts["layer"]))
    if "scale" in facts:
        scale = kicad_scale(facts["scale"])
        _put(node, "scale", build("scale", scale) if scale != 1 else None)
    if "locked" in facts:
        for atom in [a for a in node.atoms() if a.raw == "locked"]:
            node.remove(atom)
        _put(node, "locked", build("locked", True) if facts["locked"] else None)
    if "data" in facts:
        _put(node, "data", build("data", *textwrap.wrap(facts["data"], 76)))


def _set_xy(message: Any, point: Point) -> None:
    message.x_nm, message.y_nm = to_nm(point[0]), to_nm(point[1])


def _fill(message: board_types_pb2.ReferenceImage, facts: Facts) -> None:
    if "position" in facts:
        _set_xy(message.position, facts["position"])
    if "layer" in facts:
        message.layer = layer_to_ipc(facts["layer"])
    if "scale" in facts:
        message.image_scale.value = facts["scale"]
    if "locked" in facts:
        states = base_types_pb2.LockedState
        message.locked = states.LS_LOCKED if facts["locked"] else states.LS_UNLOCKED
    if "data" in facts:
        message.image_data = png_of(facts)


IMAGE = register_kind(
    ItemKind(
        "image",
        "image",
        read=_read,
        write=_write,
        writable=frozenset({"type", "position", "layer", "scale", "locked", "data"}),
        message=board_types_pb2.ReferenceImage,
        object_type=enums_pb2.KiCadObjectType.KOT_PCB_REFERENCE_IMAGE,
        fill=_fill,
        geometry=GEOMETRY | {"scale", "data"},
    )
)


def data_of(png: bytes) -> str:
    return base64.b64encode(png).decode()


def describe(node: Node) -> dict[str, Any]:
    """The image as tools report it: size on the board, centre, layer, scale and opacity."""
    facts = _read(node)
    try:
        picture = picture_facts(png_of(facts))
    except (OkmError, binascii.Error, ValueError):
        picture = {"width": 0.0, "height": 0.0, "ratio": 1.0, "opacity": 1.0}
    scale = facts["scale"]
    x, y = facts["position"]
    return {
        "uuid": item_id(node) or "",
        "size": {
            "width": snap(picture["width"] * scale),
            "height": snap(picture["height"] * scale),
        },
        "position": {"x": x, "y": y},
        "layer": facts["layer"],
        "scale": float(f"{scale / picture['ratio']:.5g}"),
        "opacity": picture["opacity"],
        "locked": facts["locked"],
    }
