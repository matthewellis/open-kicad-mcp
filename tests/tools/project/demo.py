# SPDX-License-Identifier: Apache-2.0
"""The scenarios' demo project: a divider, one child sheet, a board, custom rules and libraries."""

from __future__ import annotations

import json
import shutil
from collections.abc import Callable
from pathlib import Path
from typing import Any

from open_kicad_mcp.kicad.sexpr import build, parse_file
from tests.fixtures.generator import FixtureProject, write_divider_project

CHILD_UUID = "5b0b6c6e-0f0a-4b54-9a39-0d8f6f1f0001"
RULES = b'(version 1)\n(rule "wide"\n\t(constraint track_width (min 0.2mm)))\n'


def write_demo(folder: Path, *, major: int = 10, name: str = "demo") -> FixtureProject:
    fixture = write_divider_project(folder, major=major, name=name)
    fixture.board.with_suffix(".kicad_dru").write_bytes(RULES)
    fixture.board.with_suffix(".kicad_prl").write_text(
        json.dumps({"board": {}, "meta": {"filename": f"{name}.kicad_prl", "version": 5}}, indent=2)
    )
    root = parse_file(fixture.schematic)
    uuid = root.root.value_of("uuid")
    spare = write_divider_project(folder / "spare", major=major, name="child")
    inner = parse_file(spare.schematic).root.value_of("uuid")
    text = spare.schematic.read_text("utf-8")
    text = text.replace(f'"/{inner}"', f'"/{uuid}/{CHILD_UUID}"')
    text = text.replace('(project "child"', f'(project "{name}"')
    for old, new in (("R1", "R11"), ("R2", "R12"), ("J1", "J11")):
        text = text.replace(f'"{old}"', f'"{new}"')
    (folder / "child.kicad_sch").write_text(text, "utf-8")
    shutil.rmtree(spare.folder)
    sheet = build(
        "sheet",
        build("at", 150, 50),
        build("size", 20, 20),
        build("uuid", CHILD_UUID),
        build("property", "Sheetname", "Child", build("at", 150, 49, 0)),
        build("property", "Sheetfile", "child.kicad_sch", build("at", 150, 71, 0)),
        build("instances", build("project", name, build("path", f"/{uuid}", build("page", "2")))),
    )
    root.root.append(sheet)
    fixture.schematic.write_bytes(root.to_bytes())
    return fixture


def edit_json(path: Path, change: Callable[[dict[str, Any]], None]) -> None:
    body = json.loads(path.read_bytes())
    change(body)
    path.write_text(json.dumps(body, indent=2), "utf-8")


def tree(folder: Path) -> dict[str, bytes]:
    return {str(p.relative_to(folder)): p.read_bytes() for p in folder.rglob("*") if p.is_file()}


def without_state(folder: Path) -> dict[str, bytes]:
    return {name: data for name, data in tree(folder).items() if not name.startswith(".okm")}


def codes(result: dict[str, Any]) -> set[str]:
    return {w["code"] for w in result.get("warnings", [])}
