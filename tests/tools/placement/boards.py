# SPDX-License-Identifier: Apache-2.0
"""Small boards for the placement tests, written from a list of parts."""

from __future__ import annotations

import itertools
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, replace
from pathlib import Path

from open_kicad_mcp.kicad.board.footprint_model import flip, place
from open_kicad_mcp.kicad.board.geometry import Point
from open_kicad_mcp.kicad.documents import blank_board, blank_project
from open_kicad_mcp.kicad.formats import inspect
from open_kicad_mcp.kicad.sexpr import Node, build, sym
from tests.fixtures.generator import _uid as uid  # pyright: ignore[reportPrivateUsage]


@dataclass(frozen=True)
class Pad:
    number: str
    x: float
    y: float
    net: str = ""
    size: tuple[float, float] = (0.8, 0.8)
    drill: float = 0
    shape: str = "rect"


@dataclass(frozen=True)
class Part:
    reference: str
    x: float
    y: float
    pads: tuple[Pad, ...] = ()
    #: Width and height of a centred courtyard, or its corners; None leaves it out.
    courtyard: tuple[float, float] | Sequence[Point] | None = (3.0, 1.5)
    value: str = "x"
    rotation: float = 0
    back: bool = False
    locked: bool = False
    path: str | None = None
    extra: tuple[Node, ...] = ()
    #: The sheet path, such as /ch1/, and the sheet's file.
    sheet: str | None = None
    sheet_file: str = "ch.kicad_sch"
    #: Library and footprint name; default test:<reference>.
    footprint: str | None = None
    classes: tuple[str, ...] = ()

    def moved(self, x: float, y: float, **changes: object) -> Part:
        return replace(self, x=x, y=y, **changes)  # type: ignore[arg-type]


def two(reference: str, x: float, y: float, a: str = "", b: str = "", **more: object) -> Part:
    """A two-pin chip part, pads 1.6 mm apart."""
    pads = (Pad("1", -0.8, 0, a), Pad("2", 0.8, 0, b))
    return Part(reference, x, y, pads, **more)  # type: ignore[arg-type]


def soic(reference: str, x: float, y: float, nets: dict[str, str], **more: object) -> Part:
    """Eight pins: 1 to 4 down the left side, 5 to 8 up the right."""
    at = [(-2.7, -1.905 + 1.27 * i) for i in range(4)]
    at += [(2.7, 1.905 - 1.27 * i) for i in range(4)]
    pads = tuple(
        Pad(str(n), px, py, nets.get(str(n), ""), (1.5, 0.6)) for n, (px, py) in enumerate(at, 1)
    )
    return Part(reference, x, y, pads, **{"courtyard": (7.4, 5.4), **more})  # type: ignore[arg-type]


def bga(reference: str, x: float, y: float, n: int = 6, pitch: float = 0.8, **more: object) -> Part:
    """An n x n grid with a net on every pad that is not in the outer ring."""
    pads: list[Pad] = []
    for row in range(n):
        for column in range(n):
            name = f"{'ABCDEFGHJK'[row]}{column + 1}"
            inner = 0 < row < n - 1 and 0 < column < n - 1
            at = ((column - (n - 1) / 2) * pitch, (row - (n - 1) / 2) * pitch)
            pads.append(Pad(name, *at, f"N_{name}" if inner else "", (0.4, 0.4), 0, "circle"))
    size = n * pitch + 1
    return Part(reference, x, y, tuple(pads), **{"courtyard": (size, size), **more})  # type: ignore[arg-type]


def stroke(width: float = 0.05) -> Node:
    return build("stroke", build("width", width), build("type", sym("solid")))


def courtyard_ring(points: Iterable[Point], key: str, layer: str = "F.CrtYd") -> list[Node]:
    """One closed ring drawn as lines."""
    ring = list(points)
    return [
        build(
            "fp_line",
            build("start", *a),
            build("end", *b),
            stroke(),
            build("layer", layer),
            build("uuid", uid(key, layer, i)),
        )
        for i, (a, b) in enumerate(zip(ring, [*ring[1:], ring[0]], strict=True))
    ]


def rectangle(w: float, h: float) -> list[Point]:
    return [(-w / 2, -h / 2), (w / 2, -h / 2), (w / 2, h / 2), (-w / 2, h / 2)]


