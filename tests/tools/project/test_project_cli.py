# SPDX-License-Identifier: Apache-2.0
"""What kicad-cli makes of the files that the project tools write."""

from __future__ import annotations

import json
import re
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from open_kicad_mcp.kicad import embedded_files as embedded
from open_kicad_mcp.kicad.sexpr import Node, build, parse_file, sym
from tests.fixtures.generator import FixtureProject

from .conftest import KiCadTools
from .demo import edit_json, without_state, write_demo
from .test_project_settings import add_source_settings

pytestmark = pytest.mark.kicad

LEGACY_LIBRARY = """EESchema-LIBRARY Version 2.4
#encoding utf-8
#
# THING
#
DEF THING U 0 40 Y Y 1 F N
F0 "U" 0 150 50 H V C CNN
F1 "THING" 0 -150 50 H V C CNN
F2 "" 0 0 50 H I C CNN
F3 "" 0 0 50 H I C CNN
DRAW
S -100 100 100 -100 0 1 10 f
X IN 1 -200 0 100 R 50 50 1 1 I
X OUT 2 200 0 100 L 50 50 1 1 O
ENDDRAW
ENDDEF
#
#End Library
"""


@pytest.fixture
def demo(kicad_tools: KiCadTools, tmp_path: Path) -> FixtureProject:
    return write_demo(tmp_path / "demo", major=kicad_tools.major)


def netlist(tools: KiCadTools, schematic: Path) -> Node:
    output = tools.root / "out.net"
    tools.cli("sch", "export", "netlist", "-o", output, schematic)
    return parse_file(output).root


def parts(net: Node) -> set[str | None]:
    components = net.find("components")
    assert components is not None
    return {c.value_of("ref") for c in components.find_all("comp")}


PARTS = {"R1", "R2", "J1", "R11", "R12", "J11"}


async def test_scn_sc_prj_019(kicad_tools: KiCadTools, demo: FixtureProject) -> None:
    assert parts(netlist(kicad_tools, demo.schematic)) == PARTS
    args: dict[str, Any] = {"project": str(demo.project), "new_name": "board2"}
    plan = await kicad_tools.ok("rename_project", **args)
    await kicad_tools.ok(
        "rename_project", **args, dry_run=False, expected_plan_revision=plan["plan_revision"]
    )
    schematic = demo.folder / "board2.kicad_sch"
    assert parts(netlist(kicad_tools, schematic)) == PARTS
    kicad_tools.cli(
        "pcb", "drc", "-o", kicad_tools.root / "a.rpt", demo.folder / "board2.kicad_pcb"
    )


async def test_scn_sc_prj_025_and_026(
    kicad_tools: KiCadTools, demo: FixtureProject, tmp_path: Path
) -> None:
    before = without_state(demo.folder)
    args: dict[str, Any] = {"project": str(demo.project)}
    result = await kicad_tools.ok("snapshot_project", **args, label="pre edit")
    folder = Path(result["snapshot_dir"])
    for name in ("demo.pdf", "demo_pcb.pdf"):
        assert (folder / name).read_bytes().startswith(b"%PDF")
    assert (folder / "demo.kicad_sch").read_bytes() == before["demo.kicad_sch"]
    assert json.loads((folder / "snapshot.json").read_bytes())["label"] == "pre edit"
    assert without_state(demo.folder) == before
    args.update(output_dir=str(tmp_path / "snaps"), include=["pdf"])
    made = [(await kicad_tools.ok("snapshot_project", **args))["snapshot_dir"] for _ in range(2)]
    assert len(set(made)) == 2
    for path in made:
        assert {p.suffix for p in Path(path).iterdir()} == {".pdf", ".json"}


async def test_scn_sc_inv_prj_002_loads(
    kicad_tools: KiCadTools, demo: FixtureProject, tmp_path: Path
) -> None:
    folder = tmp_path / "templates"
    await kicad_tools.ok(
        "save_project_as_template", project=str(demo.project), name="tpl", template_dir=str(folder)
    )
    made = await kicad_tools.ok(
        "create_project",
        directory=str(tmp_path / "amp"),
        name="amp",
        template=str(folder / "tpl"),
    )
    schematic = made["project"]["schematic"]
    kicad_tools.cli("sch", "erc", "-o", tmp_path / "erc.rpt", schematic)
    assert parts(netlist(kicad_tools, Path(schematic))) == PARTS


