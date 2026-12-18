# SPDX-License-Identifier: Apache-2.0
"""Toolset ``gerber``: inspect, compare and render fabrication files without KiCad.

Spec: docs/spec/01-tools/export-manufacturing.md, "Toolset: gerber".
"""

from __future__ import annotations

import asyncio
import math
from collections import Counter
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Annotated, Any, Literal, TypeVar, cast

from pydantic import Field

from open_kicad_mcp.errors import ErrorKind, OkmError
from open_kicad_mcp.handles import file_revision
from open_kicad_mcp.kicad import gerber, gerber_view
from open_kicad_mcp.kicad.export import output_path
from open_kicad_mcp.kicad.gerber import FabFile, FabSet
from open_kicad_mcp.kicad.gerber_geometry import (
    Box,
    FabObject,
    Paths,
    area,
    box_of,
    join_boxes,
    region_count,
    shifted,
)
from open_kicad_mcp.kicad.raster import svg_to_png
from open_kicad_mcp.kicad.safety import atomic_write
from open_kicad_mcp.server import ToolContext
from open_kicad_mcp.settings import Settings, resolve_path
from open_kicad_mcp.toolsets import Record, ToolInput, ToolOutput, Toolset, ToolSpec

Json = dict[str, Any]
Warn = Callable[[str, str], None]
T = TypeVar("T")

MAX_LISTED = 200


def invalid(message: str, reason: str, **fields: Any) -> OkmError:
    return OkmError(ErrorKind.INVALID_ARGUMENT, message, reason=reason, **fields)


def mm(value: float) -> float:
    return round(value, 3) + 0.0  # no negative zero


# --- Gerber sets -----------------------------------------------------------------------------


class GerberSet(ToolInput):
    """Fabrication files. Give exactly one of the four fields."""

    files: list[str] | None = Field(None, min_length=1, description="Paths of the files.")
    directory: str | None = Field(None, description="Every recognised file directly inside it.")
    job_file: str | None = Field(None, description="A .gbrjob file and the files it lists.")
    archive: str | None = Field(None, description="A .zip with the files.")


def load(source: GerberSet, settings: Settings, warn: Warn) -> FabSet:
    kinds = source_kinds(source)
    if len(kinds) != 1:
        raise invalid(
            "Give exactly one of files, directory, job_file and archive.", "one_source_required"
        )

    def read(path: Path) -> tuple[str, bytes]:
        if path.stat().st_size > gerber.MAX_FILE_BYTES:
            raise invalid(f"{path.name} is too large.", "file_too_large", path=str(path))
        with path.open("rb") as stream:
            data = stream.read(64 * 1024)
            # A file of another kind is only listed, so its start is enough.
            if data.lstrip()[:1] == b"{" or gerber.detect_type(data) != "unknown":
                data += stream.read()
        return str(path), data

    try:
        if source.archive is not None:
            return gerber.load_set(gerber.read_archive(existing(source.archive, settings)))
        if source.files is not None:
            paths = dict.fromkeys(existing(f, settings) for f in source.files)
            return gerber.load_set(map(read, paths))
        if source.directory is not None:
            folder = existing(source.directory, settings, folder=True)
            return gerber.load_set(map(read, list(files_in(folder, settings, warn))))
        assert source.job_file is not None
        job = existing(source.job_file, settings)
        entry = gerber.parse_file(*read(job))
        if entry.type != "gerber_job":
            raise invalid(f"{job.name} is not a Gerber job file.", "job_file_invalid")
        listed = gerber.job_files(gerber.job_data(entry))
        paths = [resolve_path(p, settings, base=job.parent) for p in listed]
        for path in paths:
            if not path.is_file():
                warn("missing_file", f"{job.name} lists {path.name}, which does not exist.")
        return gerber.load_set(map(read, [job, *(p for p in paths if p.is_file())]))
    except OSError as exc:
        raise invalid(f"A file cannot be read: {exc.strerror}", "file_unreadable") from exc


def source_kinds(source: GerberSet) -> list[str]:
    names = ("files", "directory", "job_file", "archive")
    return [name for name in names if getattr(source, name) is not None]


def existing(raw: str, settings: Settings, *, folder: bool = False) -> Path:
    path = resolve_path(raw, settings)
    if not (path.is_dir() if folder else path.is_file()):
        kind = "directory" if folder else "file"
        raise OkmError(ErrorKind.NOT_FOUND, f"There is no such {kind}.", path=str(path))
    return path


def files_in(folder: Path, settings: Settings, warn: Warn) -> Iterator[Path]:
    for path in sorted(folder.iterdir()):
        if not path.is_file():
            continue
        try:
            yield resolve_path(str(path), settings)
        except OkmError:
            warn("file_skipped", f"{path.name} links to a place outside the allowed roots.")


