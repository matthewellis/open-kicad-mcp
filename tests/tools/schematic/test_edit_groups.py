# SPDX-License-Identifier: Apache-2.0
"""Groups of schematic items."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from tests.helpers import Tools

from .builder import Design
from .conftest import KiCadTools
from .edit_support import broken_rules, read, refused

GROUP = "set_schematic_group"


def _design(folder: Path, major: int = 10) -> tuple[Path, dict[str, str]]:
    design = Design(folder, major=major)
    uuids = {
        "R1": design.root.symbol("R", "R1", (50.8, 50.8)),
        "R2": design.root.symbol("R", "R2", (50.8, 76.2)),
        "wire": design.root.wire((50.8, 54.61), (50.8, 72.39)),
        "label": design.root.label("MID", (50.8, 63.5)),
    }
    return design.write(), uuids


def _names(group: dict[str, Any]) -> list[str]:
    return [m.get("reference") or m["kind"] for m in group["members"]]


async def test_scn_inv_sch_012(tools: Tools, tmp_path: Path) -> None:
    path, uuids = _design(tmp_path)

    async def act(action: str, **more: Any) -> list[dict[str, Any]]:
        body = await tools.ok(GROUP, schematic=str(path), action=action, **more)
        return list(body["groups"])

    members = {"references": ["R1", "R2"], "uuids": [uuids["wire"]]}
    (group,) = await act("create", name="div", members=members, design_block="Blocks:Divider")
    assert (group["name"], group["design_block"], group["parent"]) == (
        "div",
        "Blocks:Divider",
        None,
    )
    assert _names(group) == ["wire", "R1", "R2"]
    (group,) = await act("rename", group="div", name="divider", design_block=None)
    assert (group["name"], group["design_block"]) == ("divider", None)
    error = await refused(tools, path, GROUP, action="lock", group="divider")
    assert (error["kind"], error["capability"]) == ("unsupported_capability", "fmt_group_lock_sch")
    (group,) = await act("remove", group="divider", members={"references": ["R2"]})
    assert _names(group) == ["wire", "R1"]
    assert (await act("list")) == [group]
    assert await act("ungroup", group=group["uuid"]) == []
    assert len(list(read(path).find_all("symbol"))) == 2


async def test_scn_inv_sch_013(tools: Tools, tmp_path: Path) -> None:
    path, _ = _design(tmp_path, major=9)
    assert (await tools.ok(GROUP, schematic=str(path), action="list"))["groups"] == []
    error = await refused(tools, path, GROUP, action="create", members={"references": ["R1"]})
    assert (error["kind"], error["capability"], error["required_version"]) == (
        "unsupported_capability",
        "fmt_groups_sch",
        "10.0",
    )


async def test_nested_groups(tools: Tools, tmp_path: Path) -> None:
    path, uuids = _design(tmp_path)

    async def act(action: str, **more: Any) -> dict[str, Any]:
        return await tools.ok(GROUP, schematic=str(path), action=action, **more)

    inner = (await act("create", name="a", members={"references": ["R1"]}))["groups"][0]
    await act("create", name="b", members={"uuids": [inner["uuid"], uuids["wire"]]})
    error = await refused(
        tools,
        path,
        GROUP,
        action="add",
        group="a",
        members={"uuids": [uuids["wire"], inner["uuid"]]},
    )
    assert error["reason"] == "nesting_cycle"
    moved = await act("add", group="a", members={"uuids": [uuids["wire"]]})
    assert moved["warnings"][0]["code"] == "moved_from_group"
    parents = {g["name"]: g["parent"] for g in moved["groups"]}
    assert parents["a"] == next(g["uuid"] for g in moved["groups"] if g["name"] == "b")
    left = (await act("ungroup", group="a"))["groups"]
    assert [(g["name"], _names(g)) for g in left] == [("b", ["R1", "wire"])]
    # Deleting an item takes it out, and the last one takes the group with it.
    await tools.ok("delete_schematic_component", schematic=str(path), reference="R1")
    assert _names((await act("list"))["groups"][0]) == ["wire"]
    await tools.ok("delete_schematic_items", schematic=str(path), uuids=[uuids["wire"]])
    assert (await act("list"))["groups"] == []


async def test_group_arguments(tools: Tools, tmp_path: Path) -> None:
    path, uuids = _design(tmp_path)
    one = {"uuids": [uuids["R1"]]}
    for wrong, kind in (
        ({"action": "create"}, "invalid_argument"),
        ({"action": "create", "group": "x", "members": one}, "invalid_argument"),
        ({"action": "create", "members": one, "design_block": "x"}, "invalid_argument"),
        ({"action": "create", "members": {"uuids": ["nope"]}}, "not_found"),
        ({"action": "ungroup"}, "invalid_argument"),
        ({"action": "ungroup", "group": "x", "members": one}, "invalid_argument"),
        ({"action": "ungroup", "group": "x"}, "not_found"),
        ({"action": "rename", "group": "x"}, "invalid_argument"),
    ):
        assert (await refused(tools, path, GROUP, **wrong))["kind"] == kind
    for uuid in (uuids["R1"], uuids["R2"]):
        await tools.ok(
            GROUP, schematic=str(path), action="create", name="same", members={"uuids": [uuid]}
        )
    error = await refused(tools, path, GROUP, action="ungroup", group="same")
    assert error["kind"] == "ambiguous_target"
    error = await refused(
        tools, path, GROUP, action="remove", group="same", members={"uuids": [uuids["wire"]]}
    )
    assert error["kind"] == "ambiguous_target"


async def test_member_of_another_sheet(tools: Tools, tmp_path: Path) -> None:
    design = Design(tmp_path)
    child = design.sheet("ch.kicad_sch")
    other = child.symbol("R", "R1", (50.8, 50.8))
    design.root.box("ch", child, (100, 100))
    path = design.write()
    error = await refused(tools, path, GROUP, action="create", members={"uuids": [other]})
    assert error["reason"] == "member_on_other_sheet"


@pytest.mark.kicad
async def test_kicad_loads_groups(kicad_tools: KiCadTools, tmp_path: Path) -> None:
    if kicad_tools.major < 10:
        pytest.skip("KiCad 9 has no schematic groups")
    path, uuids = _design(tmp_path)
    for step in (
        {"action": "create", "name": "a", "members": {"references": ["R1", "R2"]}},
        {"action": "create", "members": {"uuids": [uuids["wire"]]}, "design_block": "L:B"},
        {"action": "remove", "group": "a", "members": {"references": ["R2"]}},
        {"action": "ungroup", "group": "a"},
    ):
        await kicad_tools.ok(GROUP, schematic=str(path), **step)
        assert "pin_not_connected" in await broken_rules(kicad_tools, path)