def _is_size(courtyard: object) -> bool:
    return isinstance(courtyard, tuple) and isinstance(courtyard[0], int | float)  # pyright: ignore[reportUnknownArgumentType]


def _footprint(part: Part, net: object) -> Node:
    key = part.reference
    body: list[Node] = []
    for i, (name, value, y, layer) in enumerate(
        (("Reference", part.reference, -2.0, "F.Fab"), ("Value", part.value, 2.0, "F.Fab"))
    ):
        font = build("font", build("size", 0.5, 0.5), build("thickness", 0.08))
        body.append(
            build(
                "property",
                name,
                value,
                build("at", 0, y, 0),
                build("layer", layer),
                build("uuid", uid(key, "text", i)),
                build("effects", font),
            )
        )
    if part.classes:
        body.append(build("component_classes", *(build("class", c) for c in part.classes)))
    if part.path is not None:
        body.append(build("path", part.path))
    if part.sheet is not None:
        body += [build("sheetname", part.sheet), build("sheetfile", part.sheet_file)]
    body.append(build("attr", sym("smd")))
    if part.courtyard is not None:
        ring = rectangle(*part.courtyard) if _is_size(part.courtyard) else part.courtyard  # type: ignore[misc]
        body += courtyard_ring(ring, key)  # type: ignore[arg-type]
    body += [node.copy() for node in part.extra]
    for i, pad in enumerate(part.pads):
        layers = ("*.Cu", "*.Mask") if pad.drill else ("F.Cu", "F.Mask", "F.Paste")
        body.append(
            build(
                "pad",
                pad.number,
                sym("thru_hole" if pad.drill else "smd"),
                sym(pad.shape),
                build("at", pad.x, pad.y),
                build("size", *pad.size),
                build("drill", pad.drill) if pad.drill else None,
                build("layers", *layers),
                net(pad.net) if pad.net else None,  # type: ignore[operator]
                build("uuid", uid(key, "pad", i)),
            )
        )
    node = build(
        "footprint",
        part.footprint or f"test:{part.reference}",
        build("locked", True) if part.locked else None,
        build("layer", "F.Cu"),
        build("uuid", uid(key)),
        build("at", 0, 0),
        *body,
    )
    if part.back:
        flip(node, 0)
    place(node, (part.x, part.y), part.rotation)
    return node


def rule_area(points: Iterable[Point], layers: Sequence[str] = ("F.Cu",), **kinds: bool) -> Node:
    """A keep-out area. ``footprints=True`` forbids footprints, and so on."""
    ring = list(points)
    return build(
        "zone",
        build("net", 0),
        build("net_name", ""),
        build("layers", *layers),
        build("uuid", uid("area", *ring)),
        build("hatch", sym("edge"), 0.5),
        build("connect_pads", build("clearance", 0)),
        build("min_thickness", 0.25),
        build("filled_areas_thickness", False),
        build(
            "keepout",
            *(
                build(kind, sym("not_allowed" if kinds.get(kind) else "allowed"))
                for kind in ("tracks", "vias", "pads", "copperpour", "footprints")
            ),
        ),
        build("placement", build("enabled", False), build("sheetname", "")),
        build("fill", build("thermal_gap", 0.5), build("thermal_bridge_width", 0.5)),
        build("polygon", build("pts", *(build("xy", *p) for p in ring))),
    )


def outline(x1: float, y1: float, x2: float, y2: float, radius: float = 0) -> Node:
    return build(
        "gr_rect",
        build("start", x1, y1),
        build("end", x2, y2),
        stroke(),
        build("fill", False),
        build("layer", "Edge.Cuts"),
        build("uuid", uid("outline")),
        build("radius", radius) if radius else None,
    )


def track(net: str, *points: Point, layer: str = "F.Cu", width: float = 0.2) -> list[Node]:
    return [
        build(
            "segment",
            build("start", *a),
            build("end", *b),
            build("width", width),
            build("layer", layer),
            build("net", net),
            build("uuid", uid("track", net, layer, a, b)),
        )
        for a, b in itertools.pairwise(points)
    ]


def via(net: str, x: float, y: float, size: float = 0.6, drill: float = 0.3) -> Node:
    return build(
        "via",
        build("at", x, y),
        build("size", size),
        build("drill", drill),
        build("layers", "F.Cu", "B.Cu"),
        build("net", net),
        build("uuid", uid("via", net, x, y)),
    )