def member(found: FabSet, raw: str, field: str) -> FabFile:
    """The file of a set that an argument names, by path or by file name."""
    file = found.find(raw) or found.find(str(Path(raw).expanduser().resolve()))
    if file is None:
        raise invalid(
            f"{raw} is not one file of the set.",
            "file_not_in_set",
            field=field,
            candidates=[found.key(f) for f in found.files][:MAX_LISTED],
        )
    return file


def bbox(box: Box | None) -> BBox | None:
    if box is None:
        return None
    x1, y1, x2, y2 = map(mm, box)
    return BBox(min_x=x1, min_y=y1, max_x=x2, max_y=y2)


class BBox(Record):
    min_x: float
    min_y: float
    max_x: float
    max_y: float


# --- inspect_gerbers -------------------------------------------------------------------------


class XY(ToolInput):
    x: float
    y: float


class SourceRange(ToolInput):
    file: str
    from_line: int = Field(1, ge=1)
    to_line: int = Field(ge=1, description="Last line, at most 500 lines in all.")


class QueryPoint(ToolInput):
    file: str | None = None
    layer: str | None = Field(None, description="KiCad layer such as F.Cu, instead of file.")
    x: float = Field(description="mm, in the file's own axes: Y points up.")
    y: float
    radius: float = Field(0.1, ge=0, description="mm")


class Distance(ToolInput):
    """Two points, or two object ids from ``query_hits``."""

    from_: XY | None = Field(None, alias="from")
    to: XY | None = None
    from_object: str | None = None
    to_object: str | None = None


class InspectGerbersInput(GerberSet):
    detail: Literal["summary", "apertures", "attributes", "full"] = "summary"
    compute_area: bool = Field(False, description="Dark area of each Gerber layer; can be slow.")
    source: SourceRange | None = Field(None, description="Return these source lines.")
    query_point: QueryPoint | None = Field(None, description="Find the objects near a point.")
    distance: Distance | None = None
    max_items: int = Field(200, ge=1, le=10_000, description="Cap on each list.")


class LayerInfo(Record):
    function: str | None
    side: Literal["top", "bottom", "inner", "n/a"]
    polarity: Literal["positive", "negative"]
    kicad_layer_guess: str | None
    source: Literal["x2", "job_file", "filename", "content"] | None


class FormatInfo(Record):
    integer_digits: int | None
    decimal_digits: int | None
    zero_suppression: Literal["leading", "trailing", "none"]


class Counts(Record):
    """Objects in the image, with step-and-repeats and block apertures expanded."""

    flashes: int
    draws: int
    arcs: int
    regions: int
    step_repeats: int
    block_apertures: int


class ApertureInfo(Record):
    dcode: int
    template: str
    params: list[float]
    uses: int


class ComponentInfo(Record):
    refdes: str
    objects: int
    footprint: str | None = None
    rotation: float | None = None
    x: float | None = None
    y: float | None = None


class NetInfo(Record):
    name: str
    objects: int


class AttributeInfo(Record):
    file: dict[str, str]
    components: list[ComponentInfo]
    component_count: int
    nets: list[NetInfo]
    net_count: int
    aperture_functions: dict[str, int]


class ToolInfo(Record):
    tool: int
    diameter_mm: float
    plated: bool | None
    hits: int
    slots: int


class DrillInfo(Record):
    tools: list[ToolInfo]
    total_hits: int
    total_slots: int
    min_diameter_mm: float | None
    max_diameter_mm: float | None


class FileIssue(Record):
    code: str
    message: str
    line: int


class FileInfo(Record):
    path: str
    type: gerber.FileType
    layer: LayerInfo | None = None
    units: Literal["mm", "in"] | None = None
    format: FormatInfo | None = None
    bbox: BBox | None = None
    counts: Counts | None = None
    apertures: list[ApertureInfo] | None = None
    aperture_count: int | None = None
    attributes: AttributeInfo | None = None
    drill: DrillInfo | None = None
    area_mm2: float | None = None
    warnings: list[FileIssue] = Field(default_factory=list[FileIssue])


class JobInfo(Record):
    board_size_mm: dict[str, float | None]
    layer_count: int | None
    thickness_mm: float | None
    finish: str | None
    materials: list[Json]
    design_rules: list[Json]


class SetInfo(Record):
    source_kind: str
    file_count: int
    job_file: JobInfo | None


class ParseError(Record):
    file: str
    line: int
    message: str


class QueryHit(Record):
    object_id: str
    kind: Literal["flash", "draw", "arc", "region", "drill_hit"]
    file: str
    aperture: int | None
    polarity: Literal["dark", "clear"]
    x: float
    y: float
    net: str | None = None
    component: str | None = None
    pin: str | None = None
    line: int


