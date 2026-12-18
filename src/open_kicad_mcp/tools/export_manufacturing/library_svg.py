# SPDX-License-Identifier: Apache-2.0
"""``export_library_svg``: pictures of library symbols and footprints (A-INV-EXP-07)."""

from __future__ import annotations

import re
import tempfile
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Literal
from xml.etree import ElementTree

from pydantic import Field

from open_kicad_mcp.errors import ErrorKind, OkmError
from open_kicad_mcp.kicad.board.layers import LAYER_IDS
from open_kicad_mcp.kicad.cli import CliProbe, Output
from open_kicad_mcp.kicad.export import Options, Step, export_all, output_path
from open_kicad_mcp.kicad.libraries import (
    Kind,
    Libraries,
    find_paths,
    footprint_names,
    load_symbols,
    nearest,
)
from open_kicad_mcp.kicad.raster import svg_to_png
from open_kicad_mcp.kicad.sexpr import parse, read_bytes
from open_kicad_mcp.server import ToolContext
from open_kicad_mcp.settings import resolve_path
from open_kicad_mcp.tools.libraries.common import project_directory
from open_kicad_mcp.toolsets import Record, ToolInput

from .boards import invalid
from .common import ExportRunsOutput, export_facts


class LibrarySvgInput(ToolInput):
    kind: Literal["symbol", "footprint"]
    library: str = Field(
        description="A .kicad_sym file, .kicad_symdir or .pretty folder, or a library nickname."
    )
    project: str | None = Field(
        None, description="Project whose library tables to search for a nickname."
    )
    items: list[str] | None = Field(None, min_length=1, description="Names. Default: all.")
    output: str = Field(description="Directory. Symbols get one file per unit.")
    format: Literal["svg", "png"] = "svg"
    png_width_px: int = Field(1024, ge=64, le=8192)
    theme: str | None = Field(None, description="Name of a KiCad colour theme.")
    black_and_white: bool = False
    include_hidden_pins: bool = Field(False, description="symbol only.")
    include_hidden_fields: bool = Field(False, description="symbol only.")
    layers: list[str] | None = Field(
        None, min_length=1, description="footprint only: the layers to draw."
    )
    overwrite: bool = True


class DrawnItem(Record):
    name: str
    files: list[str]


class SkippedItem(Record):
    name: str
    reason: str


class LibrarySvgOutput(ExportRunsOutput):
    kind: str
    format: str
    items: list[DrawnItem]
    skipped: list[SkippedItem]


_SUFFIXES = {"symbol": (".kicad_sym", ".kicad_symdir"), "footprint": (".pretty",)}


def _check(args: LibrarySvgInput) -> None:
    if args.kind == "symbol" and args.layers is not None:
        raise invalid("layers", "layers is for footprints.", "footprint_only")
    for name in ("include_hidden_pins", "include_hidden_fields"):
        if args.kind == "footprint" and getattr(args, name):
            raise invalid(name, f"{name} is for symbols.", "symbol_only")
    if unknown := [name for name in args.layers or () if name not in LAYER_IDS]:
        raise invalid("layers", f"KiCad has no layer {', '.join(unknown)}.", "unknown_layer")


def _find_library(args: LibrarySvgInput, ctx: ToolContext, major: int) -> Path:
    suffixes = _SUFFIXES[args.kind]
    if re.search(r"[/\\]", args.library):
        path = resolve_path(args.library, ctx.settings)
        if path.suffix not in suffixes:
            expected = " or ".join(suffixes)
            raise invalid("library", f"Expected a {expected} library.", "unsupported_extension")
        if not path.exists():
            raise OkmError(
                ErrorKind.NOT_FOUND, f"No such library: {path}", what="library", path=str(path)
            )
        return path
    folder = None if args.project is None else project_directory(args.project, ctx)
    paths = find_paths(ctx.kicad.cli_runner().path, major)
    kind = Kind.SYMBOL if args.kind == "symbol" else Kind.FOOTPRINT
    return Libraries(paths, folder, ctx.warn).library_path(kind, args.library)


def _names(args: LibrarySvgInput, library: Path) -> list[str]:
    known = load_symbols(library).names if args.kind == "symbol" else footprint_names(library)
    if args.items is None:
        if not known:
            raise OkmError(
                ErrorKind.NOT_FOUND, f"{library.name} is empty.", what=args.kind, path=str(library)
            )
        return known
    for name in args.items:
        if name not in known:
            raise OkmError(
                ErrorKind.NOT_FOUND,
                f"{library.name} has no {args.kind} called {name}.",
                what=args.kind,
                name=name,
                suggestions=nearest(name, known),
                path=str(library),
            )
    return list(dict.fromkeys(args.items))


