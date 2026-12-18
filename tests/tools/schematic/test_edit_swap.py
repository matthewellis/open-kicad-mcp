# SPDX-License-Identifier: Apache-2.0
"""Swapping positions, labels, pins and units."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from open_kicad_mcp.kicad.schematic.connectivity import SheetGraph
from tests.helpers import Tools

from .builder import Design
from .conftest import KiCadTools
from .edit_support import netlist, read, refused

SWAP = "swap_schematic_items"


def divider(folder: Path, major: int = 10) -> Path:
    """R1 and R2 joined by MID, with a label A on a stub at R1 pin 1 and B at R2 pin 2."""
    design = Design(folder, major=major)
    root = design.root
    root.symbol("R", "R1", (50.8, 50.8))
    root.symbol("R", "R2", (76.2, 50.8))
    root.wire((50.8, 54.61), (63.5, 54.61))
    root.wire((63.5, 54.61), (63.5, 46.99))
    root.wire((63.5, 46.99), (76.2, 46.99))
    root.label("MID", (63.5, 50.8))
    root.wire((50.8, 46.99), (50.8, 41.91))
    root.label("A", (50.8, 41.91))
    root.wire((76.2, 54.61), (76.2, 59.69))
    root.label("B", (76.2, 59.69))
    return design.write()


def pins_on(path: Path) -> dict[str, str | None]:
    return {
        f"{p.symbol.stored_reference}:{p.pin.number}": g.name
        for g in SheetGraph(read(path)).groups
        for p in g.pins
        if not p.symbol.is_power
    }


async def test_scn_inv_sch_009(tools: Tools, tmp_path: Path) -> None:
    path = divider(tmp_path)
    body = await tools.ok(
        SWAP,
        schematic=str(path),
        kind="pin_labels",
        a={"reference": "R1", "pin": "1"},
        b={"reference": "R2", "pin": "2"},
    )
    assert {
        (c["reference"], c["pin"], c["net_before"], c["net_after"]) for c in body["net_changes"]
    } == {
        ("R1", "1", "A", "B"),
        ("R2", "2", "B", "A"),
    }
    assert pins_on(path) == {"R1:1": "B", "R1:2": "MID", "R2:1": "MID", "R2:2": "A"}
    moved = await tools.ok(
        SWAP, schematic=str(path), kind="positions", a={"reference": "R1"}, b={"reference": "R2"}
    )
    assert moved["net_changes"] == []
    assert pins_on(path) == {"R1:1": "B", "R1:2": "MID", "R2:1": "MID", "R2:2": "A"}
    components = {s.stored_reference: s.at for s in SheetGraph(read(path)).symbols}
    assert components == {"R1": (762_000, 508_000), "R2": (508_000, 508_000)}


async def test_swap_arguments(tools: Tools, tmp_path: Path) -> None:
    path = divider(tmp_path)
    one = {"reference": "R1", "pin": "1"}
    for kind, a, b in (
        ("pins", one, {"reference": "R2", "pin": "1"}),
        ("pin_labels", one, one),
        ("pin_labels", {"reference": "R1"}, one),
        ("positions", {"reference": "R1", "pin": "1"}, {"reference": "R2"}),
        ("units", {"reference": "R1", "unit": 1}, {"reference": "R2", "unit": 1}),
    ):
        error = await refused(tools, path, SWAP, kind=kind, a=a, b=b)
        assert error["kind"] == "invalid_argument", (kind, error)
    error = await refused(
        tools, path, SWAP, kind="pin_labels", a=one, b={"reference": "R1", "pin": "2"}
    )
    assert (error["kind"], error["reason"]) == ("plan_blocked", "no_label_on_pin")
    error = await refused(
        tools, path, SWAP, kind="pin_labels", a=one, b={"reference": "R9", "pin": "2"}
    )
    assert error["kind"] == "not_found"


def opamp(folder: Path, major: int = 10) -> Path:
    """U1 with units 1 and 2 placed, a label on every input and output."""
    design = Design(folder, major=major)
    for unit, x, names in ((1, 50.8, ("P1", "N1", "O1")), (2, 101.6, ("P2", "N2", "O2"))):
        design.root.symbol("OPAMP2", "U1", (x, 50.8), unit=unit)
        for name, (dx, dy) in zip(names, ((-7.62, -2.54), (-7.62, 2.54), (7.62, 0)), strict=True):
            design.root.label(name, (round(x + dx, 4), round(50.8 + dy, 4)))
    return design.write()


def allow(monkeypatch: pytest.MonkeyPatch, folder: Path, on: bool) -> None:
    config = folder / "config"
    (config / "10.0").mkdir(parents=True, exist_ok=True)
    data = {"input": {"allow_unconstrained_pin_swaps": on}}
    (config / "10.0" / "eeschema.json").write_text(json.dumps(data))
    monkeypatch.setenv("KICAD_CONFIG_HOME", str(config))


async def _gate_steps(tools: Tools, path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    units: dict[str, Any] = {
        "a": {"reference": "U1", "unit": 1},
        "b": {"reference": "U1", "unit": 2},
    }
    body = await tools.ok(SWAP, schematic=str(path), kind="units", **units)
    assert {(c["pin"], c["net_after"]) for c in body["net_changes"]} == {
        ("3", "P2"),
        ("2", "N2"),
        ("1", "O2"),
        ("5", "P1"),
        ("6", "N1"),
        ("7", "O1"),
    }
    pins: dict[str, Any] = {
        "a": {"reference": "U1", "pin": "2"},
        "b": {"reference": "U1", "pin": "3"},
    }
    error = await refused(tools, path, SWAP, kind="pins", **pins)
    assert error["reason"] == "swap_not_allowed"
    allow(monkeypatch, path.parent, False)
    error = await refused(tools, path, SWAP, kind="pins", allow_unconstrained=True, **pins)
    assert error["reason"] == "swap_not_allowed"
    allow(monkeypatch, path.parent, True)
    body = await tools.ok(SWAP, schematic=str(path), kind="pins", allow_unconstrained=True, **pins)
    assert {(c["pin"], c["net_before"], c["net_after"]) for c in body["net_changes"]} == {
        ("2", "N2", "P2"),
        ("3", "P2", "N2"),
    }


async def test_scn_inv_sch_010(
    tools: Tools, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _gate_steps(tools, opamp(tmp_path), monkeypatch)
    old = opamp(tmp_path / "nine", major=9)
    allow(monkeypatch, tmp_path, True)
    pins = {"a": {"reference": "U1", "pin": "2"}, "b": {"reference": "U1", "pin": "3"}}
    error = await refused(tools, old, SWAP, kind="pins", allow_unconstrained=True, **pins)
    assert (error["kind"], error["required_version"]) == ("unsupported_capability", "10.0")
    unit = {"a": {"reference": "U1", "unit": 1}, "b": {"reference": "U1", "unit": 2}}
    assert (await tools.ok(SWAP, schematic=str(old), kind="units", **unit))["changed"]


async def test_unit_labels(tools: Tools, tmp_path: Path) -> None:
    path = opamp(tmp_path)
    units = {"a": {"reference": "U1", "unit": 1}, "b": {"reference": "U1", "unit": 2}}
    body = await tools.ok(SWAP, schematic=str(path), kind="unit_labels", **units)
    assert len(body["swapped"]) == 3
    assert {k: v for k, v in pins_on(path).items() if k in ("U1:3", "U1:5")} == {
        "U1:3": "P2",
        "U1:5": "P1",
    }


@pytest.mark.kicad
async def test_kicad_sees_the_swaps(
    kicad_tools: KiCadTools, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = divider(tmp_path, major=kicad_tools.major)
    await kicad_tools.ok(
        SWAP,
        schematic=str(path),
        kind="pin_labels",
        a={"reference": "R1", "pin": "1"},
        b={"reference": "R2", "pin": "2"},
    )
    await kicad_tools.ok(
        SWAP, schematic=str(path), kind="positions", a={"reference": "R1"}, b={"reference": "R2"}
    )
    found = {
        (m.reference, m.pin): n.name.lstrip("/")
        for n in (await netlist(kicad_tools, path)).nets
        for m in n.nodes
    }
    assert (found["R1", "1"], found["R2", "2"], found["R1", "2"]) == ("B", "A", "MID")
    if kicad_tools.major < 10:
        return
    gates = opamp(tmp_path / "gates")
    await _gate_steps(kicad_tools, gates, monkeypatch)
    found = {
        (m.reference, m.pin): n.name.lstrip("/")
        for n in (await netlist(kicad_tools, gates)).nets
        for m in n.nodes
    }
    assert (found["U1", "2"], found["U1", "3"], found["U1", "5"]) == ("P2", "N2", "P1")