class DistanceInfo(Record):
    centre_mm: float
    edge_mm: float | None = Field(description="Between the shapes' edges; null for two points.")


class InspectGerbersOutput(ToolOutput):
    set: SetInfo
    files: list[FileInfo]
    source_text: str | None = None
    query_hits: list[QueryHit] | None = None
    query_hit_count: int | None = None
    distance: DistanceInfo | None = None
    parse_errors: list[ParseError]


async def inspect_gerbers(args: InspectGerbersInput, ctx: ToolContext) -> InspectGerbersOutput:
    return await asyncio.to_thread(_inspect, args, ctx)


def _inspect(args: InspectGerbersInput, ctx: ToolContext) -> InspectGerbersOutput:
    found = load(args, ctx.settings, ctx.warn)
    hits = _query(found, args.query_point) if args.query_point else None
    return InspectGerbersOutput(
        set=SetInfo(
            source_kind=source_kinds(args)[0],
            file_count=len(found.files),
            job_file=None if found.job is None else _job_info(found.job),
        ),
        files=[_file_info(f, args) for f in found.files],
        source_text=_source_text(found, args.source) if args.source else None,
        query_hits=None if hits is None else hits[: args.max_items],
        query_hit_count=None if hits is None else len(hits),
        distance=_distance(found, args.distance) if args.distance else None,
        parse_errors=[
            ParseError(file=found.key(f), line=f.error.line, message=f.error.message)
            for f in found.files
            if f.error
        ],
    )


def _job_info(job: Json) -> JobInfo:
    """The job file comes from anywhere, so values of an unexpected type are left out."""

    def typed(value: Any, kind: type[T]) -> T | None:
        return value if isinstance(value, kind) and not isinstance(value, bool) else None

    def number(value: Any) -> float | None:
        return float(value) if isinstance(value, int | float) else None

    def rows(name: str) -> list[Json]:
        values = cast(list[Any], typed(job.get(name), list) or [])
        return [cast(Json, v) for v in values if isinstance(v, dict)][:MAX_LISTED]

    specs = cast(Json, typed(job.get("GeneralSpecs"), dict) or {})
    size = cast(Json, typed(specs.get("Size"), dict) or {})
    return JobInfo(
        board_size_mm={"x": number(size.get("X")), "y": number(size.get("Y"))},
        layer_count=typed(specs.get("LayerNumber"), int),
        thickness_mm=number(specs.get("BoardThickness")),
        finish=typed(specs.get("Finish"), str),
        materials=rows("MaterialStackup"),
        design_rules=rows("DesignRules"),
    )


def _file_info(file: FabFile, args: InspectGerbersInput) -> FileInfo:
    info = FileInfo(path=file.path, type=file.type)
    if not (file.is_gerber or file.is_drill):
        return info
    info.layer = LayerInfo(
        function=file.layer.function,
        side=file.layer.side,
        polarity="negative" if file.layer.negative else "positive",
        kicad_layer_guess=file.layer.kicad_layer,
        source=file.layer.source,
    )
    info.units = file.units
    info.format = FormatInfo(
        integer_digits=file.format.integer_digits,
        decimal_digits=file.format.decimal_digits,
        zero_suppression=file.format.zero_suppression,
    )
    info.bbox = bbox(file.box)
    info.warnings = [FileIssue(code=w.code, message=w.message, line=w.line) for w in file.warnings]
    if file.is_drill:
        info.drill = _drill_info(file)
    else:
        kinds = Counter(o.kind for o in file.objects)
        info.counts = Counts(
            flashes=kinds["flash"],
            draws=kinds["draw"],
            arcs=kinds["arc"],
            regions=kinds["region"],
            step_repeats=file.step_repeats,
            block_apertures=sum(a.block is not None for a in file.apertures.values()),
        )
        if args.compute_area:
            info.area_mm2 = round(area(file.image), 6)
    if args.detail in ("apertures", "full"):
        info.aperture_count = len(file.apertures)
        info.apertures = [
            ApertureInfo(
                dcode=code,
                template=aperture.template,
                params=[round(p, 6) for p in aperture.params],
                uses=file.uses[code],
            )
            for code, aperture in sorted(file.apertures.items())[: args.max_items]
        ]
    if args.detail in ("attributes", "full"):
        info.attributes = _attribute_info(file, args.max_items)
    return info


def _drill_info(file: FabFile) -> DrillInfo:
    slots = Counter(o.aperture.code for o in file.objects if o.aperture and o.contours)
    tools = [
        ToolInfo(
            tool=code,
            diameter_mm=round(tool.params[0], 4),
            plated=file.plated[code],
            hits=file.uses[code] - slots[code],
            slots=slots[code],
        )
        for code, tool in sorted(file.apertures.items())
    ]
    diameters = [t.diameter_mm for t in tools if t.hits or t.slots]
    return DrillInfo(
        tools=tools,
        total_hits=sum(t.hits for t in tools),
        total_slots=sum(t.slots for t in tools),
        min_diameter_mm=min(diameters, default=None),
        max_diameter_mm=max(diameters, default=None),
    )


