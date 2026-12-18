# SPDX-License-Identifier: Apache-2.0
"""Checks against numbers published elsewhere, or derived another way than in the code.

The scenario values in the spec come from the same formulas as the code, so they cannot show that
a formula was copied wrongly. These can.
"""

from __future__ import annotations

import itertools
import math
import random
from typing import Any

import pytest

from open_kicad_mcp.kicad.e_series import E_SERIES
from open_kicad_mcp.tools.calculators import eseries
from open_kicad_mcp.tools.calculators import line_models as models
from open_kicad_mcp.tools.calculators.conductors import ipc2221_area, ipc2221_current
from open_kicad_mcp.tools.calculators.tables import awg_diameter
from tests.helpers import Tools


def near(value: float, percent: float) -> Any:
    return pytest.approx(value, rel=percent / 100)  # pyright: ignore[reportUnknownMemberType]


# M. Steer, Microwave and RF Design (LibreTexts), table 4.1: Z0, then w/h and effective
# permittivity for er = 4, 10 and 11.9.
STEER = [
    (120, (0.290, 2.757), (0.061, 5.982), (0.041, 6.985)),
    (90, (0.646, 2.843), (0.195, 6.150), (0.145, 7.168)),
    (75, (0.976, 2.910), (0.350, 6.286), (0.273, 7.321)),
    (50, (2.056, 3.077), (0.954, 6.679), (0.800, 7.763)),
    (30, (4.364, 3.288), (2.355, 7.298), (2.067, 8.498)),
    (15, (10.361, 3.538), (6.090, 8.126), (5.476, 9.509)),
]


def test_microstrip_against_steers_table() -> None:
    for z0, *columns in STEER:
        for er, (u, er_eff) in zip((4, 10, 11.9), columns, strict=True):
            line = models.microstrip(u, 1, 0, er)
            assert line.z == near(z0, 1), (z0, er)
            assert line.er_eff == near(er_eff, 0.5), (z0, er)


def test_coupled_microstrip_against_steers_example() -> None:
    # Example 5.6.1, read from charts: u = 1, g = 0.5, er = 10.
    line = models.coupled_microstrip(1, 0.5, 1, 0, 10)
    assert line.even.z == near(59, 1)
    assert line.odd.z == near(37, 1)
    assert line.even.er_eff == near(7.28, 0.5)
    assert line.odd.er_eff == near(5.82, 0.5)


def test_stripline_where_the_exact_value_is_known() -> None:
    # k = k' at sech^2 = 1/2, where the ratio of the elliptic integrals is 1.
    width = 2 / math.pi * math.asinh(1)
    assert models.stripline(width, 1, 0, 1).z == near(models.ETA0 / 4, 1e-9)
    assert models.stripline(0.4, 1, 1e-9, 1).z == near(models.stripline(0.4, 1, 0, 1).z, 0.1)


@pytest.mark.parametrize("w", [0.4, 1.0, 2.0])
def test_thick_stripline_against_cohns_wide_strip_formula(w: float) -> None:
    # As published by Rogers Corporation, publication 92-311.
    b, t, er = 1.0, 0.07, 4.3
    x = b / (b - t)
    fringe = (2 * x * math.log(x + 1) - (x - 1) * math.log(x**2 - 1)) / math.pi
    expected = 94.15 / (math.sqrt(er) * (fringe + w / (b - t)))
    assert models.stripline(w, b, t, er).z == near(expected, 0.5)


def test_coupled_stripline_limits() -> None:
    far = models.coupled_stripline(0.3, 20, 1, 2.2)
    assert far.even.z == near(far.single.z, 1e-6)
    assert far.odd.z == near(far.single.z, 1e-6)
    # Two touching strips in the even mode are one strip of twice the width, at twice its Z0.
    touching = models.coupled_stripline(0.3, 1e-9, 1, 2.2)
    assert touching.even.z == near(2 * models.stripline(0.6, 1, 0, 2.2).z, 1e-4)


