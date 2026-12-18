# SPDX-License-Identifier: Apache-2.0
"""export_netlist, export_schematic_pdf and export_schematic_svg scenarios."""

from __future__ import annotations

import json
import re
import sys
import zlib
from pathlib import Path
from typing import Any
from xml.etree import ElementTree

import pytest

from open_kicad_mcp.kicad.sandbox import SandboxInstall
from open_kicad_mcp.kicad.sexpr import Node, build, parse_file
from tests.fixtures.generator import EXPECTED_NETLIST, write_divider_project
from tests.helpers import Tools

from .conftest import KiCadTools
from .fixtures import edit, edit_project, symbol, write_hierarchy, write_variant_project


def read_pdf(path: Path) -> tuple[int, set[str]]:
    """The page count, and the designators named in the pop-ups."""
    data = path.read_bytes()
    assert data.startswith(b"%PDF-")
    assert b"%%EOF" in data[-32:]
    stream = re.search(rb"stream\r?\n", data)
    assert stream
    assert zlib.decompressobj().decompress(data[stream.end() :])
    return len(re.findall(rb"/Type\s*/Page\b", data)), {
        name.decode() for name in re.findall(rb"\(([RJ]\d+)\)", data)
    }


def svg_texts(path: Path) -> set[str]:
    root = ElementTree.parse(path).getroot()
    assert root.tag.endswith("svg")
    return set(re.findall(r"\b[RJ]\d+\b", " ".join(root.itertext())))


def tree(folder: Path) -> dict[str, bytes]:
    return {str(p.relative_to(folder)): p.read_bytes() for p in folder.rglob("*") if p.is_file()}


def members(result: dict[str, Any]) -> dict[str, set[tuple[str, str]]]:
    return {n["name"]: {(p["reference"], p["pin"]) for p in n["nodes"]} for n in result["nets"]}


@pytest.mark.kicad
async def test_scn_sc_exp_022_and_024(tools: KiCadTools, tmp_path: Path) -> None:
    project = write_divider_project(tmp_path / "p", major=tools.major)
    before = tree(project.folder)
    args: dict[str, Any] = {"schematic": str(project.schematic)}
    native, spice, xml = (tmp_path / n for n in ("n.net", "n.cir", "n.xml"))
    result = await tools.ok("export_netlist", **args, output=str(native))
    assert result["format"] == "kicadsexpr"
    assert result["components"] is None
    nets = parse_file(native).root.find("nets")
    assert nets is not None
    found = {
        (net.value_of("name") or "").lstrip("/"): {
            (n.value_of("ref"), n.value_of("pin")) for n in net.find_all("node")
        }
        for net in nets.find_all("net")
    }
    assert found == EXPECTED_NETLIST
    await tools.ok("export_netlist", **args, output=str(spice), format="spice")
    lines = spice.read_text().splitlines()
    assert lines[0][0] in "*."
    assert any(line.startswith("R1 ") for line in lines)
    await tools.ok("export_netlist", **args, output=str(xml), format="python_bom")
    assert ElementTree.parse(xml).getroot().tag == "export"
    error = await tools.fail("export_netlist", **args, output=str(xml), format="bogus")
    assert (error["kind"], error["field"]) == ("invalid_argument", "format")
    board = tmp_path / "n.d356"
    result = await tools.ok("export_netlist", board=str(project.board), output=str(board))
    assert result["format"] == "ipcd356"
    assert "R1" in board.read_text()
    assert tree(project.folder) == before


