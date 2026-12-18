# SPDX-License-Identifier: Apache-2.0
"""The sheet walker and the search for a sheet's project."""

from __future__ import annotations

import json
from pathlib import Path
from xml.etree import ElementTree

import pytest

from open_kicad_mcp.errors import ErrorKind, OkmError
from open_kicad_mcp.kicad.cli import CliRunner, Output
from open_kicad_mcp.kicad.discovery import private_env
from open_kicad_mcp.kicad.sandbox import SandboxInstall
from open_kicad_mcp.kicad.schematic import find_hierarchy, walk_hierarchy
from tests.tools.schematic.builder import Design


def _nested(folder: Path, major: int = 10) -> Design:
    """Pages are out of drawing order, ``b`` is used twice and ``x`` sits in two folders down."""
    design = Design(folder, major=major)
    root, a, b = design.root, design.sheet("sub/a.kicad_sch"), design.sheet("b.kicad_sch")
    shared = design.sheet("../shared/x.kicad_sch")
    (folder / "sub").mkdir(parents=True)
    (folder / "../shared").mkdir()
    root.box("B", b, (25.4, 50.8), page="10")
    root.box("A{slash}1", a, (50.8, 50.8), page="2")
    a.box("X", shared, (50.8, 50.8), page="11", file="../../shared/x.kicad_sch")
    root.box("B2", b, (101.6, 50.8), page="3")
    root.box("Last", shared, (127, 50.8), page="iv")
    for sheet in (a, b, shared):
        sheet.symbol("R", ("R1", "R2"), (50.8, 50.8))
    design.write()
    return design


EXPECTED = [("/", "1"), ("/A/1/", "2"), ("/B2/", "3"), ("/B/", "10"), ("/A/1/X/", "11")]


def test_instances_in_page_order(tmp_path: Path) -> None:
    design = _nested(tmp_path / "p")
    found = walk_hierarchy(design.root.path)
    assert [(i.sheet_path, i.page) for i in found.instances] == [*EXPECTED, ("/Last/", "iv")]
    assert not found.problems
    assert found.project_name == "p"
    assert len(found.uses((tmp_path / "p/b.kicad_sch").resolve())) == 2
    drawn = sorted(path for paths in design.paths().values() for path in paths)
    assert sorted(i.uuid_path for i in found.instances) == drawn
    nested = next(i for i in found.instances if i.sheet_path == "/A/1/X/")
    assert nested.path == (tmp_path / "shared/x.kicad_sch").resolve()
    assert nested.parent is not None
    assert nested.uuid_path.startswith(nested.parent + "/")
    assert len(found.revisions) == 4


def test_problems_are_reported(tmp_path: Path) -> None:
    design = Design(tmp_path / "p")
    root, a = design.root, design.sheet("a.kicad_sch")
    root.box("A", a, (25.4, 50.8), page="2")
    root.box("A2", a, (50.8, 50.8), page="3")
    a.box("Loop", root, (25.4, 50.8), file="p.kicad_sch")
    for name, file in (
        ("Gone", "gone.kicad_sch"),
        ("Bad", "bad.kicad_sch"),
        ("Out", "../outside.kicad_sch"),
    ):
        root.box(name, a, (76.2, 50.8), file=file)
    design.write()
    (tmp_path / "p/bad.kicad_sch").write_text("(kicad_sch (")
    found = walk_hierarchy(root.path, allowed_roots=[tmp_path / "p"])
    assert [i.sheet_path for i in found.instances] == ["/", "/A/", "/A2/"]
    assert {(p.kind, p.sheet_name) for p in found.problems} == {
        ("sheet_cycle", "Loop"),
        ("sheet_missing", "Gone"),
        ("sheet_unreadable", "Bad"),
        ("sheet_path_not_allowed", "Out"),
    }
    assert len(found.problems) == 4
    with pytest.raises(OkmError) as caught:
        walk_hierarchy(tmp_path / "p/none.kicad_sch")
    assert caught.value.kind is ErrorKind.NOT_FOUND


def test_other_top_level_sheets_are_reported(tmp_path: Path) -> None:
    design = Design(tmp_path)
    design.write()
    listed = [{"filename": "p.kicad_sch"}, {"filename": "q.kicad_sch"}]
    project = tmp_path / "p.kicad_pro"
    project.write_text(json.dumps({"schematic": {"top_level_sheets": listed}}))
    problems = walk_hierarchy(design.root.path).problems
    assert [(p.kind, p.file) for p in problems] == [("other_top_level_sheet", "q.kicad_sch")]


def test_find_hierarchy(tmp_path: Path) -> None:
    design = _nested(tmp_path / "p")
    root = design.root.path.resolve()
    assert find_hierarchy(tmp_path / "p/sub/a.kicad_sch").root.path == root
    # Another project whose root does not reach the sheet is passed over.
    other = Design(tmp_path / "p", name="a")
    other.write()
    assert find_hierarchy(tmp_path / "p/b.kicad_sch").root.path == root
    assert find_hierarchy(other.root.path).root.path == other.root.path.resolve()
    # The shared folder is beside the project, not below it, so nothing leads to the project.
    shared = find_hierarchy(tmp_path / "shared/x.kicad_sch")
    assert shared.project_file is None
    assert len(shared.instances) == 1
    # Parents outside the allowed roots are not searched.
    alone = find_hierarchy(tmp_path / "p/sub/a.kicad_sch", allowed_roots=[tmp_path / "p/sub"])
    assert alone.project_file is None
    assert [p.kind for p in alone.problems] == ["sheet_path_not_allowed"]


def test_root_with_another_name_than_the_project(tmp_path: Path) -> None:
    design = Design(tmp_path, name="real")
    child = design.sheet("child.kicad_sch")
    design.root.box("C", child, (25.4, 50.8))
    design.write()
    design.root.path.with_suffix(".kicad_pro").rename(tmp_path / "renamed.kicad_pro")
    found = find_hierarchy(child.path)
    assert found.root.path.name == "real.kicad_sch"
    assert len(found.instances) == 2


@pytest.mark.kicad
async def test_same_sheets_as_kicad(kicad_install: SandboxInstall, tmp_path: Path) -> None:
    major = int(kicad_install.version.split(".")[0])
    design = _nested(tmp_path / "p", major)
    runner = CliRunner(kicad_install.cli, timeout_s=90, env=private_env(tmp_path / "env"))
    output = Output("n.xml")
    command = ["sch", "export", "netlist", "--format", "kicadxml", "-o", output]
    result = await runner.run([*command, design.root.path])
    sheets = ElementTree.fromstring(result.contents["n.xml"]).findall("design/sheet")
    found = walk_hierarchy(design.root.path)
    root_path = f"/{found.root.uuid}"
    assert [(s.get("name"), s.get("tstamps")) for s in sheets] == [
        (i.sheet_path, i.uuid_path.removeprefix(root_path) + "/") for i in found.instances
    ]