async def test_scn_sc_inv_prj_011_netlist(kicad_tools: KiCadTools, demo: FixtureProject) -> None:
    """A bus labelled with the alias joins the labels of its members."""
    values = {"DATA": ["WR", "RD"]}
    args: dict[str, Any] = {"project": str(demo.project), "section": "bus_aliases"}
    if kicad_tools.major == 9:
        error = await kicad_tools.fail("set_kicad_project_settings", **args, values=values)
        assert error["kind"] == "unsupported_capability"
        return
    edit_json(demo.project, lambda b: b.setdefault("schematic", {}).pop("bus_aliases", None))
    for name in ("child.kicad_sch", "demo.kicad_sch"):
        # VIN of each sheet is labelled WR and tied to the bus; sheets connect through it.
        path = demo.folder / name
        path.write_text(path.read_text().replace('"VIN"', '"WR"'))
    doc = parse_file(demo.schematic)
    x, y = 101.6, 69.85  # the end of the WR wire
    for node in (
        build("bus_entry", build("at", x, y), build("size", 2.54, -2.54)),
        _line("bus", (x + 2.54, y - 2.54), (x + 12.7, y - 2.54)),
        _label("{DATA}", x + 12.7, y - 2.54),
        build("bus_entry", build("at", 40.64, 50.8), build("size", 2.54, -2.54)),
        _line("bus", (43.18, 48.26), (50.8, 48.26)),
        _label("{DATA}", 50.8, 48.26),
    ):
        doc.root.append(node)
    demo.schematic.write_bytes(doc.to_bytes())
    await kicad_tools.ok("set_kicad_project_settings", **args, values=values)
    report = kicad_tools.root / "erc.rpt"
    kicad_tools.cli("sch", "erc", "-o", report, demo.schematic)
    with_alias = report.read_text()
    await kicad_tools.ok("set_kicad_project_settings", **args, values={"DATA": None})
    kicad_tools.cli("sch", "erc", "-o", report, demo.schematic)
    conflict = "bus_entry_needed|net_not_bus_member|bus_definition_conflict"
    assert not re.search(r"\[net_not_bus_member\]", with_alias), with_alias
    assert re.search(conflict, report.read_text()), "the alias made no difference"


def _line(kind: str, start: tuple[float, float], end: tuple[float, float]) -> Node:
    return build(kind, build("pts", build("xy", *start), build("xy", *end)))


def _label(text: str, x: float, y: float) -> Node:
    return build(
        "label",
        text,
        build("at", x, y, 0),
        build("effects", build("font", build("size", 1.27, 1.27))),
    )


async def test_scn_sc_inv_prj_005_loads(
    kicad_tools: KiCadTools, demo: FixtureProject, tmp_path: Path
) -> None:
    """DRC applies the imported rules, also for every board-side category."""
    source = write_demo(tmp_path / "source", major=kicad_tools.major, name="source")

    def strict(body: dict[str, Any]) -> None:
        add_source_settings(body)
        body["board"]["design_settings"]["rules"]["min_through_hole_diameter"] = 5.0

    edit_json(source.project, strict)
    categories = [
        "board_layers",
        "stackup",
        "design_rules",
        "predefined_sizes",
        "net_classes",
        "text_variables",
        "severities",
        "formatting",
        "bom_presets",
        "field_templates",
        "mask_paste",
        "text_defaults",
        "teardrops",
        "custom_rules",
    ]
    if kicad_tools.major >= 10:
        categories += ["tuning_profiles", "component_classes"]
    args: dict[str, Any] = {
        "source": str(source.project),
        "target": str(demo.project),
        "categories": categories,
    }
    report = tmp_path / "drc.rpt"
    kicad_tools.cli("pcb", "drc", "-o", report, demo.board)
    assert "5.0000 mm" not in report.read_text()
    plan = await kicad_tools.ok("import_project_settings", **args)
    await kicad_tools.ok(
        "import_project_settings",
        **args,
        dry_run=False,
        expected_plan_revision=plan["plan_revision"],
    )
    kicad_tools.cli("pcb", "drc", "-o", report, demo.board)
    assert "5.0000 mm" in report.read_text()


# Upgrades ---------------------------------------------------------------------------------------


async def test_scn_sc_inv_prj_014_and_015(kicad_tools: KiCadTools, tmp_path: Path) -> None:
    old = write_demo(tmp_path / "old", major=9)
    before = without_state(old.folder)
    board: dict[str, Any] = {"kind": "pcb", "input": str(old.board)}
    if kicad_tools.major == 9:
        for kind, path in (("pcb", old.board), ("sch", old.schematic)):
            error = await kicad_tools.fail("upgrade_kicad_files", kind=kind, input=str(path))
            assert error["kind"] == "unsupported_capability"
            assert (error["capability"], error["required_version"]) == (f"cli_{kind}_upgrade", "10")
        assert without_state(old.folder) == before
        return
    plan = await kicad_tools.ok("upgrade_kicad_files", **board)
    assert plan["needs_upgrade"]
    assert plan["dry_run"]
    assert plan["input"]["format_version"] < 20260000
    assert without_state(old.folder) == before
    done = await kicad_tools.ok("upgrade_kicad_files", **board, dry_run=False)
    upgraded = old.folder / "demo.upgraded.kicad_pcb"
    assert done["output"]["path"] == str(upgraded)
    assert int(parse_file(upgraded).root.value_of("version") or 0) == done["target_version"]
    assert old.board.read_bytes() == before["demo.kicad_pcb"]
    error = await kicad_tools.fail("upgrade_kicad_files", **board, dry_run=False, in_place=True)
    assert error["kind"] == "invalid_argument"

    sheet: dict[str, Any] = {"kind": "sch", "input": str(old.schematic), "dry_run": False}
    await kicad_tools.ok("upgrade_kicad_files", **sheet, in_place=True, confirm_in_place=True)
    versions = {
        parse_file(old.folder / n).root.value_of("version")
        for n in ("demo.kicad_sch", "child.kicad_sch")
    }
    assert len(versions) == 1
    assert int(versions.pop() or 0) > 20260000
    assert parts(netlist(kicad_tools, old.schematic)) == PARTS