@pytest.mark.kicad
async def test_scn_sc_exp_023(tools: KiCadTools, tmp_path: Path) -> None:
    project = write_divider_project(tmp_path / "p", major=tools.major)

    def unlabel(root: Node) -> None:
        for label in list(root.find_all("label")):
            if label.get(0) == "OUT":
                root.remove(label)

    edit(project.schematic, unlabel)
    before = tree(project.folder)
    result = await tools.ok("export_netlist", schematic=str(project.schematic))
    assert [c["reference"] for c in result["components"]] == ["J1", "R1", "R2"]
    assert result["component_count"] == 3
    assert result["net_count"] == len(result["nets"])
    nets = members(result)
    assert ("R1", "1") in nets["/VIN"]
    middle = next(name for name, pins in nets.items() if pins == {("R1", "2"), ("R2", "1")})
    assert middle.startswith("Net-(")
    assert result["files"] is None
    assert tree(project.folder) == before


async def test_netlist_arguments(tmp_path: Path) -> None:
    tools = Tools(tmp_path, kicad_cli=str(tmp_path / "nowhere"))
    project = write_divider_project(tmp_path / "p")
    sch, pcb, out = str(project.schematic), str(project.board), str(tmp_path / "o")
    for args in (
        {},
        {"schematic": sch, "board": pcb},
        {"board": pcb, "format": "spice", "output": out},
        {"schematic": sch, "format": "ipcd356", "output": out},
        {"schematic": sch, "format": "spice"},
        {"board": pcb},
        {"schematic": pcb, "output": out},
        {"schematic": sch, "output": sch},
    ):
        assert (await tools.fail("export_netlist", **args))["kind"] == "invalid_argument", args


@pytest.mark.kicad
async def test_scn_sc_exp_031_and_032(tools: KiCadTools, tmp_path: Path) -> None:
    project = write_hierarchy(tmp_path / "p", major=tools.major)
    output = tmp_path / "out/plot.pdf"
    args: dict[str, Any] = {"schematic": str(project.schematic), "output": str(output)}
    result = await tools.ok("export_schematic_pdf", **args)
    assert result["pages"] == ["1", "2", "3", "4"]
    assert read_pdf(output)[0] == 4
    result = await tools.ok("export_schematic_pdf", **args, root_only=True, black_and_white=True)
    assert result["pages"] == ["1"]
    assert result["black_and_white"]
    assert read_pdf(output)[0] == 1
    result = await tools.ok("export_schematic_pdf", **args, pages=["2"])
    assert read_pdf(output) == (1, {"R10"})
    before = output.read_bytes()
    error = await tools.fail("export_schematic_pdf", **args, pages=["9"])
    assert (error["kind"], error["pages"]) == ("invalid_argument", ["1", "2", "3", "4"])
    error = await tools.fail("export_schematic_pdf", **args, pages=["1"], root_only=True)
    assert error["kind"] == "invalid_argument"
    missing = {**args, "schematic": str(tmp_path / "none.kicad_sch")}
    assert (await tools.fail("export_schematic_pdf", **missing))["kind"] == "not_found"
    assert output.read_bytes() == before


@pytest.mark.kicad
async def test_plot_options_reach_kicad(tools: KiCadTools, tmp_path: Path) -> None:
    project, output = write_hierarchy(tmp_path / "p", major=tools.major), tmp_path / "a.pdf"
    args: dict[str, Any] = {"schematic": str(project.schematic), "output": str(output)}
    sheet = tmp_path / "s.kicad_wks"
    sheet.write_text('(kicad_wks (version 20220228) (generator "t") (setup))')
    result = await tools.ok(
        "export_schematic_pdf", **args, theme="KiCad Classic", default_font="KiCad Font",
        no_background_color=True, drawing_sheet=str(sheet), define_vars={"REV": "a b"},
        exclude_property_popups=True, exclude_hierarchical_links=True, exclude_metadata=True,
    )  # fmt: skip
    assert "REV=a b" in result["kicad_cli"]["argv"]
    assert read_pdf(output)[0] == 4
    quiet = output.read_bytes().count(b"/Subtype /Link")
    await tools.ok("export_schematic_pdf", **args)
    assert output.read_bytes().count(b"/Subtype /Link") > quiet
    error = await tools.fail(
        "export_schematic_pdf", **args, drawing_sheet=str(tmp_path / "x.kicad_wks")
    )
    assert error["kind"] == "not_found"


