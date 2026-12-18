# SPDX-License-Identifier: Apache-2.0
"""Footprints: search, listing and description."""

from __future__ import annotations

import math
import re
from collections.abc import Iterator
from pathlib import Path
from typing import Annotated, Any, Literal, cast

from pydantic import Field

from open_kicad_mcp.errors import ErrorKind, OkmError
from open_kicad_mcp.kicad.formats import FileType, inspect
from open_kicad_mcp.kicad.libraries import (
    Kind,
    Libraries,
    NamePattern,
    Point,
    bounds,
    footprint_names,
    footprint_summary,
    is_hidden,
    point,
    split_lib_id,
)
from open_kicad_mcp.kicad.sexpr import Document, Node, parse_file
from open_kicad_mcp.server import ToolContext
from open_kicad_mcp.settings import resolve_path
from open_kicad_mcp.toolsets import Record, ToolInput, ToolOutput

from .common import Bounds, FootprintLibraryArg, ProjectPath, lib_id, library_tool, locate

NameMatch = Literal["exact", "prefix", "substring", "metadata"]
MATCH_ORDER = ("exact", "prefix", "substring", "metadata")


class SearchFootprintsInput(ToolInput):
    query: Annotated[
        str, Field(description="Part of the name. * matches anything; case is ignored.")
    ]
    library: Annotated[
        str | None, Field(description="Search only this nickname or .pretty directory.")
    ] = None
    project: ProjectPath = None
    match_metadata: Annotated[
        bool, Field(description="Also match descriptions and tags. Slower.")
    ] = False
    limit: Annotated[int, Field(ge=1, le=1000)] = 50


class FootprintMatch(Record):
    library: str
    name: str
    lib_id: str | None
    path: str
    match: NameMatch
    description: str | None


class SearchFootprintsOutput(ToolOutput):
    query: str
    count: int
    total_matches: int
    truncated: bool
    results: list[FootprintMatch]


def _search_places(
    args: SearchFootprintsInput, ctx: ToolContext, libs: Libraries
) -> Iterator[tuple[str | None, Path]]:
    entries = libs.effective(Kind.FOOTPRINT)
    if args.library is not None:
        wanted = args.library.lower()
        same = [e.nickname for e in entries if e.nickname.lower() == wanted]
        yield locate(same[0] if same else args.library, Kind.FOOTPRINT, ctx, libs)
        return
    for entry in entries:
        if entry.row.path is not None and entry.row.is_kicad and entry.row.path.is_dir():
            yield entry.nickname, entry.row.path
        else:
            ctx.warn("library_skipped", f"{entry.nickname}: {entry.row.uri} cannot be searched.")


@library_tool
def search_footprints(
    args: SearchFootprintsInput, ctx: ToolContext, libs: Libraries
) -> SearchFootprintsOutput:
    pattern = NamePattern(args.query)
    found: list[FootprintMatch] = []
    for nickname, folder in _search_places(args, ctx, libs):
        for name in footprint_names(folder):
            file = folder / f"{name}.kicad_mod"
            match: NameMatch | None = pattern.match(name)
            description = None
            if args.match_metadata:
                try:
                    description, tags = footprint_summary(file)
                except (OkmError, OSError) as exc:
                    ctx.warn("footprint_skipped", f"{folder.name}/{file.name}: {exc}")
                    continue
                if match is None and (pattern.found_in(description) or pattern.found_in(tags)):
                    match = "metadata"
            if match is not None:
                found.append(
                    FootprintMatch(
                        library=nickname or folder.stem,
                        name=name,
                        lib_id=lib_id(nickname, name),
                        path=str(file),
                        match=match,
                        description=description,
                    )
                )
    found.sort(key=lambda m: MATCH_ORDER.index(m.match))  # stable, so library order is kept
    return SearchFootprintsOutput(
        query=args.query,
        count=min(len(found), args.limit),
        total_matches=len(found),
        truncated=len(found) > args.limit,
        results=found[: args.limit],
    )


class ListLibraryFootprintsInput(ToolInput):
    library: FootprintLibraryArg
    project: ProjectPath = None
    filter: Annotated[
        str | None, Field(description="Part of the name. * matches anything; case is ignored.")
    ] = None
    limit: Annotated[int, Field(ge=1)] = 100


