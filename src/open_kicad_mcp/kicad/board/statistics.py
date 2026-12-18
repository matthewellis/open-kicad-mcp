# SPDX-License-Identifier: Apache-2.0
"""KiCad's Board Statistics, counted from the board itself (A-INV-PCB-03)."""

from __future__ import annotations

import json
import math
import tempfile
from collections import Counter
from collections.abc import Iterable, Mapping
from pathlib import Path
from typing import Any, cast

import pyclipper as _pyclipper

from ..cli import CliProbe, CliRunner, Output
from ..sexpr import Node
from .contact import Shape, Stroke, graphic_shape, pads_of, track_shape, via_shape, via_span
from .items import point_of, points_of
from .layers import is_back, is_copper
from .model import BoardDoc
from .render import write_copy
from .zones import loop_points

pyclipper = cast(Any, _pyclipper)  # it has no type information
_SCALE = 1e6  # nm
_ARC_ERROR = 0.005 * _SCALE
TIMEOUT_S = 120
Paths = list[list[tuple[int, int]]]


def _rings(shape: Shape) -> Paths:
    rings: Paths = []
    for stroke in shape:
        path = [(round(x * _SCALE), round(y * _SCALE)) for x, y in stroke.points]
        if stroke.filled and not stroke.radius:
            rings.append(path)
            continue
        offset = pyclipper.PyclipperOffset(2.0, _ARC_ERROR)
        kind = pyclipper.ET_CLOSEDPOLYGON if stroke.filled else pyclipper.ET_OPENROUND
        offset.AddPath(path, pyclipper.JT_ROUND, kind)
        rings += offset.Execute(stroke.radius * _SCALE)
    return rings


def _area(subject: Paths, holes: Paths = (), *, even_odd: bool = False) -> float:  # pyright: ignore[reportArgumentType]
    """mm² of the union of ``subject`` less ``holes``."""
    if not subject:
        return 0.0
    clip = pyclipper.Pyclipper()
    clip.AddPaths(subject, pyclipper.PT_SUBJECT, True)
    fill = pyclipper.PFT_EVENODD if even_odd else pyclipper.PFT_NONZERO
    if holes:
        clip.AddPaths(holes, pyclipper.PT_CLIP, True)
        result = clip.Execute(pyclipper.CT_DIFFERENCE, fill, pyclipper.PFT_NONZERO)
    else:
        result = clip.Execute(pyclipper.CT_UNION, fill, fill)
    return abs(sum(pyclipper.Area(ring) for ring in result)) / _SCALE**2


DrillKey = tuple[float, float | None, bool, tuple[str, str]]


def _table(rows: Counter[DrillKey]) -> list[dict[str, Any]]:
    """Drill rows sorted by size: diameter and, for a slot, its length."""
    return [
        {
            "diameter": d,
            "length": length,
            "shape": "round" if length is None else "slot",
            "plated": plated,
            "count": count,
            "layers": list(layers),
        }
        for (d, length, plated, layers), count in sorted(
            rows.items(), key=lambda row: (row[0][0], row[0][1] or 0)
        )
    ]


