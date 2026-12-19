# SPDX-License-Identifier: Apache-2.0
"""set_board_table on closed KiCad 10 boards."""

from __future__ import annotations

import csv
from pathlib import Path

import pytest

from open_kicad_mcp.kicad.board.model import BoardDoc
from tests.helpers import Tools

from .inventory_board import write_inventory_board
from .test_board_tools import _fresh_latch, tools

__all__ = ["_fresh_latch", "tools"]


def board_of(path: Path) -> BoardDoc:
    return BoardDoc.parse(path.read_bytes(), lambda d: "r1:x")


def table_nodes(path: Path) -> list[str]:
    return [n.value_of("uuid") or "" for n in board_of(path).root.nodes() if n.head == "table"]


async def test_scn_inv_pcb_017_stackup_and_drill_tables(tools: Tools, tmp_path: Path) -> None:
    path = write_inventory_board(tmp_path, 10, layers=4)
    stackup = await tools.ok(
        "set_board_table",
        board=str(path),
        action="create",
        content="stackup",
        origin={"x": 60, "y": 0},
    )
    assert stackup["changed"]
    assert stackup["source"] == "file"
    assert stackup["content"] == "stackup"
    assert stackup["layer"] == "Cmts.User"
    rows = (await tools.ok("get_board_stackup", board=str(path)))["layers"]
    cells = stackup["cells"]
    assert cells[0][:4] == ["Layer", "Type", "Material", "Thickness (mm)"]
    assert len(cells) == len(rows) + 2
    assert cells[-1][0] == "Total"
    for row, line in zip(rows, cells[1:-1], strict=True):
        assert line[2] == (row["material"] or "")
        assert line[3] == ("" if row["thickness"] is None else f"{row['thickness']:.3f}")
    assert stackup["origin"] == {"x": 60, "y": 0}
    assert len(stackup["column_widths"]) == 7
    assert min(stackup["column_widths"]) > 1

    drills = await tools.ok(
        "set_board_table", board=str(path), action="create", content="drill_table",
        origin={"x": 60, "y": 40},
    )  # fmt: skip
    stats = (await tools.ok("get_board_statistics", board=str(path)))["drill_table"]
    assert [r[3] for r in drills["cells"][1:]] == [str(r["count"]) for r in stats]
    assert [r[0] for r in drills["cells"][1:]] == [f"{r['diameter']:.3f}" for r in stats]
    assert sorted(table_nodes(path)) == sorted([stackup["uuid"], drills["uuid"]])

    out = tmp_path / "out" / "drills.csv"
    exported = await tools.ok(
        "set_board_table", board=str(path), action="export_csv", uuid=drills["uuid"],
        output=str(out),
    )  # fmt: skip
    assert exported["changed"] is False
    assert exported["output"] == str(out)
    with out.open(newline="") as f:
        assert list(csv.reader(f)) == drills["cells"]


async def test_scn_inv_pcb_018_custom_table_edit_and_merge(tools: Tools, tmp_path: Path) -> None:
    path = write_inventory_board(tmp_path, 10)
    cells = [["A", "B", "C"], ["1", "2", "3"], ["x", "y", "z"]]
    made = await tools.ok(
        "set_board_table", board=str(path), action="create", cells=cells,
        origin={"x": 10, "y": 50}, layer="User.1",
    )  # fmt: skip
    assert made["rows"] == 3
    assert made["cols"] == 3
    assert made["cells"] == cells
    assert made["layer"] == "User.1"
    assert made["header"] is True
    widths = made["column_widths"]
    merged = await tools.ok(
        "set_board_table", board=str(path), action="edit", uuid=made["uuid"],
        merge=[{"row": 0, "col": 0, "rows": 1, "cols": 3}],
    )  # fmt: skip
    assert merged["merged"] == [{"row": 0, "col": 0, "rows": 1, "cols": 3}]
    assert merged["uuid"] == made["uuid"]
    assert merged["column_widths"] == widths
    assert merged["cells"][0] == ["A", "", ""]
    assert "merged_text_dropped" not in str(merged.get("warnings"))
    before = path.read_bytes()
    error = await tools.fail(
        "set_board_table", board=str(path), action="edit", uuid=made["uuid"],
        cells=[["a", "b"], ["c"]],
    )  # fmt: skip
    assert error["kind"] == "invalid_argument"
    assert error["reason"] == "ragged_cells"
    assert path.read_bytes() == before
    gone = await tools.ok("set_board_table", board=str(path), action="delete", uuid=made["uuid"])
    assert gone["changed"]
    assert table_nodes(path) == []


async def test_characteristics_table(tools: Tools, tmp_path: Path) -> None:
    path = write_inventory_board(tmp_path, 10, layers=4)
    done = await tools.ok(
        "set_board_table", board=str(path), action="create", content="board_characteristics",
        origin={"x": 0, "y": 60}, units="mils",
    )  # fmt: skip
    rows = dict(map(tuple, done["cells"][1:]))
    assert rows["Copper layer count"] == "4"
    assert rows["Board size"] == f"{50 / 0.0254:.1f} × {40 / 0.0254:.1f}"
    assert rows["Min hole size"] == f"{0.3 / 0.0254:.1f}"
    again = await tools.ok(
        "set_board_table", board=str(path), action="edit", uuid=done["uuid"],
        content="board_characteristics", units="mils",
    )  # fmt: skip
    assert again["cells"] == done["cells"]
    assert again["changed"] is False


@pytest.mark.parametrize(
    ("arguments", "reason"),
    [
        ({"action": "create", "cells": [["a"]]}, "missing_argument"),
        ({"action": "create", "content": "stackup", "cells": [["a"]], "origin": {"x": 0, "y": 0}},
         "wrong_arguments"),
        ({"action": "create", "cells": [["a", "b"], ["c"]], "origin": {"x": 0, "y": 0}},
         "ragged_cells"),
        ({"action": "create", "cells": [["a", "b"], ["c", "d"]], "origin": {"x": 0, "y": 0},
          "merge": [{"row": 0, "col": 0, "cols": 2}, {"row": 0, "col": 1, "rows": 2}]},
         "overlapping_merges"),
        ({"action": "export_csv", "uuid": "x"}, "missing_argument"),
        ({"action": "edit", "uuid": "x"}, "no_change"),
    ],
)  # fmt: skip
async def test_refusals(
    tools: Tools, tmp_path: Path, arguments: dict[str, object], reason: str
) -> None:
    path = write_inventory_board(tmp_path, 10)
    before = path.read_bytes()
    error = await tools.fail("set_board_table", board=str(path), **arguments)
    assert error["kind"] == "invalid_argument"
    assert error["reason"] == reason
    assert path.read_bytes() == before


async def test_unknown_table(tools: Tools, tmp_path: Path) -> None:
    path = write_inventory_board(tmp_path, 10)
    error = await tools.fail("set_board_table", board=str(path), action="delete", uuid="nope")
    assert error["kind"] == "not_found"


async def test_table_refused_on_kicad_9(tools: Tools, tmp_path: Path) -> None:
    path = write_inventory_board(tmp_path, 9)
    before = path.read_bytes()
    error = await tools.fail(
        "set_board_table",
        board=str(path),
        action="create",
        content="drill_table",
        origin={"x": 60, "y": 0},
    )
    assert (error["kind"], error["capability"]) == ("unsupported_capability", "fmt_table_uuid")
    assert path.read_bytes() == before