def _attribute_info(file: FabFile, limit: int) -> AttributeInfo:
    components: dict[str, ComponentInfo] = {}
    nets: Counter[str] = Counter()
    functions: Counter[str] = Counter()
    for o in file.objects:
        nets.update(o.nets)
        if function := o.aperture_attributes.get(".AperFunction"):
            functions[",".join(function)] += 1
        if not o.component:
            continue
        part = components.setdefault(o.component, ComponentInfo(refdes=o.component, objects=0))
        part.objects += 1
        if footprint := o.attributes.get(".CFtp"):
            part.footprint = footprint[0]
        if turn := o.attributes.get(".CRot"):
            try:
                angle = float(turn[0])
            except ValueError:
                angle = math.nan
            part.rotation = angle if math.isfinite(angle) else None
        # In a component layer this flash marks the part's centre.
        if o.aperture_attributes.get(".AperFunction", ("",))[0] == "ComponentMain":
            part.x, part.y = mm(o.position[0]), mm(o.position[1])
    return AttributeInfo(
        file={name: ",".join(values) for name, values in file.attributes.items()},
        components=[components[name] for name in sorted(components)][:limit],
        component_count=len(components),
        nets=[NetInfo(name=name, objects=nets[name]) for name in sorted(nets)][:limit],
        net_count=len(nets),
        aperture_functions=dict(functions.most_common(limit)),
    )


def _source_text(found: FabSet, source: SourceRange) -> str:
    file = member(found, source.file, "source.file")
    if not 0 <= source.to_line - source.from_line < 500:
        raise invalid("Ask for 1 to 500 lines, first to last.", "line_range", field="source")
    if file.type == "unknown":
        raise invalid(f"{file.name} is not a fabrication file.", "unknown_type", field="source")
    return "\n".join(file.text.split("\n")[source.from_line - 1 : source.to_line])


def _query(found: FabSet, query: QueryPoint) -> list[QueryHit]:
    if (query.file is None) == (query.layer is None):
        raise invalid("Give either file or layer.", "one_of", field="query_point")
    if query.file is not None:
        files = [member(found, query.file, "query_point.file")]
    else:
        files = [f for f in found.drawn if f.layer.kicad_layer == query.layer]
        if not files:
            raise invalid(
                f"No file of the set holds {query.layer}.",
                "file_not_in_set",
                field="query_point.layer",
                candidates=sorted(
                    {f.layer.kicad_layer for f in found.drawn if f.layer.kicad_layer}
                ),
            )
    point, reach = (query.x, query.y), query.radius
    hits: list[tuple[float, QueryHit]] = []
    for file in files:
        for index, o in enumerate(file.objects):
            box = o.box
            if box is None or not (
                box[0] - reach <= point[0] <= box[2] + reach
                and box[1] - reach <= point[1] <= box[3] + reach
            ):
                continue
            if (distance := o.distance_to(point)) <= reach:
                hits.append((distance, _hit(found, file, index, o)))
    return [hit for _, hit in sorted(hits, key=lambda item: item[0])]


def _hit(found: FabSet, file: FabFile, index: int, o: FabObject) -> QueryHit:
    return QueryHit(
        object_id=f"{found.key(file)}#{index}",
        kind=o.kind,
        file=file.path,
        aperture=o.aperture.code if o.aperture else None,
        polarity="dark" if o.dark else "clear",
        x=mm(o.anchor[0]),
        y=mm(o.anchor[1]),
        net=", ".join(o.nets) or None,
        component=o.component,
        pin=o.pin,
        line=o.line,
    )


def _distance(found: FabSet, query: Distance) -> DistanceInfo:
    start, end = query.from_, query.to
    ids = query.from_object, query.to_object
    if start and end and ids == (None, None):
        centre = math.dist((start.x, start.y), (end.x, end.y))
        return DistanceInfo(centre_mm=round(centre, 6), edge_mm=None)
    if None in ids or start or end:
        raise invalid("Give from and to, or from_object and to_object.", "one_of", field="distance")
    a, b = (_object(found, name) for name in ids if name is not None)
    centre, edge = math.dist(a.anchor, b.anchor), a.edge_distance(b)
    return DistanceInfo(centre_mm=round(centre, 6), edge_mm=mm(edge))


def _object(found: FabSet, name: str) -> FabObject:
    file_name, _, index = name.rpartition("#")
    file = found.find(file_name)
    if file is None or not index.isdecimal() or int(index) >= len(file.objects):
        raise invalid(
            f"There is no object {name!r} in the set.", "unknown_object", field="distance"
        )
    return file.objects[int(index)]


