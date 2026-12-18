# SPDX-License-Identifier: Apache-2.0
"""What every tool of sch_wiring inherits: revisions, KiCad's lock file and tool annotations."""

from __future__ import annotations

from typing import Any

import pytest

from open_kicad_mcp.tools.schematic.wiring import TOOLSET

from .conftest import Bench
from .test_wires import line

CALLS: dict[str, dict[str, Any]] = {
    "add_schematic_wire": line(10.16, 10.16, 20.32, 10.16),
    "delete_schematic_wire": line(50.8, 71.12, 60.96, 71.12),
    "split_schematic_wire": {"x": 55.88, "y": 71.12},
    "add_schematic_net_label": {"net": "X", "reference": "R1", "pin": "1"},
    "delete_schematic_net_label": {"net": "SDA"},
    "edit_schematic_net_label": {"net": "SDA", "rotation": 180},
    "batch_edit_schematic_net_labels": {"items": [{"net": "SDA", "rotation": 180}]},
    "add_power_symbol": {"net": "GND", "reference": "R1", "pin": "1"},
    "add_no_connect": {"reference": "R1", "pin": "1"},
    "batch_add_no_connects": {"items": [{"reference": "R1", "pin": "1"}]},
    "delete_no_connect": {"reference": "R1", "pin": "2"},
    "add_junction": {"x": 55.88, "y": 71.12},
    "connect_to_net": {"net": "X", "reference": "R1", "pin": "1"},
    "batch_connect_to_net": {"net": "X", "pins": [{"reference": "R1", "pin": "1"}]},
    "connect_pins": {
        "from": {"reference": "R1", "pin": "1"},
        "to": {"reference": "R2", "pin": "1"},
    },
    "batch_connect_pins": {
        "connections": [
            {"from": {"reference": "R1", "pin": "1"}, "to": {"reference": "R2", "pin": "1"}}
        ]
    },
    "connect_passthrough": {"source_reference": "R1", "target_reference": "R2", "pins": ["1"]},
    "batch_add_and_connect": {
        "items": [{"lib_id": "lib:R", "reference": "R3", "x": 101.6, "y": 50.8, "nets": {"1": "X"}}]
    },
    "add_schematic_bus": line(10.16, 10.16, 20.32, 10.16),
    "add_bus_entry": {"x": 10.16, "y": 10.16},
    "connect_pins_to_bus": {
        "bus_y": 30.48,
        "connections": [{"reference": "R1", "pin": "1", "member": "D0"}],
    },
}


def draw(bench: Bench) -> None:
    bench.sheet.symbol("R", "R1", (50.8, 50.8))
    bench.sheet.symbol("R", "R2", (71.12, 50.8))
    bench.sheet.no_connect((50.8, 54.61))
    bench.sheet.wire((50.8, 71.12), (60.96, 71.12))
    bench.sheet.label("SDA", (60.96, 71.12))
    bench.sheet.bus((40.64, 30.48), (101.6, 30.48))


def test_every_tool_has_a_call() -> None:
    assert set(CALLS) == {tool.name for tool in TOOLSET.tools}


@pytest.mark.parametrize("tool", CALLS)
async def test_scn_sc_x_004_and_005_revision_and_lock(bench: Bench, tool: str) -> None:
    draw(bench)
    error = await bench.fail(tool, **CALLS[tool], expected_revision="0" * 64)
    assert (error["kind"], error["reason"]) == ("conflict", "revision_mismatch")
    lock = bench.path.with_name(f"~{bench.path.name}.lck")
    lock.write_text("{}", "utf-8")
    error = await bench.fail(tool, **CALLS[tool])
    assert (error["kind"], error["reason"]) == ("not_permitted", "file_open_in_kicad")
    lock.unlink()
    assert (await bench.ok(tool, **CALLS[tool]))["changed"] is True


@pytest.mark.parametrize("tool", [t for t in TOOLSET.tools if t.idempotent], ids=lambda t: t.name)
async def test_idempotent_tools_change_nothing_twice(bench: Bench, tool: Any) -> None:
    draw(bench)
    await bench.ok(tool.name, **CALLS[tool.name])
    failed, body = await bench.tools.raw(tool.name, schematic=str(bench.path), **CALLS[tool.name])
    # What is deleted is gone, and what is placed is there.
    assert body["error"]["kind"] == "not_found" if failed else body["changed"] is False


async def test_scn_sc_x_006_unknown_content_is_kept(bench: Bench) -> None:
    if bench.runner:
        pytest.skip("no KiCad release reads a token that is not invented yet")
    draw(bench)
    bench.write()
    text = bench.path.read_text("utf-8")
    extra = '(future_thing (colour 1 2 3) "keep\\tme")'
    bench.path.write_text(text.replace("(lib_symbols", f"{extra}\n\t(lib_symbols", 1), "utf-8")
    tool = {"net": "X", "reference": "R1", "pin": "1"}
    await bench.ok("connect_to_net", **tool)
    assert extra in bench.path.read_text("utf-8")
