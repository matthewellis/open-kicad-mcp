# SPDX-License-Identifier: Apache-2.0
"""KiCad 9 and 10 load every symbol edit, and keep all of it when they save the library."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from open_kicad_mcp.kicad.formats import inspect
from open_kicad_mcp.kicad.library_edit import find_property
from open_kicad_mcp.kicad.sandbox import SandboxInstall
from open_kicad_mcp.kicad.sexpr import Node, parse_file
from open_kicad_mcp.kicad.symbol_edit import SymbolBody, read_settings
from open_kicad_mcp.kicad.symbol_graphics import shape_ids
from open_kicad_mcp.kicad.symbol_pins import table
from tests.fixtures.generator import write_divider_project
from tests.helpers import Tools

from .test_authoring_kicad import Cli
from .test_editing_symbols import ALL_SHAPES, NC, graphics, make_library, pins, settings

pytestmark = pytest.mark.kicad


@pytest.fixture
def cli(kicad_install: SandboxInstall, tmp_path: Path) -> Cli:
    return Cli(kicad_install, tmp_path)


@pytest.fixture
async def library(tools: Tools, cli: Cli, tmp_path: Path) -> Path:
    return await make_library(tools, tmp_path, cli.major)


def content(path: Path) -> dict[str, Any]:
    """Pins, settings, fields and the number of graphics in each part of every symbol."""
    document = parse_file(path)
    info = inspect(document)
    found: dict[str, Any] = {}
    for node in document.root.find_all("symbol"):
        found[node.get(0) or ""] = {
            "settings": read_settings(node),
            "fields": sorted(p.get(0) or "" for p in node.find_all("property")),
            "locked": find_property(node, "ki_locked") is not None,
            "extends": node.value_of("extends"),
        }
        if node.value_of("extends") is None:
            body = SymbolBody(node, info)
            found[node.get(0) or ""]["pins"] = table(body)
            places = sorted((u, s, n.head) for u, s, _, n in shape_ids(body).values())
            found[node.get(0) or ""]["graphics"] = places
    return found


def same(cli: Cli, library: Path) -> None:
    saved = cli.loads(library)
    assert content(saved) == content(library)
    assert texts(parse_file(saved).root) == texts(parse_file(library).root)


def texts(root: Node) -> list[tuple[str | None, ...]]:
    return sorted(
        (n.get(0), n.get(1), *(a.value for a in at.atoms()))
        for n in root.walk()
        if n.head in ("text", "text_box") and (at := n.find("at")) is not None
    )


async def test_scn_sc_inv_lib_001_to_004_pins(tools: Tools, cli: Cli, library: Path) -> None:
    edit = pins(tools, library)
    alternates = [{"name": "ALT", "type": "output", "style": "clock"}]
    await edit("add", pins=[{**NC, "alternates": alternates, "name_size": 1, "hidden": True}])
    await edit("update", pins=[{"number": "1", "name": "A", "number_size": 0.8, "length": 0}])
    await edit("update", pins=[{"number": "3", "hidden": False, "style": "inverted_clock"}])
    if cli.major >= 10:
        stacked = {**NC, "number": "[5-7]", "x": 2.54, "type": "power_in"}
        await edit("add", pins=[stacked, {**stacked, "number": "[8,A1]", "x": -2.54}])
    amplifier = pins(tools, library, "OPAMP_Test")
    push = {"from_pin": "1", "properties": ["length", "name_size"]}
    await amplifier("update", pins=[{"number": "1", "length": 3.81, "name_size": 1}])
    await amplifier("push_properties", push=push)
    await pins(tools, library, "JUMPER_Test")(
        "renumber", renumber={"start": 1, "step": 2, "prefix": "P"}
    )
    same(cli, library)


async def test_scn_sc_inv_lib_005_and_006_graphics(tools: Tools, cli: Cli, library: Path) -> None:
    edit = graphics(tools, library)
    await edit("add", shapes=ALL_SHAPES)
    await edit("add", shapes=ALL_SHAPES, unit=1, body_style=1, private=True)
    await edit("move_anchor", anchor={"dx": 2.54, "dy": -1.27})
    same(cli, library)


async def test_scn_sc_inv_lib_007_to_010_settings(tools: Tools, cli: Cli, library: Path) -> None:
    edit = settings(tools, library)
    wanted: dict[str, Any] = {
        "keywords": "op amp",
        "description": 'Dual "amplifier"',
        "footprint_filters": ["SO*", "DIP*"],
        "show_pin_numbers": False,
        "units_interchangeable": False,
        "pin_name_offset": 0,
        "exclusions": {"exclude_from_sim": True, "in_bom": False, "on_board": False},
    }
    if cli.major >= 10:
        wanted["exclusions"]["in_pos_files"] = False
        wanted["unit_names"] = {"1": "Left", "2": "Right"}
        jumper = settings(tools, library, "JUMPER_Test")
        await jumper(
            jumper_pin_groups=[["1", "2"], ["3", "4"]], duplicate_pin_numbers_are_jumpers=True
        )
        await jumper(body_style_names=["Normal", "IEC", "DeMorgan"], unit_names={"1": "Only"})
        add = pins(tools, library, "JUMPER_Test")
        for style in (2, 3):
            await add("add", pins=[{**NC, "number": f"1{style}", "body_style": style}])
        await jumper(unit_names={"1": "Every"})
        await settings(tools, library, "R_Test")(power="local")
    else:
        await settings(tools, library, "R_Test")(power="global")
    await edit(**wanted)
    await settings(tools, library, "R_Derived")(keywords="mine", footprint_filters=["R_*"])
    for action, args in (
        ("derive", {"symbol": "OPAMP_Test", "new_name": "LM358"}),
        ("flatten", {"symbol": "LM358", "new_name": "LM358_Flat", "keep_derived": True}),
        ("flatten", {"symbol": "R_Derived"}),
    ):
        await tools.ok("derive_library_symbol", library=str(library), action=action, **args)
    same(cli, library)


async def test_scn_sc_inv_lib_004_embedded_copy_loads(
    tools: Tools, cli: Cli, tmp_path: Path
) -> None:
    fixture = write_divider_project(tmp_path / "divider", major=cli.major)
    target = {
        "schematic": str(fixture.schematic),
        "symbol": f"{fixture.symbol_library.stem}:Conn_01x03",
    }
    rename = [{"number": "1", "new_name": "IN", "new_number": "11"}]
    await tools.ok("edit_library_symbol_pins", action="update", pins=rename, **target)
    await tools.ok("edit_library_symbol_graphics", action="add", shapes=ALL_SHAPES, **target)
    report, netlist = tmp_path / "erc.json", tmp_path / "net.xml"
    cli("sch", "erc", "--format", "json", "-o", str(report), str(fixture.schematic))
    cli(
        *("sch", "export", "netlist", "--format", "kicadxml"),
        *("-o", str(netlist), str(fixture.schematic)),
    )
    assert "violations" in json.dumps(json.loads(report.read_text()))
    assert 'pin="11" pinfunction="IN' in netlist.read_text()