# --- compare_gerbers -------------------------------------------------------------------------


class FilePair(ToolInput):
    a: str
    b: str


class CompareGerbersInput(ToolInput):
    set_a: GerberSet
    set_b: GerberSet
    pairing: Literal["auto", "explicit"] = Field(
        "auto", description="auto pairs by layer function, then by file name."
    )
    pairs: list[FilePair] | None = Field(None, min_length=1, description="For explicit pairing.")
    align: Literal["none", "origin", "bbox"] = Field(
        "none", description="bbox moves B so that its board outline starts where A's does."
    )
    tolerance: float = Field(0.005, ge=0, le=1, description="mm; narrower differences are ignored.")
    ignore_attributes: bool = Field(
        True, description="false also compares the nets, components and pins of the objects."
    )
    diff_images: str | None = Field(
        None, description="Directory for one PNG per differing layer: A red, B blue, XOR yellow."
    )
    dpi: int = Field(600, ge=100, le=2400)


class LayerComparison(Record):
    a_file: str | None
    b_file: str | None
    function: str | None
    status: Literal["identical", "different", "only_in_a", "only_in_b"]
    xor_area_mm2: float | None = None
    a_area_mm2: float | None = None
    b_area_mm2: float | None = None
    diff_bbox: BBox | None = None
    diff_regions: int | None = None
    attribute_changes: dict[str, list[Json]] | None = None


class HoleInfo(Record):
    x: float
    y: float
    d: float
    end: dict[str, float] | None = Field(None, description="Other end of a slot.")


class ResizedHole(Record):
    x: float
    y: float
    from_d: float
    to_d: float


class DrillComparison(Record):
    a_file: str
    b_file: str
    status: Literal["identical", "different"]
    added: list[HoleInfo]
    removed: list[HoleInfo]
    moved: list[dict[str, HoleInfo | float]] = Field(description="Each with from, to and d.")
    diameter_changed: list[ResizedHole]
    counts: dict[str, int]


class Alignment(Record):
    """How far B lies from A; B was moved back by this before the comparison."""

    offset_x: float
    offset_y: float


class CompareGerbersOutput(ToolOutput):
    identical: bool
    layers: list[LayerComparison]
    drills: list[DrillComparison]
    alignment: Alignment
    images: list[str] | None = None


async def compare_gerbers(args: CompareGerbersInput, ctx: ToolContext) -> CompareGerbersOutput:
    output, images = await asyncio.to_thread(_compare, args, ctx)
    if args.diff_images is not None:
        output.images = [str(path) for path in images]
        for path, data in images.items():
            atomic_write(path, data)
    return output


def _compare(
    args: CompareGerbersInput, ctx: ToolContext
) -> tuple[CompareGerbersOutput, dict[Path, bytes]]:
    folder = None
    if args.diff_images is not None:
        folder = output_path(args.diff_images, ctx.settings, kind="directory", field="diff_images")
    a, b = (load(s, ctx.settings, ctx.warn) for s in (args.set_a, args.set_b))
    for name, found in (("A", a), ("B", b)):
        for file in found.files:
            if file.error:
                message = f"Set {name}: {file.name} stops at line {file.error.line}: "
                ctx.warn("parse_error", message + file.error.message)
    pairs = _pairs(args, a, b)
    dx, dy = _offset(a, b) if args.align == "bbox" else (0.0, 0.0)

    layers: list[LayerComparison] = []
    drills: list[DrillComparison] = []
    images: dict[Path, bytes] = {}
    for left, right in pairs:
        one = left or right
        assert one is not None
        if left is None or right is None:
            status = "only_in_a" if left else "only_in_b"
            layers.append(
                LayerComparison(
                    a_file=left and left.path,
                    b_file=right and right.path,
                    function=one.layer.function,
                    status=status,
                )
            )
        elif left.is_drill:
            drills.append(_compare_drills(left, right, (dx, dy), args.tolerance))
        else:
            right_image = shifted(right.image, -dx, -dy)
            difference = gerber_view.layer_difference(left.image, right_image, args.tolerance)
            changes = {} if args.ignore_attributes else gerber_view.attribute_changes(left, right)
            layers.append(
                LayerComparison(
                    a_file=left.path,
                    b_file=right.path,
                    function=left.layer.function,
                    status="different" if difference or changes else "identical",
                    xor_area_mm2=round(area(difference), 6),
                    a_area_mm2=round(area(left.image), 6),
                    b_area_mm2=round(area(right.image), 6),
                    diff_bbox=bbox(box_of(difference)),
                    diff_regions=region_count(difference),
                    attribute_changes={k: v[:MAX_LISTED] for k, v in changes.items()} or None,
                )
            )
            if folder and difference:
                image = _difference_image((left.image, right_image, difference), args.dpi)
                images[folder / f"{a.key(left).replace('/', '_')}-diff.png"] = image
    broken = any(f.error for f in (*a.files, *b.files))
    same = all(item.status == "identical" for item in (*layers, *drills))
    if broken and same:
        ctx.warn("incomplete", "Some files could only be read in part, so this is not proven.")
    return (
        CompareGerbersOutput(
            identical=same and not broken,
            layers=layers,
            drills=drills,
            alignment=Alignment(offset_x=mm(dx), offset_y=mm(dy)),
        ),
        images,
    )


