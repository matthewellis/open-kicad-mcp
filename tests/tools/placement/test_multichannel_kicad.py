# SPDX-License-Identifier: Apache-2.0
"""The multichannel tools against kicad-cli and a live KiCad, on 9 and 10."""

from __future__ import annotations

from collections import Counter
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from open_kicad_mcp.kicad.sandbox import SandboxInstall
from open_kicad_mcp.kicad.sexpr import parse_file
from tests.helpers import Tools

from .boards import channel, routed, write_board
from .test_multichannel import SCRAMBLED, apply
from .test_placement_kicad import live_board, major

pytestmark = pytest.mark.kicad
#: What DRC may say about these small test boards whatever the layout.
_ALWAYS = {"lib_footprint_issues", "lib_footprint_mismatch", "silk_over_copper", "silk_overlap"}


def findings(violations: list[Any]) -> Counter[str]:
    return Counter(v.rule for v in violations if v.rule not in _ALWAYS)


def unconnected(violations: list[Any]) -> Counter[str]:
    return Counter(
        v.items[0].description.split("[")[1].split("]")[0]
        for v in violations
        if v.rule == "unconnected_items"
    )


@pytest.mark.parametrize("back", [False, True], ids=["same_side", "other_side"])
async def test_replicated_channels_pass_drc(
    kicad_install: SandboxInstall, tmp_path: Path, tools: Tools, drc: Any, back: bool
) -> None:
    second = [replace(p, back=back) for p in channel(2, 30, 10, None if back else SCRAMBLED)]
    parts = [*channel(1, 10, 10), *second]
    path = write_board(tmp_path / "r", parts, major=major(kicad_install), items=routed())
    before = await drc(path)
    assert unconnected(before)["/ch2/MID"] > unconnected(before)["/ch1/MID"]
    await apply(tools, "replicate_layout", board=str(path), source={"sheet": "/ch1/"})
    after = await drc(path)
    nets = unconnected(after)
    assert nets["/ch2/MID"] == nets["/ch1/MID"] < unconnected(before)["/ch2/MID"]
    # Nothing new but copies of what channel 1 already had, such as its one dangling via.
    new = findings(after) - findings(before)
    assert set(new) <= set(findings(before))
    bad = {
        "clearance",
        "shorting_items",
        "tracks_crossing",
        "courtyards_overlap",
        "copper_edge_clearance",
    }
    assert not bad & set(findings(after))


async def test_rule_areas_survive_kicad(
    kicad_install: SandboxInstall, tmp_path: Path, tools: Tools, drc: Any
) -> None:
    parts = [*channel(1, 10, 10), *channel(2, 30, 10)]
    path = write_board(tmp_path / "a", parts, major=major(kicad_install))
    await apply(tools, "generate_placement_rule_areas", board=str(path), source="sheet")
    assert "malformed" not in str(findings(await drc(path)))
    zones = parse_file(path).root.find_all("zone")
    # kicad-cli loaded the areas for DRC above. It cannot save a board safely (pcb upgrade can hang
    # KiCad 10 for good), so the file is checked as written.
    kept = sorted(
        (z.value_of("name"), z.find("placement").value_of("sheetname"))  # type: ignore[union-attr]
        for z in zones
    )
    assert kept == [("/ch1/", "/ch1/"), ("/ch2/", "/ch2/")]
    again = await tools.ok("generate_placement_rule_areas", board=str(path), source="sheet")
    assert {a["status"] for a in again["plan"]["areas"]} == {"unchanged"}


async def test_multichannel_live(
    kicad_install: SandboxInstall, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    second = channel(2, 30, 10, SCRAMBLED)
    parts = [*channel(1, 10, 10), *second]
    path = write_board(tmp_path / "live", parts, major=major(kicad_install), items=routed())
    async with live_board(kicad_install, tmp_path, monkeypatch, path) as (tools, board):
        saved = board.read_bytes()
        areas = await apply(
            tools, "generate_placement_rule_areas", board=str(board), source="sheet"
        )
        assert (areas["source"], len(areas["uuids"])) == ("live", 2)
        zones = await tools.ok("list_zones", board=str(board))
        assert {z["placement"]["source"] for z in zones["zones"]} == {"/ch1/", "/ch2/"}
        again = await apply(
            tools, "generate_placement_rule_areas", board=str(board), source="sheet"
        )
        assert again["changed"] is False
        if major(kicad_install) < 10:
            # KiCad 9's API would drop each footprint's link to the schematic.
            plan = await tools.ok("replicate_layout", board=str(board), source={"sheet": "/ch1/"})
            error = await tools.fail(
                "replicate_layout",
                board=str(board),
                source={"sheet": "/ch1/"},
                dry_run=False,
                expected_plan_revision=plan["plan_revision"],
            )
            assert error["reason"] == "api_unrepresentable_item"
            return
        done = await apply(tools, "replicate_layout", board=str(board), source={"sheet": "/ch1/"})
        assert (done["source"], done["changed"]) == ("live", True)
        found = await tools.ok("find_footprint", board=str(board), reference="R201")
        moved = {m["reference"]: m for m in done["plan"]["targets"][0]["moves"]}
        spot = found["matches"][0]
        assert (spot["x"], spot["y"]) == (moved["R201"]["x"], moved["R201"]["y"])
        assert board.read_bytes() == saved
