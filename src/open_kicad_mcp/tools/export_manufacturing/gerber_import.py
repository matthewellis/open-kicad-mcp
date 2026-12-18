# SPDX-License-Identifier: Apache-2.0
"""``import_gerbers_to_board``: a new KiCad board from Gerber and drill files (A-GBR-07).

Gerber axes have Y up and KiCad's have Y down, so every Y is negated. Positions are otherwise
kept, so a set that KiCad exported comes back where it was.
"""

from __future__ import annotations

import math
import os
import tempfile
from collections import Counter
from collections.abc import Iterable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

from pydantic import Field

from open_kicad_mcp.errors import ErrorKind, OkmError
from open_kicad_mcp.handles import file_revision
from open_kicad_mcp.kicad import cli, drc
from open_kicad_mcp.kicad.board import routing
from open_kicad_mcp.kicad.board.access import BoardEdit
from open_kicad_mcp.kicad.board.model import BoardDoc
from open_kicad_mcp.kicad.documents import blank_board, new_uuid
from open_kicad_mcp.kicad.gerber import FabFile, FabSet
from open_kicad_mcp.kicad.gerber_geometry import NM, FabObject, Paths, Segment, clip, signed_area
from open_kicad_mcp.kicad.safety import write_document
from open_kicad_mcp.kicad.sexpr import Node, build, sym
from open_kicad_mcp.server import ToolContext
from open_kicad_mcp.settings import resolve_path
from open_kicad_mcp.toolsets import Record, ToolOutput

from .gerber import GerberSet, load

#: Flashes and drill hits closer than this are one hole (A-GBR-07 step 4).
MATCH_MM = 0.005
EDGE_WIDTH_MM = 0.05
#: Ring added around an unmatched hole that becomes a via.
VIA_RING_MM = 0.15
_TECH = (
    "F.Adhes", "B.Adhes", "F.Paste", "B.Paste", "F.SilkS", "B.SilkS", "F.Mask", "B.Mask",
    "Dwgs.User", "Cmts.User", "Eco1.User", "Eco2.User", "Edge.Cuts", "Margin", "F.CrtYd",
    "B.CrtYd", "F.Fab", "B.Fab",
)  # fmt: skip
#: The names that people and other tools use for KiCad 9 and 10's own names.
_ALIASES = {
    "F.Silkscreen": "F.SilkS",
    "B.Silkscreen": "B.SilkS",
    "F.Courtyard": "F.CrtYd",
    "B.Courtyard": "B.CrtYd",
    "F.Adhesive": "F.Adhes",
    "B.Adhesive": "B.Adhes",
    "User.Drawings": "Dwgs.User",
    "User.Comments": "Cmts.User",
    "User.Eco1": "Eco1.User",
    "User.Eco2": "Eco2.User",
}


class ImportGerbersInput(GerberSet):
    output: str = Field(description="A new .kicad_pcb. It must not exist.")
    layer_map: dict[str, str] | None = Field(
        None,
        description='File name to KiCad layer, e.g. {"top.gtl": "F.Cu"}. Default: from each '
        "file's layer function. Files with no layer are skipped and listed.",
    )
    copper_layers: int | None = Field(
        None, ge=2, le=32, description="Default: from the job file or the mapped copper files."
    )
    flashes_as: Literal["vias", "pads", "graphics"] = "vias"
    draws_as: Literal["tracks", "graphics"] = "tracks"
    regions_as: Literal["graphics", "zones"] = "graphics"
    use_net_attributes: bool = True
    drill_unmatched: Literal["npth", "via", "skip"] = "npth"
    target_version: Literal["10", "9"] = "10"


class Created(Record):
    tracks: int = 0
    arcs: int = 0
    vias: int = 0
    footprints: int = 0
    graphics: int = 0
    zones: int = 0
    holes: int = 0


class Skipped(Record):
    file: str
    reason: str


class Approximation(Record):
    kind: str
    count: int
    reason: str


class ImportGerbersOutput(ToolOutput):
    output: str
    revision: str
    changed: bool = True
    layer_map_used: dict[str, str]
    created: Created
    skipped: list[Skipped]
    approximations: list[Approximation]


def _invalid(field: str, message: str, reason: str, **extra: Any) -> OkmError:
    return OkmError(ErrorKind.INVALID_ARGUMENT, message, field=field, reason=reason, **extra)