def _pairs(
    args: CompareGerbersInput, a: FabSet, b: FabSet
) -> list[tuple[FabFile | None, FabFile | None]]:
    if args.pairing == "auto":
        if args.pairs is not None:
            raise invalid("pairs needs pairing: explicit.", "pairs_unused", field="pairs")
        return gerber_view.pair_files(a.drawn, b.drawn)
    if args.pairs is None:
        raise invalid("Explicit pairing needs pairs.", "pairs_missing", field="pairs")
    pairs: list[tuple[FabFile | None, FabFile | None]] = []
    for pair in args.pairs:
        left, right = member(a, pair.a, "pairs"), member(b, pair.b, "pairs")
        if left.is_drill != right.is_drill or not (left.is_drill or left.is_gerber):
            raise invalid(f"{left.name} and {right.name} are not files of one kind.", "pair_kind")
        pairs.append((left, right))
    return pairs


def _offset(a: FabSet, b: FabSet) -> tuple[float, float]:
    """B's minimum corner minus A's, taken from the board outlines when both sets have one."""
    outlines = [join_boxes(f.box for f in s.drawn if f.layer.group == "profile") for s in (a, b)]
    left, right = outlines if all(outlines) else (a.box, b.box)
    if left is None or right is None:
        return 0.0, 0.0
    # Whole nanometres, so that equal sets match exactly after the shift.
    return round(right[0] - left[0], 6), round(right[1] - left[1], 6)


def _compare_drills(
    a: FabFile, b: FabFile, offset: tuple[float, float], tolerance: float
) -> DrillComparison:
    def hole(h: gerber_view.Hole) -> HoleInfo:
        (x, y), last = h.points[0], h.points[-1]
        end = {"x": mm(last[0]), "y": mm(last[1])} if len(h.points) > 1 else None
        return HoleInfo(x=mm(x), y=mm(y), d=mm(h.diameter), end=end)

    found = gerber_view.drill_difference(
        gerber_view.holes(a), gerber_view.holes(b, -offset[0], -offset[1]), tolerance
    )
    counts = {
        "added": len(found.added),
        "removed": len(found.removed),
        "moved": len(found.moved),
        "diameter_changed": len(found.diameter_changed),
    }
    return DrillComparison(
        a_file=a.path,
        b_file=b.path,
        status="different" if any(counts.values()) else "identical",
        added=[hole(h) for h in found.added[:MAX_LISTED]],
        removed=[hole(h) for h in found.removed[:MAX_LISTED]],
        moved=[
            {"from": hole(old), "to": hole(new), "d": mm(old.diameter)}
            for old, new in found.moved[:MAX_LISTED]
        ],
        diameter_changed=[
            ResizedHole(
                x=mm(old.points[0][0]),
                y=mm(old.points[0][1]),
                from_d=mm(old.diameter),
                to_d=mm(new.diameter),
            )
            for old, new in found.diameter_changed[:MAX_LISTED]
        ],
        counts=counts,
    )


def _difference_image(images: tuple[Paths, Paths, Paths], dpi: int) -> bytes:
    box = join_boxes(map(box_of, images))
    assert box is not None
    size = gerber_view.pixel_size(box, dpi)
    colours = (gerber_view.DIFF_A, gerber_view.DIFF_B, gerber_view.DIFF_XOR)
    opacities = (0.6, 0.6, 1.0)
    shapes = [
        gerber_view.Shape(name, colour, paths, opacity)
        for name, colour, paths, opacity in zip("AB^", colours, images, opacities, strict=True)
    ]
    return svg_to_png(gerber_view.to_svg(shapes, box, size, background=(0, 0, 0)), *size)


# --- render_gerbers --------------------------------------------------------------------------


class RenderLayer(ToolInput):
    file: str
    color: str | None = Field(None, description="CSS colour: #rrggbb, rgb(r, g, b) or a name.")
    visible: bool = True
    opacity: float = Field(1.0, ge=0, le=1)


class SketchMode(ToolInput):
    """Draw outlines instead of fills."""

    flashes: bool = Field(False, description="Also drilled holes.")
    draws: bool = False
    regions: bool = False


