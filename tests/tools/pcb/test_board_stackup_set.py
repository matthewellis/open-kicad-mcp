# SPDX-License-Identifier: Apache-2.0
"""set_board_stackup: the whole physical stackup in one planned call."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from open_kicad_mcp.kicad.documents import blank_board
from tests.helpers import Tools

from .test_board_layers import apply
from .test_board_tools import _fresh_latch, tools

__all__ = ["_fresh_latch", "tools"]


def four_layer(folder: Path) -> Path:
    path = folder / "board.kicad_pcb"
    path.write_bytes(blank_board(major=10, copper_layers=4).to_bytes())
    return path


async def with_stackup(tools: Tools, folder: Path) -> Path:
    path = four_layer(folder)
    await tools.ok("set_stackup_layer", board=str(path), create_stackup=True)
    return path


async def read(tools: Tools, path: Path) -> dict[str, Any]:
    return await tools.ok("get_board_stackup", board=str(path), board_source="saved")


def row(stackup: dict[str, Any], name: str) -> dict[str, Any]:
    return next(r for r in stackup["layers"] if r["name"] == name)


JLC_7628 = {
    "copper_oz": {"outer": 1, "inner": 0.5},
    "dielectrics": [
        {"type": "prepreg", "thickness": 0.2104, "material": "7628", "epsilon_r": 4.4},
        {"type": "core", "thickness": "remainder", "material": "FR4", "epsilon_r": 4.6},
        {"type": "prepreg", "thickness": 0.2104, "material": "7628", "epsilon_r": 4.4},
    ],
    "finish": "ENIG",
    "impedance_controlled": True,
    "board_thickness": 1.6,
}


async def test_plan_then_apply_a_whole_stackup(tools: Tools, tmp_path: Path) -> None:
    path = await with_stackup(tools, tmp_path)
    before = path.read_bytes()
    plan = await tools.ok("set_board_stackup", board=str(path), **JLC_7628)
    assert path.read_bytes() == before  # a dry run writes nothing
    assert plan["dry_run"] is True
    assert plan["plan"]["stackup_created"] is False
    assert plan["plan"]["board_thickness_before"] == pytest.approx(1.6)
    assert plan["plan"]["board_thickness_after"] == pytest.approx(1.6)
    fields = {(c["name"], c["field"]) for c in plan["plan"]["changes"]}
    assert ("In1.Cu", "thickness") in fields
    assert ("dielectric 1", "dielectric_type") in fields
    assert (None, "finish") in fields
    assert row(plan, "dielectric 1")["material"] == "7628"  # the planned stackup

    done = await apply(tools, "set_board_stackup", board=str(path), **JLC_7628)
    assert done["changed"] is True
    stackup = await read(tools, path)
    assert row(stackup, "F.Cu")["thickness"] == pytest.approx(0.035)
    assert row(stackup, "In1.Cu")["thickness"] == pytest.approx(0.0175)
    assert row(stackup, "In2.Cu")["thickness"] == pytest.approx(0.0175)
    d1, d2 = row(stackup, "dielectric 1"), row(stackup, "dielectric 2")
    assert (d1["material"], d1["epsilon_r"], d1["thickness"]) == ("7628", 4.4, 0.2104)
    # 1.6 - 2 x 0.01 mask - 2 x 0.035 - 2 x 0.0175 - 2 x 0.2104
    assert d2["thickness"] == pytest.approx(1.0542)
    assert (d2["material"], d2["epsilon_r"], d2["loss_tangent"]) == ("FR4", 4.6, 0.02)
    assert stackup["board_thickness"] == pytest.approx(1.6)
    assert stackup["general_thickness"] == pytest.approx(1.6)
    assert stackup["finish"] == "ENIG"
    assert stackup["impedance_controlled"] is True
    assert [d1["dielectric_type"], d2["dielectric_type"]] == ["prepreg", "core"]
    assert row(stackup, "F.Cu")["dielectric_type"] is None

    again = await tools.ok("set_board_stackup", board=str(path), **JLC_7628)
    assert again["plan"]["changes"] == []


async def test_named_layers_beat_groups(tools: Tools, tmp_path: Path) -> None:
    path = await with_stackup(tools, tmp_path)
    await apply(
        tools,
        "set_board_stackup",
        board=str(path),
        copper_oz={"all": 1, "outer": 2},
        copper_thickness={"In2.Cu": 0.07},
    )
    stackup = await read(tools, path)
    assert [row(stackup, n)["thickness"] for n in ("F.Cu", "In1.Cu", "In2.Cu", "B.Cu")] == [
        0.07,
        0.035,
        0.07,
        0.07,
    ]
    # The board thickness follows the rows when no board_thickness is given.
    assert stackup["general_thickness"] == pytest.approx(1.6 + 0.035 * 2 + 0.035)


async def test_plies_replace_and_come_back(tools: Tools, tmp_path: Path) -> None:
    path = await with_stackup(tools, tmp_path)
    plies = [{"thickness": 0.3, "material": "1080"}, {"thickness": 0.18}]
    await apply(tools, "set_board_stackup", board=str(path), dielectrics=[{}, {"plies": plies}, {}])
    d2 = row(await read(tools, path), "dielectric 2")
    assert d2["thickness"] == pytest.approx(0.48)
    assert [p["material"] for p in d2["sublayers"]] == ["1080", "FR4"]  # the first old ply's
    assert [p["epsilon_r"] for p in d2["sublayers"]] == [4.5, 4.5]

    # A scalar thickness on a row with two plies is ambiguous.
    error = await tools.fail(
        "set_board_stackup", board=str(path), dielectrics=[{}, {"thickness": 0.5}, {}]
    )
    assert error["reason"] == "several_plies"
    # Material reaches every ply.
    await apply(
        tools, "set_board_stackup", board=str(path), dielectrics=[{}, {"material": "2116"}, {}]
    )
    d2 = row(await read(tools, path), "dielectric 2")
    assert [p["material"] for p in d2["sublayers"]] == ["2116", "2116"]
    await apply(
        tools,
        "set_board_stackup",
        board=str(path),
        dielectrics=[{}, {"plies": [{"thickness": 0.48}]}, {}],
    )
    d2 = row(await read(tools, path), "dielectric 2")
    assert d2["sublayers"] is None
    assert (d2["thickness"], d2["material"]) == (0.48, "2116")


async def test_board_settings(tools: Tools, tmp_path: Path) -> None:
    path = await with_stackup(tools, tmp_path)
    await apply(
        tools,
        "set_board_stackup",
        board=str(path),
        edge_connector="bevelled",
        edge_plating=True,
        soldermask_thickness=0.02,
    )
    stackup = await read(tools, path)
    assert (stackup["edge_connector"], stackup["edge_plating"]) == ("bevelled", True)
    assert row(stackup, "F.Mask")["thickness"] == row(stackup, "B.Mask")["thickness"] == 0.02
    text = path.read_text()
    assert text.index("(copper_finish") < text.index("(edge_connector bevelled)")
    await apply(
        tools, "set_board_stackup", board=str(path), edge_connector="no", edge_plating=False
    )
    stackup = await read(tools, path)
    assert (stackup["edge_connector"], stackup["edge_plating"]) == ("no", False)
    assert "edge_connector" not in path.read_text()


async def test_a_board_without_a_stackup_gets_one(tools: Tools, tmp_path: Path) -> None:
    path = four_layer(tmp_path)
    done = await apply(tools, "set_board_stackup", board=str(path), copper_oz={"outer": 2})
    assert done["plan"]["stackup_created"] is True
    assert "stackup_created" in [w["code"] for w in done["warnings"]]
    assert row(await read(tools, path), "B.Cu")["thickness"] == pytest.approx(0.07)


@pytest.mark.parametrize(
    ("arguments", "kind", "reason"),
    [
        ({}, "invalid_argument", "no_value"),
        ({"copper_oz": {"F.Mask": 1}}, "invalid_argument", "not_a_copper_layer"),
        ({"copper_oz": {"In7.Cu": 1}}, "invalid_argument", "not_a_copper_layer"),
        (
            {"copper_oz": {"F.Cu": 1}, "copper_thickness": {"F.Cu": 0.035}},
            "invalid_argument",
            "given_twice",
        ),
        ({"dielectrics": [{}, {}]}, "invalid_argument", "wrong_count"),
        (
            {"dielectrics": [{"thickness": "remainder"}, {}, {}]},
            "invalid_argument",
            "remainder_needs_board_thickness",
        ),
        (
            {
                "board_thickness": 1.6,
                "dielectrics": [{"thickness": "remainder"}, {"thickness": "remainder"}, {}],
            },
            "invalid_argument",
            "several_remainders",
        ),
        (
            {"dielectrics": [{"plies": [{"thickness": 0.1}], "material": "FR4"}, {}, {}]},
            "invalid_argument",
            "plies_and_values",
        ),
        ({"board_thickness": 1.0}, "plan_blocked", "thickness_mismatch"),
        (
            {
                "board_thickness": 0.5,
                "dielectrics": [{"thickness": "remainder"}, {"thickness": 0.4}, {}],
            },
            "plan_blocked",
            "no_room_for_remainder",
        ),
    ],
)
async def test_refusals_change_nothing(
    tools: Tools, tmp_path: Path, arguments: dict[str, Any], kind: str, reason: str
) -> None:
    path = await with_stackup(tools, tmp_path)
    before = path.read_bytes()
    error = await tools.fail("set_board_stackup", board=str(path), **arguments)
    assert (error["kind"], error.get("reason")) == (kind, reason)
    error = await tools.fail("set_board_stackup", board=str(path), dry_run=False, **arguments)
    assert error["kind"] in (kind, "invalid_argument")
    assert path.read_bytes() == before


async def test_locked_thickness_stays_locked(tools: Tools, tmp_path: Path) -> None:
    path = await with_stackup(tools, tmp_path)
    text = path.read_text()
    assert text.count("(thickness 0.48)") == 3
    path.write_text(text.replace("(thickness 0.48)", "(thickness 0.48 locked)", 1))
    await apply(
        tools,
        "set_board_stackup",
        board=str(path),
        dielectrics=[{"thickness": 0.3, "material": "7628"}, {}, {}],
    )
    assert "(thickness 0.3 locked)" in path.read_text()
    d1 = row(await read(tools, path), "dielectric 1")
    assert (d1["thickness"], d1["thickness_locked"], d1["material"]) == (0.3, True, "7628")