BOARD = (0.0, 0.0, 50.0, 40.0)
#: Symbol UUIDs inside the channel sheet, the same in every instance, as in KiCad.
SYMBOLS = {"R": uid("sym", "R"), "C": uid("sym", "C"), "U": uid("sym", "U")}


def channel(
    k: int, x: float, y: float, places: dict[str, tuple[float, float, float]] | None = None
) -> list[Part]:
    """Channel ``k`` of a reused sheet ch.kicad_sch: R, C and U at ``x, y`` plus ``places``."""
    sheet = uid("sheet", k)
    where = places or {"R": (0, 0, 0), "C": (0, 4, 90), "U": (6, 2, 0)}
    nets = {
        "R": (f"/ch{k}/IN", f"/ch{k}/MID"),
        "C": (f"/ch{k}/MID", "GND"),
        "U": (f"/ch{k}/MID", f"/ch{k}/OUT", "GND", "VCC"),
    }
    parts: list[Part] = []
    for kind, (dx, dy, turn) in where.items():
        if kind == "U":
            pads = tuple(
                Pad(str(i + 1), -1.5 if i < 2 else 1.5, -0.65 if i % 2 == 0 else 0.65, net)
                for i, net in enumerate(nets["U"])
            )
            size: tuple[float, float] = (4.5, 3.0)
        else:
            pads = (Pad("1", -0.8, 0, nets[kind][0]), Pad("2", 0.8, 0, nets[kind][1]))
            size = (3.0, 1.5)
        parts.append(
            Part(
                f"{kind}{k}01",
                x + dx,
                y + dy,
                pads,
                courtyard=size,
                rotation=turn,
                path=f"/{sheet}/{SYMBOLS[kind]}",
                sheet=f"/ch{k}/",
                footprint=f"test:{kind}",
            )
        )
    return parts


def write_board(
    folder: Path,
    parts: Iterable[Part],
    *,
    major: int = 10,
    edge: tuple[float, float, float, float] | None = BOARD,
    radius: float = 0,
    items: Iterable[Node] = (),
) -> Path:
    """The board ``b.kicad_pcb`` with a project. ``items`` name their nets; 9 gets numbers."""
    doc = blank_board(major=major)
    root = doc.root
    tail = root.find("embedded_fonts")
    assert tail is not None
    listed, others = list(parts), [node.copy() for node in items]
    if edge is not None:
        others.append(outline(*edge, radius))
    numbers: dict[str, int] = {"": 0}
    for name in [p.net for part in listed for p in part.pads]:
        numbers.setdefault(name, len(numbers))
    for node in others:
        if node.head in ("segment", "via"):
            numbers.setdefault(node.value_of("net") or "", len(numbers))
    table = inspect(doc).supports("net_table")
    if table:
        for name, number in numbers.items():
            if name:
                root.insert_before(tail, build("net", number, name))

    def net(name: str) -> Node:
        return build("net", numbers[name], name) if table else build("net", name)

    for part in listed:
        root.insert_before(tail, _footprint(part, net))
    for node in others:
        row = node.find("net")
        if row is not None and node.head in ("segment", "via") and table:
            node.replace(row, build("net", numbers[row.get(0) or ""]))
        if node.head == "zone" and not table:
            for head in ("net", "net_name"):
                old = node.find(head)
                if old is not None:
                    node.remove(old)
        root.insert_before(tail, node)
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / "b.kicad_pcb"
    path.write_bytes(doc.to_bytes())
    path.with_suffix(".kicad_pro").write_bytes(blank_project("b", major=major))
    return path


def routed(k: int = 1, x: float = 10, y: float = 10) -> list[Node]:
    """Channel k's MID and GND tracks, for the default places at x, y."""
    mid = track(f"/ch{k}/MID", (x + 0.8, y), (x + 0.8, y + 1.35), (x + 4.5, y + 1.35))
    gnd = track("GND", (x, y + 3.2), (x, y + 3.8), (x + 8.5, y + 3.8), (x + 8.5, y + 1.35))
    return [
        *mid,
        *gnd,
        *track("GND", (x + 7.5, y + 1.35), (x + 8.5, y + 1.35)),
        via("GND", x + 8.5, y + 3.0),
    ]
