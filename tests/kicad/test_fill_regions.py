# SPDX-License-Identifier: Apache-2.0
"""Stored zone fills with many holes are split into regions quickly and correctly."""

from __future__ import annotations

import time

from open_kicad_mcp.kicad.board.artwork import (
    _fracture,  # pyright: ignore[reportPrivateUsage]
    _regions,  # pyright: ignore[reportPrivateUsage]
)
from open_kicad_mcp.kicad.board.zones import filled_regions
from open_kicad_mcp.kicad.sexpr import parse

Ring = list[tuple[int, int]]


def _octagon(cx: int, cy: int, r: int) -> Ring:
    """Clockwise, as a hole runs against its outer edge."""
    d = r * 41 // 100
    return [(cx - d, cy + r), (cx + d, cy + r), (cx + r, cy + d), (cx + r, cy - d),
            (cx + d, cy - r), (cx - d, cy - r), (cx - r, cy - d), (cx - r, cy + d)]  # fmt: skip


def _fill(holes_across: int) -> Ring:
    """One ring with a grid of holes joined to the edge by cuts, as KiCad stores a fill."""
    size = holes_across * 1_000_000
    outer = [(0, 0), (size, 0), (size, size), (0, size)]
    holes = [
        _octagon(500_000 + i * 1_000_000, 500_000 + j * 1_000_000, 300_000)
        for i in range(holes_across)
        for j in range(holes_across)
    ]
    return _fracture(outer, holes)


def _canonical(regions: object) -> list[tuple[tuple[tuple[int, int], ...], list[tuple]]]:
    def ring(r: list[tuple[float, float]]) -> tuple[tuple[int, int], ...]:
        points = [(round(x * 1e6), round(y * 1e6)) for x, y in r]
        first = points.index(min(points))
        return tuple(points[first:] + points[:first])

    assert isinstance(regions, list)
    return sorted((ring(outer), sorted(map(ring, holes))) for outer, holes in regions)


def _zone(ring: Ring) -> str:
    points = " ".join(f"(xy {x / 1e6} {y / 1e6})" for x, y in ring)
    return f'(zone (net 0) (layer "F.Cu") (filled_polygon (layer "F.Cu") (pts {points})))'


def test_a_large_fill_keeps_its_holes() -> None:
    # 2025 holes, over 22000 corners: one union of this ring took about 30 s.
    ring = _fill(45)
    assert len(ring) > 22000
    started = time.perf_counter()
    regions = filled_regions(parse(_zone(ring)).root)["F.Cu"]
    took = time.perf_counter() - started
    assert len(regions) == 1
    assert len(regions[0][1]) == 2025
    assert took < 10, took


def test_the_split_gives_the_same_regions_as_one_union() -> None:
    ring = _fill(24)  # 576 holes, above the corner count where the fill is split
    assert len(ring) > 5000
    direct = [
        (
            [(x / 1e6, y / 1e6) for x, y in outer],
            [[(x / 1e6, y / 1e6) for x, y in h] for h in holes],
        )
        for outer, holes in _regions([ring], even_odd=False)
    ]
    split = filled_regions(parse(_zone(ring)).root)["F.Cu"]
    assert _canonical(split) == _canonical(direct)