class Counted:
    """The counts and measures of one board."""

    def __init__(self, board: BoardDoc, *, exclude_footprints_without_pads: bool) -> None:
        self.board = board
        self.copper = board.layers.copper
        self.footprints = [
            f
            for f in board.footprints()
            if not exclude_footprints_without_pads or pads_of(f, self.copper)
        ]
        self.pads = [pad for f in board.footprints() for pad in pads_of(f, self.copper)]
        self.vias = [n for n in board.items() if n.head == "via"]

    # Counts ---------------------------------------------------------------------------------------

    def footprint_counts(self) -> dict[str, int]:
        counts = Counter[str]()
        for footprint in self.footprints:
            side = "back" if is_back(footprint.value_of("layer") or "") else "front"
            row = footprint.find("attr")
            words = {a.raw for a in row.atoms()} if row is not None else set[str]()
            kind = "smd" if "smd" in words else "tht" if "through_hole" in words else "unspecified"
            counts[f"{side}_{kind}"] += 1
        names = [f"{s}_{k}" for s in ("front", "back") for k in ("smd", "tht", "unspecified")]
        return {**{name: counts[name] for name in names}, "total": len(self.footprints)}

    def pad_counts(self) -> dict[str, int]:
        kinds = {"smd": "smd", "thru_hole": "tht", "np_thru_hole": "npth", "connect": "connector"}
        counts = Counter(kinds.get(pad.node.get(1) or "", "smd") for pad in self.pads)
        return {**{name: counts[name] for name in kinds.values()}, "total": len(self.pads)}

    def via_counts(self) -> dict[str, int]:
        def kind(via: Node) -> str:
            words = {a.raw for a in via.atoms()}
            return (
                "micro"
                if "micro" in words
                else "blind_buried"
                if words & {"blind", "buried"}
                else "through"
            )

        counts = Counter(kind(v) for v in self.vias)
        names = ("through", "blind_buried", "micro")
        return {**{name: counts[name] for name in names}, "total": len(self.vias)}

    # Holes ----------------------------------------------------------------------------------------

    def holes(self) -> list[dict[str, Any]]:
        """Every drilled hole: size, shape, plating, layer pair and where it is."""
        found: list[dict[str, Any]] = []
        for pad in self.pads:
            drill = pad.node.find("drill")
            if drill is None or pad.node.get(1) not in ("thru_hole", "np_thru_hole"):
                continue
            oval = drill.get(0) == "oval"
            sizes = [a.value for a in drill.atoms() if a.raw != "oval"]
            width = float(sizes[0]) if sizes else 0.0
            length = float(sizes[1]) if oval and len(sizes) > 1 else width
            found.append(
                {
                    "diameter": min(width, length),
                    "length": max(width, length) if oval and width != length else None,
                    "plated": pad.node.get(1) == "thru_hole",
                    "layers": [self.copper[0], self.copper[-1]],
                    "at": pad.position,
                    "turn": pad.rotation + (90 if length < width else 0),
                }
            )
        for via in self.vias:
            span = via_span(via, self.copper)
            found.append(
                {
                    "diameter": float(via.value_of("drill") or 0),
                    "length": None,
                    "plated": True,
                    "layers": [span[0], span[-1]],
                    "at": point_of(via, "at"),
                    "turn": 0.0,
                }
            )
        return found

    def drill_table(self) -> list[dict[str, Any]]:
        rows = Counter[DrillKey]()
        for hole in self.holes():
            length = hole["length"]
            key = (round(hole["diameter"], 3), length and round(length, 3), hole["plated"])
            rows[(*key, (hole["layers"][0], hole["layers"][1]))] += 1
        return _table(rows)

    def _hole_rings(self) -> Paths:
        rings: Paths = []
        for hole in self.holes():
            (x, y), r = hole["at"], hole["diameter"] / 2
            if hole["length"] is None:
                shape: Shape = (Stroke(((x, y),), r),)
            else:
                half = (hole["length"] - hole["diameter"]) / 2
                a = math.radians(-hole["turn"])
                dx, dy = half * math.cos(a), half * math.sin(a)
                shape = (Stroke(((x - dx, y - dy), (x + dx, y + dy)), r),)
            rings += _rings(shape)
        return rings

    # Measures -------------------------------------------------------------------------------------

    def board_area(self, *, subtract_holes: bool) -> float | None:
        outline = self.board.outline
        if not outline.loops:
            return None
        rings: Paths = []
        for loop in outline.loops:
            points = loop_points(loop, 0.005)
            if len(points) >= 3:
                rings.append([(round(x * _SCALE), round(y * _SCALE)) for x, y in points])
        return _area(rings, self._hole_rings() if subtract_holes else [], even_odd=True)

    def copper_area(self, *, subtract_holes: bool) -> dict[str, float]:
        """The copper of each item, added up as KiCad 10 does: overlaps count twice."""
        items: dict[str, list[Paths]] = {layer: [] for layer in self.copper}
        for pad in self.pads:
            for layer in pad.layers & items.keys():
                items[layer].append(_rings(pad.shape(layer)))
        for node in self.board.items():
            layer = node.value_of("layer") or ""
            if node.head in ("segment", "arc") and layer in items:
                items[layer].append(_rings(track_shape(node)))
            elif node.head == "via":
                for name in via_span(node, self.copper):
                    items[name].append(_rings(via_shape(node, name)))
            elif node.head.startswith("gr_") and layer in items:
                items[layer].append(_rings(graphic_shape(node)))
            elif node.head == "zone":
                for fill in node.find_all("filled_polygon"):
                    if fill.value_of("layer") in items:
                        ring = [(round(x * _SCALE), round(y * _SCALE)) for x, y in points_of(fill)]
                        items[fill.value_of("layer") or ""].append([ring])
        holes = [(_box(ring), ring) for ring in self._hole_rings()] if subtract_holes else []

        def area(rings: Paths) -> float:
            box = _box([p for ring in rings for p in ring])
            near = [ring for hole, ring in holes if _overlap(box, hole)]
            return _area(rings, near)

        return {layer: round(sum(map(area, found)), 3) for layer, found in items.items()}

    def minima(self) -> dict[str, float | None]:
        widths = [
            float(n.value_of("width") or 0)
            for n in self.board.items()
            if n.head in ("segment", "arc")
        ]
        sizes = [float(v.value_of("size") or 0) for v in self.vias]
        drills = [hole["diameter"] for hole in self.holes() if hole["diameter"] > 0]
        return {
            "min_track_width": min(widths, default=None),
            "min_via_diameter": min(sizes, default=None),
            "min_drill": min(drills, default=None),
        }

    def unfilled_zones(self) -> int:
        """Copper zones with no saved fill."""
        return sum(
            1
            for n in self.board.items()
            if n.head == "zone"
            and n.find("keepout") is None
            and any(is_copper(layer) for layer in _zone_layers(n))
            and n.find("filled_polygon") is None
        )


