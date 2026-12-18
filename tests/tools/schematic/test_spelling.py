# SPDX-License-Identifier: Apache-2.0
"""A box that names its file in another case than the disk, on a case-insensitive disk."""

from __future__ import annotations

from pathlib import Path

import pytest

from open_kicad_mcp.kicad.schematic.hierarchy import find_hierarchy, node_property, walk_hierarchy
from open_kicad_mcp.kicad.sexpr import parse
from tests.helpers import Tools

from .builder import Design


@pytest.fixture
def design(tmp_path: Path) -> Path:
    probe = tmp_path / "case_probe"
    probe.write_text("")
    if not (tmp_path / "CASE_PROBE").exists():
        pytest.skip("The temporary folder is on a case-sensitive file system.")
    probe.unlink()
    built = Design(tmp_path / "p")
    child = built.sheet("child.kicad_sch")
    child.symbol("R", ["R10", "R11"], (101.6, 50.8))
    built.root.box("A", child, (127, 25.4), file="Child.kicad_sch")
    built.root.box("B", child, (127, 76.2), page="3")
    return built.write()


def test_walker_reads_one_file(design: Path) -> None:
    found = walk_hierarchy(design)
    child = design.parent / "child.kicad_sch"
    assert list(found.files) == [design.resolve(), child.resolve()]
    assert [use.path for use in found.uses(child.resolve())] == [child.resolve()] * 2
    upper = find_hierarchy(design.parent / "CHILD.kicad_sch")
    assert upper.files.keys() == found.files.keys()


async def test_copy_names_the_disk_file(tools: Tools, design: Path) -> None:
    root = parse(design.read_bytes()).root
    box = next(b for b in root.find_all("sheet") if node_property(b, "Sheetname") == "A")
    body = await tools.ok(
        "copy_schematic_items", schematic=str(design), uuids=[box.value_of("uuid")], dx=0, dy=50.8
    )
    new = next(c["uuid"] for c in body["created"] if c["kind"] == "sheet")
    after = parse(design.read_bytes()).root
    copy = next(b for b in after.find_all("sheet") if b.value_of("uuid") == new)
    assert node_property(copy, "Sheetfile") == "child.kicad_sch"
    assert len(walk_hierarchy(design).uses(design.parent.resolve() / "child.kicad_sch")) == 3