class DimInactive(ToolInput):
    active: str = Field(description="The file that keeps its full opacity.")
    factor: float = Field(0.3, ge=0, le=1)


class Highlight(ToolInput):
    """Objects that match every given value are drawn in white, the others dimmed."""

    component: str | None = None
    net: str | None = None
    aperture_attribute: str | None = Field(None, description="Such as ViaPad or Conductor.")

    def matches(self, o: FabObject) -> bool:
        wanted = self.aperture_attribute
        return (
            (self.component is None or o.component == self.component)
            and (self.net is None or self.net in o.nets)
            and (
                wanted is None
                or any(wanted in (v[0], ",".join(v)) for v in o.aperture_attributes.values() if v)
            )
        )


class CropRegion(ToolInput):
    x1: float
    y1: float
    x2: float
    y2: float


class RenderGerbersInput(GerberSet):
    layers: list[RenderLayer] | None = Field(
        None, min_length=1, description="Files to draw, last on top. Default: all, in stack order."
    )
    output: str = Field(description="Image file, or a directory with one_file_per_layer.")
    format: Literal["png", "svg", "pdf"] = "png"
    one_file_per_layer: bool = False
    dpi: int = Field(600, ge=50, le=2400, description="For png.")
    sketch_mode: SketchMode | None = None
    mirror: bool = Field(False, description="View from the bottom.")
    dim_inactive: DimInactive | None = None
    highlight: Highlight | None = None
    background: str = Field("#000000", description="CSS colour, or transparent for png and svg.")
    negative_objects: Literal["background", "ghost"] = Field(
        "background", description="ghost draws clear objects in grey instead of cutting them out."
    )
    region: CropRegion | None = Field(None, description="Crop, in mm and the files' own axes.")
    overwrite: bool = True


class OutputFile(Record):
    path: str
    bytes: int


class SourceInfo(Record):
    path: str | None = Field(description="Directory, job file or archive; null for a file list.")
    revision: str = Field(description="Changes when any file of the set changes.")


class RenderGerbersOutput(ToolOutput):
    output: str
    files: list[OutputFile]
    source: SourceInfo
    kicad_cli: None = None
    format: Literal["png", "svg", "pdf"]
    size_px: dict[str, int] | None = None
    bbox_mm: BBox
    layers_drawn: list[str]
    highlighted_objects: Annotated[int, Field(ge=0)]


async def render_gerbers(args: RenderGerbersInput, ctx: ToolContext) -> RenderGerbersOutput:
    output, files = await asyncio.to_thread(_render, args, ctx)
    for path, data in files.items():
        atomic_write(path, data, must_not_exist=not args.overwrite)
    return output


def _colour(text: str, field: str) -> gerber_view.Colour:
    try:
        return gerber_view.parse_colour(text)
    except ValueError as exc:
        raise invalid(f"{exc}.", "bad_colour", field=field) from exc