class ListLibraryFootprintsOutput(ToolOutput):
    library: str | None
    path: str
    count: int
    total: int
    truncated: bool
    footprints: list[str]


@library_tool
def list_library_footprints(
    args: ListLibraryFootprintsInput, ctx: ToolContext, libs: Libraries
) -> ListLibraryFootprintsOutput:
    nickname, folder = locate(args.library, Kind.FOOTPRINT, ctx, libs)
    pattern = NamePattern(args.filter or "")
    names = [name for name in footprint_names(folder) if pattern.found_in(name)]
    return ListLibraryFootprintsOutput(
        library=nickname,
        path=str(folder),
        count=min(len(names), args.limit),
        total=len(names),
        truncated=len(names) > args.limit,
        footprints=names[: args.limit],
    )


class FootprintInfoInput(ToolInput):
    footprint: Annotated[
        str, Field(description="Library:Name, a .kicad_mod path, or a name with `library`.")
    ]
    library: Annotated[str | None, Field(description="Nickname or .pretty directory path.")] = None
    project: ProjectPath = None
    include_pads: bool = False
    include_graphics: bool = False
    graphics_layer: Annotated[
        str | None,
        Field(description="Return only the graphics on this layer, such as F.SilkS."),
    ] = None


class XY(Record):
    x: float
    y: float


class XYZ(Record):
    x: float
    y: float
    z: float


class Attributes(Record):
    type: Literal["smd", "through_hole", "unspecified"]
    board_only: bool
    exclude_from_pos_files: bool
    exclude_from_bom: bool
    allow_missing_courtyard: bool
    dnp: bool


class Sides(Record):
    front: Bounds | None
    back: Bounds | None


class Model(Record):
    path: str
    offset: XYZ
    scale: XYZ
    rotate: XYZ
    hidden: bool


class Size(Record):
    w: float
    h: float


class Drill(Record):
    shape: Literal["circle", "oval"]
    w: float
    h: float
    offset: XY


class Pad(Record):
    number: str
    type: str
    shape: str
    x: float
    y: float
    rotation: float
    size: Size
    drill: Drill | None
    layers: list[str]
    roundrect_rratio: float | None
    zone_connect: Literal["inherited", "solid", "thermal", "none"]
    uuid: str | None


class Graphic(Record):
    type: Literal["line", "arc", "rect", "circle", "poly", "curve"]
    layer: str
    item_id: str
    stroke_width: float
    fill: Literal["none", "solid"] | None = None
    start: XY | None = None
    mid: XY | None = None
    end: XY | None = None
    center: XY | None = None
    radius: float | None = None
    points: list[XY] | None = None


class FootprintInfoOutput(ToolOutput):
    name: str
    library: str | None
    lib_id: str | None
    path: str
    format_version: int | None
    description: str
    tags: list[str]
    attributes: Attributes
    net_tie_pad_groups: list[str]
    pad_count: int
    pad_numbers: list[str]
    layers: list[str]
    has_courtyard: bool
    courtyard: Sides
    models: list[Model]
    has_3d_model: bool
    coordinate_space: Literal["footprint_local"] = "footprint_local"
    pads: list[Pad] | None
    graphic_count: int | None
    graphics: list[Graphic] | None


_LAYER = re.compile(
    r"([FB]|In([1-9]|[12]\d|30))\.Cu|[FB]\.(SilkS|Mask|Paste|Fab|CrtYd|Adhes)"
    r"|Edge\.Cuts|Margin|(Dwgs|Cmts|Eco1|Eco2)\.User|User\.([1-9]|[1-3]\d|4[0-5])"
)
_SHAPES = {
    "fp_line": "line",
    "fp_arc": "arc",
    "fp_rect": "rect",
    "fp_circle": "circle",
    "fp_poly": "poly",
    "fp_curve": "curve",
}