@pytest.mark.kicad
async def test_scn_sc_exp_033(tools: KiCadTools, tmp_path: Path) -> None:
    project, out = write_hierarchy(tmp_path / "p", major=tools.major), tmp_path / "out"
    args: dict[str, Any] = {"schematic": str(project.schematic), "output": str(out / "x.svg")}
    result = await tools.ok("export_schematic_svg", **args)
    assert result["mode"] == "single_page"
    assert [p.name for p in out.iterdir()] == ["x.svg"]
    assert [(p["page"], p["sheet_path"]) for p in result["pages"]] == [("1", "/")]
    assert {"R1", "R2", "J1"} <= svg_texts(out / "x.svg")
    (out / "demo.svg").write_text("mine")
    # kicad-cli would plot the root page here, whatever --pages says.
    await tools.ok("export_schematic_svg", **args, pages=["3"])
    assert svg_texts(out / "x.svg") == {"R11"}
    assert (out / "demo.svg").read_text() == "mine"
    error = await tools.fail("export_schematic_svg", **args, pages=["1", "2"])
    assert error["kind"] == "invalid_argument"


@pytest.mark.kicad
async def test_scn_sc_exp_034_and_039(tools: KiCadTools, tmp_path: Path) -> None:
    project, out = write_hierarchy(tmp_path / "p", major=tools.major), tmp_path / "out"

    def rename(root: Node) -> None:
        right = list(root.find_all("sheet"))[1]
        next(right.find_all("property")).set(1, "A/b: ü 2")

    edit(project.schematic, rename)
    out.mkdir()
    (out / "stale.txt").write_text("old")
    args: dict[str, Any] = {"schematic": str(project.schematic), "output": str(out)}
    result = await tools.ok("export_schematic_svg", **args)
    assert result["mode"] == "all_pages"
    assert len(result["files"]) == 4
    parts = {p["page"]: svg_texts(Path(p["file"])) for p in result["pages"]}
    assert parts["2"] == {"R10"}
    assert parts["3"] == {"R11"}
    assert "R20" in parts["4"]
    assert {f["path"] for f in result["files"]} == {p["file"] for p in result["pages"]}
    assert (out / "stale.txt").read_text() == "old"
    error = await tools.fail("export_schematic_svg", **args, overwrite=False)
    assert (error["kind"], error["reason"]) == ("conflict", "output_exists")


async def test_scn_sc_exp_036(tmp_path: Path) -> None:
    tools = Tools(tmp_path, kicad_cli=str(tmp_path / "nowhere"))
    project = write_divider_project(tmp_path / "p")
    args = {"schematic": str(project.schematic), "output": str(tmp_path / "a.pdf")}
    error = await tools.fail("export_schematic_pdf", **args)
    assert (error["kind"], error["reason"]) == ("external_tool_failed", "kicad_cli_not_found")
    assert error["searched"] == [str(tmp_path / "nowhere")]


async def test_scn_sc_exp_037(tmp_path: Path) -> None:
    tools = Tools(tmp_path, kicad_cli=str(tmp_path / "nowhere"))
    none, out = str(tmp_path / "none.kicad_sch"), str(tmp_path / "o")
    for tool in ("export_netlist", "export_schematic_pdf", "export_schematic_svg", "export_bom"):
        assert (await tools.fail(tool, schematic=none, output=out))["kind"] == "not_found"
        assert (await tools.fail(tool, output=out))["kind"] == "invalid_argument"


@pytest.mark.kicad
async def test_scn_sc_exp_038_lock_file(tools: KiCadTools, tmp_path: Path) -> None:
    """The warning only. The live-edit half needs export_gerbers and a board edit tool."""
    project = write_divider_project(tmp_path / "p", major=tools.major)
    project.schematic.with_name(f"~{project.schematic.name}.lck").write_text("{}")
    args = {"schematic": str(project.schematic), "output": str(tmp_path / "a.pdf")}
    result = await tools.ok("export_schematic_pdf", **args)
    assert [w["code"] for w in result["warnings"]] == ["open_in_kicad"]