def test_coplanar_limits() -> None:
    # On a thick substrate half the field is in air: er_eff = (er + 1)/2.
    assert models.cpw(1, 0.5, 1000, 10, grounded=False).er_eff == near(5.5, 0.01)
    # A ground plane far below changes nothing but the thick-substrate case.
    deep, open_ = (models.cpw(1, 0.5, 1000, 10, grounded=g) for g in (True, False))
    assert deep.z == near(open_.z, 0.01)
    # A very wide strip over a close plane is a parallel-plate line: Z0 = eta h/w.
    assert models.cpw(200, 50, 1, 1, grounded=True).z == near(models.ETA0 / 200, 2)
    # k0 = 1/sqrt(2) makes the ratio 1.
    gap = (math.sqrt(2) - 1) / 2
    assert models.cpw(1, gap, 1, 1, grounded=False).z == near(models.ETA0 / 4, 1e-9)


def test_waveguide_loss_from_the_power_in_the_fields() -> None:
    """Integrate the TE10 fields instead of using the closed form."""
    a, b, er, f, rs = 22.86, 10.16, 1.0, 10e9, 0.026
    guide = models.waveguide(a, b, er, f, 0.001, rs)
    am, bm, k = a * 1e-3, b * 1e-3, 2 * math.pi * f / models.C0
    beta = math.sqrt(k**2 - (math.pi / am) ** 2)
    # Hz = cos(pi x/a): Hx = beta a/pi sin, Ey = k eta a/pi sin
    flow = k * models.ETA0 * beta * (am / math.pi) ** 2 * am * bm / 4
    walls = rs * (bm + am / 2 + (beta * am / math.pi) ** 2 * am / 2)
    assert guide.conductor_loss == near(walls / (2 * flow), 1e-6)
    assert guide.dielectric_loss == near(k**2 * 0.001 / (2 * beta), 1e-6)


def test_skin_depth_of_copper() -> None:
    assert models.skin_depth_um(1e9, 5.8e7) == near(2.09, 0.2)


def test_onderdonk_and_wire_gauge_against_published_tables() -> None:
    # Wikipedia, American wire gauge: diameter mm, area mm2, mohm/m.
    for gauge, diameter, area, resistance in (
        (-3, 11.684, 107, 0.1608),
        (0, 8.251, 53.5, 0.3224),
        (10, 2.588, 5.26, 3.277),
        (20, 0.812, 0.518, 33.31),
        (30, 0.255, 0.0509, 338.6),
        (40, 0.0799, 0.00501, 3441),
    ):
        d = awg_diameter(gauge)
        assert d == near(diameter, 0.2)
        assert math.pi / 4 * d**2 == near(area, 0.3)
        assert 1.7241e-8 / (math.pi / 4 * d**2) * 1e9 == near(resistance, 0.3)


async def test_fusing_current_against_a_published_table(tools_: Tools) -> None:
    # The same article's 1 s and 32 ms columns. They run 5 to 6 % above Onderdonk's equation with
    # the constants of A-CALC-07, so this only guards against a gross error.
    for gauge, second, short in ((-3, 33e3, 182e3), (20, 158, 882), (24, 62, 348), (30, 15, 86)):
        for time, expected in ((1, second), (0.032, short)):
            result = await tools_.ok("calc_fusing_current", awg=gauge, time=time)
            assert result["current"] == near(expected, 7)


@pytest.fixture
def tools_(tmp_path: Any) -> Tools:
    return Tools(tmp_path)


async def test_attenuators_against_a_published_table(tools_: Tools) -> None:
    # electronics-notes.com, 50 ohm: tee series and shunt, pi shunt and series, bridged tee
    # bridge and shunt.
    for db, tee, pi, bridged in (
        (1, (2.9, 433), (870, 5.8), (6.1, 410)),
        (3, (8.5, 142), (292, 17.6), (20.6, 121)),
        (6, (16.6, 66.9), (151, 37.3), (48.9, 50.3)),
        (20, (40.9, 10.1), (61.1, 248), (450, 5.6)),
    ):
        for topology, expected, names in (
            ("tee", tee, ("R1", "R3")),
            ("pi", pi, ("R1", "R3")),
            ("bridged_tee", bridged, ("R3", "R4")),
        ):
            result = await tools_.ok("calc_attenuator", topology=topology, attenuation_db=db)
            values = {r["name"]: r["value"] for r in result["resistors"]}
            for name, value in zip(names, expected, strict=True):
                assert values[name] == near(value, 2), (topology, db)


