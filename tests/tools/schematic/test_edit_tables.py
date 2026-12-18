# SPDX-License-Identifier: Apache-2.0
"""set_schematic_table."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from open_kicad_mcp.kicad.sexpr import parse
from tests.helpers import Tools

from .builder import Design
from .conftest import KiCadTools
from .test_drawing_sheets import pdf_text, plot

Json = dict[str, Any]

GRID = [["Ref", "Value", "Note"], ["R1", "10k", "x"], ["R2", "4k7", "y"]]


def codes(body: Json) -> list[str]:
    return [w["code"] for w in body["warnings"]]


def create(root: Path, **more: Any) -> dict[str, Any]:
    return {
        "schematic": str(root),
        "action": "create",
        "origin": {"x": 50.8, "y": 50.8},
        "column_widths": [15.24, 15.24, 20.32],
        "cells": GRID,
        **more,
    }


async def test_scn_sc_inv_sch_006_table(tools: Tools, tmp_path: Path) -> None:
    root = Design(tmp_path / "p").write()
    body = await tools.ok("set_schematic_table", **create(root, header=True))
    assert (body["rows"], body["cols"], body["header"]) == (3, 3, True)
    assert body["bbox"] == {"x_min": 50.8, "y_min": 50.8, "x_max": 101.6, "y_max": 66.04}
    uuid = body["uuid"]
    body = await tools.ok(
        "set_schematic_table",
        schematic=str(root),
        action="edit",
        uuid=uuid,
        merge=[{"row": 2, "col": 0, "cols": 2}],
    )
    assert body["merged"] == [{"row": 2, "col": 0, "rows": 1, "cols": 2}]
    assert codes(body) == ["merged_text_dropped"]
    assert body["cells"][2][:2] == ["R2", ""]
    body = await tools.ok(
        "set_schematic_table",
        schematic=str(root),
        action="edit",
        uuid=uuid,
        cell_updates=[{"row": 1, "col": 1, "text": "22k"}],
    )
    assert body["cells"][1] == ["R1", "22k", "x"]
    assert len(body["merged"]) == 1
    out = tmp_path / "t.csv"
    body = await tools.ok(
        "set_schematic_table", schematic=str(root), action="export_csv", uuid=uuid, output=str(out)
    )
    assert body["changed"] is False
    assert body["output"] == str(out)
    assert out.read_bytes() == b"Ref,Value,Note\r\nR1,22k,x\r\nR2,,y\r\n"
    error = await tools.fail("set_schematic_table", **create(root, cells=[["a", "b", "c"], ["d"]]))
    assert (error["kind"], error["reason"]) == ("invalid_argument", "ragged_cells")


async def test_table_file_layout(tools: Tools, tmp_path: Path) -> None:
    root = Design(tmp_path / "p").write()
    body = await tools.ok(
        "set_schematic_table",
        **create(root, row_heights=[5.08, 7.62, 5.08], merge=[{"row": 0, "col": 1, "rows": 2}]),
        text={"size": 2, "bold": True, "justify": "center"},
        border={"width": 0.3, "color": [255, 0, 0]},
        separators={"cols": False},
    )
    table = parse(root.read_bytes()).root.find("table")
    assert table is not None
    assert table.value_of("uuid") == body["uuid"]
    cells = list(table.find("cells").find_all("table_cell"))  # type: ignore[union-attr]
    assert len(cells) == 9
    merged, covered = cells[1], cells[4]
    assert merged.find("span").atoms()[0].value == "1"  # type: ignore[union-attr]
    assert [a.value for a in merged.find("size").atoms()] == ["15.24", "12.7"]  # type: ignore[union-attr]
    assert [a.value for a in covered.find("span").atoms()] == ["0", "0"]  # type: ignore[union-attr]
    text = root.read_text()
    assert "(bold yes)" in text
    assert "(cols no)" in text
    assert "(color 255 0 0 1)" in text


async def test_table_errors(tools: Tools, tmp_path: Path) -> None:
    root = Design(tmp_path / "p").write()
    args = {"schematic": str(root)}
    cases = [
        (create(root, column_widths=[10, 10]), "width_count_mismatch"),
        (create(root, row_heights=[5]), "height_count_mismatch"),
        (create(root, merge=[{"row": 0, "col": 2, "cols": 2}]), "merge_out_of_range"),
        (
            create(root, merge=[{"row": 0, "col": 0, "cols": 2}, {"row": 0, "col": 1, "rows": 2}]),
            "overlapping_merges",
        ),
        ({**args, "action": "edit"}, "missing_argument"),
        ({**args, "action": "edit", "uuid": "x"}, "no_change"),
        ({**args, "action": "export_csv", "uuid": "x"}, "missing_argument"),
    ]
    before = root.read_bytes()
    for arguments, reason in cases:
        error = await tools.fail("set_schematic_table", **arguments)
        assert (error["kind"], error.get("reason")) == ("invalid_argument", reason), arguments
    error = await tools.fail("set_schematic_table", **args, action="delete", uuid="nope")
    assert error["kind"] == "not_found"
    assert root.read_bytes() == before


async def test_delete_and_kicad_9_identity(tools: Tools, tmp_path: Path) -> None:
    root = Design(tmp_path / "p", major=9).write()
    body = await tools.ok("set_schematic_table", **create(root))
    table = parse(root.read_bytes()).root.find("table")
    assert table is not None
    assert table.find("uuid") is None
    first = next(table.find("cells").find_all("table_cell"))  # type: ignore[union-attr]
    assert body["uuid"] == first.value_of("uuid")
    body = await tools.ok(
        "set_schematic_table", schematic=str(root), action="delete", uuid=body["uuid"]
    )
    assert body["changed"] is True
    assert "(table" not in root.read_text()


@pytest.mark.kicad
async def test_tables_plot(kicad_tools: KiCadTools, tmp_path: Path) -> None:
    """KiCad reads and draws the tables we write and edit."""
    root = Design(tmp_path / "p", major=kicad_tools.major).write()
    body = await kicad_tools.ok("set_schematic_table", **create(root, header=True))
    await kicad_tools.ok(
        "set_schematic_table",
        schematic=str(root),
        action="edit",
        uuid=body["uuid"],
        merge=[{"row": 1, "col": 1, "cols": 2}],
        cell_updates=[{"row": 1, "col": 1, "text": "Merged wide"}],
        column_widths=[15.24, 25.4, 20.32],
    )
    text = pdf_text(await plot(kicad_tools, root), tmp_path)
    for word in ("Ref", "Value", "Note", "R2", "4k7", "Merged wide"):
        assert word in text
    assert " x " not in f" {text} "  # covered by the merge