def _join_symbol_files(folder: Path, target: Path) -> None:
    """One library file with the symbols of a ``.kicad_symdir``, which KiCad 9 cannot read."""
    files = sorted(folder.glob("*.kicad_sym"))
    joined = parse(read_bytes(files[0]), path=files[0])
    for file in files[1:]:
        for symbol in parse(read_bytes(file), path=file).root.find_all("symbol"):
            joined.root.append(symbol.copy())
    target.write_bytes(joined.to_bytes())


def _key(name: str) -> str:
    return re.sub(r"\W", "_", name)


def _item_of(file: str, kind: str) -> str:
    """The item a picture shows, as it appears in the file name."""
    stem = Path(file).stem
    unit = re.fullmatch(r"(.*)_unit\d+.*", stem) if kind == "symbol" else None
    return _key(unit[1] if unit else stem)


def _to_png(file: Path, width: int) -> None:
    svg = file.read_text("utf-8")
    box = [float(v) for v in (ElementTree.fromstring(svg).get("viewBox") or "").split()]
    ratio = box[3] / box[2] if len(box) == 4 and box[2] > 0 else 1
    height = max(round(width * ratio), 1)
    file.write_bytes(svg_to_png(svg, width, height, background="white"))


async def export_library_svg(args: LibrarySvgInput, ctx: ToolContext) -> LibrarySvgOutput:
    _check(args)
    target = output_path(args.output, ctx.settings, kind="directory", overwrite=args.overwrite)
    runner = ctx.kicad.cli_runner()
    major = await CliProbe(runner.path).major()
    library = _find_library(args, ctx, major)
    if target == library or library in target.parents:
        raise invalid("output", "The output is inside the library.", "output_is_design_file")
    names = _names(args, library)
    drawn: dict[str, list[str]] = {}
    skipped: list[SkippedItem] = []

    def placing(only: str | None) -> Callable[[Mapping[str, Path]], dict[str, Path]]:
        by_key: dict[str, list[str]] = {}
        for name in names:
            by_key.setdefault(_key(name), []).append(name)

        def place(staged: Mapping[str, Path]) -> dict[str, Path]:
            places: dict[str, Path] = {}
            for file in sorted(staged):
                owners = [only] if only else by_key.get(_item_of(file, args.kind), [])
                if len(owners) != 1:
                    continue
                if args.format == "png":
                    _to_png(staged[file], args.png_width_px)
                places[file] = target / Path(file).with_suffix(f".{args.format}").name
                drawn.setdefault(owners[0], []).append(str(places[file]))
            return places

        return place

    command = "sym export svg" if args.kind == "symbol" else "fp export svg"
    steps: list[Step] = []
    # All items of a library are drawn in one run, which is much faster than one run each.
    for number, only in enumerate((args.items and names) or [None]):
        options = Options().value("--theme", args.theme, field="theme")
        options.switch("--black-and-white", args.black_and_white)
        options.switch("--include-hidden-pins", args.include_hidden_pins)
        options.switch("--include-hidden-fields", args.include_hidden_fields)
        options.joined("--layers", args.layers, field="layers")
        options.value(f"--{args.kind}", only, field="items")
        output = Output(f"pictures{number}", placing(only), "directory")
        steps.append(Step(command, output, options))

    def skip(step: Step, error: OkmError) -> None:
        name = names[steps.index(step)]
        tail = str(error.fields.get("stderr_tail") or "").strip()
        skipped.append(SkippedItem(name=name, reason=tail or error.message))

    with tempfile.TemporaryDirectory(prefix="okm-library-") as tmp:
        read_as = None
        if library.suffix == ".kicad_symdir" and major < 10:
            read_as = Path(tmp, f"{library.stem}.kicad_sym")
            _join_symbol_files(library, read_as)
        done = await export_all(
            runner, steps, library, overwrite=args.overwrite, read_as=read_as, skip=skip
        )
    failed = {item.name for item in skipped}
    for name in names:
        if name not in drawn and name not in failed:
            reason = "kicad-cli wrote no file for it that could be told from the others."
            skipped.append(SkippedItem(name=name, reason=reason))
    return LibrarySvgOutput.model_validate(
        {
            **export_facts(done, target, ctx),
            "kind": args.kind,
            "format": args.format,
            "items": [DrawnItem(name=n, files=drawn[n]) for n in names if n in drawn],
            "skipped": skipped,
        }
    )
