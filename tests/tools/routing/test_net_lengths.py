# SPDX-License-Identifier: Apache-2.0
"""get_net_lengths on closed boards of both formats and on a board open in KiCad."""

from __future__ import annotations

import csv
from pathlib import Path

import pytest

from open_kicad_mcp.kicad.board.contact import reference_of
from open_kicad_mcp.kicad.board.stackup import read_stackup
from open_kicad_mcp.kicad.sexpr import build, parse
from tests.helpers import Tools

from .boards import Maker, f_r2
from .test_tracks import Scenario


def routed(major: int) -> Maker:
    """N1 from R1.1 down to B.Cu and back up to R2.1: 6 mm on F.Cu, 4 mm on B.Cu, two vias."""
    made = f_r2(major)
    made.track("N1", (9.225, 30), (9.225, 33))
    made.via("N1", 9.225, 33)
    made.track("N1", (9.225, 33), (13.225, 33), layer="B.Cu")
    made.via("N1", 13.225, 33)
    made.track("N1", (13.225, 33), (13.225, 30))
    made.track("N1", (30, 35), (31, 35))  # a stray piece, counted but not on the path
    r1 = next(f for f in made.root.find_all("footprint") if reference_of(f) == "R1")
    next(r1.find_all("pad")).append(build("die_length", 2))
    return made


@pytest.mark.parametrize("major", [9, 10])
async def test_sc_inv_rte_013_lengths(tools: Tools, tmp_path: Path, major: int) -> None:
    made = routed(major)
    board = made.write(tmp_path)
    stackup = read_stackup(made.root)
    body = await tools.ok(
        "get_net_lengths",
        board=str(board),
        nets=["N1"],
        from_to=[{"from": {"reference": "R1", "pad": "1"}, "to": {"reference": "R2", "pad": "1"}}],
        output=str(tmp_path / "lengths.csv"),
    )
    (net,) = body["nets"]
    assert (net["net"], net["pad_count"], net["via_count"]) == ("N1", 2, 2)
    assert net["track_length"] == pytest.approx(11)
    assert net["per_layer"] == pytest.approx({"F.Cu": 7, "B.Cu": 4})
    assert net["die_length"] == 2
    span = net["via_length"] / 2
    if stackup is not None:
        assert span == pytest.approx(stackup.thickness or 0, abs=0.05)
        assert net["delay_source"] == "stackup"
        assert net["delay_ps"] > 0
    assert net["total_length"] == pytest.approx(11 + 2 * span + 2)
    assert net["unrouted"] is False
    (path,) = body["from_to"]
    assert path["path_found"] is True
    assert path["length"] == pytest.approx(10 + 2 * span + 2)
    rows = list(csv.DictReader((tmp_path / "lengths.csv").open()))
    assert rows[0]["net"] == "N1"
    assert float(rows[0]["total_length"]) == net["total_length"]

    body = await tools.ok("get_net_lengths", board=str(board), pattern="+*", per_layer=False)
    assert [n["net"] for n in body["nets"]] == ["+3V3"]
    assert body["nets"][0]["unrouted"] is True
    assert body["nets"][0]["per_layer"] is None
    body = await tools.ok("get_net_lengths", board=str(board))
    assert "GND" in {n["net"] for n in body["nets"]}
    for args, kind in (
        ({"nets": ["NOPE"]}, "not_found"),
        ({"netclasses": ["NOPE"]}, "not_found"),
        (
            {
                "from_to": [
                    {"from": {"reference": "R9", "pad": "1"}, "to": {"reference": "R1", "pad": "1"}}
                ]
            },
            "not_found",
        ),
        ({"output": str(tmp_path / "x.txt")}, "invalid_argument"),
    ):
        error = await tools.fail("get_net_lengths", board=str(board), **args)
        assert error["kind"] == kind, args


async def live_lengths(tools: Tools, board: Path) -> None:
    body = await tools.ok("get_net_lengths", board=str(board), nets=["GND"])
    assert body["source"] == "live"
    assert body["nets"][0]["pad_count"] >= 2


LIVE: list[Scenario] = [live_lengths]


@pytest.mark.kicad
@pytest.mark.parametrize("scenario", LIVE, ids=lambda s: s.__name__)
async def test_live(scenario: Scenario, live_r2: Path) -> None:
    data = live_r2.read_bytes()
    await scenario(Tools(live_r2.parent), live_r2)
    assert live_r2.read_bytes() == data


STACKUP = b"""(stackup
  (layer "F.Cu" (type "copper") (thickness 0.035))
  (layer "dielectric 1" (type "core") (thickness 1.51) (material "FR4") (epsilon_r 4.5)
    (loss_tangent 0.02))
  (layer "B.Cu" (type "copper") (thickness 0.035))
  (copper_finish "None") (dielectric_constraints no))"""


async def test_delay_from_the_stackup(tools: Tools, tmp_path: Path) -> None:
    made = routed(10)
    setup = made.root.find("setup")
    assert setup is not None
    setup.insert(1, parse(STACKUP).root)
    board = made.write(tmp_path)
    (net,) = (await tools.ok("get_net_lengths", board=str(board), nets=["N1"]))["nets"]
    assert net["via_length"] == pytest.approx(2 * 1.58)
    assert net["delay_source"] == "stackup"
    # A 0.25 mm microstrip over 1.51 mm of FR4 is slower than air and faster than FR4 itself.
    per_mm = (net["delay_ps"] - 2 * 1.58 * 4.5**0.5 / 0.299792458) / 11
    assert 1 / 0.299792458 < per_mm < 4.5**0.5 / 0.299792458
    body = await tools.ok("get_net_lengths", board=str(board), nets=["N1"], delay=False)
    assert (body["nets"][0]["delay_ps"], body["nets"][0]["delay_source"]) == (None, "none")