def _find_footprint(
    args: FootprintInfoInput, ctx: ToolContext, libs: Libraries
) -> tuple[str | None, Path]:
    """The footprint's library nickname and its file."""
    text = args.footprint
    if parts := split_lib_id(text):
        nickname, name = parts
        if args.library is not None:
            given, folder = args.library, None
            if given != nickname:
                given, folder = locate(args.library, Kind.FOOTPRINT, ctx, libs)
            if given != nickname:
                raise OkmError(
                    ErrorKind.INVALID_ARGUMENT,
                    f"{text} is not in the library {args.library}.",
                    field="library",
                    reason="library_mismatch",
                )
            if folder is not None:
                return nickname, libs.footprint_in(folder, name)
        return nickname, libs.footprint_file(text)
    if args.library is not None and not re.search(r"[/\\]", text):
        nickname, folder = locate(args.library, Kind.FOOTPRINT, ctx, libs)
        return nickname, libs.footprint_in(folder, text.removesuffix(".kicad_mod"))
    if not text.endswith(".kicad_mod"):
        raise OkmError(
            ErrorKind.INVALID_ARGUMENT,
            "Give Library:Name, a .kicad_mod path, or a name together with `library`.",
            field="footprint",
            reason="malformed_lib_id",
        )
    stock = tuple(libs.paths.stock.values())
    path = resolve_path(text, ctx.settings, base=libs.project_dir, extra_roots=stock)
    return libs.nickname_of(Kind.FOOTPRINT, path.parent), path


def _xy(node: Node, head: str) -> XY | None:
    found: Point | None = point(node, head)
    return XY(x=found[0], y=found[1]) if found else None


def _number(node: Node, head: str) -> float | None:
    child = node.find(head)
    return child.get_float(0) if child is not None else None


def read_pad(node: Node) -> Pad:
    number = node.get(0, "") or ""
    at = node.find("at")
    position = _xy(node, "at")
    if at is None or position is None:
        raise OkmError(
            ErrorKind.INVALID_ARGUMENT,
            f"The pad {number!r} has no position.",
            field="footprint",
            reason="parse_failed",
        )
    size = point(node, "size") or (0.0, 0.0)
    drill = node.find("drill")
    hole = None
    if drill is not None and drill.atoms():
        oval = drill.get(0) == "oval"
        width = drill.get_float(1 if oval else 0, 0) or 0
        height = drill.get_float(2, width) if oval else width
        hole = Drill(
            shape="oval" if oval else "circle",
            w=width,
            h=height or width,
            offset=_xy(drill, "offset") or XY(x=0, y=0),
        )
    layers = node.find("layers")
    # KiCad's 3 means thermal relief for through-hole pads only.
    connect = {"0": "none", "1": "thermal", "2": "solid", "3": "thermal"}
    return Pad(
        number=number,
        type=node.get(1, "") or "",
        shape=node.get(2, "") or "",
        x=position.x,
        y=position.y,
        rotation=at.get_float(2, 0) or 0,
        size=Size(w=size[0], h=size[1]),
        drill=hole,
        layers=[a.value for a in layers.atoms()] if layers is not None else [],
        roundrect_rratio=_number(node, "roundrect_rratio"),
        zone_connect=cast(Any, connect.get(node.value_of("zone_connect") or "", "inherited")),
        uuid=node.value_of("uuid") or node.value_of("tstamp"),
    )


def _graphic(index: int, node: Node) -> Graphic:
    kind = _SHAPES[node.head]
    stroke = node.find("stroke")
    fill = node.find("fill")
    solid = fill is not None and (fill.value_of("type") or fill.get(0)) in {"solid", "yes"}
    graphic = Graphic(
        type=cast(Any, kind),
        layer=node.value_of("layer") or "",
        item_id=node.value_of("uuid") or node.value_of("tstamp") or f"index:{index}",
        stroke_width=_number(stroke if stroke is not None else node, "width") or 0,
        fill=("solid" if solid else "none") if kind in {"rect", "circle", "poly"} else None,
    )
    if kind == "circle":
        graphic.center = _xy(node, "center")
        center, rim = point(node, "center"), point(node, "end")
        graphic.radius = round(math.dist(center, rim), 6) if center and rim else None
    elif kind in {"poly", "curve"}:
        pts = node.find("pts")
        graphic.points = [
            XY(x=p.get_float(0, 0) or 0, y=p.get_float(1, 0) or 0)
            for p in (pts.find_all("xy") if pts is not None else ())
        ]
    else:
        graphic.start, graphic.end = _xy(node, "start"), _xy(node, "end")
        graphic.mid = _xy(node, "mid") if kind == "arc" else None
    return graphic


