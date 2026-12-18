# SPDX-License-Identifier: Apache-2.0
"""The net tools of sch_analysis against kicad-cli 9 and 10."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from open_kicad_mcp.kicad.cli import CliRunner
from open_kicad_mcp.kicad.netlist import export_netlist
from open_kicad_mcp.kicad.schematic import nets
from tests.helpers import Tools
from tests.kicad.schematic.test_connectivity import hierarchy_design

from .builder import Design
from .conftest import KiCadTools
from .test_analysis import check_504, codes, near_miss, pins, two_sheets

pytestmark = pytest.mark.kicad

Json = dict[str, Any]


async def oracle(tools: Tools, root: Path) -> dict[str, set[str]]:
    """Pins per net, straight from kicad-cli."""
    netlist = await export_netlist(CliRunner(str(tools.server.settings.kicad_cli)), root)
    return {
        net.name: {f"{n.reference}.{n.pin}" for n in net.nodes}
        for net in netlist.nets
        if not net.unconnected
    }


async def test_scn_sc_sch_503_power_names(kicad_tools: KiCadTools, tmp_path: Path) -> None:
    design = Design(tmp_path / "p", major=kicad_tools.major)
    design.root.symbol("R", "R1", (50.8, 54.61))
    design.root.wire((50.8, 50.8), (63.5, 50.8))
    design.root.power("+3V3", (63.5, 50.8))
    design.root.power("PWR_FLAG", (50.8, 50.8))
    root = design.write()
    args = {"include_pins": True, "scope": "hierarchy"}
    body = await kicad_tools.ok("list_schematic_nets", schematic=str(root), **args)
    assert body["connectivity_source"] == "netlist"
    assert body["count"] == 1
    net = body["nets"][0]
    assert (net["name"], net["net"], net["sources"]) == ("+3V3", "+3V3", ["power_symbol"])
    assert pins(net["pins"]) == {"R1.1"} == (await oracle(kicad_tools, root))["+3V3"]
    assert net["pin_count"] == 1
    assert body["warnings"] == []


async def test_scn_sc_sch_504_pins_on_a_net(kicad_tools: KiCadTools, tmp_path: Path) -> None:
    design = two_sheets(tmp_path / "p", kicad_tools.major)
    await check_504(kicad_tools, design, "auto")
    path = str(design.root.path)
    body = await kicad_tools.ok("get_net_connections", schematic=path, net="VCC")
    assert body["connectivity_source"] == "netlist"
    assert pins(body["pins"]) == (await oracle(kicad_tools, design.root.path))["VCC"]
    # With pins, equal names on different nets are listed apart.
    args = {"schematic": path, "include_pins": True, "scope": "hierarchy"}
    listed = (await kicad_tools.ok("list_schematic_nets", **args))["nets"]
    assert {n["net"]: pins(n["pins"]) for n in listed if n["name"] == "EN"} == {
        "/EN": {"C1.2"},
        "/Sensor/EN": {"U2.1"},
    }


async def test_scn_sc_sch_506_oracle(kicad_tools: KiCadTools, tmp_path: Path) -> None:
    design = Design(tmp_path / "p", major=kicad_tools.major)
    design.root.wire((50.8, 50.8), (76.2, 50.8))
    design.root.label("N1", (50.8, 50.8))
    design.root.symbol("R", "R2", (50.8, 54.61))
    design.root.wire((63.5, 50.8), (63.5, 63.5))
    design.root.symbol("R", "R1", (63.5, 67.31))
    for expected in ({"R2.1"}, {"R1.1", "R2.1"}):
        root = design.write()
        body = await kicad_tools.ok("get_net_connectivity", schematic=str(root), net="N1")
        assert pins(body["pins"]) == expected == (await oracle(kicad_tools, root))["/N1"]
        design.root.junction((63.5, 50.8))


async def test_scn_sc_sch_507_pin_and_component_nets(
    kicad_tools: KiCadTools, tmp_path: Path
) -> None:
    design = Design(tmp_path / "p", major=kicad_tools.major)
    root = design.root
    root.symbol("OPAMP2", "U1", (50.8, 50.8), unit=1)  # pins 3, 2, 1
    root.symbol("OPAMP2", "U1", (101.6, 50.8), unit=2)  # pins 5, 6, 7
    root.label("IN", (43.18, 48.26))
    root.label("FB", (43.18, 53.34))
    root.label("FB", (58.42, 50.8))
    root.no_connect((93.98, 48.26))
    root.symbol("HIDDEN", "U2", (152.4, 50.8))
    root.symbol("R", "R1", (43.18, 44.45))  # pin 2 on IN
    path = str(design.write())

    body = await kicad_tools.ok("get_pin_connections", schematic=path, reference="U1", pin="3")
    expected = {"pin_name": "+", "pin_type": "input", "unit": 1, "net": "/IN", "net_named": True}
    assert body.items() >= {**expected, "x": 43.18, "y": 48.26}.items()
    assert body["net_names"] == ["IN"]
    assert pins(body["connected"]) == {"R1.2"}
    body = await kicad_tools.ok("get_component_nets", schematic=path, reference="U1")
    assert body["units"] == [1, 2]
    assert body["lib_id"] == "lib:OPAMP2"
    assert {p["pin"]: (p["unit"], p["placed"], p["net"]) for p in body["pins"]} == {
        "1": (1, True, "/FB"),
        "2": (1, True, "/FB"),
        "3": (1, True, "/IN"),
        "4": (3, False, None),
        "5": (2, True, None),
        "6": (2, True, None),
        "7": (2, True, None),
        "8": (3, False, None),
    }
    assert [p["pin"] for p in body["pins"] if p["no_connect"]] == ["5"]
    ask = {"schematic": path, "reference": "U1"}
    error = await kicad_tools.fail("get_pin_connections", **ask, pin="+")
    assert (error["kind"], error["candidates"]) == ("ambiguous_target", ["3", "5"])
    for missing in ("99", "8"):
        error = await kicad_tools.fail("get_pin_connections", **ask, pin=missing)
        assert (error["kind"], error["what"]) == ("not_found", "pin")
    body = await kicad_tools.ok("get_pin_connections", schematic=path, reference="U2", pin="VDD")
    assert (body["pin"], body["net"], body["hidden_power"]) == ("3", "VDD", True)
    assert body["net_named"]
    assert body["net_names"] == []


async def test_scn_sc_sch_514_single_pin_nets(kicad_tools: KiCadTools, tmp_path: Path) -> None:
    design = Design(tmp_path / "p", major=kicad_tools.major)
    root, child = design.root, design.sheet("s.kicad_sch")
    root.power("+5V", (101.6, 25.4))
    root.symbol("IC", "U1", (50.8, 50.8))
    root.wire((43.18, 50.8), (38.1, 50.8))
    root.label("DBG", (38.1, 50.8))
    root.glabel("IRQ", (43.18, 53.34))
    root.box("S", child, (101.6, 50.8))
    child.symbol("IC", "U2", (50.8, 50.8))
    child.glabel("IRQ", (43.18, 50.8))
    path = str(design.write())
    body = await kicad_tools.ok("find_single_pin_nets", schematic=path)
    found = {n["net"]: n for n in body["nets"]}
    assert {name: n["pin_count"] for name, n in found.items()} == {"+5V": 0, "/DBG": 1}
    assert not any(n["cross_sheet_unverified"] for n in found.values())
    assert found["/DBG"]["label_types"] == ["local_label"]
    assert found["+5V"]["location"]["x"] == 101.6
    args = {"connectivity_source": "file_trace"}
    body = await kicad_tools.ok("find_single_pin_nets", schematic=path, **args)
    unverified = {n["net"]: n["cross_sheet_unverified"] for n in body["nets"]}
    assert unverified == {"+5V": True, "/DBG": False, "IRQ": True}
    loose = Design(tmp_path / "loose", major=kicad_tools.major, project=False)
    loose.root.glabel("X", (50.8, 50.8))
    body = await kicad_tools.ok("find_single_pin_nets", schematic=str(loose.write()))
    assert body["connectivity_source"] == "file_trace"
    assert codes(body) == {"no_project_root"}


async def test_scn_sc_sch_516_netlist_summary(kicad_tools: KiCadTools, tmp_path: Path) -> None:
    design = hierarchy_design(tmp_path / "p", kicad_tools.major)
    design.root.symbol("IC", "U1", (203.2, 50.8), dnp=True)
    design.root.symbol("R", "C1", (195.58, 46.99))  # pin 2 on U1 pin 1
    path = str(design.write())
    bodies: list[Json] = []
    for source in ("netlist", "file_trace"):
        args = {"connectivity_source": source, "include_pin_positions": True}
        body = await kicad_tools.ok("get_netlist_summary", schematic=path, **args)
        assert body["connectivity_source"] == source
        assert body["warnings"] == []
        bodies.append(body)
    kicad, traced = bodies
    expected = await oracle(kicad_tools, design.root.path)
    assert {n["name"]: pins(n["pins"]) for n in kicad["nets"]} == expected
    pair = next(n for n in kicad["nets"] if pins(n["pins"]) == {"C1.2", "U1.1"})
    assert not pair["named"]
    assert pair["name"].startswith("Net-(")
    refs = [c["reference"] for c in kicad["components"]]
    assert "C1" in refs
    assert not any(r.startswith("#") for r in refs)
    assert next(c for c in kicad["components"] if c["reference"] == "U1")["dnp"]

    # Both sources agree on everything but the names that KiCad makes up.
    def facts(body: Json) -> tuple[Any, ...]:
        made_up = {n["name"] for n in body["nets"] if not n["named"]}
        for component in body["components"]:
            for pin in component["pins"]:
                pin["net"] = "?" if pin["net"] in made_up else pin["net"]
        named = {n["name"]: n["pins"] for n in body["nets"] if n["named"]}
        return body["components"], named, body["unconnected_pin_count"], body["net_count"]

    assert facts(kicad) == facts(traced)
    sheet = str(design.sheet("deep.kicad_sch").path)
    body = await kicad_tools.ok("get_netlist_summary", schematic=sheet, scope="file")
    assert [c["reference"] for c in body["components"]] == ["R301", "R401"]
    assert {n["name"]: pins(n["pins"]) for n in body["nets"]}["GND"] == {"R301.2", "R401.2"}


async def test_scn_sc_sch_517_oracle(kicad_tools: KiCadTools, tmp_path: Path) -> None:
    root = near_miss(tmp_path / "p", major=kicad_tools.major).write()
    assert "/N" not in await oracle(kicad_tools, root)
    args = {"schematic": str(root)}
    plan = (await kicad_tools.ok("fix_connectivity", **args))["plan_revision"]
    await kicad_tools.ok("fix_connectivity", **args, dry_run=False, expected_plan_revision=plan)
    assert (await oracle(kicad_tools, root))["/N"] == {"R1.1"}
    body = await kicad_tools.ok("get_net_connections", **args, net="N")
    assert body["net"] == "/N"
    assert pins(body["pins"]) == {"R1.1"}


async def test_buses_between_sheets(kicad_tools: KiCadTools, tmp_path: Path) -> None:
    """KiCad's netlist follows a bus through a sheet pin; labels on both sides belong to the net."""
    design = Design(tmp_path / "p", major=kicad_tools.major)
    child = design.sheet("c.kicad_sch")
    design.root.box("C", child, (101.6, 50.8), [("D[0..1]", (101.6, 60.96))])
    design.root.label("D[0..1]", (76.2, 60.96))
    child.hlabel("D[0..1]", (76.2, 60.96))
    for sheet, reference in ((design.root, "R1"), (child, "R2")):
        sheet.bus((76.2, 60.96), (88.9, 60.96))
        sheet.bus((88.9, 60.96), (101.6, 60.96))
        sheet.entry((88.9, 60.96), (2.54, 2.54))
        sheet.symbol("R", reference, (91.44, 67.31))
        sheet.label("D0", (91.44, 63.5))
    path = str(design.write())
    body = await kicad_tools.ok("get_net_connections", schematic=path, net="D0")
    assert body["net"] == "/D0"
    assert pins(body["pins"]) == {"R1.1", "R2.1"}
    assert body["label_count"] == 2
    assert body["warnings"] == []
    args = {"schematic": path, "connectivity_source": "file_trace"}
    body = await kicad_tools.ok("get_netlist_summary", **args)
    assert codes(body) == {"buses_not_traced"}


