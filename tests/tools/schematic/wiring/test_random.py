# SPDX-License-Identifier: Apache-2.0
"""On crowded random sheets a connection helper joins what it names and nothing else."""

from __future__ import annotations

import random
from typing import Any

import pytest

from open_kicad_mcp.kicad.netlist import export_netlist
from open_kicad_mcp.kicad.schematic import DesignTrace, SheetGraph, walk_hierarchy
from tests.kicad.schematic.oracle import kicad_nets, random_sheet, traced_nets

from .conftest import Bench

Net = frozenset[tuple[str, str]]


async def partition(bench: Bench) -> set[Net]:
    root = bench.design.root.path
    if bench.runner:
        return set(kicad_nets(await export_netlist(bench.runner, root)))
    return set(traced_nets(DesignTrace(walk_hierarchy(root))))


def holding(nets: set[Net], pin: dict[str, Any]) -> Net:
    return next(n for n in nets if (pin["reference"], pin["pin"]) in n)


@pytest.mark.parametrize("seed", range(12))
async def test_helpers_join_only_what_they_name(bench: Bench, seed: int) -> None:
    bench.design = random_sheet(bench.folder, seed, bench.major)
    bench.sheet = bench.design.root
    bench.write("HIDDEN", "SHARED", "AA", "BB", "CC", "DD")
    graph = SheetGraph(walk_hierarchy(bench.path).root.root)
    if graph.unclear_points:
        pytest.skip("KiCad 9 and 10 read this sheet differently")
    rnd = random.Random(seed)
    parts = [
        {"reference": p.symbol.stored_reference, "pin": p.pin.number}
        for p in graph.pins
        if p.is_component and p.pin.number != "3"
    ]
    done = 0
    for i in range(8):
        before = await partition(bench)
        one, two = rnd.sample(parts, 2)
        tool, args = rnd.choice(
            [
                ("connect_pins", {"from": one, "to": two}),
                ("connect_to_net", {"net": f"N{i}", **one, "label_type": "net_label"}),
                (
                    "batch_connect_to_net",
                    {"net": f"N{i}", "pins": [one, two], "stub_length": rnd.choice([0, 2.54])},
                ),
            ]
        )
        failed, body = await bench.tools.raw(tool, schematic=str(bench.path), **args)
        after = await partition(bench)
        a, b = holding(before, one), holding(before, two)
        if failed:
            assert body["error"]["kind"] == "plan_blocked", body
            assert after == before
        elif tool == "connect_to_net":
            assert after == before
            done += 1
        else:
            assert after == (before - {a, b}) | {a | b}
            done += 1
    assert done or len(parts) < 4


async def test_random_sheets_are_not_all_refused(bench: Bench) -> None:
    """A lone pair in the clear always connects, whatever the direction of its pins."""
    for i, turn in enumerate((0, 90, 180, 270)):
        bench.sheet.symbol("R", f"R{i + 1}", (50.8 + 20.32 * i, 50.8), turn)
    pins = [{"reference": f"R{i + 1}", "pin": p} for i in range(4) for p in ("1", "2")]
    body = await bench.ok("batch_connect_to_net", net="ALL", pins=pins, stub_length=2.54)
    assert body["connected_count"] == 8
    assert len((await bench.nets())["/ALL"]) == 8