# Layers -----------------------------------------------------------------------------------------


def _inner_index(layer: str) -> int | None:
    if layer.startswith("In") and layer.endswith(".Cu") and layer[2:-3].isdigit():
        return int(layer[2:-3])
    return None


def _is_copper(layer: str) -> bool:
    return layer.endswith(".Cu")


def _layer_map(args: ImportGerbersInput, found: FabSet) -> tuple[dict[FabFile, str], list[Skipped]]:
    given = dict(args.layer_map or {})
    mapped: dict[FabFile, str] = {}
    skipped: list[Skipped] = []
    for file in found.files:
        if not file.is_gerber:
            if not file.is_drill and file.type != "gerber_job":
                skipped.append(Skipped(file=found.key(file), reason="not_a_gerber_or_drill_file"))
            continue
        key = next((k for k in (file.path, file.name, found.key(file)) if k in given), None)
        layer = given.pop(key) if key is not None else file.layer.kicad_layer
        if file.error is not None:
            skipped.append(Skipped(file=found.key(file), reason="unreadable"))
            continue
        if not layer:
            skipped.append(Skipped(file=found.key(file), reason="no_layer"))
            continue
        layer = _ALIASES.get(layer, layer)
        if layer not in _TECH and not _is_copper(layer):
            raise _invalid(
                "layer_map", f"{layer!r} is not a KiCad layer.", "unknown_layer", file=file.name
            )
        if _is_copper(layer) and layer not in ("F.Cu", "B.Cu") and _inner_index(layer) is None:
            raise _invalid("layer_map", f"{layer!r} is not a KiCad layer.", "unknown_layer")
        mapped[file] = layer
    if given:
        raise _invalid(
            "layer_map",
            "layer_map names files that are not in the set: " + ", ".join(sorted(given)),
            "file_not_in_set",
            candidates=[found.key(f) for f in found.files],
        )
    copper = [layer for layer in mapped.values() if _is_copper(layer)]
    if twice := sorted({c for c in copper if copper.count(c) > 1}):
        raise _invalid(
            "layer_map",
            f"Two files are mapped to {', '.join(twice)}.",
            "copper_layer_twice",
            layers=twice,
        )
    return mapped, skipped


def _copper_count(args: ImportGerbersInput, found: FabSet, layers: Iterable[str]) -> int:
    inner = [i for layer in layers if (i := _inner_index(layer)) is not None]
    needed = max(inner, default=0) + 2
    needed += needed % 2
    if args.copper_layers is not None:
        if args.copper_layers % 2:
            raise _invalid("copper_layers", "copper_layers must be even.", "odd_layer_count")
        if args.copper_layers < needed:
            raise _invalid(
                "copper_layers",
                f"The mapped inner layers need at least {needed} copper layers.",
                "too_few_copper_layers",
                needed=needed,
            )
        return args.copper_layers
    specs = (found.job or {}).get("GeneralSpecs", {})
    number = specs.get("LayerNumber") if isinstance(specs, dict) else None
    if isinstance(number, int) and 2 <= number <= 32:
        number += number % 2
        return max(number, needed)
    return needed


# Geometry ---------------------------------------------------------------------------------------


def _k(point: tuple[float, float]) -> tuple[float, float]:
    """A Gerber point in KiCad's axes."""
    return round(point[0], 6) + 0.0, round(-point[1], 6) + 0.0


def _paths_k(paths: Paths) -> list[list[tuple[float, float]]]:
    return [[(x / NM, -y / NM) for x, y in path] for path in paths]


def _round_flash(obj: FabObject) -> float | None:
    aperture = obj.aperture
    if aperture is None or aperture.template != "C" or not aperture.params:
        return None
    scale = math.sqrt(abs(obj.matrix[0] * obj.matrix[3] - obj.matrix[1] * obj.matrix[2]))
    return aperture.params[0] * scale


@dataclass
class Hit:
    file: FabFile
    position: tuple[float, float]
    diameter: float
    plated: bool | None
    used: bool = False


def _hits(found: FabSet, approx: Counter[tuple[str, str]]) -> list[Hit]:
    hits: list[Hit] = []
    for file in found.files:
        if not file.is_drill:
            continue
        for obj in file.objects:
            if obj.kind != "drill_hit" or obj.aperture is None:
                continue
            if obj.contours:
                approx["slot", "routed slots are not imported"] += 1
                continue
            tool = obj.aperture.code
            plated = file.plated.get(tool)
            if plated is None:
                plated = {"plated": True, "nonplated": False}.get(file.layer.fields[0].lower())
            hits.append(Hit(file, obj.position, obj.aperture.params[0], plated))
    return hits