def _render(
    args: RenderGerbersInput, ctx: ToolContext
) -> tuple[RenderGerbersOutput, dict[Path, bytes]]:
    target = output_path(
        args.output, ctx.settings, kind="directory" if args.one_file_per_layer else "file"
    )
    background = None
    if args.background != "transparent":
        background = _colour(args.background, "background")
    elif args.format == "pdf":
        raise invalid("A PDF page cannot be transparent.", "pdf_transparent", field="background")
    found = load(args, ctx.settings, ctx.warn)
    for file in found.files:
        if file.error:
            message = f"{file.name} is drawn up to line {file.error.line}: {file.error.message}"
            ctx.warn("parse_error", message)

    chosen = args.layers or [
        RenderLayer(file=found.key(f), color=None, opacity=1)
        for f in sorted(found.drawn, key=gerber_view.stack_order)
    ]
    layers = [(member(found, entry.file, "layers"), entry) for entry in chosen]
    for file, _ in layers:
        if not (file.is_gerber or file.is_drill):
            raise invalid(f"{file.name} holds nothing to draw.", "unknown_type", field="layers")
    active = member(found, args.dim_inactive.active, "dim_inactive") if args.dim_inactive else None
    sketch = args.sketch_mode or SketchMode(flashes=False)
    kinds = {
        *(("flash", "drill_hit") if sketch.flashes else ()),
        *(("draw", "arc") if sketch.draws else ()),
        *(("region",) if sketch.regions else ()),
    }
    matches = _highlighter(args.highlight, found)

    shapes: list[tuple[FabFile, list[gerber_view.Shape]]] = []
    for file, entry in layers:
        if not entry.visible:
            continue
        faded = args.dim_inactive.factor if args.dim_inactive and file is not active else 1.0
        colour = _colour(entry.color, "layers") if entry.color else gerber_view.default_colour(file)
        drawn = gerber_view.layer_shapes(
            file,
            colour,
            entry.opacity * faded,
            sketch=frozenset(kinds),
            ghost=args.negative_objects == "ghost",
            highlighted=matches,
        )
        shapes.append((file, drawn))
    box = found.box
    if args.region:
        r = args.region
        box = min(r.x1, r.x2), min(r.y1, r.y2), max(r.x1, r.x2), max(r.y1, r.y2)
    if box is None or box[0] >= box[2] or box[1] >= box[3]:
        raise invalid("There is nothing to draw in this area.", "nothing_to_draw")
    size = gerber_view.pixel_size(box, args.dpi) if args.format == "png" else None

    if args.one_file_per_layer:
        names = [(f"{found.key(file).replace('/', '_')}.{args.format}", s) for file, s in shapes]
        pictures = {target / name: content for name, content in names}
    else:
        pictures = {target: [shape for _, content in shapes for shape in content]}
    if not args.overwrite and (taken := [str(p) for p in pictures if p.exists()]):
        raise OkmError(
            ErrorKind.CONFLICT, "The output already exists.", reason="output_exists", paths=taken
        )

    def draw(content: list[gerber_view.Shape]) -> bytes:
        options: Json = {"background": background, "mirror": args.mirror}
        if args.format == "pdf":
            return gerber_view.to_pdf(content, box, **options)
        svg = gerber_view.to_svg(content, box, size, **options)
        return svg_to_png(svg, *size) if size else svg.encode("utf-8")

    files = {path: draw(content) for path, content in pictures.items()}
    highlighted = sum(map(matches, (o for f, _ in shapes for o in f.objects))) if matches else 0
    if matches and not highlighted:
        ctx.warn("nothing_highlighted", "No drawn object has the highlighted attributes.")
    kind = source_kinds(args)[0]
    root = (
        None
        if kind == "files"
        else str(existing(getattr(args, kind), ctx.settings, folder=kind == "directory"))
    )
    return (
        RenderGerbersOutput(
            output=str(target),
            files=[OutputFile(path=str(p), bytes=len(files[p])) for p in sorted(files)],
            source=SourceInfo(
                path=root,
                revision=file_revision(
                    "".join(file_revision(f.data) for f in found.files).encode()
                ),
            ),
            format=args.format,
            size_px={"width": size[0], "height": size[1]} if size else None,
            bbox_mm=cast(BBox, bbox(box)),
            layers_drawn=[found.key(file) for file, _ in shapes],
            highlighted_objects=highlighted,
        ),
        files,
    )


def _highlighter(highlight: Highlight | None, found: FabSet) -> Callable[[FabObject], bool] | None:
    if highlight is None:
        return None
    if not any((highlight.component, highlight.net, highlight.aperture_attribute)):
        raise invalid("highlight needs a component, net or aperture_attribute.", "one_of")
    if not any(o.attributes or o.aperture_attributes for f in found.files for o in f.objects):
        raise invalid("No file of the set has X2 attributes.", "no_attributes", field="highlight")
    return highlight.matches


TOOLSET = Toolset(
    name="gerber",
    domain="export_manufacturing",
    description="Inspect, compare and render Gerber and drill files, without KiCad.",
    tools=(
        ToolSpec(
            name="inspect_gerbers",
            title="Inspect Gerber files",
            description=(
                "Report what Gerber (RS-274X, X2), Excellon drill and Gerber job files hold: "
                "layer, units, extents, object counts, and on request apertures, nets and "
                "components, areas, source lines, the objects near a point and distances. "
                "All values are in mm in the files' own axes, where Y points up, so a KiCad "
                "board position (x, y) is (x, -y) here unless the export used another origin. "
                "Parameters of macro apertures are as written in the file."
            ),
            input=InspectGerbersInput,
            output=InspectGerbersOutput,
            handler=inspect_gerbers,
        ),
        ToolSpec(
            name="compare_gerbers",
            title="Compare Gerber sets",
            description=(
                "Compare two sets of Gerber and drill files layer by layer and hole by hole, and "
                "say whether they make the same board. Dates and other header text are ignored. "
                "With diff_images it also writes a PNG per differing layer."
            ),
            input=CompareGerbersInput,
            output=CompareGerbersOutput,
            handler=compare_gerbers,
        ),
        ToolSpec(
            name="render_gerbers",
            title="Render Gerber files",
            description=(
                "Draw Gerber and drill files as a PNG, SVG or PDF (at true scale), with layer "
                "colours, mirroring, outlines, dimming and highlighting by net or component."
            ),
            input=RenderGerbersInput,
            output=RenderGerbersOutput,
            handler=render_gerbers,
            mode_class="export",
            access="write-file",
        ),
    ),
)