async def test_netlist_is_cached_until_a_file_changes(
    kicad_tools: KiCadTools, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    runs = 0
    real = nets.export_netlist
    edit = None

    async def counted(*args: Any, **kwargs: Any) -> Any:
        nonlocal runs
        runs += 1
        found = await real(*args, **kwargs)
        if edit is not None:
            edit(runs)
        return found

    monkeypatch.setattr(nets, "export_netlist", counted)
    design = two_sheets(tmp_path / "p", kicad_tools.major)
    path = str(design.root.path)
    for _ in range(2):
        await kicad_tools.ok("get_net_components", schematic=path, net="VCC")
    assert runs == 1
    sensor = design.sheet("sensor.kicad_sch")

    def save(run: int) -> None:
        sensor.label(f"NEW{run}", (43.18, 53.34 + 2.54 * run))
        if run == 2:
            design.write()

    # One save during the export: the answer is of the new files.
    edit = save
    sensor.label("NEW", (43.18, 53.34))
    design.write()
    body = await kicad_tools.ok("get_net_connections", schematic=path, net="NEW2")
    assert runs == 3
    assert body["connectivity_source"] == "netlist"

    def always(run: int) -> None:
        sensor.label(f"MORE{run}", (10, 10))
        design.write()

    edit = always
    sensor.label("OTHER", (10, 10))
    design.write()
    error = await kicad_tools.fail("get_net_connections", schematic=path, net="NEW2")
    assert error["kind"] == "conflict"