def _box(points: list[tuple[int, int]]) -> tuple[int, int, int, int]:
    xs, ys = [x for x, _ in points], [y for _, y in points]
    return min(xs, default=0), min(ys, default=0), max(xs, default=0), max(ys, default=0)


def _overlap(a: tuple[int, int, int, int], b: tuple[int, int, int, int]) -> bool:
    return a[0] <= b[2] and b[0] <= a[2] and a[1] <= b[3] and b[1] <= a[3]


def _zone_layers(zone: Node) -> list[str]:
    row = zone.find("layers") or zone.find("layer")
    return [a.value for a in row.atoms()] if row is not None else []


def from_kicad_cli(report: Mapping[str, Any]) -> dict[str, Any]:
    """kicad-cli's ``pcb export stats`` JSON, in the tool's terms; lengths in mm."""

    def mm(text: str | None) -> float | None:
        return None if text is None else float(str(text).split()[0])

    board, pads, vias, parts = report["board"], report["pads"], report["vias"], report["components"]
    footprints = {
        f"{side}_{kind}": parts[source][side]
        for side in ("front", "back")
        for kind, source in (("smd", "smd"), ("tht", "tht"), ("unspecified", "unspecified"))
    }
    rows = Counter[DrillKey]()
    for row in report.get("drill_holes", []):
        x, y = mm(row["x_size"]) or 0.0, mm(row["y_size"]) or 0.0
        round_ = row["shape"].lower() == "round" or x == y
        key = (
            round(min(x, y), 3),
            None if round_ else round(max(x, y), 3),
            bool(row["plated"]),
            (row["start_layer"], row["stop_layer"]),
        )
        rows[key] += int(row["count"])
    return {
        "footprints": {**footprints, "total": parts["total"]["total"]},
        "pads": {
            "smd": pads["smd"],
            "tht": pads["through_hole"],
            "npth": pads["npth"],
            "connector": pads["connector"],
            "total": sum(int(v) for v in pads.values()),
        },
        "vias": {
            "through": vias["through"],
            "blind_buried": vias["blind"] + vias["buried"],
            "micro": vias["micro"],
            "total": sum(int(v) for v in vias.values()),
        },
        "board": {
            "width": mm(board.get("width")),
            "height": mm(board.get("height")),
            "area": mm(board.get("area")),
        }
        if board.get("has_outline")
        else None,
        "copper_area": {
            "F.Cu": mm(board.get("front_copper_area")),
            "B.Cu": mm(board.get("back_copper_area")),
        },
        "min_track_width": mm(board.get("min_track_width")),
        "min_drill": mm(board.get("min_drill_diameter")),
        "drill_table": _table(rows),
    }


async def kicad_cli_stats(
    runner: CliRunner, path: Path, board: BoardDoc | None, flags: Iterable[str]
) -> tuple[dict[str, Any], str]:
    """``pcb export stats`` of the saved file, or of ``board`` when given, and the version.

    ``unsupported_capability`` (``cli_pcb_export_stats``) when this kicad-cli has no such command.
    """
    probe = CliProbe(runner.path)
    await probe.require("pcb export stats", "--format")
    output = Output("stats.json")
    arguments = ["pcb", "export", "stats", "--format", "json", "--units", "mm", *flags]
    with tempfile.TemporaryDirectory(prefix="okm-stats-") as folder:
        target = path if board is None else write_copy(board, path, Path(folder))
        result = await runner.run([*arguments, "--output", output, target], timeout_s=TIMEOUT_S)
    report = json.loads(next(iter(result.contents.values())))
    return from_kicad_cli(report), await probe.version()