def test_ipc2221_is_its_own_inverse() -> None:
    assert ipc2221_current(ipc2221_area(3, 20), 20) == near(3, 1e-9)


# The E192 list as printed (Wikipedia, E series of preferred numbers, after IEC 60063).
E192 = """
100 101 102 104 105 106 107 109 110 111 113 114 115 117 118 120 121 123 124 126 127 129 130 132
133 135 137 138 140 142 143 145 147 149 150 152 154 156 158 160 162 164 165 167 169 172 174 176
178 180 182 184 187 189 191 193 196 198 200 203 205 208 210 213 215 218 221 223 226 229 232 234
237 240 243 246 249 252 255 258 261 264 267 271 274 277 280 284 287 291 294 298 301 305 309 312
316 320 324 328 332 336 340 344 348 352 357 361 365 370 374 379 383 388 392 397 402 407 412 417
422 427 432 437 442 448 453 459 464 470 475 481 487 493 499 505 511 517 523 530 536 542 549 556
562 569 576 583 590 597 604 612 619 626 634 642 649 657 665 673 681 690 698 706 715 723 732 741
750 759 768 777 787 796 806 816 825 835 845 856 866 876 887 898 909 920 931 942 953 965 976 988
"""


def test_series_against_the_published_lists() -> None:
    assert [int(v) for v in E192.split()] == E_SERIES["E192"]
    assert E_SERIES["E96"][:5] == [100, 102, 105, 107, 110]
    assert E_SERIES["E6"] == [100, 150, 220, 330, 470, 680]
    assert E_SERIES["E3"] == [100, 220, 470]
    assert E_SERIES["E1"] == [100]
    assert [len(v) for v in E_SERIES.values()] == [1, 3, 6, 12, 24, 48, 96, 192]


Frozen = Any


def every_network(values: list[float], parts: int) -> dict[Frozen, float]:
    if parts == 1:
        return {v: v for v in values}
    found: dict[Frozen, float] = {}
    for first in range(1, parts // 2 + 1):
        pairs = itertools.product(
            every_network(values, first).items(),
            every_network(values, parts - first).items(),
            ("+", "∥"),
        )
        for (left, x), (right, y), op in pairs:
            children = [
                c
                for side in (left, right)
                for c in (side[1] if isinstance(side, tuple) and side[0] == op else (side,))
            ]
            network = (op, tuple(sorted(children, key=repr)))
            found[network] = x + y if op == "+" else x * y / (x + y)
    return found


@pytest.mark.parametrize("parts", [2, 3, 4])
def test_the_combination_search_misses_nothing(parts: int) -> None:
    """Compare with an enumeration of every series-parallel network."""
    pick = random.Random(parts)
    for target in (100.0, pick.uniform(1, 900), pick.uniform(1, 900)):
        values = sorted(pick.sample(eseries.values("E24", 0, 2), 5))
        sums = [v for n in range(1, parts + 1) for v in every_network(values, n).values()]
        expected = sorted(abs(v - target) / target * 100 for v in sums)[:20]
        found, narrowed = eseries.combinations(
            target, values, parts, {"series", "parallel", "mixed"}, 20
        )
        errors = [abs(s["error_percent"]) for s in found]
        assert not narrowed
        assert errors == pytest.approx(expected, abs=1e-9)  # pyright: ignore[reportUnknownMemberType]


def test_the_divider_search_misses_nothing() -> None:
    values = eseries.values("E24", 0, 6)
    for ratio, low, high in ((0.66, 1e4, 2e4), (0.01, 1e3, 1e5), (0.999, 10, 100)):
        every = [
            (round(abs(b / (a + b) / ratio - 1), 11), a + b, a)
            for a in values
            for b in values
            if low <= a + b <= high
        ]
        best = eseries.dividers(ratio, values, low, high, 10)
        found = [(round(abs(b / (a + b) / ratio - 1), 11), a + b, a) for a, b in best]
        assert found == sorted(every)[:10]
