# SPDX-License-Identifier: Apache-2.0
"""The templates toolset, without KiCad and with the libraries of KiCad 9 and 10."""

from __future__ import annotations

import json
from collections import Counter
from pathlib import Path
from typing import Any

import pytest

from open_kicad_mcp.kicad.cli import CliRunner, run_erc
from open_kicad_mcp.kicad.libraries import find_paths
from open_kicad_mcp.kicad.netlist import export_netlist
from open_kicad_mcp.kicad.schematic.hierarchy import node_property
from open_kicad_mcp.kicad.schematic.instances import split_reference
from open_kicad_mcp.kicad.schematic.symbols import read_symbols
from open_kicad_mcp.kicad.sexpr import parse
from open_kicad_mcp.tools.schematic.templates.library import TEMPLATES, TemplateData
from tests.helpers import Tools

from .builder import Design
from .conftest import KiCadTools

Json = dict[str, Any]
each = pytest.mark.parametrize("template", TEMPLATES, ids=lambda t: t.id)


async def test_scn_sc_sch_084_template_browse(tools: Tools) -> None:
    body = await tools.ok("list_template_categories")
    names = [c["category"] for c in body["categories"]]
    assert len(names) == body["total_templates"] == 6
    assert names == sorted(names)
    assert {c["count"] for c in body["categories"]} == {1}
    body = await tools.ok("search_templates", query="Regulator")
    assert [t["id"] for t in body["templates"]] == ["ldo_3v3", "buck_converter"]
    assert body["templates"][0]["component_count"] == 5
    body = await tools.ok("search_templates", query="zzz")
    assert (body["count"], body["templates"]) == (0, [])
    body = await tools.ok("search_templates", query="regulator switching", category="power")
    assert [t["id"] for t in body["templates"]] == ["buck_converter"]
    body = await tools.ok("search_templates", query="", category="connectivity/i2c")
    assert [t["id"] for t in body["templates"]] == ["i2c_pullups"]
    assert (await tools.fail("search_templates", query=" "))["kind"] == "invalid_argument"
    body = await tools.ok("get_template", template_id="i2c_pullups")
    assert {"from": "R1.2", "net": "SDA", "notes": ""} in body["connections"]
    error = await tools.fail("get_template", template_id="nope")
    assert (error["kind"], error["what"]) == ("not_found", "template")
    assert "search_templates" in error["message"]


@each
def test_templates_are_consistent(template: TemplateData) -> None:
    ids = [c.id for c in template.components]
    assert len(set(ids)) == len(ids)
    pins = [link.source for link in template.connections]
    assert {p.partition(".")[0] for p in pins} == set(ids)
    assert all(count == 1 for count in Counter(pins).values())
    # VIN and the like go to the rest of the design. Nothing else may have one pin.
    uses = Counter(link.net for link in template.connections)
    assert {n for n, count in uses.items() if count == 1} <= {"SDA", "SCL", "LED_IN", "GND"}


async def test_apply_refuses_before_writing(tools: Tools, tmp_path: Path) -> None:
    root = Design(tmp_path / "p").write()
    before = root.read_bytes()
    args = {"schematic": str(root), "template_id": "i2c_pullups"}
    for arguments, kind in (
        ({"net_mappings": {"SDX": "A"}}, "invalid_argument"),
        ({"net_mappings": {"SDA": " "}}, "invalid_argument"),
        ({"template_id": "nope"}, "not_found"),
        ({"spacing": 0}, "invalid_argument"),
    ):
        error = await tools.fail("apply_template", **{**args, **arguments})
        assert error["kind"] == kind, arguments
    assert root.read_bytes() == before


# With KiCad's libraries