def _flash_at(file: FabFile, point: tuple[float, float]) -> FabObject | None:
    return next(
        (
            o for o in file.objects
            if o.kind == "flash" and o.dark and math.dist(o.position, point) <= MATCH_MM
        ),
        None,
    )  # fmt: skip


def _component_pad(obj: FabObject) -> bool:
    """X2 says the flash is a component's pad, not a via."""
    function = (obj.aperture_attributes.get(".AperFunction") or ("",))[0]
    return function.lower().endswith("pad") and function.lower() != "viapad"


def _hit_at(hits: list[Hit], point: tuple[float, float]) -> Hit | None:
    return next((h for h in hits if not h.used and math.dist(h.position, point) <= MATCH_MM), None)


# Building ---------------------------------------------------------------------------------------


@dataclass
class Builder:
    board: BoardDoc
    edit: BoardEdit
    nets: bool
    created: Created = field(default_factory=Created)
    approx: Counter[tuple[str, str]] = field(default_factory=Counter[tuple[str, str]])
    parts: int = 0

    def net(self, obj: FabObject) -> str | None:
        if not self.nets:
            return None
        names = obj.nets
        if len(names) > 1:
            self.approx["net", "an object on several nets keeps the first"] += 1
        return names[0] if names else None

    def track(self, segment: Segment, width: float, layer: str, net: str | None) -> None:
        if segment.centre is not None and abs(segment.sweep) >= 2 * math.pi - 1e-9:
            self.approx["arc", "a full-circle draw became a circle graphic"] += 1
            self.circle(segment, width, layer)
            return
        facts: dict[str, Any] = {
            "start": _k(segment.start),
            "end": _k(segment.end),
            "width": width,
            "layer": layer,
            "net": net,
        }
        if segment.centre is None:
            routing.create(self.edit, "track", facts)
            self.created.tracks += 1
        else:
            routing.create(self.edit, "arc", {**facts, "mid": _k(segment.midpoint)})
            self.created.arcs += 1

    def line(self, segment: Segment, width: float, layer: str) -> None:
        if segment.centre is not None and abs(segment.sweep) >= 2 * math.pi - 1e-9:
            self.circle(segment, width, layer)
            return
        facts: dict[str, Any] = {"start": _k(segment.start), "end": _k(segment.end)}
        facts |= {"layer": layer, "width": width}
        if segment.centre is None:
            self.edit.create("line", facts)
        else:
            self.edit.create("arc", {**facts, "mid": _k(segment.midpoint)})
        self.created.graphics += 1

    def circle(self, segment: Segment, width: float, layer: str) -> None:
        assert segment.centre is not None
        facts = {"center": _k(segment.centre), "radius": segment.radius, "fill": False}
        self.edit.create("circle", {**facts, "layer": layer, "width": width})
        self.created.graphics += 1

    def polygons(self, paths: Paths, layer: str, why: str | None = None) -> None:
        """Filled graphic polygons. A polygon with holes keeps its outline only."""
        outlines = [p for p in paths if signed_area(p) > 0]
        holes = len(paths) - len(outlines)
        if holes:
            self.approx["polygon_hole", "graphic polygons have no holes; holes were dropped"] += 1
        for points in _paths_k(outlines):
            if len(points) >= 3:
                facts = {"points": points, "layer": layer, "width": 0, "fill": True}
                self.edit.create("poly", facts)
                self.created.graphics += 1
        if why:
            self.approx["flash_polygon", why] += 1

    def via(self, at: tuple[float, float], diameter: float, drill: float, net: str | None) -> None:
        facts = {"position": _k(at), "diameter": diameter, "drill": drill, "net": net}
        routing.create(self.edit, "via", {**facts, "start_layer": "F.Cu", "end_layer": "B.Cu"})
        self.created.vias += 1

    def zone(self, paths: Paths, layer: str, net: str | None) -> None:
        polygons = _paths_k(paths)
        outlines = [p for p, raw in zip(polygons, paths, strict=True) if signed_area(raw) > 0]
        cutouts = [p for p, raw in zip(polygons, paths, strict=True) if signed_area(raw) <= 0]
        for outline in outlines:
            node = routing.create(
                self.edit,
                "zone",
                {"layers": [layer], "net": net, "outline": outline, "cutouts": cutouts},
            )
            # The stored fill is the region itself; KiCad keeps it until a refill.
            for points in (outline, *cutouts):
                pts = build("pts", *(build("xy", x, y) for x, y in points))
                node.append(build("filled_polygon", build("layer", layer), pts))
            fill = node.find("fill")
            if fill is not None:
                fill.insert(0, sym("yes"))
            self.created.zones += 1
            cutouts = []  # holes go with the first outline only

    def footprint(
        self,
        at: tuple[float, float],
        lib_id: str,
        pad: Node,
        prefix: str,
        attr: tuple[str, ...],
    ) -> None:
        self.parts += 1
        reference = f"{prefix}{self.parts}"
        layer = "F.Cu"
        node = build(
            "footprint",
            lib_id,
            build("layer", layer),
            build("uuid", new_uuid()),
            build("at", *_k(at)),
            _field("Reference", reference, "F.SilkS", hidden=True),
            _field("Value", lib_id.rpartition(":")[2], "F.Fab", hidden=True),
            build("attr", *(sym(a) for a in attr)),
            pad,
        )
        self.edit.add(node)
        self.created.footprints += 1

    def pad(self, kind: str, shape: str, size: tuple[float, float], layers: list[str],
            net: str | None, drill: float | None = None) -> Node:  # fmt: skip
        pad = build(
            "pad",
            "1" if kind != "np_thru_hole" else "",
            sym(kind),
            sym(shape),
            build("at", 0, 0),
            build("size", round(size[0], 6), round(size[1], 6)),
            build("drill", round(drill, 6)) if drill else None,
            build("layers", *layers),
        )
        if net:
            rows = {n.get(1): n.get(0) for n in self.board.root.find_all("net")}
            pad.append(build("net", int(rows[net] or 0), net) if rows else build("net", net))
        pad.append(build("uuid", new_uuid()))
        return pad


