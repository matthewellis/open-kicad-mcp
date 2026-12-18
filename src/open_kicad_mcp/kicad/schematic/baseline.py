# SPDX-License-Identifier: Apache-2.0
"""Saved pictures of sheets, and how much a new one differs (A-SCH-67)."""

from __future__ import annotations

import io
import json
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from PIL import Image, ImageChops

from ...errors import ErrorKind, OkmError
from ...settings import Settings, resolve_path
from ..safety import atomic_write, ensure_state_dir

FOLDER = "baselines"
#: Channels that differ by this much look the same.
_TOLERANCE = 8
_CHANGED = (255, 0, 0, 255)


@dataclass(frozen=True)
class Baseline:
    """What is stored beside the picture."""

    width: int
    height: int
    source_sha256: str
    renderer: str
    sheet: str
    sheet_instance_path: str | None
    created: str


def baseline_files(project: Path, name: str, settings: Settings) -> tuple[Path, Path]:
    """The picture and its facts. Refuses a folder that leads out of the allowed roots."""
    folder = project / ".okm" / FOLDER
    png, meta = (resolve_path(str(folder / f"{name}{end}"), settings) for end in (".png", ".json"))
    return png, meta


def save(project: Path, files: tuple[Path, Path], png: bytes, facts: Baseline) -> None:
    ensure_state_dir(project)
    files[0].parent.mkdir(exist_ok=True)
    # The old facts go first, so that they never describe the new picture.
    files[1].unlink(missing_ok=True)
    atomic_write(files[0], png)
    atomic_write(files[1], json.dumps(asdict(facts), indent=2).encode() + b"\n")


def load(files: tuple[Path, Path]) -> tuple[bytes, Baseline] | None:
    """None when there is no baseline."""
    png, meta = files
    if not png.is_file() and not meta.is_file():
        return None
    try:
        data: Any = json.loads(meta.read_bytes())
        facts = Baseline(**{name: data.get(name) for name in Baseline.__dataclass_fields__})
        picture = png.read_bytes()
        with Image.open(io.BytesIO(picture)) as image:
            if image.width == facts.width:
                return picture, facts
    except (OSError, ValueError, AttributeError):
        pass
    raise OkmError(
        ErrorKind.INVALID_ARGUMENT,
        f"The baseline {png.stem} is incomplete or damaged.",
        field="name",
        reason="baseline_metadata_incomplete",
        hint="Save it again with set_visual_baseline.",
    )


@dataclass(frozen=True)
class Difference:
    changed: int
    content: int
    total: int
    #: The part of the picture that changed: left, top, right, bottom in pixels.
    box: tuple[int, int, int, int] | None
    #: The new picture in pale colours with the changed pixels in red.
    picture: bytes

    @property
    def of_content(self) -> float:
        return round(100 * self.changed / self.content, 3) if self.content else 0.0

    @property
    def of_page(self) -> float:
        return round(100 * self.changed / self.total, 3)


def compare(old: bytes, new: bytes) -> Difference:
    """Compare two PNG files. Where one is smaller, white is missing from it."""
    first, second = (Image.open(io.BytesIO(data)).convert("RGBA") for data in (old, new))
    size = max(first.width, second.width), max(first.height, second.height)
    background = max(first.getcolors(first.width * first.height) or [(0, (255,) * 4)])[1]
    first, second = (_on_canvas(image, size) for image in (first, second))
    changed = _differs(first, second, _TOLERANCE)
    paper = Image.new("RGBA", size, background)  # pyright: ignore[reportArgumentType]
    content = ImageChops.lighter(_differs(first, paper, 0), _differs(second, paper, 0))
    # A changed pixel is content in one of the pictures, as both cannot be background.
    pale = Image.blend(Image.new("RGBA", size, "white"), second, 0.3)
    pale.paste(Image.new("RGBA", size, _CHANGED), mask=changed)
    buffer = io.BytesIO()
    pale.save(buffer, "PNG", optimize=True)
    return Difference(
        _count(changed), _count(content), size[0] * size[1], changed.getbbox(), buffer.getvalue()
    )


def _on_canvas(image: Image.Image, size: tuple[int, int]) -> Image.Image:
    canvas = Image.new("RGBA", size, "white")
    canvas.paste(image)
    return canvas


def _differs(a: Image.Image, b: Image.Image, tolerance: int) -> Image.Image:
    """A mask that is 255 where any channel differs by more than ``tolerance``."""
    table = [255 if value > tolerance else 0 for value in range(256)]
    found = Image.new("L", a.size, 0)
    for channel in ImageChops.difference(a, b).split():
        found = ImageChops.lighter(found, channel.point(table))
    return found


def _count(mask: Image.Image) -> int:
    return mask.histogram()[255]
