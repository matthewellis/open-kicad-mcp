# SPDX-License-Identifier: Apache-2.0
"""Netlist export and parsing."""

from __future__ import annotations

import textwrap
from pathlib import Path

import pytest

from open_kicad_mcp.errors import ErrorKind, OkmError
from open_kicad_mcp.kicad.cli import CliRunner
from open_kicad_mcp.kicad.discovery import private_env
from open_kicad_mcp.kicad.netlist import Netlist, export_netlist, natural_key, parse_netlist
from open_kicad_mcp.kicad.sandbox import SandboxInstall
from tests.fixtures.generator import EXPECTED_NETLIST, write_divider_project
from tests.tools.schematic.builder import Design


def _xml(suffix: str = "", code: int = 1, nets: str = "") -> str:
    """A small netlist. ``suffix`` is what KiCad 10 adds to the pin names in nets."""
    s = f"{suffix}3" if suffix else ""
    return textwrap.dedent(f"""\
        <export version="E"><design><tool>Eeschema test</tool></design>
        <components>
          <comp ref="U10"><value>MCU</value><footprint>~</footprint>
            <libsource lib="t" part="MCU" description=""/><property name="dnp"/>
            <sheetpath names="/A &amp; B/" tstamps="/box/"/><tstamps>u1 u2</tstamps></comp>
          <comp ref="U2"><value>~</value><libsource lib="" part="MCU" description=""/>
            <sheetpath names="/" tstamps="/"/><tstamps>u3</tstamps></comp>
        </components>
        <libparts><libpart lib="t" part="MCU"><pins>
          <pin num="3" name="PA_3" type="input"/><pin num="4" name="~" type="passive"/>
        </pins></libpart></libparts>
        <nets>
          <net code="{code}" name="/B"><node ref="U10" pin="4" pintype="passive+no_connect"/>
            <node ref="U10" pin="3" pinfunction="PA_3{s}" pintype="input"/></net>
          <net code="{code + 1}" name="unconnected-(U2-Pad1)"><node ref="U2" pin="1"/></net>{nets}
        </nets></export>""")


@pytest.mark.parametrize("suffix", ["", "_"])
def test_parse(suffix: str) -> None:
    netlist = parse_netlist(_xml(suffix))
    assert [c.reference for c in netlist.components] == ["U2", "U10"]
    part = netlist.by_reference["U10"]
    assert (part.value, part.footprint, part.lib_id) == ("MCU", "", "t:MCU")
    assert (part.sheet_path, part.sheet_uuid_path) == ("/A & B/", "/box")
    assert part.uuids == ("u1", "u2")
    assert part.dnp
    assert not part.exclude_from_bom
    assert [(p.number, p.name) for p in part.pins] == [("3", "PA_3"), ("4", "")]
    root = netlist.by_reference["U2"]
    assert (root.value, root.lib_id, root.sheet_uuid_path) == ("", "MCU", "")
    net = netlist.by_name["/B"]
    assert [(n.pin, n.name, n.type, n.no_connect) for n in net.nodes] == [
        ("3", "PA_3", "input", False),
        ("4", "", "passive", True),
    ]
    assert net.named
    assert not net.unconnected
    lone = netlist.net_of("U2", "1")
    assert lone is not None
    assert lone.unconnected
    assert not lone.named
    assert netlist.net_of("U2", "2") is None


def test_hash_ignores_net_codes_only() -> None:
    first = parse_netlist(_xml())
    assert parse_netlist(_xml(code=7)).sha256 == first.sha256
    assert parse_netlist(_xml(nets='<net code="9" name="X"/>')).sha256 != first.sha256


@pytest.mark.parametrize("data", ["", "<export>", "<export/>", "<other/>"])
def test_unusable_output(data: str) -> None:
    with pytest.raises(OkmError) as caught:
        parse_netlist(data)
    assert caught.value.kind is ErrorKind.EXTERNAL_TOOL_FAILED


def test_natural_key() -> None:
    assert sorted(["R10", "R2", "#PWR1", "R", "10", "9"], key=natural_key) == [
        "9",
        "10",
        "#PWR1",
        "R",
        "R2",
        "R10",
    ]


def groups(netlist: Netlist) -> dict[str, set[tuple[str, str]]]:
    return {n.name: {(x.reference, x.pin) for x in n.nodes} for n in netlist.nets}


@pytest.mark.kicad
async def test_export(kicad_install: SandboxInstall, tmp_path: Path) -> None:
    major = int(kicad_install.version.split(".")[0])
    runner = CliRunner(kicad_install.cli, timeout_s=90, env=private_env(tmp_path / "env"))
    divider = write_divider_project(tmp_path / "divider", major=major)
    netlist = await export_netlist(runner, divider.schematic)
    assert groups(netlist) == {f"/{name}": pins for name, pins in EXPECTED_NETLIST.items()}
    assert netlist.by_reference["J1"].footprint == "okm_fixture:Conn_01x03"

    design = Design(tmp_path / "flags", major=major)
    root, amp = design.root, design.sheet("amp.kicad_sch")
    root.symbol("R", "R1", (50.8, 50.8), dnp=True)
    root.symbol("R", "R2", (60.96, 50.8), in_bom=False)
    root.symbol("R", "R3", (71.12, 50.8), on_board=False)
    root.no_connect((50.8, 46.99))
    root.wire((50.8, 54.61), (60.96, 54.61))
    root.power("+5V", (71.12, 46.99))
    root.symbol("OPAMP2", "U1", (101.6, 50.8))
    root.symbol("OPAMP2", "U1", (101.6, 76.2), unit=2)
    boxes = [root.box(name, amp, (152.4, y), []) for name, y in (("Amp A", 50.8), ("Amp B", 101.6))]
    amp.symbol("R", ("R20", "R21"), (50.8, 50.8))
    amp.label("X", (50.8, 54.61))
    netlist = await export_netlist(runner, design.write())
    parts = netlist.by_reference
    assert parts["R1"].dnp
    assert parts["R2"].exclude_from_bom
    assert parts["R3"].exclude_from_board
    assert len(parts["U1"].uuids) == 2
    assert len(parts["U1"].pins) == 8
    assert (parts["R20"].sheet_path, parts["R20"].sheet_uuid_path) == ("/Amp A/", f"/{boxes[0]}")
    assert (parts["R21"].sheet_path, parts["R21"].sheet_uuid_path) == ("/Amp B/", f"/{boxes[1]}")
    flagged = netlist.net_of("R1", "1")
    assert flagged is not None
    assert flagged.unconnected
    assert flagged.nodes[0].no_connect
    joined = netlist.net_of("R1", "2")
    assert joined is not None
    assert not joined.named
    assert not joined.unconnected
    assert {n.reference for n in joined.nodes} == {"R1", "R2"}
    assert groups(netlist)["+5V"] == {("R3", "1")}
    assert groups(netlist)["/Amp B/X"] == {("R21", "2")}
    plus = netlist.net_of("U1", "3")
    assert plus is not None
    assert plus.nodes[0].name == "+"
