# SPDX-License-Identifier: Apache-2.0
from __future__ import annotations

import math

import pytest

from open_kicad_mcp.errors import OkmError
from open_kicad_mcp.kicad.board.artwork import Artwork, import_svg, svg_outlines
from open_kicad_mcp.kicad.board.geometry import polygon_area


def draw(body: str, attributes: str = "", *, width: float = 10, filled: bool = True) -> Artwork:
    svg = f'<svg xmlns="http://www.w3.org/2000/svg" {attributes}>{body}</svg>'
    return import_svg(svg, at=(0, 0), width=width, filled=filled)


def area(art: Artwork) -> float:
    return sum(abs(polygon_area(p)) for p in art.polygons)


def test_scaling_and_position() -> None:
    svg = '<svg><rect x="7" y="9" width="100" height="50"/></svg>'
    box = import_svg(svg, at=(10, 10), width=20, filled=True).box
    assert (box.x_min, box.y_min, box.x_max, box.y_max) == (10, 10, 30, 20)


def test_letter_o_keeps_its_hole() -> None:
    outer, inner = "M0 0H10V10H0Z", "M3 3H7V7H3Z"
    art = draw(f'<path fill-rule="evenodd" d="{outer}{inner}"/>')
    assert (len(art.polygons), art.holes, area(art)) == (1, 1, pytest.approx(84))
    # The same direction fills the hole under the default rule; the opposite one does not.
    assert area(draw(f'<path d="{outer}{inner}"/>')) == pytest.approx(100)
    assert area(draw(f'<path d="{outer}M3 3V7H7V3Z"/>')) == pytest.approx(84)
    outlines = draw(f'<path fill-rule="evenodd" d="{outer}{inner}"/>', filled=False)
    assert (len(outlines.polygons), outlines.holes) == (2, 1)


def test_many_holes_and_an_island() -> None:
    holes = "".join(f"M{x} {y}h1v1h-1z" for x in (1, 3, 5, 7) for y in (1, 3, 5, 7))
    art = draw(f'<path fill-rule="evenodd" d="M0 0H10V10H0Z{holes}M1.2 1.2h.5v.5h-.5z"/>')
    assert (len(art.polygons), art.holes) == (2, 16)
    assert area(art) == pytest.approx(100 - 16 + 0.25, abs=1e-5)


def test_curves_are_smooth() -> None:
    circle = draw('<circle cx="3" cy="4" r="5"/>')
    assert len(circle.polygons[0]) == 36
    cubic = draw('<path d="M0 0C0 10 10 10 10 0Z"/>')
    assert len(cubic.polygons[0]) >= 16
    assert cubic.box.height == pytest.approx(7.5, abs=0.02)
    half = math.pi * 25 / 2
    # Packed arc flags, and relative smooth curves.
    assert area(draw('<path d="M0 0a5 5 0 0110 0z"/>')) == pytest.approx(half, rel=0.01)
    assert draw('<path d="M0 0q5 5 10 0t10 0v9h-20z"/>', width=20).box.width == 20


def test_transforms_and_units() -> None:
    art = draw(
        '<g transform="translate(5) scale(2)"><rect width="5" height="5" '
        'transform="rotate(90 2.5 2.5)"/></g><rect width="1" height="1"/>',
        width=15,
    )
    assert (art.box.width, art.box.height) == (15, 10)
    tall = draw(
        '<rect width="10" height="10"/>',
        'width="20mm" height="1in" viewBox="0 0 10 10" preserveAspectRatio="none"',
    )
    assert tall.box.height == pytest.approx(12.7)


def test_what_is_left_out_is_counted() -> None:
    art = draw(
        '<rect width="4" height="4"/><text>x</text><image href="a.png"/>'
        '<path d="M0 0L9 9" fill="none" stroke="red"/>'
        '<g display="none"><rect width="99" height="9"/></g>'
        '<rect width="99" height="9" style="visibility: hidden"/>'
        '<defs><rect width="99" height="9"/></defs>'
    )
    assert (len(art.polygons), art.skipped, art.strokes_not_drawn) == (1, 4, 1)
    assert art.box.width == 10


@pytest.mark.parametrize(
    ("svg", "reason"),
    [
        ("<svg><rect", "svg_parse_error"),
        ("<html/>", "svg_parse_error"),
        ('<!DOCTYPE svg [<!ENTITY a "b">]><svg/>', "svg_parse_error"),
        ('<svg><rect width="5" height="5" display="none"/></svg>', "no_drawable_shapes"),
        ('<svg><path d="M3 0V9"/></svg>', "svg_zero_size"),
        ('<svg><path d="M0 0H9"/></svg>', "no_valid_polygons_after_scaling"),
    ],
)
def test_refusals(svg: str, reason: str) -> None:
    with pytest.raises(OkmError) as caught:
        import_svg(svg, at=(0, 0), width=10, filled=True)
    assert caught.value.reason == reason


def test_outlines_keep_strokes_and_open_paths() -> None:
    svg = (
        '<svg xmlns="http://www.w3.org/2000/svg" width="20mm" height="10mm" viewBox="0 0 20 10">'
        '<g transform="translate(1 1)">'
        '<path d="M0 0 L5 0 L5 5 Z" fill="none" stroke="black"/>'
        '<polyline points="10 0 12 3" fill="none" stroke="black"/>'
        '<rect x="0" y="0" width="1" height="1" style="display:none"/>'
        "</g></svg>"
    )
    found = svg_outlines(svg)
    unit = 96 / 25.4  # viewBox units are millimetres here
    assert [closed for _, closed in found.paths] == [True, False]
    (x, y), *_ = found.paths[0][0]
    assert (x, y) == (pytest.approx(unit), pytest.approx(unit))
    assert found.paths[1][0][-1] == (pytest.approx(13 * unit), pytest.approx(4 * unit))
    assert (found.skipped, found.has_stylesheet) == (1, False)
