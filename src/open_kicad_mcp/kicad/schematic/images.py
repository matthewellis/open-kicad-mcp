# SPDX-License-Identifier: Apache-2.0
"""Pictures that a sheet holds (A-INV-SCH-02). KiCad keeps them as PNG data in the file."""

from __future__ import annotations

import base64
import binascii
import io
import warnings
from dataclasses import dataclass

from PIL import Image, UnidentifiedImageError

from ...errors import ErrorKind, OkmError
from ..sexpr import Node, build

MAX_BYTES = 20 * 1024 * 1024
#: Of the file to read, which may be stored without compression.
_MAX_SOURCE = 256 * 1024 * 1024
DEFAULT_DPI = 300
_FORMATS = ("PNG", "JPEG", "BMP", "GIF", "TIFF")
_MODES = frozenset({"1", "L", "LA", "P", "RGB", "RGBA"})
_LINE = 76


@dataclass(frozen=True)
class Picture:
    png: bytes
    width: int
    height: int
    #: What KiCad makes of the stored resolution.
    dpi: int
    #: The file did not say, so ``dpi`` is a default.
    assumed: bool = False

    def size(self, scale: float) -> tuple[float, float]:
        """Width and height on the sheet, in mm."""
        factor = 25.4 / self.dpi * scale
        return round(self.width * factor, 4), round(self.height * factor, 4)


def _kicad_dpi(per_inch: float) -> int:
    """KiCad reads whole dots per centimetre, as seen in plots by 9.0.6 and 10.0.6."""
    per_metre = int(per_inch / 0.0254 + 0.5)
    return round(per_metre // 100 * 2.54)


def load_picture(data: bytes, *, grey: bool = False) -> Picture:
    """Decode an image and encode it as KiCad stores it."""
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error", Image.DecompressionBombWarning)
            with Image.open(io.BytesIO(data), formats=_FORMATS) as image:
                image.load()
                stored = image.info.get("dpi")
                picture = image.copy()
    except (Image.DecompressionBombError, Image.DecompressionBombWarning) as exc:
        raise _too_large("The image has too many pixels.") from exc
    except (UnidentifiedImageError, OSError, SyntaxError, ValueError) as exc:
        raise OkmError(
            ErrorKind.INVALID_ARGUMENT,
            "The image cannot be read. Give a PNG, JPEG, BMP, GIF or TIFF file.",
            field="image",
            reason="image_decode_failed",
        ) from exc
    per_inch = float(stored[0]) if stored else 0.0
    assumed = _kicad_dpi(per_inch) < 1
    if assumed:
        per_inch = DEFAULT_DPI
    if grey:
        clear = "A" in picture.getbands() or "transparency" in picture.info
        picture = picture.convert("RGBA").convert("LA") if clear else picture.convert("L")
    elif picture.mode not in _MODES:
        picture = picture.convert("RGB")
    out = io.BytesIO()
    picture.save(out, "PNG", dpi=(per_inch, per_inch))
    if out.tell() > MAX_BYTES:
        raise _too_large("The image is larger than 20 MiB as PNG data.")
    return Picture(out.getvalue(), *picture.size, _kicad_dpi(per_inch), assumed)


def _too_large(message: str) -> OkmError:
    return OkmError(ErrorKind.INVALID_ARGUMENT, message, field="image", reason="image_too_large")


def check_length(size: int) -> None:
    if size > _MAX_SOURCE:
        raise _too_large("The image file is larger than 256 MiB.")


def data_node(png: bytes) -> Node:
    text = base64.b64encode(png).decode()
    return build("data", *(text[i : i + _LINE] for i in range(0, len(text), _LINE)))


def image_node(picture: Picture, x: float, y: float, scale: float) -> Node:
    return build("image", build("at", x, y), build("scale", scale), data_node(picture.png))


def stored_picture(node: Node) -> Picture | None:
    """The picture of an ``image`` item, without decoding its pixels; None if it is damaged."""
    data = node.find("data")
    text = "".join(a.value for a in data.atoms()) if data is not None else ""
    try:
        png = base64.b64decode(text)
        with Image.open(io.BytesIO(png)) as image:
            dpi = _kicad_dpi(float(image.info.get("dpi", (0, 0))[0]))
            return Picture(png, *image.size, dpi or DEFAULT_DPI)
    except (binascii.Error, OSError, SyntaxError, ValueError, Image.DecompressionBombError):
        return None


def scale_of(node: Node) -> float:
    holder = node.find("scale")
    return (holder.get_float(0) if holder is not None else None) or 1.0


def image_size(node: Node) -> tuple[float, float]:
    picture = stored_picture(node)
    return picture.size(scale_of(node)) if picture is not None else (0.0, 0.0)