def read_model(node: Node) -> Model:
    def xyz(head: str, default: float) -> XYZ:
        holder = node.find(head)
        values = holder.find("xyz") if holder is not None else None
        x, y, z = ((values.get_float(i) if values else None) for i in range(3))
        return XYZ(
            x=default if x is None else x,
            y=default if y is None else y,
            z=default if z is None else z,
        )

    return Model(
        path=node.get(0, "") or "",
        offset=xyz("offset", 0),
        scale=xyz("scale", 1),
        rotate=xyz("rotate", 0),
        hidden=is_hidden(node),
    )


def _read_footprint(path: Path) -> Document:
    document = parse_file(path)
    if inspect(document).file_type is not FileType.FOOTPRINT:
        raise OkmError(
            ErrorKind.INVALID_ARGUMENT,
            f"{path.name} is not a footprint file.",
            field="footprint",
            reason="wrong_file_type",
            path=str(path),
        )
    return document


@library_tool
def get_footprint_info(
    args: FootprintInfoInput, ctx: ToolContext, libs: Libraries
) -> FootprintInfoOutput:
    if args.graphics_layer is not None and not _LAYER.fullmatch(args.graphics_layer):
        raise OkmError(
            ErrorKind.INVALID_ARGUMENT,
            f"{args.graphics_layer} is not a KiCad layer.",
            field="graphics_layer",
            reason="invalid_layer",
        )
    nickname, path = _find_footprint(args, ctx, libs)
    document = _read_footprint(path)
    root = document.root
    name = root.get(0, "") or path.stem
    flags = {a.value for node in root.find_all("attr") for a in node.atoms()}
    pads = [read_pad(node) for node in root.find_all("pad")]
    shapes = [(i, n) for i, n in enumerate(root.nodes()) if n.head in _SHAPES]
    courtyards = {
        side: [n for _, n in shapes if n.value_of("layer") == f"{side}.CrtYd"] for side in "FB"
    }
    layers: set[str] = set()
    for node in root.walk():
        if node.head == "layer" and (layer := node.get(0)):
            layers.add(layer)
        elif node.head == "layers":
            layers.update(a.value for a in node.atoms())
    graphics = None
    if args.include_graphics or args.graphics_layer is not None:
        graphics = [
            _graphic(i, n) for i, n in shapes if args.graphics_layer in (None, n.value_of("layer"))
        ]
    ties = root.find("net_tie_pad_groups")
    models = [read_model(node) for node in root.find_all("model")]
    return FootprintInfoOutput(
        name=name,
        library=nickname,
        lib_id=lib_id(nickname, path.stem),
        path=str(path),
        format_version=inspect(document).version,
        description=root.value_of("descr") or "",
        tags=(root.value_of("tags") or "").split(),
        attributes=Attributes(
            type="smd"
            if "smd" in flags
            else "through_hole"
            if "through_hole" in flags
            else "unspecified",
            board_only="board_only" in flags,
            exclude_from_pos_files="exclude_from_pos_files" in flags,
            exclude_from_bom="exclude_from_bom" in flags,
            allow_missing_courtyard="allow_missing_courtyard" in flags,
            dnp="dnp" in flags,
        ),
        net_tie_pad_groups=[a.value for a in ties.atoms()] if ties is not None else [],
        pad_count=len(pads),
        pad_numbers=list(dict.fromkeys(p.number for p in pads if p.number)),
        layers=sorted(layers),
        has_courtyard=any(courtyards.values()),
        courtyard=Sides(
            front=Bounds.of(bounds(courtyards["F"])), back=Bounds.of(bounds(courtyards["B"]))
        ),
        models=models,
        has_3d_model=bool(models),
        pads=pads if args.include_pads else None,
        graphic_count=len(graphics) if graphics is not None else None,
        graphics=graphics,
    )
