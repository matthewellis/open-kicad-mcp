# SPDX-License-Identifier: Apache-2.0
"""``gap`` with a limit looks sides up through a grid; it must agree with the exact distance."""

from __future__ import annotations

import math
import random

import pytest

from open_kicad_mcp.kicad.board.connectivity import _NEAR_MM, TOUCH_MM, Island
from open_kicad_mcp.kicad.board.contact import Stroke, gap
from open_kicad_mcp.kicad.sexpr import parse


def _blob(rng: random.Random, cx: float, cy: float, sides: int) -> Stroke:
    """A star-shaped filled polygon with many short sides, like a zone fill."""
    points = []
    for i in range(sides):
        angle = math.tau * i / sides
        r = 5 + rng.uniform(-1.5, 1.5)
        points.append((cx + r * math.cos(angle), cy + r * math.sin(angle)))
    return Stroke(tuple(points), 0.0, filled=True)


def _track(rng: random.Random) -> Stroke:
    a = (rng.uniform(-20, 20), rng.uniform(-20, 20))
    b = (a[0] + rng.uniform(-15, 15), a[1] + rng.uniform(-15, 15))
    return Stroke((a, b), rng.uniform(0.05, 0.5))


@pytest.mark.parametrize("seed", range(40))
def test_limited_gap_agrees_with_the_exact_one(seed: int) -> None:
    rng = random.Random(seed)
    fill = _blob(rng, rng.uniform(-3, 3), rng.uniform(-3, 3), rng.choice((40, 300, 2000)))
    others = [
        (_track(rng),),
        (_blob(rng, rng.uniform(-12, 12), rng.uniform(-12, 12), rng.choice((30, 500))),),
        (Stroke(((rng.uniform(-12, 12), rng.uniform(-12, 12)),), rng.uniform(0.1, 1)),),
    ]
    for shape in others:
        exact = gap(shape, (fill,))
        for limit in (1e-2, 0.5, 3.0):
            found = gap(shape, (fill,), limit)
            if exact <= limit:
                assert found == pytest.approx(exact, abs=1e-9), (seed, limit)
            else:
                assert found > limit, (seed, limit)


def test_a_long_side_next_to_a_dense_fill() -> None:
    """A track much longer than the fill's sides, ending inside a notch, still touches."""
    rng = random.Random(7)
    fill = _blob(rng, 0, 0, 3000)
    track = (Stroke(((-40.0, 0.0), (0.0, 0.0)), 0.1),)
    assert gap(track, (fill,), 0.01) <= 0
    far = (Stroke(((-40.0, 30.0), (40.0, 30.0)), 0.1),)
    assert gap(far, (fill,), 0.01) > 0.01


@pytest.mark.parametrize("seed", range(20))
def test_contains_agrees_with_inside(seed: int) -> None:
    from open_kicad_mcp.kicad.board.contact import inside

    rng = random.Random(seed)
    fill = _blob(rng, 0, 0, rng.choice((40, 500, 3000)))
    for _ in range(300):
        p = (rng.uniform(-8, 8), rng.uniform(-8, 8))
        assert fill.contains(p) == inside(p, fill.points), (seed, p)
    for x, y in fill.points[:50]:  # on the border: either answer, but the same one
        assert fill.contains((x, y)) == inside((x, y), fill.points)


def _touches_every_hole(island: Island, shape: tuple[Stroke, ...]) -> bool:
    """Island.touches as it was before holes were looked up by box: every hole is tried."""
    if gap(shape, island.area, _NEAR_MM) > TOUCH_MM:
        return False
    edges = island.edges
    if edges and gap(shape, edges, _NEAR_MM) <= TOUCH_MM:
        return True
    first = shape[0].points[0]
    return not any(hole.contains(first) for hole in island.hole_areas)


def _square(cx: float, cy: float, half: float) -> list[tuple[float, float]]:
    return [
        (cx - half, cy - half),
        (cx + half, cy - half),
        (cx + half, cy + half),
        (cx - half, cy + half),
    ]


@pytest.mark.parametrize("seed", range(10))
def test_island_with_many_holes_touches_as_before(seed: int) -> None:
    """A fill pierced by hundreds of holes, as around a field of vias, against random copper."""
    rng = random.Random(seed)
    outer = [(-20.0, -20.0), (20.0, -20.0), (20.0, 20.0), (-20.0, 20.0)]
    holes = [
        _square(x + rng.uniform(-0.3, 0.3), y + rng.uniform(-0.3, 0.3), rng.uniform(0.2, 0.7))
        for x in range(-18, 19, 2)
        for y in range(-18, 19, 2)
    ]
    island = Island(parse("(zone)").root, None, "F.Cu", outer, holes)
    shapes = [(_track(rng),) for _ in range(150)]
    shapes += [
        (Stroke(((rng.uniform(-21, 21), rng.uniform(-21, 21)),), rng.uniform(0.05, 0.4)),)
        for _ in range(300)
    ]
    shapes += [
        (Stroke(((x + 0.0, y + 0.0),), 0.1),) for x in range(-18, 19, 4) for y in range(-18, 19, 4)
    ]
    results = [island.touches(shape) for shape in shapes]
    assert results == [_touches_every_hole(island, shape) for shape in shapes]
    assert True in results
    assert False in results
