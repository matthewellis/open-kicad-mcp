# SPDX-License-Identifier: Apache-2.0
"""``estimate_cost`` and the fab house choice (A-EXP-09, A-EXP-15, A-EXP-16)."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from open_kicad_mcp.kicad.sexpr import Node, build
from tests.fixtures.generator import FixtureProject
from tests.helpers import Tools

from .boards import footprint, write_fab_project
from .fixtures import edit, uid


def _outline(project: FixtureProject, *items: Node, parts: int | None = None) -> None:
    def change(root: Node) -> None:
        for node in list(root.nodes()):
            if node.head.startswith("gr_") and node.value_of("layer") == "Edge.Cuts":
                root.remove(node)
        tail = root.find("embedded_fonts")
        assert tail is not None
        for item in items:
            item.append(build("layer", "Edge.Cuts"))
            root.insert_before(tail, item)
        if parts is not None:
            found = list(root.find_all("footprint"))
            for node in found[parts:]:
                root.remove(node)
            for i in range(parts - len(found)):
                copy = footprint(root, "R1").copy()
                copy.replace(copy.find("uuid"), build("uuid", uid("extra", i)))  # pyright: ignore[reportArgumentType]
                root.insert_before(tail, copy)

    edit(project.board, change)


def _line(a: tuple[float, float], b: tuple[float, float]) -> Node:
    return build("gr_line", build("start", *a), build("end", *b))


def _arc(a: tuple[float, float], m: tuple[float, float], b: tuple[float, float]) -> Node:
    return build("gr_arc", build("start", *a), build("mid", *m), build("end", *b))


def _rounded(w: float, h: float, r: float) -> list[Node]:
    k = r * (1 - 2**-0.5)
    return [
        _line((r, 0), (w - r, 0)),
        _arc((w - r, 0), (w - k, k), (w, r)),
        _line((w, r), (w, h - r)),
        _arc((w, h - r), (w - k, h - k), (w - r, h)),
        _line((w - r, h), (r, h)),
        _arc((r, h), (k, h - k), (0, h - r)),
        _line((0, h - r), (0, r)),
        _arc((0, r), (k, k), (r, 0)),
    ]


def _rect(w: float, h: float) -> Node:
    return build("gr_rect", build("start", 0, 0), build("end", w, h))


async def _cost(tools: Tools, project: FixtureProject, **args: object) -> dict[str, object]:
    return await tools.ok("estimate_cost", board=str(project.board), **args)


async def test_scn_sc_exp_057(tmp_path: Path) -> None:
    project = write_fab_project(tmp_path / "p")
    _outline(project, _rect(50, 40), parts=10)
    done = await _cost(Tools(tmp_path), project, fab_house="jlcpcb", quantity=5)
    assert done["cost"] == {
        "currency": "USD",
        "pcb_fabrication": 2.0,
        "smt_assembly": 8.15,
        "components": 2.5,
        "total": 12.65,
        "per_board": 2.53,
    }
    board = done["board"]
    assert (board["width_mm"], board["height_mm"], board["footprint_count"]) == (50, 40, 10)  # type: ignore[index]
    assert done["model_version"] == 1
    assert "not a quote" in str(done["disclaimer"])


async def test_scn_sc_exp_058(tmp_path: Path) -> None:
    project = write_fab_project(tmp_path / "p")
    _outline(project, _rect(50, 40), parts=0)
    tools = Tools(tmp_path)
    done = await _cost(tools, project, fab_house="pcbway", quantity=10, layers=4)
    cost = done["cost"]
    assert cost["pcb_fabrication"] == 22.0  # type: ignore[index]
    assert cost["total"] == 22.0  # type: ignore[index]
    assert cost["smt_assembly"] == 0  # type: ignore[index]
    assert cost["components"] == 0  # type: ignore[index]
    warning = next(w for w in done["warnings"] if w["code"] == "layers_differ_from_board")  # type: ignore[union-attr]
    assert "4" in warning["message"]
    assert "2" in warning["message"]
    for bad in ({"quantity": 0}, {"layers": 3}, {"layers": 34}):
        error = await tools.fail("estimate_cost", board=str(project.board), **bad)
        assert error["kind"] == "invalid_argument"


async def test_scn_sc_exp_059(tmp_path: Path) -> None:
    tools = Tools(tmp_path)
    circle = write_fab_project(tmp_path / "c")
    _outline(circle, build("gr_circle", build("center", 30, 30), build("end", 50, 30)))
    board = (await _cost(tools, circle))["board"]
    assert (board["width_mm"], board["height_mm"]) == (40, 40)  # type: ignore[index]
    assert board["outline_closed"] is True  # type: ignore[index]

    rounded = write_fab_project(tmp_path / "r")
    _outline(rounded, *_rounded(50, 40, 3))
    board = (await _cost(tools, rounded))["board"]
    assert (board["width_mm"], board["height_mm"]) == (50, 40)  # type: ignore[index]
    assert 1990 < board["area_mm2"] < 2000  # type: ignore[index, operator]

    done = await _cost(tools, rounded, fab_house="generic", quantity=2)
    assert done["cost"]["pcb_fabrication"] == 10  # type: ignore[index]

    inch = write_fab_project(tmp_path / "i")
    _outline(inch, _rect(25.4, 25.4))
    done = await _cost(tools, inch, fab_house="oshpark", quantity=4)
    cost = done["cost"]
    assert cost["pcb_fabrication"] == 10  # type: ignore[index]
    assert cost["smt_assembly"] == 0  # type: ignore[index]
    assert cost["components"] == 0  # type: ignore[index]

    bare = write_fab_project(tmp_path / "b")
    _outline(bare)
    done = await _cost(tools, bare)
    assert (done["board"]["width_mm"], done["board"]["height_mm"]) == (0, 0)  # type: ignore[index]
    assert "no_outline" in [w["code"] for w in done["warnings"]]  # type: ignore[union-attr]

    open_outline = write_fab_project(tmp_path / "o")
    _outline(open_outline, _line((0, 0), (10, 0)), _line((10, 0), (10, 5)))
    done = await _cost(tools, open_outline)
    assert done["board"]["area_mm2"] == 50  # type: ignore[index]
    assert "outline_not_closed" in [w["code"] for w in done["warnings"]]  # type: ignore[union-attr]


async def test_footprint_edge_cuts_count(tmp_path: Path) -> None:
    project = write_fab_project(tmp_path / "p")
    _outline(project, _rect(20, 10))

    def cut(root: Node) -> None:
        part = footprint(root, "R1")
        tail = part.find("pad")
        assert tail is not None
        part.insert_before(
            tail,
            build(
                "fp_line", build("start", 0, 0), build("end", 30, 0), build("layer", "Edge.Cuts")
            ),
        )

    edit(project.board, cut)
    board = (await _cost(Tools(tmp_path), project))["board"]
    assert board["width_mm"] == 150  # type: ignore[index]  # R1 sits at x = 120


@pytest.mark.parametrize(
    ("stored", "argument", "expected"),
    [
        ("pcbway", None, ("pcbway", "project_config")),
        ("pcbway", "generic", ("generic", "argument")),
    ],
)
async def test_scn_sc_exp_051(
    tmp_path: Path, stored: str, argument: str | None, expected: tuple[str, str]
) -> None:
    project = write_fab_project(tmp_path / "p")
    preferences = project.board.parent / ".okm" / "project.json"
    preferences.parent.mkdir()
    preferences.write_text(json.dumps({"fab_constraints": {"fab_house": stored}}))
    tools = Tools(tmp_path)
    done = await _cost(tools, project, **({"fab_house": argument} if argument else {}))
    assert (done["fab_house"], done["fab_house_source"]) == expected
    preferences.write_text(json.dumps({"fab_constraints": {"fab_house": "acme"}}))
    if argument is None:
        error = await tools.fail("estimate_cost", board=str(project.board))
        assert (error["field"], error["source"]) == ("fab_house", "project_config")
    default = write_fab_project(tmp_path / "d")
    done = await _cost(tools, default)
    assert (done["fab_house"], done["fab_house_source"]) == ("jlcpcb", "default")