@pytest.mark.kicad
@pytest.mark.skipif(sys.platform == "win32", reason="the stub is a script")
async def test_scn_sc_exp_040(
    tools: KiCadTools, kicad_install: SandboxInstall, tmp_path: Path
) -> None:
    project = write_divider_project(tmp_path / "p", major=tools.major)
    stub = tmp_path / "stub"
    output = tmp_path / "a.pdf"
    args = {"schematic": str(project.schematic), "output": str(output)}

    def write_stub(ending: str) -> Tools:
        stub.write_text(
            f"#!{sys.executable}\nimport os, subprocess, sys\na = sys.argv[1:]\n"
            f"code = subprocess.call([{str(kicad_install.cli)!r}, *a])\n"
            f"if '--output' not in a: sys.exit(code)\n{ending}\n"
        )
        stub.chmod(0o755)
        return Tools(tmp_path, kicad_cli=str(stub))

    result = await write_stub("sys.exit(1)").ok("export_schematic_pdf", **args)
    assert [w["code"] for w in result["warnings"]] == ["kicad_cli_nonzero_exit"]
    assert result["kicad_cli"]["exit_code"] == 1
    assert read_pdf(output)[0] == 1
    output.unlink()
    broken = write_stub("os.unlink(a[a.index('--output') + 1])")
    error = await broken.fail("export_schematic_pdf", **args)
    assert (error["kind"], error["reason"]) == ("external_tool_failed", "no_output")
    assert not output.exists()


@pytest.mark.kicad
async def test_newer_file_and_damaged_file(tools: KiCadTools, tmp_path: Path) -> None:
    project, output = write_divider_project(tmp_path / "p", major=10), tmp_path / "a.pdf"
    args = {"schematic": str(project.schematic), "output": str(output)}
    if tools.major == 9:
        for tool in ("export_schematic_pdf", "run_erc"):
            given = args if tool != "run_erc" else {"schematic": args["schematic"]}
            error = await tools.fail(tool, **given)
            assert error["kind"] == "unsupported_capability"
            assert (error["capability"], error["required_version"]) == ("file_format", "10")
    edit(project.schematic, lambda r: r.set_child("version", 20250114) and None)
    edit(project.schematic, lambda r: r.append(build("zork", 1)) and None)
    error = await tools.fail("export_schematic_pdf", **args)
    assert error["kind"] == "external_tool_failed"
    assert error["exit_code"] == 3
    assert "Failed to load" in error["stderr_tail"]
    assert not output.exists()


@pytest.mark.kicad
async def test_partial_designs_are_reported(tools: KiCadTools, tmp_path: Path) -> None:
    project = write_hierarchy(tmp_path / "p", major=tools.major)
    (project.folder / "pw.kicad_sch").unlink()
    output = str(tmp_path / "o")
    for tool in ("export_bom", "export_netlist", "export_schematic_pdf", "export_schematic_svg"):
        target = f"{output}-{tool}"
        result = await tools.ok(tool, schematic=str(project.schematic), output=target)
        assert [w["code"] for w in result["warnings"]] == ["incomplete_design"], tool
        assert "Power" in result["warnings"][0]["message"]
    child = {"schematic": str(project.folder / "ch.kicad_sch"), "output": f"{output}.pdf"}
    result = await tools.ok("export_schematic_pdf", **child)
    assert "not_root_sheet" in [w["code"] for w in result["warnings"]]

    def second_root(data: dict[str, Any]) -> None:
        data["schematic"]["top_level_sheets"] = [
            {"filename": "demo.kicad_sch", "name": "demo", "uuid": ""},
            {"filename": "other.kicad_sch", "name": "other", "uuid": ""},
        ]

    edit_project(project, second_root)
    result = await tools.ok(
        "export_netlist", schematic=str(project.schematic), output=f"{output}.net"
    )
    assert any("other.kicad_sch" in w["message"] for w in result["warnings"])