def _field(name: str, value: str, layer: str, *, hidden: bool) -> Node:
    effects = build("effects", build("font", build("size", 1, 1), build("thickness", 0.15)))
    return build(
        "property",
        name,
        value,
        build("at", 0, 0, 0),
        build("layer", layer),
        build("hide", sym("yes")) if hidden else None,
        build("uuid", new_uuid()),
        effects,
    )


_PAD_SHAPES = {"C": "circle", "R": "rect", "O": "oval"}


def _pad_shape(obj: FabObject) -> tuple[str, tuple[float, float]] | None:
    aperture = obj.aperture
    if aperture is None or aperture.template not in _PAD_SHAPES or obj.matrix[1] or obj.matrix[2]:
        return None
    params = aperture.params
    size = (params[0], params[0]) if aperture.template == "C" else (params[0], params[1])
    scale = abs(obj.matrix[0])
    return _PAD_SHAPES[aperture.template], (size[0] * scale, size[1] * abs(obj.matrix[3]))


def _clear_paths(file: FabFile) -> Paths:
    return [p for o in file.objects if not o.dark for p in o.paths]


def _copper(builder: Builder, file: FabFile, layer: str, args: ImportGerbersInput,
            via_points: list[tuple[float, float]]) -> None:  # fmt: skip
    clear = _clear_paths(file)
    for obj in file.objects:
        if not obj.dark:
            if obj.kind != "region":
                builder.approx["clear", "clear objects cannot remove copper; kept out"] += 1
            continue
        net = builder.net(obj)
        if obj.kind == "flash":
            if any(math.dist(obj.position, p) <= MATCH_MM for p in via_points):
                continue  # part of a via
            shape = _pad_shape(obj)
            if args.flashes_as == "pads" and shape is not None:
                pad = builder.pad("smd", shape[0], shape[1], [layer], net)
                code = obj.aperture.code if obj.aperture else 0
                builder.footprint(obj.position, f"gerber_import:D{code}", pad, "GBR_", ("smd",))
            else:
                why = None
                if args.flashes_as == "pads":
                    why = "apertures with no pad shape became filled polygons"
                builder.polygons(obj.paths, layer, why)
        elif obj.kind in ("draw", "arc"):
            aperture = obj.aperture
            round_ = aperture is not None and aperture.template == "C" and aperture.params
            if not round_:
                builder.approx["draw", "draws with a non-round aperture became polygons"] += 1
                builder.polygons(obj.paths, layer)
                continue
            assert aperture is not None
            width = aperture.params[0]
            for segment in obj.contours[0] if obj.contours else ():
                if args.draws_as == "tracks":
                    if segment.centre is None and segment.start == segment.end:
                        builder.polygons(obj.paths, layer)
                        continue
                    builder.track(segment, width, layer, net)
                else:
                    builder.line(segment, width, layer)
        elif obj.kind == "region":
            paths = clip("difference", obj.paths, clear) if clear else obj.paths
            if args.regions_as == "zones":
                builder.zone(paths, layer, net)
            else:
                builder.polygons(paths, layer)


