# SPDX-License-Identifier: Apache-2.0
"""SVG to PNG, in process. The SVG is untrusted: it can load no file, address or system font."""

from __future__ import annotations

import re
from xml.etree import ElementTree

import resvg_py

from open_kicad_mcp.errors import ErrorKind, OkmError

#: Equal input and an equal renderer give equal pixels.
RENDERER = f"resvg_py {resvg_py.__version__} (resvg {resvg_py.__resvg_version__})"
MAX_PIXELS = 100_000_000


def svg_to_png(svg: str, width: int, height: int, background: str | None = None) -> bytes:
    """Rasterise ``svg`` to exactly ``width`` by ``height`` pixels.

    A drawing of another shape is centred, or stretched when its ``preserveAspectRatio`` is
    "none"; an SVG without a viewBox only fits inside the size. ``background`` is a CSS colour;
    without one, unpainted areas stay transparent. Text elements need a font and are not drawn;
    KiCad draws its text as strokes, which are.
    """
    if width < 1 or height < 1 or width * height > MAX_PIXELS:
        raise OkmError(
            ErrorKind.INVALID_ARGUMENT,
            f"An image of {width} x {height} pixels is not between 1 and {MAX_PIXELS} pixels.",
            reason="image_too_large" if width > 0 and height > 0 else "image_empty",
        )
    root = _checked(svg)
    if root.get("viewBox"):
        root.set("width", str(width))
        root.set("height", str(height))
    try:
        data = resvg_py.svg_to_bytes(
            svg_string=ElementTree.tostring(root, encoding="unicode"),
            width=width,
            height=height,
            background=background,
            dpi=96,  # the default of 0 makes every size in mm or in empty
            skip_system_fonts=True,
        )
    except ValueError as exc:
        raise _bad_svg(f"The SVG cannot be drawn: {exc}", "svg_invalid") from exc
    return bytes(data)


def _bad_svg(message: str, reason: str) -> OkmError:
    return OkmError(ErrorKind.INVALID_ARGUMENT, message, reason=reason)


def _checked(svg: str) -> ElementTree.Element:
    """Parse an SVG and refuse references to files.

    The renderer opens image paths, so only images embedded as raster data may pass.
    """
    if "<!ENTITY" in svg:
        raise _bad_svg("The SVG declares entities.", "svg_external_reference")
    try:
        root = ElementTree.fromstring(svg)
    except (ElementTree.ParseError, ValueError) as exc:
        raise _bad_svg(f"The SVG is not valid XML: {exc}", "svg_invalid") from exc
    for element in root.iter():
        if element.tag.rpartition("}")[2] not in ("image", "feImage"):
            continue
        for name, value in element.attrib.items():
            embedded = re.match(r"\s*data:image/(png|jpeg|gif|webp);", value)
            if name.rpartition("}")[2] == "href" and not embedded and not value.startswith("#"):
                raise _bad_svg("The SVG refers to another file.", "svg_external_reference")
    return root