@pytest.mark.kicad
@each
async def test_symbols_pins_and_footprints_exist(
    kicad_tools: KiCadTools, tmp_path: Path, template: TemplateData
) -> None:
    """Placing a template proves the symbols. Its checklist must name pins that they have."""
    root = standard_project(kicad_tools, tmp_path / "p")
    body = await kicad_tools.ok(
        "apply_template", schematic=str(root), template_id=template.id, x=152.4, y=25.4
    )
    placed = read_symbols(parse(root.read_bytes(), path=root).root)
    pins = {f"{s.stored_reference}.{p}" for s in placed for q in s.pins for p in (q.number, q.name)}
    assert {c["from"] for c in body["connections"]} <= pins
    folder = stock(kicad_tools, "FOOTPRINT")
    for symbol in placed:
        library, _, name = node_property(symbol.node, "Footprint").partition(":")
        assert (folder / f"{library}.pretty" / f"{name}.kicad_mod").is_file(), (library, name)
    # No two parts touch, and KiCad reads all of them with their numbers.
    listed = await export_netlist(CliRunner(str(kicad_tools.server.settings.kicad_cli)), root)
    assert {c.reference for c in listed.components} == set(body["reference_map"].values())
    assert all(len({n.reference for n in net.nodes}) == 1 for net in listed.nets)


def stock(tools: KiCadTools, kind: str) -> Path:
    return find_paths(str(tools.server.settings.kicad_cli), tools.major).stock[kind]


def standard_project(tools: KiCadTools, folder: Path) -> Path:
    """A project whose symbol table has KiCad's own libraries."""
    root = Design(folder, major=tools.major).write()
    names = {c.lib_id.partition(":")[0] for t in TEMPLATES for c in t.components}
    symbols = stock(tools, "SYMBOL")
    rows = "".join(
        f'(lib (name "{n}")(type "KiCad")(uri "{symbols}/{n}.kicad_sym")(options "")(descr ""))'
        for n in sorted(names)
    )
    (folder / "sym-lib-table").write_text(f"(sym_lib_table (version 7){rows})")
    return root


@pytest.mark.kicad
async def test_scn_sc_sch_085_apply_with_mapping(kicad_tools: KiCadTools, tmp_path: Path) -> None:
    root = standard_project(kicad_tools, tmp_path / "p")
    args = {"schematic": str(root), "template_id": "i2c_pullups"}
    body = await kicad_tools.ok("apply_template", **args, net_mappings={"SDA": "I2C_SDA"})
    assert [(p["reference"], p["x"], p["y"], p["value"]) for p in body["placed"]] == [
        ("R1", 101.6, 101.6, "4.7k"),
        ("R2", 101.6, 116.84, "4.7k"),
    ]
    sda = next(c for c in body["connections"] if c["net"] == "I2C_SDA")
    assert (sda["from"], sda["mapped_from"], sda["done"]) == ("R1.2", "SDA", False)
    assert body["outcome"]["completed"] == 2
    report, _ = await run_erc(CliRunner(str(kicad_tools.server.settings.kicad_cli)), root)
    assert "unannotated" not in {v.rule for v in report.violations}

    # SC-SCH-086, first half
    body = await kicad_tools.ok("apply_template", **args)
    assert body["reference_map"] == {"R1": "R3", "R2": "R4"}
    assert {c["from"].partition(".")[0] for c in body["connections"]} == {"R3", "R4"}
    body = await kicad_tools.ok("apply_template", **args, ref_start=2, x=127)
    assert body["reference_map"] == {"R1": "R5", "R2": "R6"}
    body = await kicad_tools.ok("apply_template", **args, ref_start=100, x=152.4)
    assert body["reference_map"] == {"R1": "R100", "R2": "R101"}
    body = await kicad_tools.ok("apply_template", **args, x=25.4)
    assert body["reference_map"] == {"R1": "R102", "R2": "R103"}


def runner(tools: KiCadTools) -> CliRunner:
    return CliRunner(str(tools.server.settings.kicad_cli), timeout_s=90)


def wanted(body: Json, root: Path) -> dict[str, frozenset[str]]:
    """The pins on each net by number, from the list of connections that the tool returned."""
    numbers: dict[str, str] = {}
    for symbol in read_symbols(parse(root.read_bytes(), path=root).root):
        for pin in symbol.pins:
            for name in (pin.number, pin.name):
                numbers[f"{symbol.stored_reference}.{name}"] = (
                    f"{symbol.stored_reference}.{pin.number}"
                )
    found: dict[str, set[str]] = {}
    for item in body["connections"]:
        found.setdefault(item["net"], set()).add(numbers[item["from"]])
    return {net: frozenset(pins) for net, pins in found.items()}