def _other(builder: Builder, file: FabFile, layer: str) -> None:
    for obj in file.objects:
        if not obj.dark:
            builder.approx["clear", "clear objects cannot remove copper; kept out"] += 1
            continue
        aperture = obj.aperture
        round_ = aperture is not None and aperture.template == "C" and aperture.params
        if obj.kind in ("draw", "arc") and round_:
            assert aperture is not None
            for segment in obj.contours[0] if obj.contours else ():
                if segment.centre is None and segment.start == segment.end:
                    builder.polygons(obj.paths, layer)
                else:
                    builder.line(segment, aperture.params[0], layer)
        else:
            builder.polygons(obj.paths, layer)


def _outline(builder: Builder, file: FabFile) -> None:
    for obj in file.objects:
        aperture = obj.aperture
        round_ = aperture is not None and aperture.template == "C" and aperture.params
        width = (aperture.params[0] if aperture and round_ else 0) or EDGE_WIDTH_MM
        for contour in obj.contours:
            for segment in contour:
                builder.line(segment, width, "Edge.Cuts")
        if obj.kind == "flash":
            builder.approx["profile_flash", "flashes on the profile layer were left out"] += 1


# The tool ---------------------------------------------------------------------------------------


async def import_gerbers_to_board(
    args: ImportGerbersInput, ctx: ToolContext
) -> ImportGerbersOutput:
    target = resolve_path(args.output, ctx.settings)
    if target.suffix != ".kicad_pcb":
        raise _invalid("output", "Expected a new .kicad_pcb file.", "unsupported_extension")
    if target.exists() or target.is_symlink():
        raise OkmError(
            ErrorKind.CONFLICT,
            f"{target.name} exists. This tool only makes new boards.",
            reason="target_exists",
            paths=[str(target)],
        )
    found = load(args, ctx.settings, ctx.warn)
    for file in found.files:
        if file.error is not None:
            ctx.warn("parse_error", f"{file.name}: {file.error.message}")
    mapped, skipped = _layer_map(args, found)
    if not mapped:
        raise _invalid("layer_map", "No file could be given a KiCad layer.", "nothing_mapped")
    copper_count = _copper_count(args, found, mapped.values())
    major = int(args.target_version)

    names: list[str] = []
    if args.use_net_attributes:
        names = sorted({n for f in mapped for o in f.objects for n in o.nets})
    document = blank_board(major=major, copper_layers=copper_count)
    if major <= 9:
        tail = document.root.find("embedded_fonts")
        assert tail is not None
        for number, name in enumerate(names, start=1):
            document.root.insert_before(tail, build("net", number, name))
    board = BoardDoc.parse(document.to_bytes(), file_revision, path=str(target))
    builder = Builder(board, BoardEdit(board, live=False), args.use_net_attributes)
    approx = builder.approx
    hits = _hits(found, approx)

    # 1. The outline.
    profile = [f for f, layer in mapped.items() if layer == "Edge.Cuts"]
    for file in profile:
        _outline(builder, file)
    if not profile:
        box = found.box
        if box is None:
            raise _invalid("files", "The files draw nothing.", "empty_set")
        corners = [(box[0], box[1]), (box[2], box[1]), (box[2], box[3]), (box[0], box[3])]
        for a, b in zip(corners, [*corners[1:], corners[0]], strict=True):
            builder.line(Segment(a, b), EDGE_WIDTH_MM, "Edge.Cuts")
        ctx.warn(
            "no_profile_layer", "No file is the board outline; the extent of all files was used."
        )

    # 2. Plated holes with a flash on each outer copper layer: vias, or through-hole pads.
    outer = {layer: f for f, layer in mapped.items() if layer in ("F.Cu", "B.Cu")}
    via_points: list[tuple[float, float]] = []
    if args.flashes_as != "graphics" and outer:
        first = outer.get("F.Cu") or next(iter(outer.values()))
        others = [f for f in outer.values() if f is not first]
        for obj in first.objects:
            if obj.kind != "flash" or not obj.dark:
                continue
            hit = _hit_at(hits, obj.position)
            if hit is None or hit.plated is False:
                continue
            stack = [obj, *(_flash_at(f, obj.position) for f in others)]
            flashes = [o for o in stack if o is not None]
            if len(flashes) < len(stack):
                continue
            sizes = [_round_flash(o) for o in flashes]
            if args.flashes_as == "vias" and not _component_pad(obj) and None not in sizes:
                hit.used = True
                via_points.append(obj.position)
                diameter = max(s for s in sizes if s is not None)
                builder.via(obj.position, diameter, hit.diameter, builder.net(obj))
                continue
            shape = _pad_shape(obj)
            if shape is None:
                continue  # left to the layers as graphics
            if any(_pad_shape(o) != shape for o in flashes[1:]):
                builder.approx["pad_stack", "a pad's shape on the first outer layer was used"] += 1
            hit.used = True
            via_points.append(obj.position)
            pad = builder.pad(
                "thru_hole", shape[0], shape[1], ["*.Cu", "*.Mask"], builder.net(obj), hit.diameter
            )
            code = obj.aperture.code if obj.aperture else 0
            builder.footprint(
                obj.position, f"gerber_import:D{code}", pad, "GBR_", ("through_hole",)
            )

    # 3. Copper and the other layers.
    for file, layer in mapped.items():
        if layer == "Edge.Cuts":
            continue
        # A mask file is negative by convention: what it draws are openings, as in KiCad.
        if file.layer.negative and not layer.endswith(".Mask"):
            approx["negative_file", "a negative file was imported as drawn"] += 1
        if _is_copper(layer):
            _copper(builder, file, layer, args, via_points)
        else:
            _other(builder, file, layer)

    # 4. Holes that no via took.
    for hit in hits:
        if hit.used:
            continue
        if args.drill_unmatched == "skip":
            skipped.append(Skipped(file=found.key(hit.file), reason=f"hole at {_k(hit.position)}"))
        elif args.drill_unmatched == "via":
            builder.via(hit.position, hit.diameter + 2 * VIA_RING_MM, hit.diameter, None)
        else:
            d = hit.diameter
            pad = builder.pad("np_thru_hole", "circle", (d, d), ["*.Cu", "*.Mask"], None, d)
            builder.footprint(
                hit.position, f"gerber_import:Hole_{d:g}mm", pad, "H", ("exclude_from_pos_files",)
            )
            builder.created.holes += 1

    data = board.document.to_bytes()
    # 5. KiCad must be able to load it, before it is written.
    await _check_loads(data, target, major, ctx)
    revision = write_document(target, data, lock_dir=ctx.settings.lock_dir, must_not_exist=True)
    return ImportGerbersOutput(
        output=str(target),
        revision=revision,
        layer_map_used={found.key(f): layer for f, layer in mapped.items()},
        created=builder.created,
        skipped=skipped,
        approximations=[
            Approximation(kind=kind, count=count, reason=reason)
            for (kind, reason), count in sorted(approx.items())
        ],
    )


async def _check_loads(data: bytes, target: Path, major: int, ctx: ToolContext) -> None:
    try:
        runner = ctx.kicad.cli_runner()
        version = await cli.CliProbe(runner.path).major()
    except OkmError:
        ctx.warn("not_validated", "No kicad-cli was found, so KiCad did not load the new board.")
        return
    if version < major:
        ctx.warn(
            "not_validated",
            f"The board is in the KiCad {major} format, which this kicad-cli cannot read.",
        )
        return
    with tempfile.TemporaryDirectory(prefix="okm-import-") as folder:
        copy = Path(os.path.realpath(folder)) / target.name
        copy.write_bytes(data)
        try:
            await drc.check_board(runner, copy, parity=False, refill=False)
        except OkmError as exc:
            raise OkmError(
                ErrorKind.EXTERNAL_TOOL_FAILED,
                f"KiCad could not load the board that was built: {exc.message}",
                reason="board_not_loadable",
                tool="kicad-cli",
            ) from exc