@pytest.mark.kicad
async def test_scn_sc_inv_exp_017_and_025(tools: KiCadTools, tmp_path: Path) -> None:
    project, output = write_variant_project(tmp_path / "v"), tmp_path / "a.svg"
    args: dict[str, Any] = {"schematic": str(project.schematic), "output": str(output)}
    pdf = {**args, "output": str(tmp_path / "${VARIANT}.pdf")}
    if tools.major == 9:
        for extra, capability in (
            ({"variant": "Lite"}, "cli_variant"),
            ({"draw_hop_over": True}, "cli_draw_hop_over"),
        ):
            error = await tools.fail("export_schematic_pdf", **pdf, **extra)
            assert (error["capability"], error["required_version"]) == (capability, "10")
        return
    result = await tools.ok("export_schematic_pdf", **pdf, variant="Lite")
    assert result["output"].endswith("Lite.pdf")
    assert read_pdf(Path(result["output"]))[0] == 1
    error = await tools.fail("export_schematic_pdf", **pdf, variant="lite")
    assert error["registered"] == ["Lite"]
    inline = await tools.ok("export_netlist", schematic=args["schematic"], variant="Lite")
    parts = {c["reference"]: c for c in inline["components"]}
    assert [parts[r]["dnp"] for r in ("R1", "R2")] == [True, False]
    assert parts["R2"]["value"] == "4k7"

    def override(root: Node) -> None:
        path = next(n for n in symbol(root, "R2").walk() if n.head == "path")
        value = build("field", build("name", "Value"), build("value", "9k"))
        flags = [build("dnp", False), build("in_bom", False)]
        path.append(build("variant", build("name", "Lite"), *flags, value))
        symbol(root, "R2").set_child("dnp", True)

    edit(project.schematic, override)
    inline = await tools.ok("export_netlist", schematic=args["schematic"], variant="Lite")
    part = next(c for c in inline["components"] if c["reference"] == "R2")
    assert (part["dnp"], part["exclude_from_bom"], part["value"]) == (False, True, "9k")

    def cross(root: Node) -> None:
        wire = next(root.find_all("wire"))
        for start, end in (((20.32, 30.48), (40.64, 30.48)), ((30.48, 20.32), (30.48, 40.64))):
            copy = wire.copy()
            points = copy.find("pts")
            assert points is not None
            for xy, value in zip(points.find_all("xy"), (start, end), strict=True):
                xy.set(0, value[0])
                xy.set(1, value[1])
            copy.set_child("uuid", f"00000000-0000-4000-8000-0000000{int(start[0] * 100):05d}")
            root.insert_before(wire, copy)

    edit(project.schematic, cross)
    arcs = []
    args |= {"exclude_drawing_sheet": True}
    result = await tools.ok("export_schematic_svg", **args, draw_hop_over=True)
    assert [w["code"] for w in result["warnings"]] == ["hops_have_no_size"]
    drawing = {"hop_over_size_choice": 2}
    edit_project(project, lambda data: data["schematic"].update(drawing=drawing))
    for hop in (False, True):
        result = await tools.ok("export_schematic_svg", **args, draw_hop_over=hop)
        assert result["warnings"] == []
        arcs.append(len(re.findall(r"\bA\s*[\d.]+[ ,]", output.read_text())))
    assert arcs[1] > arcs[0]


def test_schemas_are_serialisable(tmp_path: Path) -> None:
    registry = Tools(tmp_path).server.registry
    for name in ("export_bom", "export_netlist", "export_schematic_pdf", "export_schematic_svg"):
        tool, toolset = registry.tools[name]
        assert toolset == "export"
        assert json.dumps(tool.definition.model_dump(mode="json"))
        annotations = tool.definition.annotations
        assert annotations is not None
        assert annotations.read_only_hint is False
