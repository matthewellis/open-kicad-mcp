# SPDX-License-Identifier: Apache-2.0
"""set_component_classes on a KiCad 10 project."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from tests.helpers import Tools

from .boards import f_r2

DECOUPLING: dict[str, Any] = {
    "name": "Decoupling",
    "match": "all",
    "rules": [{"by": "reference", "pattern": "C*"}, {"by": "side", "pattern": "front"}],
}
POWER: dict[str, Any] = {
    "name": "Power",
    "match": "any",
    "rules": [
        {"by": "field", "field_name": "Value", "pattern": "10k"},
        {"by": "rotation", "pattern": "90"},
        {"by": "expression", "pattern": "A.Reference == 'U1'"},
    ],
}


def project(tmp_path: Path) -> Path:
    made = f_r2(10)
    made.chip("C3", 30, 35, "+3V3", "GND", back=True)
    return made.write(tmp_path).with_suffix(".kicad_pro")


async def upsert(tools: Tools, pro: Path, *classes: Any) -> dict[str, Any]:
    return await tools.ok(
        "set_component_classes", project=str(pro), action="upsert", classes=list(classes)
    )


async def test_sc_inv_rte_014_classes(tools: Tools, tmp_path: Path) -> None:
    pro = project(tmp_path)
    body = await upsert(tools, pro, DECOUPLING)
    assert body["changed"] is True
    assert body["classes"] == [DECOUPLING]
    assert {r["reference"] for r in body["matches"]["Decoupling"]} == {"C1", "C2"}  # not C3
    stored = json.loads(pro.read_text())["component_class_settings"]["assignments"]
    assert stored == [
        {
            "component_class": "Decoupling",
            "conditions_operator": "ALL",
            "conditions": [
                {"type": "REFERENCE", "primary": "C*", "secondary": ""},
                {"type": "SIDE", "primary": "Front", "secondary": ""},
            ],
        }
    ]
    settings = await tools.ok(
        "get_kicad_project_settings", project=str(pro), sections=["component_classes"]
    )
    assert "Decoupling" in json.dumps(settings)
    assert (await upsert(tools, pro, DECOUPLING))["changed"] is False

    body = await upsert(tools, pro, POWER)
    assert [c["name"] for c in body["classes"]] == ["Decoupling", "Power"]
    # Only KiCad can evaluate the expression, so U1 is a maybe.
    assert {r["reference"]: r["certain"] for r in body["matches"]["Power"]}["U1"] is False

    body = await tools.ok(
        "set_component_classes", project=str(pro), action="delete", classes=[{"name": "Power"}]
    )
    assert [c["name"] for c in body["classes"]] == ["Decoupling"]
    body = await tools.ok(
        "set_component_classes", project=str(pro), action="replace_all", classes=[POWER]
    )
    assert [c["name"] for c in body["classes"]] == ["Power"]
    body = await upsert(tools, pro, {"name": "Schematic only"})
    assert "class_has_no_rules" in [w["code"] for w in body["warnings"]]


async def test_refusals(tools: Tools, tmp_path: Path) -> None:
    pro = project(tmp_path)
    before = pro.read_bytes()
    broken = {"name": "X", "rules": [{"by": "expression", "pattern": "A.Reference == 'U1"}]}
    error = await tools.fail(
        "set_component_classes", project=str(pro), action="upsert", classes=[broken]
    )
    assert (error["kind"], error["line"]) == ("invalid_argument", 1)
    for wrong in (
        {"name": "X", "rules": [{"by": "side", "pattern": "top"}]},
        {"name": "X", "rules": [{"by": "field", "pattern": "1"}]},
        {"name": "X", "rules": [{"by": "rotation", "pattern": "left"}]},
        {"name": "", "rules": []},
    ):
        error = await tools.fail(
            "set_component_classes", project=str(pro), action="upsert", classes=[wrong]
        )
        assert error["kind"] == "invalid_argument", wrong
    error = await tools.fail(
        "set_component_classes", project=str(pro), action="upsert", classes=[POWER, POWER]
    )
    assert error["reason"] == "duplicate_class"
    error = await tools.fail(
        "set_component_classes", project=str(pro), action="delete", classes=[{"name": "Nope"}]
    )
    assert error["kind"] == "not_found"
    assert pro.read_bytes() == before
