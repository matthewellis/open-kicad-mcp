# SPDX-License-Identifier: Apache-2.0
"""Pictures of a board, drawn by kicad-cli (A-PCB-19)."""

from __future__ import annotations

import io
import math
import re
import shutil
import tempfile
from collections.abc import Iterable, Mapping, Sequence
from pathlib import Path

from PIL import Image, ImageColor

from ...errors import ErrorKind, OkmError
from ..cli import CliProbe, CliResult, CliRunner, Output
from ..raster import svg_to_png
from ..sexpr import Document
from .geometry import Box
from .items import is_yes
from .layers import LAYER_ORDER, is_back, is_copper
from .measure import item_box
from .model import BoardDoc

TIMEOUT_S = 120
#: KiCad's own board background, on which its layer colours are easy to tell apart.
BACKGROUND = "#001023"
HIGHLIGHT = "#FF00FF"
_DIMMED = 0.25
_MIN_RENDER, _SPARE = 800, 48
_MARGIN_MM = 0.5


class Renderer:
    """Draws one board with one kicad-cli.

    ``board`` is drawn from a private copy when it is not exactly what the file holds: a live
    snapshot, or a board from which parts are left out.
    """

    def __init__(self, runner: CliRunner, path: Path, board: BoardDoc, *, live: bool) -> None:
        self.runner = runner
        self.probe = CliProbe(runner.path)
        self.path = path
        self.board = board
        self.live = live
        self._variant: list[str] = []

    async def use_variant(self, name: str) -> None:
        if await self.probe.major() < 10 or (self.board.info.major or 0) < 10:
            raise OkmError(
                ErrorKind.UNSUPPORTED_CAPABILITY,
                "Design variants need KiCad 10 and a KiCad 10 board.",
                capability="cli_variant",
                required_version="10",
                detected=await self.probe.version(),
            )
        self._variant = ["--variant", name]

    async def _draw(
        self, command: str, options: Sequence[str], suffix: str, board: BoardDoc | None
    ) -> bytes:
        output = Output(f"board{suffix}")
        arguments = [*command.split(), "--output", output, *options, *self._variant]
        if board is None and not self.live:
            return _content(await self.runner.run([*arguments, self.path], timeout_s=TIMEOUT_S))
        with tempfile.TemporaryDirectory(prefix="okm-render-") as folder:
            copy = write_copy(board or self.board, self.path, Path(folder))
            return _content(await self.runner.run([*arguments, copy], timeout_s=TIMEOUT_S))

    # 2D

    async def plot(self, layers: Sequence[str], highlight: Sequence[str] = ()) -> str:
        """The layers as one SVG in KiCad's colours, the size of the board."""
        whole = await self._plot(layers, None)
        if not highlight:
            return whole
        copper = [layer for layer in layers if is_copper(layer)]
        marked = await self._plot(copper, _only_nets(self.board, set(highlight)))
        return _overlay(whole, marked)

    async def _plot(self, layers: Sequence[str], board: BoardDoc | None) -> str:
        # KiCad 9 fits the page to every item, KiCad 10 to the outline. On the board's own page the
        # drawing has board coordinates, so the frame is set here and is the same for each plot.
        options = ["--mode-single", "--exclude-drawing-sheet", "--page-size-mode", "1"]
        options += ["--layers", ",".join(sorted(layers, key=_depth))]
        svg = (await self._draw("pcb export svg", options, ".svg", board)).decode()
        frame = self.board.outline_box() or Box.union(map(item_box, self.board.items()))
        if frame is None:
            return svg
        frame = frame.grown(_MARGIN_MM)
        view = f"{frame.x_min:.4f} {frame.y_min:.4f} {frame.width:.4f} {frame.height:.4f}"
        size = f'width="{frame.width:.4f}mm" height="{frame.height:.4f}mm" viewBox="{view}"'
        return re.sub(r'width="[^"]*"\s+height="[^"]*"\s+viewBox="[^"]*"', size, svg, count=1)

    # 3D

    async def render(
        self,
        options: Mapping[str, str | bool],
        size: tuple[int, int],
        hidden_models: Iterable[str] = (),
    ) -> tuple[bytes, list[str]]:
        """A PNG with a transparent background, and the command-line options used.

        ``options`` maps option names without their dashes to values; a true value is a flag.
        """
        arguments: list[str] = []
        for name, value in options.items():
            if value is False:
                continue
            if not await self.probe.has_flag("pcb render", f"--{name}"):
                raise OkmError(
                    ErrorKind.UNSUPPORTED_CAPABILITY,
                    f"This kicad-cli cannot render with --{name}.",
                    capability=f"cli_render_{name.replace('-', '_')}",
                    detected=await self.probe.version(),
                )
            arguments.append(f"--{name}")
            if value is not True:
                # A value that starts with a minus sign would be taken for an option.
                arguments.append(f" {value}" if value.startswith("-") else value)
        hidden = set(hidden_models)
        board = _without_models(self.board, hidden) if hidden else None
        # KiCad cuts the picture down by up to 32 pixels. So ask for more, and cut it to size.
        scale = max(1.0, _MIN_RENDER / min(size))
        large = [round(side * scale) for side in size]
        width, height = (str(side + _SPARE) for side in large)
        sized = ["--width", width, "--height", height, "--background", "transparent"]
        png = await self._draw("pcb render", [*arguments, *sized], ".png", board)
        image = Image.open(io.BytesIO(png)).convert("RGBA")
        left, top = ((have - want) // 2 for have, want in zip(image.size, large, strict=True))
        image = image.crop((left, top, left + large[0], top + large[1]))
        buffer = io.BytesIO()
        image.resize(size, Image.Resampling.LANCZOS).save(buffer, "PNG")
        return buffer.getvalue(), arguments


def _content(result: CliResult) -> bytes:
    return next(iter(result.contents.values()))


def _depth(layer: str) -> tuple[int, int]:
    """Back layers first, so that the front is drawn on top."""
    order = LAYER_ORDER[layer]
    if layer == "Edge.Cuts":
        return 4, order
    if is_copper(layer):
        return 1, 0 if is_back(layer) else 99 - order
    return (0 if is_back(layer) else 2 if layer.startswith("F.") else 3), order


# Copies of the board ----------------------------------------------------------------------------


def write_copy(board: BoardDoc, path: Path, folder: Path) -> Path:
    """The board in ``folder``, with its project settings and the 3D models beside the project."""
    root = board.root.copy()
    for footprint in root.find_all("footprint"):
        for model in footprint.find_all("model"):
            name = model.get(0) or ""
            model.set(0, re.sub(r"\$[{(]KIPRJMOD[})]", lambda _: str(path.parent), name))
    project = path.with_suffix(".kicad_pro")
    if project.is_file():
        shutil.copyfile(project, folder / project.name)
    copy = folder / path.name
    copy.write_bytes(Document(root).to_bytes())
    return copy


def _changed_copy(board: BoardDoc) -> BoardDoc:
    return BoardDoc(Document(board.root.copy()), board.info, board.revision)


def _only_nets(board: BoardDoc, nets: set[str]) -> BoardDoc:
    """The board's outline and the copper of ``nets``."""
    copy = _changed_copy(board)
    for item in list(copy.items()):
        if item.head in ("footprint", "module"):
            for child in list(item.nodes()):
                if child.head == "pad":
                    keep = copy.net_of(child) in nets
                else:  # graphics, text and zones; the rest is not drawn
                    keep = not (child.head.startswith("fp_") or child.head in ("property", "zone"))
                if not keep:
                    item.remove(child)
        elif item.value_of("layer") != "Edge.Cuts" and copy.net_of(item) not in nets:
            copy.root.remove(item)
    return copy


#: Which footprints each model filter covers, as in KiCad's 3D viewer.
MODEL_FILTERS = ("dnp", "tht", "smd", "not_in_pos", "virtual")


def _without_models(board: BoardDoc, hidden: set[str]) -> BoardDoc:
    copy = _changed_copy(board)
    for footprint in copy.footprints():
        attributes = footprint.find("attr")
        words = {a.raw for a in attributes.atoms()} if attributes is not None else set[str]()
        groups = {
            "dnp": "dnp" in words or is_yes(footprint, "dnp"),
            "tht": "through_hole" in words,
            "smd": "smd" in words,
            "not_in_pos": "exclude_from_pos_files" in words,
            "virtual": not words & {"through_hole", "smd"},
        }
        if any(groups[name] for name in hidden):
            for model in list(footprint.find_all("model")):
                footprint.remove(model)
    return copy


# Images -----------------------------------------------------------------------------------------


def _overlay(whole: str, marked: str) -> str:
    """``whole`` dimmed, with ``marked`` drawn over it in the highlight colour."""

    def body(svg: str) -> tuple[int, int]:
        return svg.index(">", svg.index("<svg")) + 1, svg.rindex("</svg>")

    start, end = body(whole)
    part = marked[slice(*body(marked))]
    part = re.sub(r"<(title|desc)>.*?</\1>", "", part, flags=re.S)
    # White is the drill holes.
    part = re.sub(r"#(?!FFFFFF)[0-9A-Fa-f]{6}", HIGHLIGHT, part)
    return (
        f'{whole[:start]}\n<g opacity="{_DIMMED}">{whole[start:end]}</g>\n'
        f'<g id="highlight">{part}</g>\n{whole[end:]}'
    )


def rasterise(svg: str, size: tuple[int, int]) -> bytes:
    """A transparent PNG that fits inside ``size`` and has the drawing's shape."""
    found = re.search(r'viewBox="([^"]+)"', svg)
    view = [float(n) for n in found[1].split()] if found else [0, 0, *size]
    if min(view[2:]) <= 0:
        raise OkmError(
            ErrorKind.EXTERNAL_TOOL_FAILED,
            "kicad-cli drew an empty picture, because the chosen layers hold nothing.",
            tool="kicad-cli",
        )
    scale = min(size[0] / view[2], size[1] / view[3])
    width, height = (max(1, round(side * scale)) for side in view[2:])
    return svg_to_png(svg, width, height)


def finish(
    png: bytes, kind: str, background: tuple[str, str] | None, limit: int | None
) -> tuple[bytes, tuple[int, int], bool]:
    """Encode a transparent PNG as ``png`` or ``jpg``.

    ``background`` is the colour at the top and at the bottom. With ``limit`` the picture is made
    smaller until it has at most that many bytes. Returns the data, its size in pixels and
    whether it was made smaller.
    """
    image = Image.open(io.BytesIO(png)).convert("RGBA")
    if background is None and kind == "jpg":  # JPEG has no transparency
        background = ("white", "white")
    if background is not None:
        top, bottom = (Image.new("RGBA", image.size, _colour(c)) for c in background)
        mask = Image.linear_gradient("L").resize(image.size)
        image = Image.alpha_composite(Image.composite(bottom, top, mask), image)
    full = image
    while True:
        buffer = io.BytesIO()
        if kind == "jpg":
            image.convert("RGB").save(buffer, "JPEG", quality=90)
        else:
            image.save(buffer, "PNG", optimize=True)
        data = buffer.getvalue()
        if limit is None or len(data) <= limit or min(image.size) < 50:
            return data, image.size, image is not full
        shrink = min(0.9, math.sqrt(limit / len(data)) * 0.95)
        smaller = (max(1, round(side * shrink)) for side in image.size)
        image = full.resize((next(smaller), next(smaller)), Image.Resampling.LANCZOS)


def _colour(text: str) -> tuple[int, ...]:
    try:
        return ImageColor.getcolor(text, "RGBA")  # type: ignore[return-value]
    except ValueError as exc:
        raise OkmError(
            ErrorKind.INVALID_ARGUMENT,
            f"{text!r} is not a colour. Use a name or #RRGGBB.",
            field="background",
            reason="bad_colour",
        ) from exc
