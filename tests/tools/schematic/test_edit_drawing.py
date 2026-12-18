# SPDX-License-Identifier: Apache-2.0
"""Texts and rectangles."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import pytest

from tests.helpers import Tools

from .conftest import KiCadTools
from .edit_support import blank, broken_rules, exported, read, refused

TEXT = "add_schematic_text"
RECTANGLE = "set_schematic_rectangle"


async def test_scn_sch_046(tools: Tools, tmp_path: Path) -> None:
    path = blank(tmp_path)
    place = {"x": 10.1, "y": 20.2}
    first = await tools.ok(
        TEXT,
        schematic=str(path),
        text="Two\nLines",
        bold=True,
        justify="center",
        color=[255, 0, 0],
        **place,
    )
    assert (first["bold"], first["justify"], first["color"]) == (True, "center", [255, 0, 0, 1])
    second = await tools.ok(TEXT, schematic=str(path), text="plain", **place)
    assert (second["justify"], second["size"], second["color"]) == ("left bottom", 1.27, None)
    assert (second["x"], second["y"]) == (10.1, 20.2)
    for bad in (
        {"justify": "middle"},
        {"size": 0},
        {"color": [256, 0, 0]},
        {"color": [0.5, 0, 0]},
        {"color": [0, 0, 0, 2]},
        {"rotation": 45},
    ):
        error = await refused(tools, path, TEXT, text="x", **place, **bad)
        assert error["kind"] == "invalid_argument"
    body = await tools.ok("list_schematic_texts", schematic=str(path), contains="two\nLINES")
    (found,) = body["texts"]
    assert (found["text"], found["bold"], found["justify"]) == ("Two\nLines", True, "center")
    assert (await tools.ok("list_schematic_texts", schematic=str(path)))["count"] == 2


async def test_text_boxes_are_listed_on_request(tools: Tools, tmp_path: Path) -> None:
    path = blank(tmp_path)
    box = '(text_box "B"\n\t\t(at 10 20 90)\n\t\t(size 30 40)\n\t)'
    path.write_text(path.read_text().replace("(sheet_instances", f"{box}\n\t(sheet_instances", 1))
    assert (await tools.ok("list_schematic_texts", schematic=str(path)))["count"] == 0
    body = await tools.ok("list_schematic_texts", schematic=str(path), include_text_boxes=True)
    assert body["texts"][0]["box"] == {"x": 10, "y": 20, "width": 30, "height": 40}
    assert (body["texts"][0]["kind"], body["texts"][0]["rotation"]) == ("text_box", 90)


async def test_scn_sch_047(tools: Tools, tmp_path: Path) -> None:
    path = blank(tmp_path)
    corners = {"start": {"x": 10, "y": 10}, "end": {"x": 20.5, "y": 30}}

    async def put(**arguments: Any) -> dict[str, Any]:
        return await tools.ok(RECTANGLE, schematic=str(path), **arguments)

    made = await put(**corners, stroke={"width": 0.5})
    uuid = made["uuid"]
    listed = await tools.ok("list_schematic_rectangles", schematic=str(path))
    assert listed["rectangles"] == [made["rectangle"]]
    assert made["rectangle"]["stroke"] == {"width": 0.5, "type": "default", "color": None}
    body = await put(uuid=uuid, stroke={"type": "dash"})
    assert (body["changed_fields"], body["rectangle"]["stroke"]["width"]) == (["stroke"], 0.5)
    for bad in (
        {"fill": {"type": "color"}},
        {"fill": {"type": "none", "color": [1, 2, 3]}},
        {"delete": True, "stroke": {"width": 1}},
        {},
        {"stroke": {}},
        {"fill": {"type": "plaid"}},
    ):
        error = await refused(tools, path, RECTANGLE, uuid=uuid, **bad)
        assert error["kind"] == "invalid_argument", bad
    body = await put(uuid=uuid, fill={"type": "color", "color": [1, 2, 3, 0.5]})
    assert body["rectangle"]["fill"] == {"type": "color", "color": [1, 2, 3, 0.5]}
    body = await put(uuid=uuid, fill={"type": "outline"})
    assert body["rectangle"]["fill"] == {"type": "outline", "color": None}
    other = (await put(**corners, radius=1))["uuid"]
    body = await put(uuid=uuid, delete=True)
    assert (body["action"], body["rectangle"]) == ("deleted", None)
    error = await refused(tools, path, RECTANGLE, uuid=uuid, delete=True)
    assert (error["kind"], error["available"]) == ("not_found", [other])
    error = await refused(tools, path, RECTANGLE, start={"x": 1, "y": 1})
    assert error["kind"] == "invalid_argument"
    (tmp_path / "nine").mkdir()
    old = blank(tmp_path / "nine", major=9)
    error = await refused(tools, old, RECTANGLE, **corners, radius=1)
    assert (error["kind"], error["required_version"]) == ("unsupported_capability", "10.0")


async def test_scn_inv_sch_001_add(tools: Tools, tmp_path: Path) -> None:
    path = blank(tmp_path)
    body = await tools.ok(
        TEXT,
        schematic=str(path),
        text="Rev ${REVISION}",
        x=50,
        y=50,
        rotation=90,
        href="https://example.org",
        font="DejaVu Sans",
    )
    assert (body["href"], body["font"], body["rotation"]) == (
        "https://example.org",
        "DejaVu Sans",
        90,
    )


@pytest.mark.kicad
async def test_kicad_draws_them(kicad_tools: KiCadTools, tmp_path: Path) -> None:
    path = blank(tmp_path, major=kicad_tools.major)
    await kicad_tools.ok(
        TEXT,
        schematic=str(path),
        text="Wibble",
        x=50,
        y=50,
        color=[255, 0, 0, 0.5],
        thickness=0.3,
        italic=True,
        href="#2",
    )
    await kicad_tools.ok(
        RECTANGLE,
        schematic=str(path),
        start={"x": 40, "y": 40},
        end={"x": 60, "y": 60},
        stroke={"type": "dash", "color": [0, 0, 255]},
        fill={"type": "color", "color": [0, 255, 0]},
        **({"radius": 2} if kicad_tools.major == 10 else {}),
    )
    svg = await exported(kicad_tools, path, "svg")
    assert "Wibble" in svg
    assert {"#FF0000", "#0000FF", "#00FF00"} <= set(_colours(svg))
    assert len(list(read(path).find_all("text"))) == 1


def _colours(svg: str) -> list[str]:
    return re.findall(r"#[0-9A-F]{6}", svg)


@pytest.mark.kicad
async def test_text_raises_an_erc_error(kicad_tools: KiCadTools, tmp_path: Path) -> None:
    path = blank(tmp_path, major=kicad_tools.major)
    assert "generic-error" not in await broken_rules(kicad_tools, path)
    await kicad_tools.ok(TEXT, schematic=str(path), text="${ERC_ERROR fix me}", x=50, y=50)
    rules = await broken_rules(kicad_tools, path)
    assert {r.replace("_", "-") for r in rules} == {"generic-error"}
