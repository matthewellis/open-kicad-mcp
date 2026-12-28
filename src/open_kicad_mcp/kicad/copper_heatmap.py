# SPDX-License-Identifier: Apache-2.0
"""A PNG of one layer's sheet current density, from ``copper_current.density``."""

from __future__ import annotations

import io
import itertools
import math
from collections.abc import Sequence
from typing import Any

from PIL import Image, ImageDraw

from .copper_current import Grid, Point, Polygon

#: Colour stops on a square-root scale, dark blue to red.
_STOPS = (
    (0.0, (28, 34, 70)),
    (0.15, (40, 80, 160)),
    (0.4, (40, 170, 150)),
    (0.65, (240, 210, 60)),
    (0.85, (240, 120, 40)),
    (1.0, (215, 30, 40)),
)
_BACKGROUND = (222, 222, 218)
_LONGEST_PX = 2400
_MOST_PX_PER_MM = 80
_CAPTION_PX = 36


def _colour(t: float) -> tuple[int, int, int]:
    for (a, ca), (b, cb) in itertools.pairwise(_STOPS):
        if t <= b:
            u = (t - a) / (b - a)
            return (
                int(ca[0] + u * (cb[0] - ca[0])),
                int(ca[1] + u * (cb[1] - ca[1])),
                int(ca[2] + u * (cb[2] - ca[2])),
            )
    return _STOPS[-1][1]


def _palette() -> list[int]:
    flat: list[int] = list(_BACKGROUND)
    for k in range(1, 256):
        flat.extend(_colour((k - 1) / 254))
    return flat


def _indices(values: Any, vmax: float, i0: int, j0: int, i1: int, j1: int) -> bytes:
    """Palette index per cell: 0 for no copper, else 1..255 on a square-root scale."""
    try:
        import numpy as np
    except ImportError:  # pragma: no cover - depends on the install
        np = None
    if np is not None and isinstance(values, np.ndarray):
        part = values[j0:j1, i0:i1]
        has = ~np.isnan(part)
        t = np.sqrt(np.clip(np.where(has, part, 0.0) / vmax, 0.0, 1.0))
        index = np.where(has, 1 + np.round(t * 254), 0).astype(np.uint8)
        return index.tobytes()
    out = bytearray()
    for row in values[j0:j1]:
        for v in row[i0:i1]:
            out.append(0 if v is None else 1 + round(math.sqrt(min(max(v / vmax, 0.0), 1.0)) * 254))
    return bytes(out)


def render(
    values: Any,
    grid: Grid,
    *,
    region: tuple[float, float, float, float] | None,
    vmax: float,
    pads: Sequence[Polygon],
    vias: Sequence[Point],
    caption: str,
) -> tuple[bytes, tuple[float, float, float, float]]:
    """The PNG and the board region it shows, ``(x1, y1, x2, y2)`` in mm."""
    if region is None:
        i0, j0, i1, j1 = 0, 0, grid.nx, grid.ny
    else:
        x1, y1, x2, y2 = region
        i0 = max(0, math.floor((min(x1, x2) - grid.x0) / grid.h))
        j0 = max(0, math.floor((min(y1, y2) - grid.y0) / grid.h))
        i1 = min(grid.nx, math.ceil((max(x1, x2) - grid.x0) / grid.h))
        j1 = min(grid.ny, math.ceil((max(y1, y2) - grid.y0) / grid.h))
    i1, j1 = max(i1, i0 + 1), max(j1, j0 + 1)
    w, h = i1 - i0, j1 - j0
    cell_px = max(1, min(round(_MOST_PX_PER_MM * grid.h), _LONGEST_PX // max(w, h)))
    image = Image.frombytes("P", (w, h), _indices(values, max(vmax, 1e-9), i0, j0, i1, j1))
    image.putpalette(_palette())
    image = image.resize((w * cell_px, h * cell_px), Image.Resampling.NEAREST).convert("RGB")
    probe = ImageDraw.Draw(image)
    width = max(image.width, int(probe.textlength(caption)) + 16)
    canvas = Image.new("RGB", (width, image.height + _CAPTION_PX), _BACKGROUND)
    canvas.paste(image, (0, 0))
    draw = ImageDraw.Draw(canvas)
    left, top = grid.x0 + i0 * grid.h, grid.y0 + j0 * grid.h
    scale = cell_px / grid.h

    def px(p: Point) -> tuple[float, float]:
        return (p[0] - left) * scale, (p[1] - top) * scale

    # A pad is one node, so it has no density of its own: it is drawn as a plain grey shape.
    for poly in pads:
        if len(poly) >= 3:
            draw.polygon([px(p) for p in poly], fill=(150, 150, 156))
    for via in vias:
        x, y = px(via)
        r = max(2.0, 0.3 * scale)
        if 0 <= x <= image.width and 0 <= y <= image.height:  # vias outside the view are skipped
            draw.ellipse([x - r, y - r, x + r, y + r], outline=(255, 255, 255), width=1)
    draw.text((8, image.height + 10), caption, fill=(20, 20, 20))
    stream = io.BytesIO()
    canvas.save(stream, format="PNG")
    shown = (left, top, left + w * grid.h, top + h * grid.h)
    return stream.getvalue(), tuple(round(v, 4) for v in shown)  # type: ignore[return-value]
