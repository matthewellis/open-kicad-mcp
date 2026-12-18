# SPDX-License-Identifier: Apache-2.0
"""The contact check against KiCad's own DRC, on many pairs of items at chosen distances.

KiCad gives loose tracks and vias the net of whatever they touch when it loads a board, and then
sees no short. So every item here also sits on a tiny pad of its own net.
"""

from __future__ import annotations

import math
import random
from collections.abc import Callable
from pathlib import Path

import pytest

from open_kicad_mcp.kicad.board.contact import CopperMap, contacts, copper_of, gap
from open_kicad_mcp.kicad.sandbox import SandboxInstall
from open_kicad_mcp.kicad.sexpr import Node, build, sym

from .boards import Maker
from .kicad import SHORTS, drc

CELL = 8.0
Place = Callable[[Maker, float, float, random.Random], None]


def pad_case(
    shape: str, *extra: Callable[[], Node], back: bool = False, hole: bool = False
) -> Place:
    def place(made: Maker, x: float, y: float, rng: random.Random) -> None:
        w, h = rng.choice(((1.6, 0.9), (0.8, 1.7), (1.2, 1.2)))
        pad = made.pad(
            "1",
            rng.uniform(-0.5, 0.5),
            rng.uniform(-0.5, 0.5),
            w,
            w if shape == "circle" else h,
            "OTHER",
            *(make() for make in extra),
            shape=shape,
            turn=rng.choice((0, 30, 90, 137.5)),
            back=back,
            kind="thru_hole" if hole else "smd",
            drill=0.4,
        )
        ref = f"P{sum(1 for _ in made.root.nodes())}"
        made.footprint(ref, x, y, [pad], rng.choice((0, 45, 90, 200)), back)

    return place


def custom() -> Node:
    return build(
        "primitives",
        build(
            "gr_poly",
            build("pts", *(build("xy", *p) for p in ((0, 0), (1.4, -0.6), (1.1, 0.9), (0.2, 1.2)))),
            build("width", 0.1),
            build("fill", True),
        ),
        build("gr_line", build("start", 0, 0), build("end", -1.5, 0.4), build("width", 0.3)),
    )


def anchor(made: Maker, x: float, y: float, net: str) -> str:
    """A pad small enough to hide inside a track."""
    pad = made.pad("1", 0, 0, 0.1, 0.1, net, shape="circle")
    return made.footprint(f"A{sum(1 for _ in made.root.nodes())}", x, y, [pad])


def track(made: Maker, x: float, y: float, rng: random.Random) -> None:
    angle = rng.uniform(0, math.pi)
    dx, dy = math.cos(angle), math.sin(angle)
    made.track("OTHER", (x - dx, y - dy), (x + dx, y + dy), width=rng.uniform(0.15, 0.6))
    anchor(made, x - dx, y - dy, "OTHER")


def arc(made: Maker, x: float, y: float, rng: random.Random) -> None:
    made.track("OTHER", (x - 1, y), (x + 1, y), mid=(x, y - rng.uniform(0.3, 1.4)), width=0.3)
    anchor(made, x - 1, y, "OTHER")


def via(made: Maker, x: float, y: float, rng: random.Random) -> None:
    made.via("OTHER", x, y, rng.uniform(0.5, 1.2))
    anchor(made, x, y, "OTHER")


CASES: dict[str, Place] = {
    "rect": pad_case("rect"),
    "circle": pad_case("circle"),
    "oval": pad_case("oval"),
    "roundrect": pad_case("roundrect", lambda: build("roundrect_rratio", 0.25)),
    "chamfer": pad_case(
        "roundrect",
        lambda: build("roundrect_rratio", 0.2),
        lambda: build("chamfer_ratio", 0.3),
        lambda: build("chamfer", sym("top_left"), sym("bottom_right")),
    ),
    "trapezoid": pad_case("trapezoid", lambda: build("rect_delta", 0.3, 0)),
    "trapezoid2": pad_case("trapezoid", lambda: build("rect_delta", 0, 0.4)),
    "custom": pad_case(
        "custom",
        lambda: build("options", build("clearance", sym("outline")), build("anchor", sym("rect"))),
        custom,
    ),
    "through": pad_case("oval", hole=True),
    "track": track,
    "arc": arc,
    "via": via,
}


def approach(made: Maker, x: float, y: float, target: float, rng: random.Random) -> str:
    """Add a track of net MINE whose distance to the copper at (x, y) is ``target``."""
    angle = rng.uniform(0, math.tau)
    out, along = (math.cos(angle), math.sin(angle)), (-math.sin(angle), math.cos(angle))
    everything = CopperMap(made.board)
    there = [c for c in everything.items if math.dist(c.position, (x, y)) < CELL / 2]
    half = rng.uniform(0.4, 1.5)

    def ends(d: float) -> tuple[tuple[float, float], tuple[float, float]]:
        mx, my = x + out[0] * d, y + out[1] * d
        a = (round(mx - along[0] * half, 6), round(my - along[1] * half, 6))
        return a, (round(mx + along[0] * half, 6), round(my + along[1] * half, 6))

    def distance(d: float) -> float:
        key = made.track("MINE", *ends(d))
        node = made.board.item(key)
        assert node is not None
        found = gap(copper_of(made.board, node, everything.copper)[0].shapes["F.Cu"], shape)
        made.root.remove(node)
        return found

    shape = tuple(stroke for c in there for stroke in c.shapes["F.Cu"])
    near, far = 0.0, 3.6
    for _ in range(40):
        middle = (near + far) / 2
        near, far = (middle, far) if distance(middle) < target else (near, middle)
    key = made.track("MINE", *ends(far))
    anchor(made, *ends(far)[0], "MINE")
    return key


@pytest.mark.kicad
async def test_contact_agrees_with_drc(kicad_install: SandboxInstall, tmp_path: Path) -> None:
    """Copper 5 µm into other copper is a short for KiCad and for us; 5 µm away is neither."""
    rng = random.Random(7)
    made = Maker(int(kicad_install.version.split(".")[0]), ("MINE", "OTHER"))
    cells: list[tuple[str, bool]] = []
    ours: set[int] = set()
    for name in CASES:
        for target in (-0.005, 0.005) * 8:
            cell = len(cells)
            x, y = 10 + CELL * (cell % 16), 10 + CELL * (cell // 16)
            CASES[name](made, x, y, rng)
            new = made.board.item(approach(made, x, y, target, rng))
            assert new is not None
            if contacts(made.board, [new]):
                ours.add(cell)
            cells.append((name, target < 0))
    assert ours == {i for i, (_, touching) in enumerate(cells) if touching}
    found = await drc(kicad_install, made.write(tmp_path), tmp_path / "drc")
    theirs: set[int] = set()
    for item in (i for v in found if v.rule in SHORTS for i in v.items):
        assert item.pos is not None
        column, row = round((item.pos.x - 10) / CELL), round((item.pos.y - 10) / CELL)
        theirs.add(column + 16 * row)
    # KiCad measures up to 0.14 mm too much at the round ends of an arc, so it misses shorts.
    missed = {i for i in ours - theirs if cells[i][0] == "arc"}
    assert len(missed) <= 4
    assert {i: cells[i] for i in (theirs ^ ours) - missed} == {}
