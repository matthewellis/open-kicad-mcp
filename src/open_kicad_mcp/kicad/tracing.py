# SPDX-License-Identifier: Apache-2.0
"""Pictures to polygons (A-LIB-14). Image files are untrusted: size and formats are limited."""

from __future__ import annotations

import io
import math
import warnings
from collections.abc import Iterator, Sequence
from dataclasses import dataclass, field
from pathlib import Path

from PIL import Image, ImageChops, ImageOps

from ..errors import ErrorKind, OkmError
from .board.geometry import Point

MAX_PIXELS = 16_000_000
MAX_FILE_BYTES = 64 * 1024 * 1024
MAX_RUNS = 100_000
MAX_HEIGHT_MM = 2000
_MIN_PITCH_MM = 2e-6
_TOLERANCE = 0.25  # pixels
_LONG = 1024  # points; longer outlines are halved before they are simplified


def _refuse(
    message: str, reason: str, *, hint: str | None = None, field: str = "image"
) -> OkmError:
    return OkmError(ErrorKind.INVALID_ARGUMENT, message, reason=reason, hint=hint, field=field)


PNG_JPEG = ("PNG", "JPEG")
RASTER_FORMATS = ("PNG", "JPEG", "BMP", "GIF", "TIFF")


def load_image(path: Path, field: str = "image", formats: Sequence[str] = PNG_JPEG) -> Image.Image:
    """Decode an image file, upright as its EXIF data says. GIF and TIFF give their first frame."""
    try:
        with path.open("rb") as stream:
            data = stream.read(MAX_FILE_BYTES + 1)
    except FileNotFoundError as exc:
        raise OkmError(
            ErrorKind.NOT_FOUND, f"No such image: {path}", what="image", path=str(path), field=field
        ) from exc
    except OSError as exc:
        raise _refuse(f"Cannot read {path}: {exc.strerror}.", "read_failed", field=field) from exc
    if len(data) > MAX_FILE_BYTES:
        raise _refuse("The image file is larger than 64 MiB.", "image_too_large", field=field)
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")  # the pixel limit below is stricter than Pillow's
            image = Image.open(io.BytesIO(data), formats=list(formats))
            if image.width * image.height > MAX_PIXELS:
                message = (
                    f"The image has {image.width} x {image.height} pixels; 16 million are allowed."
                )
                raise _refuse(message, "image_too_large", field=field)
            image.load()
            return ImageOps.exif_transpose(image)
    except OkmError:
        raise
    except Image.UnidentifiedImageError as exc:
        names = ", ".join(formats[:-1]) + f" or {formats[-1]}"
        message = f"{path.name} is not a {names} image."
        raise _refuse(message, "unsupported_format", field=field) from exc
    except Exception as exc:  # Pillow raises many types for damaged files
        raise _refuse(f"{path.name} is damaged: {exc}", "image_damaged", field=field) from exc


def png_bytes(image: Image.Image) -> bytes:
    stream = io.BytesIO()
    image.save(stream, "PNG", dpi=image.info.get("dpi", (300, 300)))
    return stream.getvalue()


def ink_mask(image: Image.Image, threshold: int, invert: bool) -> Image.Image:
    """255 where a pixel is ink. Fully transparent pixels never are."""
    if image.mode.startswith("I"):  # 16-bit grey
        key = image.info.get("transparency")
        grey = image.convert("I")
        opaque = Image.new("L", image.size, 255)
        if isinstance(key, int):
            # Compared before the precision is reduced, so near greys stay opaque.
            opaque = Image.frombytes(
                "L", image.size, bytes(0 if v == key else 255 for v in _values(grey))
            )
        grey = Image.frombytes("L", image.size, bytes(v >> 8 for v in _values(grey)))
    else:
        rgba = image.convert("RGBA")
        opaque = rgba.getchannel("A").point([0] + [255] * 255)
        paper = Image.new("RGBA", image.size, (0, 0, 0, 255) if invert else (255, 255, 255, 255))
        grey = Image.alpha_composite(paper, rgba).convert("L")
    ink = grey.point([255 if (v < threshold) != invert else 0 for v in range(256)])
    return ImageChops.darker(ink, opaque)


def _values(image: Image.Image) -> Iterator[int]:
    """The samples of a mode I image, kept within 16 bits."""
    samples = memoryview(image.tobytes()).cast("i")
    return (min(max(v, 0), 65535) for v in samples)


@dataclass
class _Shape:
    """A polygon being swept, as its left and right outline from top to bottom."""

    left: list[Point] = field(default_factory=list[Point])
    right: list[Point] = field(default_factory=list[Point])

    def seam(self, run: tuple[int, int], y: float) -> None:
        self.left.append((run[0], y))
        self.right.append((run[1], y))

    def outline(self) -> list[Point]:
        return [*_simplify(self.left), *reversed(_simplify(self.right))]


