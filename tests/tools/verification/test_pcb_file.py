# SPDX-License-Identifier: Apache-2.0
"""validate_pcb_file: lint with places, KiCad's opinion, and repaired copies."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from open_kicad_mcp.kicad.board import BoardDoc
from open_kicad_mcp.kicad.sexpr import build
from tests.fixtures.generator import write_divider_project
from tests.helpers import Tools
from tests.tools.export_manufacturing.conftest import KiCadTools

from .fixtures import edit_board_file, track, uid, write_pair_project


def codes(result: dict[str, Any]) -> list[str]:
    return [i["code"] for i in result["issues"]]


@pytest.mark.kicad
async def test_scn_sc_inv_ver_009(tools: KiCadTools, tmp_path: Path) -> None:
    project = write_pair_project(tmp_path / "p", major=tools.major)
    good = await tools.ok("validate_pcb_file", file=str(project.board))
    assert good["valid"], good
    assert good["kicad_cli"]["ok"], good
    assert good["issues"] == [], good

    def damage(doc: BoardDoc) -> None:
        twin = doc.item(uid("b"))
        assert twin is not None
        mark = twin.find("uuid")
        assert mark is not None
        mark.set(0, uid("a"))
        members = build("members", uid("a"), uid("gone"))
        doc.add(build("group", "", build("uuid", uid("g")), members))

    edit_board_file(project.board, damage)
    before = project.board.read_bytes()
    result = await tools.ok("validate_pcb_file", file=str(project.board))
    assert sorted(codes(result)) == ["duplicate_uuids", "orphan_group_members"]
    assert not result["valid"]
    assert all(i["repairable"] for i in result["issues"])
    lines = before.decode().splitlines()
    for issue, text in zip(result["issues"], ("uuid", "members"), strict=True):
        assert lines[issue["line"] - 1][issue["column"] - 1 :].startswith(f"({text}")

    copy = tmp_path / "fixed.kicad_pcb"
    result = await tools.ok("validate_pcb_file", file=str(project.board), repair_output=str(copy))
    assert {a["code"]: a["count"] for a in result["repair"]["applied"]} == {
        "regenerate_duplicate_uuids": 1,
        "remove_orphan_group_members": 1,
    }
    fixed = await tools.ok("validate_pcb_file", file=str(copy))
    assert fixed["valid"]
    assert fixed["issues"] == []
    assert fixed["kicad_cli"]["ok"]
    assert project.board.read_bytes() == before
    for output in (project.board, copy):
        error = await tools.fail(
            "validate_pcb_file", file=str(project.board), repair_output=str(output)
        )
        assert error["kind"] == "invalid_argument"


@pytest.mark.kicad
async def test_scn_sc_inv_ver_010(tools: KiCadTools, tmp_path: Path) -> None:
    project = write_divider_project(tmp_path / "p", major=tools.major)
    source = next(project.footprint_library.glob("R*.kicad_mod"))
    fine = await tools.ok("validate_pcb_file", file=str(source))
    assert fine["valid"], fine
    assert fine["kicad_cli"]["ok"], fine
    text = source.read_text().replace('"F.Fab"', '"F.Fabric"', 1)
    broken = tmp_path / "x.kicad_mod"
    broken.write_text(text.rstrip()[:-1])
    result = await tools.ok("validate_pcb_file", file=str(broken))
    assert codes(result) == ["unclosed_form"]
    assert not result["semantic_checks_ran"]
    assert (result["issues"][0]["line"], result["issues"][0]["column"]) == (1, 1)
    assert not result["kicad_cli"]["ran"]
    broken.write_text(text)
    result = await tools.ok("validate_pcb_file", file=str(broken), run_kicad_cli=False)
    assert codes(result) == ["unknown_layers"]
    assert result["semantic_checks_ran"]


async def test_the_other_checks(tmp_path: Path) -> None:
    tools, project = Tools(tmp_path), write_divider_project(tmp_path / "p", major=9)

    def damage(doc: BoardDoc) -> None:
        lost = track(doc, "/GND", (112, 108), (113, 108), name="lost")
        net, layer = lost.find("net"), lost.find("layer")
        assert net is not None
        assert layer is not None
        net.set(0, 99)
        part = doc.footprints()[0]
        part.set(0, "NoLibrary")
        silk = next(n for n in part.walk() if n.head == "layer" and n.get(0) == "F.SilkS")
        silk.set(0, "F.Silkscreen")
        size = next(part.find_all("pad")).find("size")
        assert size is not None
        size.set(0, 0)
        for node in list(doc.root.find_all("gr_rect")):
            doc.root.remove(node)
        edge = build("gr_line", build("start", 105, 95), build("end", 127, 95))
        edge.append(build("layer", "Edge.Cuts"))
        edge.append(build("uuid", uid("edge")))
        doc.add(edge)

    edit_board_file(project.board, damage)
    path, copy = str(project.board), tmp_path / "fixed.kicad_pcb"
    result = await tools.ok(
        "validate_pcb_file", file=path, run_kicad_cli=False, repair_output=str(copy)
    )
    assert set(codes(result)) >= {
        "dangling_net_references",
        "footprint_lib_links",
        "unknown_layers",
        "unclosed_outline",
        "zero_size_pads",
    }
    assert {"code": "drop_zero_size_pads", "reason": "It was not asked for."} in result["repair"][
        "skipped"
    ]
    again = await tools.ok("validate_pcb_file", file=str(copy), run_kicad_cli=False)
    left = {i["code"] for i in again["issues"] if i["severity"] == "error"}
    assert left == {"zero_size_pads"}
    assert result["repair"]["valid"] is False
    only = await tools.ok(
        "validate_pcb_file", file=path, run_kicad_cli=False, checks=["unclosed_outline"]
    )
    assert codes(only) == ["unclosed_outline"]

    wrong = tmp_path / "w.kicad_pcb"
    wrong.write_text("(kicad_sch (version 20250114))")
    assert (await tools.fail("validate_pcb_file", file=str(wrong)))["reason"] == "wrong_root"
    wrong.write_bytes(b"(kicad_pcb \xff)")
    assert (await tools.fail("validate_pcb_file", file=str(wrong)))["reason"] == "not_utf8"