async def test_upgrade_keeps_the_files_in_a_schematic(
    kicad_tools: KiCadTools, tmp_path: Path
) -> None:
    """kicad-cli 10.0.6 drops them."""
    if kicad_tools.major == 9:
        pytest.skip("kicad-cli 9 cannot upgrade schematics")
    old = write_demo(tmp_path / "old", major=9)
    document = parse_file(old.schematic)
    document.root.set_child("embedded_fonts", sym("yes"))
    embedded.add(document.root, embedded.pack("a.pdf", "datasheet", b"content"))
    old.schematic.write_bytes(document.to_bytes())
    sheet: dict[str, Any] = {"kind": "sch", "input": str(old.schematic), "dry_run": False}
    await kicad_tools.ok("upgrade_kicad_files", **sheet, in_place=True, confirm_in_place=True)
    root = parse_file(old.schematic).root
    assert int(root.value_of("version") or 0) > 20260000
    assert root.value_of("embedded_fonts") == "yes"
    assert [d for _, d in embedded.unpack_all(embedded.read(root))] == [b"content"]
    assert parts(netlist(kicad_tools, old.schematic)) == PARTS


async def test_upgrade_checks_embedded_files(kicad_tools: KiCadTools, tmp_path: Path) -> None:
    if kicad_tools.major == 9:
        pytest.skip("kicad-cli 9 cannot upgrade boards")
    demo = write_demo(tmp_path / "demo", major=9)
    document = parse_file(demo.board)
    document.root.set_child("embedded_fonts", sym("no"))  # then KiCad drops embedded fonts
    embedded.add(document.root, embedded.pack("a.ttf", "font", b"content"))
    embedded.add(document.root, embedded.pack("a.pdf", "datasheet", b"content"))
    demo.board.write_bytes(document.to_bytes())
    board: dict[str, Any] = {"kind": "pcb", "input": str(demo.board), "dry_run": False}
    done = await kicad_tools.ok("upgrade_kicad_files", **board)
    [warning] = [w for w in done["warnings"] if w["code"] == "embedded_files_lost"]
    assert warning["message"].endswith(": a.ttf")

    damaged = replace(embedded.pack("b.pdf", "datasheet", b"content"), checksum="0" * 32)
    embedded.add(document.root, damaged)
    demo.board.write_bytes(document.to_bytes())
    error = await kicad_tools.fail("upgrade_kicad_files", **board, overwrite=True)
    assert (error["reason"], error["name"]) == ("checksum_mismatch", "b.pdf")


async def test_scn_sc_inv_prj_015_legacy_library(kicad_tools: KiCadTools, tmp_path: Path) -> None:
    library = tmp_path / "old.lib"
    library.write_text(LEGACY_LIBRARY)
    done = await kicad_tools.ok(
        "upgrade_kicad_files", kind="sym", input=str(library), dry_run=False
    )
    made = Path(done["output"]["path"])
    assert made.suffix == ".kicad_sym"
    assert library.read_text() == LEGACY_LIBRARY
    names = [s.get(0) for s in parse_file(made).root.find_all("symbol")]
    assert names == ["THING"]


async def test_upgrade_of_a_footprint_library(kicad_tools: KiCadTools, tmp_path: Path) -> None:
    old = write_demo(tmp_path / "old", major=9)
    args: dict[str, Any] = {"kind": "fp", "input": str(old.footprint_library)}
    plan = await kicad_tools.ok("upgrade_kicad_files", **args)
    assert plan["needs_upgrade"] == (kicad_tools.major == 10)
    done = await kicad_tools.ok("upgrade_kicad_files", **args, dry_run=False, force=True)
    made = Path(done["output"]["path"])
    assert {p.name for p in made.iterdir()} == {"R_0805.kicad_mod", "Conn_01x03.kicad_mod"}


async def test_old_kicad_refuses_newer_files(kicad_tools: KiCadTools, tmp_path: Path) -> None:
    new = write_demo(tmp_path / "new", major=10)
    if kicad_tools.major == 10:
        plan = await kicad_tools.ok(
            "upgrade_kicad_files", kind="sym", input=str(new.symbol_library)
        )
        assert not plan["needs_upgrade"]
        return
    error = await kicad_tools.fail("upgrade_kicad_files", kind="sym", input=str(new.symbol_library))
    assert error["kind"] in {"unsupported_capability", "invalid_argument"}
