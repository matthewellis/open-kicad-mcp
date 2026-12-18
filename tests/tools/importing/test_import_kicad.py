# SPDX-License-Identifier: Apache-2.0
"""import_board and import_eagle_project against KiCad's own kicad-cli."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from open_kicad_mcp.kicad.discovery import private_env
from open_kicad_mcp.kicad.sandbox import SandboxInstall
from open_kicad_mcp.kicad.sexpr import Node, parse_file
from tests.fixtures.eagle import write_eagle
from tests.tools.export_manufacturing.conftest import KiCadTools, private_tools

pytestmark = pytest.mark.kicad


@pytest.fixture
def tools(
    kicad_install: SandboxInstall, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> KiCadTools:
    return private_tools(kicad_install, tmp_path, monkeypatch)


def netlist(install: SandboxInstall, schematic: Path, folder: Path) -> dict[str, set[str]]:
    """Net name -> {reference.pin}, from KiCad's own netlist of the converted schematic."""
    out = folder / "net.net"
    subprocess.run(
        [str(install.cli), "sch", "export", "netlist", "-o", str(out), str(schematic)],
        env=private_env(folder / "cli-env"),
        capture_output=True,
        timeout=120,
        check=True,
    )
    nets: dict[str, set[str]] = {}
    root = parse_file(out).root
    section = root.find("nets")
    assert section is not None
    for net in section.find_all("net"):
        name = (net.value_of("name") or "").lstrip("/")
        nets[name] = {f"{n.value_of('ref')}.{n.value_of('pin')}" for n in net.find_all("node")}
    return nets


async def test_scn_sc_prj_042(
    tools: KiCadTools, kicad_install: SandboxInstall, tmp_path: Path
) -> None:
    board = write_eagle(tmp_path / "eagle")
    result = await tools.raw("import_eagle_project", board_file=str(board))
    failed, body = result
    assert not failed, body
    out = tmp_path / "eagle" / "demo"
    assert body["schematic"]["status"] == "ok"
    assert {p.name for p in out.iterdir()} >= {
        "demo.kicad_sch",
        "demo_1.kicad_sch",
        "demo_2.kicad_sch",
        "demo_eagle.kicad_sym",
        "sym-lib-table",
        "demo.kicad_pro",
    }
    if tools.major < 10:
        assert body["outcome"]["status"] == "partial"
        assert body["outcome"]["failed_items"][0]["item"] == "board"
        assert body["outcome"]["failed_items"][0]["kind"] == "unsupported_capability"
        assert not (out / "demo.kicad_pcb").exists()
        return
    assert body["outcome"]["status"] == "complete", body
    assert (out / "demo.kicad_pcb").exists()
    erc = body["erc"]
    assert erc["ran"] is True, erc
    assert "label_dangling" not in erc["by_type"], erc
    assert body["schematic"]["counts"]["dangling_wires"] == 0
    nets = netlist(kicad_install, out / "demo.kicad_sch", tmp_path)
    vin = next(n for name, n in nets.items() if name.endswith("VIN"))
    assert vin == {"R1.1", "R2.1", "U1.8", "U1.5"}, nets
    gnd = nets["GND"]
    assert {"R2.2", "U1.4"} <= gnd, nets
    assert {"U1.2", "U1.1"} in nets.values() or any({"U1.2", "U1.1"} == v for v in nets.values())
    library = parse_file(out / "demo_eagle.kicad_sym").root
    symbols = {s.get(0): s for s in library.find_all("symbol")}
    opamp = symbols["okm_LM358"]
    assert [u.get(0) for u in opamp.find_all("symbol")] == [
        "okm_LM358_1_1",
        "okm_LM358_2_1",
        "okm_LM358_3_1",
    ]
    ground = symbols["okm_GND"]
    assert ground.find("power") is not None
    reference = next(p for p in ground.find_all("property") if p.get(0) == "Reference")
    assert reference.get(1) == "#PWR"
    assert _hidden(reference)
    sheet = parse_file(out / "demo_2.kicad_sch").root
    r2 = next(
        s
        for s in sheet.find_all("symbol")
        if any(p.get(0) == "Reference" and p.get(1) == "R2" for p in s.find_all("property"))
    )
    assert r2.value_of("mirror") == "y"


def _hidden(node: Node) -> bool:
    if node.value_of("hide") == "yes":
        return True
    effects = node.find("effects")
    return effects is not None and effects.value_of("hide") == "yes"


async def test_scn_sc_prj_045(tools: KiCadTools, tmp_path: Path) -> None:
    # F-ALTIUM waits for the owner, so an Eagle board stands in for the vendor file.
    board = write_eagle(tmp_path / "v", schematic=False)
    args = {"input_file": str(board), "format": "eagle", "report": "json"}
    if tools.major < 10:
        error = await tools.fail("import_board", **args)
        assert (error["kind"], error["required_version"]) == ("unsupported_capability", "10")
        return
    body = await tools.ok("import_board", **args)
    target = board.with_suffix(".kicad_pcb")
    assert body["output"] == str(target)
    assert target.exists()
    assert body["format"] == "eagle"
    assert isinstance(body["report"], dict)
    assert body["footprint_count"] == 3
    assert sorted(p.name for p in board.parent.iterdir()) == ["demo.brd", "demo.kicad_pcb"]
    error = await tools.fail("import_board", **args)
    assert (error["kind"], error["reason"]) == ("conflict", "target_exists")
    text = await tools.ok("import_board", **{**args, "report": "text"}, overwrite=True)
    assert isinstance(text["report"], str)


async def test_scn_sc_prj_046(tools: KiCadTools, tmp_path: Path) -> None:
    board = write_eagle(tmp_path / "v", schematic=False)
    error = await tools.fail("import_board", input_file=str(board), format="allegro")
    assert error["kind"] == "invalid_argument"
    error = await tools.fail("import_board", input_file=str(tmp_path / "none.brd"))
    assert error["kind"] == "not_found"
    if tools.major < 10:
        error = await tools.fail("import_board", input_file=str(board))
        assert error["kind"] == "unsupported_capability"


async def test_eagle_board_only_and_corrupt_board(tools: KiCadTools, tmp_path: Path) -> None:
    if tools.major < 10:
        pytest.skip("kicad-cli 9 has no board import")
    board = write_eagle(tmp_path / "a", schematic=False)
    body = await tools.ok("import_eagle_project", board_file=str(board))
    assert body["schematic"]["status"] == "skipped"
    assert body["outcome"]["status"] == "complete"
    assert body["library_table"] is None
    assert not (tmp_path / "a" / "demo" / "sym-lib-table").exists()
    broken = write_eagle(tmp_path / "b")
    broken.write_text("<?xml version='1.0'?><eagle><drawing><board>")
    body = await tools.ok("import_eagle_project", board_file=str(broken), run_erc=False)
    assert body["outcome"]["status"] == "partial"
    assert body["outcome"]["failed_items"][0]["item"] == "board"
    assert (tmp_path / "b" / "demo" / "demo.kicad_sch").exists()