async def kicad_groups(tools: KiCadTools, root: Path) -> dict[str, frozenset[str]]:
    """KiCad's nets that have a name, without the sheet path that local labels get."""
    netlist = await export_netlist(runner(tools), root)
    return {
        net.name.removeprefix("/"): frozenset(f"{n.reference}.{n.pin}" for n in net.nodes)
        for net in netlist.nets
        if net.named
    }


@pytest.mark.kicad
@each
async def test_connected_templates_have_the_nets_they_promise(
    kicad_tools: KiCadTools, tmp_path: Path, template: TemplateData
) -> None:
    """SC-SCH-086, second half, for every template. KiCad's netlist has these nets and no more."""
    root = standard_project(kicad_tools, tmp_path / "p")
    args = {"schematic": str(root), "template_id": template.id, "connect": True}
    first = await kicad_tools.ok("apply_template", **args, x=76.2, y=25.4)
    assert all(c["done"] for c in first["connections"])
    nets = wanted(first, root)
    assert set(nets) == set(template.nets)
    assert await kicad_groups(kicad_tools, root) == nets
    report, _ = await run_erc(runner(kicad_tools), root)
    structural = {"unannotated", "duplicate_reference", "pin_not_connected", "multiple_net_names"}
    loose = {v.rule for v in report.violations} & structural
    # SBU, EN and the free port pins are meant to stay open, and only those.
    open_pins = {"usb_c_5v_sink", "stm32_minimal", "buck_converter"}
    assert loose <= ({"pin_not_connected"} if template.id in open_pins else set())

    # A second one with its own nets beside it changes nothing about the first.
    names = {net: f"{net}_B" for net in template.nets if net != "GND"}
    second = await kicad_tools.ok("apply_template", **args, x=203.2, y=25.4, net_mappings=names)
    more = wanted(second, root)
    joined = {
        net: nets.get(net, frozenset[str]()) | more.get(net, frozenset[str]())
        for net in {*nets, *more}
    }
    assert await kicad_groups(kicad_tools, root) == joined


@pytest.mark.kicad
async def test_connecting_refuses_to_touch_other_nets(
    kicad_tools: KiCadTools, tmp_path: Path
) -> None:
    """A wire of another net runs where a pin of the template lands."""
    root = standard_project(kicad_tools, tmp_path / "p")
    other = Design(tmp_path / "x", name="p", major=kicad_tools.major)
    other.root.wire((88.9, 97.79), (114.3, 97.79))
    other.root.label("OTHER", (88.9, 97.79))
    root.write_bytes(other.write().read_bytes())
    before = root.read_bytes()
    error = await kicad_tools.fail(
        "apply_template", schematic=str(root), template_id="i2c_pullups", connect=True
    )
    assert error["kind"] == "plan_blocked"
    assert root.read_bytes() == before


@pytest.mark.kicad
async def test_every_prefix_has_its_own_numbers(kicad_tools: KiCadTools, tmp_path: Path) -> None:
    root = standard_project(kicad_tools, tmp_path / "p")
    body: Json = {}
    for _ in range(2):
        body = await kicad_tools.ok(
            "apply_template", schematic=str(root), template_id="led_indicator", x=50.8
        )
        root_text = root.read_text()
        assert all(uuid in root_text for uuid in (p["uuid"] for p in body["placed"]))
    assert body["reference_map"] == {"R1": "R2", "D1": "D2"}
    assert {split_reference(r)[0] for r in body["reference_map"].values()} == {"R", "D"}


@pytest.mark.kicad
async def test_scn_sc_sch_087_refusal_leaves_the_file(
    kicad_tools: KiCadTools, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "empty").mkdir()
    monkeypatch.setenv(f"KICAD{kicad_tools.major}_SYMBOL_DIR", str(tmp_path / "empty"))
    root = Design(tmp_path / "p", major=kicad_tools.major).write()
    before = root.read_bytes()
    error = await kicad_tools.fail("apply_template", schematic=str(root), template_id="ldo_3v3")
    assert error["kind"] == "not_found", json.dumps(error)
    assert root.read_bytes() == before