def _runs(row: bytes) -> list[tuple[int, int]]:
    runs = list[tuple[int, int]]()
    end = 0
    while (start := row.find(b"\xff", end)) >= 0:
        end = row.find(b"\x00", start)
        end = len(row) if end < 0 else end
        runs.append((start, end))
    return runs


def _sweep(mask: Image.Image) -> Iterator[_Shape]:
    """Split the ink into polygons without holes: one per stack of rows that does not branch."""
    width, height = mask.size
    data = mask.tobytes()
    above: list[tuple[tuple[int, int], _Shape]] = []
    total = 0
    for y in range(height + 1):
        runs = _runs(data[y * width : (y + 1) * width])
        total += len(runs)
        if total > MAX_RUNS:
            hint = "Use a simpler or smaller picture, or another threshold."
            raise _refuse("The image is too complex to trace.", "image_too_complex", hint=hint)
        # Both lists are sorted, so touching runs are found in one pass.
        links = list[tuple[int, int]]()
        i = j = 0
        while i < len(above) and j < len(runs):
            (a0, a1), (b0, b1) = above[i][0], runs[j]
            if a0 < b1 and b0 < a1:
                links.append((i, j))
            if a1 < b1:
                i += 1
            else:
                j += 1
        down, up = [0] * len(above), [0] * len(runs)
        for i, j in links:
            down[i] += 1
            up[j] += 1
        single = {j: i for i, j in links if down[i] == up[j] == 1}
        ongoing = set(single.values())
        for i, (run, shape) in enumerate(above):
            if i not in ongoing:
                shape.seam(run, y)
                yield shape
        current = list[tuple[tuple[int, int], _Shape]]()
        for j, run in enumerate(runs):
            shape = above[single[j]][1] if j in single else _Shape()
            if j not in single:
                shape.seam(run, y)
            shape.seam(run, y + 0.5)  # the middle of the pixel edges
            current.append((run, shape))
        above = current


def _simplify(points: Sequence[Point]) -> list[Point]:
    """Douglas-Peucker; both ends stay."""
    keep = {0, len(points) - 1}
    stack = [(0, len(points) - 1)]
    while stack:
        first, last = stack.pop()
        if last - first < 2:
            continue
        if last - first > _LONG:
            split = (first + last) // 2
        else:
            (ax, ay), (bx, by) = points[first], points[last]
            dx, dy = bx - ax, by - ay
            length = math.hypot(dx, dy)
            split, far = first, _TOLERANCE
            for i in range(first + 1, last):
                x, y = points[i]
                distance = abs(dx * (y - ay) - dy * (x - ax)) / length
                if distance > far:
                    split, far = i, distance
            if split == first:
                continue
        keep.add(split)
        stack += [(first, split), (split, last)]
    kept = [points[i] for i in sorted(keep)]
    # The halving above can leave points on a straight line.
    result = kept[:1]
    for i in range(1, len(kept) - 1):
        (ax, ay), (bx, by), (cx, cy) = result[-1], kept[i], kept[i + 1]
        if abs((bx - ax) * (cy - ay) - (by - ay) * (cx - ax)) > 1e-9:
            result.append(kept[i])
    return result + kept[-1:]


@dataclass(frozen=True)
class Tracing:
    polygons: list[list[Point]]
    width: float
    height: float


def trace(
    image: Image.Image,
    width: float,
    *,
    threshold: int = 128,
    invert: bool = False,
    mirror: bool,
    crop: bool = True,
) -> Tracing:
    """Polygons of the ink in mm, centred on the origin, without holes or overlaps.

    ``width`` is that of the inked area, or with ``crop`` false that of the whole image.
    """
    mask = ink_mask(image, threshold, invert)
    box = mask.getbbox()
    if box is None:
        raise _refuse(
            "No pixel of the image counts as ink.",
            "no_ink",
            hint="Change threshold, or set invert for a light drawing on a dark ground.",
        )
    if crop:
        mask = mask.crop(box)
    if mirror:
        mask = ImageOps.mirror(mask)
    pitch = width / mask.width
    height = mask.height * pitch
    if pitch < _MIN_PITCH_MM:
        raise _refuse("The pixels would be smaller than 2 nm.", "too_small", field="width")
    if height > MAX_HEIGHT_MM:
        message = f"The drawing would be {height:.0f} mm high; 2000 mm are allowed."
        raise _refuse(message, "too_high", field="width")
    cx, cy = mask.width / 2, mask.height / 2
    polygons = [
        [(round((x - cx) * pitch, 6), round((y - cy) * pitch, 6)) for x, y in shape.outline()]
        for shape in _sweep(mask)
    ]
    return Tracing(polygons, round(width, 6), round(height, 6))
