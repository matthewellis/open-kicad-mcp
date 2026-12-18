# SPDX-License-Identifier: Apache-2.0
"""``export_board_report``: written by OKM from the saved board, so no KiCad is needed."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from open_kicad_mcp.kicad.board_report import read_cmp, read_hyperlynx
from open_kicad_mcp.kicad.sexpr import Node, parse
from tests.helpers import Tools

from .boards import write_fab_project
from .fixtures import edit


def _pads(board: Path) -> dict[str, list[Node]]:
    root = parse(board.read_bytes()).root
    found: dict[str, list[Node]] = {}
    for part in root.find_all("footprint"):
        reference = next(p.get(1) for p in part.find_all("property") if p.get(0) == "Reference")
        found[str(reference)] = list(part.find_all("pad"))
    return found


def _blocks(text: str) -> dict[str, str]:
    return {m[1]: m[0] for m in re.finditer(r"\$MODULE (\S+)\n.*?\$EndMODULE \1", text, re.S)}


@pytest.mark.parametrize("major", [9, 10])
async def test_scn_sc_inv_exp_005(tmp_path: Path, major: int) -> None:
    project = write_fab_project(tmp_path / "p", major=major)
    tools = Tools(tmp_path)
    output = tmp_path / "out" / "demo.rpt"
    args = {"board": str(project.board), "format": "footprint_rpt", "output": str(output)}
    done = await tools.ok("export_board_report", **args, units="mm")
    assert done["kicad_cli"] is None
    assert done["experimental"] is False
    assert done["footprint_count"] == 5
    assert done["files"][0]["path"] == str(output)
    text = output.read_text()
    blocks = _blocks(text)
    pads = _pads(project.board)
    assert sorted(blocks) == sorted(pads) == ["H1", "J1", "R1", "R2", "R3"]
    for reference, block in blocks.items():
        assert block.count("$PAD ") == len(pads[reference])
    assert 'footprint "okm_fixture:Conn_01x03"' in blocks["J1"]
    assert "position 110.0000 100.0000 orientation 0.00" in blocks["J1"]
    assert "layer bottom" in blocks["R3"]
    assert "layer top" in blocks["R1"]
    assert "drill circle 2.0000 2.0000" in blocks["H1"]
    inches = await tools.ok("export_board_report", **args, units="in")
    assert "position 4.33071 3.93701" in Path(inches["output"]).read_text()
    assert "Unit = in" in output.read_text()


async def test_scn_sc_inv_exp_006(tmp_path: Path) -> None:
    project = write_fab_project(tmp_path / "p")
    tools = Tools(tmp_path)
    output = tmp_path / "demo.cmp"
    done = await tools.ok(
        "export_board_report", board=str(project.board), format="cmp", output=str(output)
    )
    text = output.read_text()
    assert text.startswith("Cmp-Mod V01")
    assert text.rstrip().endswith("EndListe")
    assert "board revision = " + done["source"]["revision"] in text
    blocks = {b["Reference"]: b for b in read_cmp(text)}
    assert list(blocks) == ["H1", "J1", "R1", "R2", "R3"]
    assert blocks["R1"]["ValeurCmp"] == "10k"
    assert blocks["J1"]["IdModule"] == "okm_fixture:Conn_01x03"
    # Each part points at its schematic symbol, as KiCad's own file does.
    root = parse(project.board.read_bytes()).root
    paths = {str(f.value_of("path")) for f in root.find_all("footprint") if f.value_of("path")}
    assert {b["TimeStamp"] for b in blocks.values() if b["TimeStamp"]} == paths


STACKUP = """(stackup
  (layer "F.Cu" (type "copper") (thickness 0.035))
  (layer "dielectric 1" (type "core") (thickness 1.2) (material "FR4") (epsilon_r 4.3)
    (loss_tangent 0.02))
  (layer "B.Cu" (type "copper") (thickness 0.035))
)"""


def _with_stackup(root: Node) -> None:
    setup = root.find("setup")
    assert setup is not None
    setup.append(parse(STACKUP.encode()).root)


@pytest.mark.parametrize("major", [9, 10])
async def test_scn_sc_inv_exp_007(tmp_path: Path, major: int) -> None:
    project = write_fab_project(tmp_path / "p", major=major)
    edit(project.board, _with_stackup)
    tools = Tools(tmp_path)
    output = tmp_path / "demo.hyp"
    done = await tools.ok(
        "export_board_report", board=str(project.board), format="hyperlynx", output=str(output)
    )
    assert done["experimental"] is True
    assert done["net_count"] == 3
    text = output.read_text()
    counts = read_hyperlynx(text)
    assert counts["SIGNAL"] == 2
    assert counts["DIELECTRIC"] == 1
    assert "(DIELECTRIC T=0.0012 C=4.3" in text
    root = parse(project.board.read_bytes()).root
    assert counts["SEG"] == len(list(root.find_all("segment")))
    assert counts["VIA"] == 1
    assert "{PADSTACK=PS4, 0.0004" in text
    nets = re.findall(r"\{NET=(\S+)", text)
    assert sorted(nets) == sorted(set(nets)) == ["/GND", "/OUT", "/VIN"]
    assert {"kind": "zone", "count": 1, "reason": "not filled: its outline was written"} in done[
        "omitted"
    ]
    plain = await tools.ok(
        "export_board_report",
        board=str(project.board),
        format="hyperlynx",
        output=str(output),
        hyperlynx_options={"include_zones": False},
    )
    assert "POLYGON" not in output.read_text()
    assert plain["omitted"] == []


async def test_board_report_refusals(tmp_path: Path) -> None:
    project = write_fab_project(tmp_path / "p")
    tools = Tools(tmp_path)
    board = str(project.board)
    cmp = str(tmp_path / "demo.cmp")
    error = await tools.fail(
        "export_board_report", board=board, format="cmp", output=cmp, units="in"
    )
    assert (error["kind"], error["field"]) == ("invalid_argument", "units")
    error = await tools.fail(
        "export_board_report",
        board=board,
        format="cmp",
        output=cmp,
        hyperlynx_options={"include_zones": False},
    )
    assert error["field"] == "hyperlynx_options"
    error = await tools.fail("export_board_report", board=board, format="cmp", output=board)
    assert error["reason"] == "output_is_design_file"
    await tools.ok("export_board_report", board=board, format="cmp", output=cmp)
    error = await tools.fail(
        "export_board_report", board=board, format="cmp", output=cmp, overwrite=False
    )
    assert error["reason"] == "output_exists"
    broken = tmp_path / "broken.kicad_pcb"
    broken.write_text("(kicad_pcb (version 20240108")
    error = await tools.fail("export_board_report", board=str(broken), format="cmp", output=cmp)
    assert (error["kind"], error["reason"]) == ("invalid_argument", "parse_failed")
    (project.board.parent / f"~{project.board.name}.lck").write_text("{}")
    done = await tools.ok("export_board_report", board=board, format="cmp", output=cmp)
    assert [w["code"] for w in done["warnings"]] == ["open_in_kicad"]
