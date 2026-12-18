# SPDX-License-Identifier: Apache-2.0
"""Whole library footprints, and placed ones saved to a library (SC-INV-LIB-011 to 013)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from open_kicad_mcp.kicad.board.footprint_model import (
    field_node,
    flip,
    place,
    reference_of,
    xyz_of,
)
from open_kicad_mcp.kicad.board.items import point_of
from open_kicad_mcp.kicad.formats import inspect_file
from open_kicad_mcp.kicad.sandbox import SandboxInstall
from open_kicad_mcp.kicad.sexpr import Node, parse, parse_file
from tests.fixtures.generator import FixtureProject, write_divider_project
from tests.helpers import Tools

from .conftest import World
from .test_authoring_footprints_kicad import Kicad

MANAGE = "manage_library_footprint"
EXPORT = "export_footprints_to_library"
ITEMS = (
    '(descr "d")(attr smd)',
    '(property "Reference" "REF**" (at 0 -2 0) (layer "F.SilkS"))',
    '(property "Value" "QFN" (at 0 2 0) (layer "F.Fab"))',
    '(fp_line (start -1 -1) (end 1 1) (stroke (width 0.1) (type solid)) (layer "F.Fab"))',
    '(fp_text user "T" (at 0 1 90) (layer "F.Fab"))',
    (
        '(pad "1" smd custom (at 1 0 90) (size 1 1) (layers "F.Cu") (options (anchor rect))'
        " (primitives (gr_line (start 0 0) (end 1 1) (width 0.1))))"
    ),
    (
        '(zone (net 0) (net_name "") (layers "F.Cu") (hatch edge 0.5) (polygon (pts (xy 0 0)'
        " (xy 1 0) (xy 1 1))))"
    ),
    '(model "m.step" (offset (xyz 0 0 1)) (scale (xyz 1 1 1)) (rotate (xyz 0 0 0)))',
)


@pytest.fixture
def library(world: World) -> Path:
    folder = world.project / "One.pretty"
    world.footprint(folder / "QFN.kicad_mod", *ITEMS)
    (world.project / "fp-lib-table").write_text(
        '(fp_lib_table (version 7) (lib (name "One") (type "KiCad") '
        '(uri "${KIPRJMOD}/One.pretty") (options "") (descr "")))'
    )
    return folder


async def names(tools: Tools, folder: Path) -> list[str]:
    listed = await tools.ok("list_library_footprints", library=str(folder))
    return [f if isinstance(f, str) else f["name"] for f in listed["footprints"]]


async def test_scn_sc_inv_lib_011(tools: Tools, library: Path, world: World) -> None:
    other = world.project / "Two.pretty"
    project = str(world.project)
    copy = {"action": "copy", "footprint": "One:QFN", "library": str(other), "project": project}
    out = await tools.ok(MANAGE, **copy)
    assert (out["name"], out["destination"], out["changed"]) == (
        "QFN",
        str(other / "QFN.kicad_mod"),
        True,
    )
    assert (other / "QFN.kicad_mod").read_bytes() == (library / "QFN.kicad_mod").read_bytes()
    again = await tools.fail(MANAGE, **copy)
    assert (again["kind"], again["reason"]) == ("conflict", "exists")
    assert not (await tools.ok(MANAGE, **copy, overwrite=True))["changed"]
    path = other / "QFN.kicad_mod"
    out = await tools.ok(MANAGE, action="rename", footprint=str(path), new_name="QFN_X")
    assert await names(tools, other) == ["QFN_X"]
    renamed = parse_file(Path(out["path"])).root
    value = field_node(renamed, "Value")
    assert renamed.get(0) == "QFN_X"
    assert value is not None
    assert value.get(1) == "QFN_X"
    file = world.project / "x.kicad_mod"
    path = Path(out["path"])
    await tools.ok(MANAGE, action="export", footprint=str(path), file=str(file))
    assert file.read_bytes() == path.read_bytes()
    await tools.ok(MANAGE, action="import", file=str(file), library=str(other), new_name="QFN_Y")
    assert await names(tools, other) == ["QFN_X", "QFN_Y"]
    gone = await tools.ok(MANAGE, action="delete", footprint=str(path))
    assert (gone["path"], gone["revision"], gone["changed"]) == (None, None, True)
    assert await names(tools, other) == ["QFN_Y"]
    symbols = world.symbol_library(world.project / "s.kicad_sym")
    error = await tools.fail(MANAGE, action="import", file=str(symbols), library=str(other))
    assert (error["kind"], error["reason"]) == ("invalid_argument", "wrong_file_type")


async def test_scn_sc_inv_lib_012(tools: Tools, library: Path, world: World) -> None:
    out = await tools.ok(
        MANAGE,
        action="move_anchor",
        footprint="One:QFN",
        project=str(world.project),
        anchor={"dx": 0.5, "dy": 0.25},
    )
    assert out["anchor_moved_by"] == {"dx": 0.5, "dy": 0.25}
    root = parse_file(library / "QFN.kicad_mod").root
    texts = {
        "property": (-0.5, -2.25),
        "fp_text": (-0.5, 0.75),
        "pad": (0.5, -0.25),
    }
    for head, at in texts.items():
        node = root.find(head)
        assert node is not None
        assert point_of(node, "at") == at
    line, pad, model, zone = (root.find(h) for h in ("fp_line", "pad", "model", "zone"))
    assert line
    assert pad
    assert model
    assert zone
    assert (point_of(line, "start"), point_of(line, "end")) == ((-1.5, -1.25), (0.5, 0.75))
    inner = next(n for n in pad.walk() if n.head == "gr_line")
    assert point_of(inner, "end") == (1, 1)
    assert [n.atoms()[0].raw for n in zone.walk() if n.head == "xy"] == ["-0.5", "0.5", "0.5"]
    offset = next(n for n in model.walk() if n.head == "xyz")
    assert [a.raw for a in offset.atoms()] == ["-0.5", "0.25", "1"]


async def test_refusals(tools: Tools, library: Path, world: World) -> None:
    before = (library / "QFN.kicad_mod").read_bytes()
    here: dict[str, Any] = {"footprint": str(library / "QFN.kicad_mod")}
    cases: list[tuple[dict[str, Any], str]] = [
        ({"action": "rename", **here}, "missing"),
        ({"action": "rename", "new_name": "a/b", **here}, "invalid_name"),
        ({"action": "delete"}, "missing"),
        ({"action": "delete", "new_name": "X", **here}, "unused"),
        ({"action": "copy", **here}, "missing"),
        ({"action": "copy", "library": str(library), **here}, "same_file"),
        ({"action": "copy", "library": str(world.project / "x"), **here}, "wrong_suffix"),
        (
            {"action": "export", "file": f"{library}/x.txt", **here},
            "unsupported_extension",
        ),
        ({"action": "move_anchor", **here}, "missing"),
        ({"action": "delete", "footprint": "QFN"}, "malformed_lib_id"),
    ]
    for args, reason in cases:
        error = await tools.fail(MANAGE, **args)
        assert (error["kind"], error["reason"]) == ("invalid_argument", reason), args
    stale = await tools.fail(MANAGE, action="delete", **here, expected_revision="sha256:0")
    assert stale["kind"] == "conflict"
    assert (library / "QFN.kicad_mod").read_bytes() == before


async def test_renaming_a_footprint_in_use_warns(tools: Tools, tmp_path: Path) -> None:
    fixture = write_divider_project(tmp_path / "divider")
    nickname = fixture.footprint_library.stem
    out = await tools.ok(
        MANAGE,
        action="rename",
        footprint=f"{nickname}:R_0805",
        new_name="R_X",
        project=str(fixture.folder),
    )
    assert [w["code"] for w in out["warnings"]] == ["footprint_referenced_by_project"]
    assert fixture.board.name in out["warnings"][0]["message"]
    assert fixture.schematic.name in out["warnings"][0]["message"]


def turned_board(root: Path, major: int) -> FixtureProject:
    """The divider board, with R2 on the back and turned by 90 degrees (F-board-fp)."""
    fixture = write_divider_project(root, major=major)
    document = parse_file(fixture.board)
    footprint = next(n for n in document.root.find_all("footprint") if reference_of(n) == "R2")
    place(footprint, None, 90)
    flip(footprint, 0)
    fixture.board.write_bytes(document.to_bytes())
    return fixture


async def test_export_keeps_fields_without_a_place(tools: Tools, tmp_path: Path) -> None:
    # KiCad writes (property ki_fp_filters "...") on a placed footprint with no (at).
    fixture = write_divider_project(tmp_path / "divider", major=10)
    document = parse_file(fixture.board)
    footprint = next(n for n in document.root.find_all("footprint") if reference_of(n) == "R2")
    footprint.append(parse('(property ki_fp_filters "CP_*")').root)
    place(footprint, None, 90)
    flip(footprint, 0)
    fixture.board.write_bytes(document.to_bytes())
    target = tmp_path / "Out.pretty"
    out = await tools.ok(EXPORT, board=str(fixture.board), library=str(target), references=["R2"])
    assert [w["reference"] for w in out["written"]] == ["R2"]
    made = parse_file(target / "R_0805.kicad_mod").root
    (field,) = [n for n in made.find_all("property") if n.get(0) == "ki_fp_filters"]
    assert field.find("at") is None


def pads(root: Node) -> list[tuple[Any, ...]]:
    return [
        (p.get(0), point_of(p, "at"), point_of(p, "size"), [a.value for a in layers.atoms()])
        for p in root.find_all("pad")
        if (layers := p.find("layers")) is not None
    ]


@pytest.mark.parametrize("major", [9, 10])
async def test_scn_sc_inv_lib_013(tools: Tools, tmp_path: Path, major: int) -> None:
    fixture = turned_board(tmp_path / "divider", major)
    original = parse_file(fixture.footprint_library / "R_0805.kicad_mod").root
    for references, reference in ((["R1", "R2"], "R1"), (["R2"], "R2")):
        target = tmp_path / f"{reference}.pretty"
        args = {"board": str(fixture.board), "library": str(target), "references": references}
        out = await tools.ok(EXPORT, **args)
        path = target / "R_0805.kicad_mod"
        [written] = out["written"]
        assert {k: written[k] for k in ("reference", "name", "path")} == {
            "reference": reference,
            "name": "R_0805",
            "path": str(path),
        }
        assert [(s["reference"], s["reason"]) for s in out["skipped"]] == [
            (r, "duplicate_name") for r in references[1:]
        ]
        made = parse_file(path).root
        assert inspect_file(path).major == major
        assert (made.get(0), made.value_of("layer"), made.find("at")) == ("R_0805", "F.Cu", None)
        assert reference_of(made) == "REF**"
        assert not [n for n in made.walk() if n.head in ("net", "path", "sheetname")]
        assert pads(made) == pads(original)
        error = await tools.fail(EXPORT, **args)
        assert (error["kind"], error["reason"]) == ("conflict", "exists")
        assert not (await tools.ok(EXPORT, **args, overwrite=True))["changed"]


async def test_export_duplicate_names_with_suffixes(tools: Tools, tmp_path: Path) -> None:
    """KiCad's microwave demo has four different footprints named POLY; each is kept."""
    fixture = turned_board(tmp_path / "divider", 10)
    target = tmp_path / "All.pretty"
    args = {"board": str(fixture.board), "library": str(target), "references": ["R1", "R2"]}
    out = await tools.ok(EXPORT, **args, duplicate_names="suffix")
    assert [(w["reference"], w["name"]) for w in out["written"]] == [
        ("R1", "R_0805"),
        ("R2", "R_0805_2"),
    ]
    assert out["skipped"] == []
    assert "duplicate_name_renamed" in [w["code"] for w in out["warnings"]]
    saved = parse_file(target / "R_0805_2.kicad_mod").root
    assert saved.get(0) == "R_0805_2"
    first = await tools.ok(EXPORT, **{**args, "library": str(tmp_path / "First.pretty")})
    assert "suffix" in first["skipped"][0]["message"]


async def test_export_names_its_sources_in_board_order(tools: Tools, tmp_path: Path) -> None:
    """Each saved file names the board footprint it came from, so same-named ones can be told
    apart (the microwave demo's four POLY footprints)."""
    fixture = turned_board(tmp_path / "divider", 10)
    document = parse_file(fixture.board)
    root = document.root
    by_ref = {reference_of(f): f for f in root.find_all("footprint")}
    r1, r2 = by_ref["R1"], by_ref["R2"]
    root.remove(r1)
    root.insert_after(r2, r1)  # R2 now comes first on the board
    fixture.board.write_bytes(document.to_bytes())
    uuids = {r: f.value_of("uuid") for r, f in by_ref.items()}
    args = {"board": str(fixture.board), "references": ["R1", "R2"]}
    out = await tools.ok(
        EXPORT, **args, library=str(tmp_path / "S.pretty"), duplicate_names="suffix"
    )
    assert [(w["reference"], w["uuid"], w["name"]) for w in out["written"]] == [
        ("R2", uuids["R2"], "R_0805"),
        ("R1", uuids["R1"], "R_0805_2"),
    ]
    out = await tools.ok(EXPORT, **args, library=str(tmp_path / "F.pretty"))
    assert [(w["reference"], w["uuid"]) for w in out["written"]] == [("R2", uuids["R2"])]
    assert [(s["reference"], s["uuid"], s["reason"]) for s in out["skipped"]] == [
        ("R1", uuids["R1"], "duplicate_name")
    ]


@pytest.mark.parametrize(
    ("offset", "rotate"),
    [
        ((0.5, 0, 0), (0, 0, 0)),
        ((0, 0.75, 0), (0, 0, 0)),
        ((0, 0, 1.25), (0, 0, 0)),
        ((0, 0, 0), (90, 0, 0)),
        ((0, 0, 0), (0, -90, 0)),
        ((0, 0, 0), (0, 0, 30)),
        ((1, -2, 3), (10, 20, 30)),
    ],
)
async def test_export_keeps_model_transforms_on_both_sides(
    tools: Tools, tmp_path: Path, offset: tuple[float, ...], rotate: tuple[float, ...]
) -> None:
    """KiCad's stickhub demo: back-side parts whose model has a Y offset or an X or Y rotation
    were skipped. KiCad's flip leaves a model's transform as it is, so un-flipping does too."""
    fixture = turned_board(tmp_path / "divider", 10)  # R1 on the front, R2 on the back
    document = parse_file(fixture.board)

    def xyz(values: tuple[float, ...]) -> str:
        return " ".join(str(v) for v in values)

    model = (
        f'(model "m.step" (offset (xyz {xyz(offset)})) (scale (xyz 1 2 3))'
        f" (rotate (xyz {xyz(rotate)})))"
    )
    for footprint in document.root.find_all("footprint"):
        if reference_of(footprint) in ("R1", "R2"):
            footprint.append(parse(model).root)
    fixture.board.write_bytes(document.to_bytes())
    target = tmp_path / "Refs.pretty"
    out = await tools.ok(
        EXPORT,
        board=str(fixture.board),
        library=str(target),
        references=["R1", "R2"],
        name_from="reference",
    )
    assert out["skipped"] == []
    for name in ("R1", "R2"):
        saved = parse_file(target / f"{name}.kicad_mod").root
        assert saved.value_of("layer") == "F.Cu"
        [found] = saved.find_all("model")
        assert [xyz_of(found, h) for h in ("offset", "scale", "rotate")] == [
            offset,
            (1, 2, 3),
            rotate,
        ]


async def test_export_names_and_side(tools: Tools, tmp_path: Path) -> None:
    fixture = turned_board(tmp_path / "divider", 10)
    args = {"board": str(fixture.board), "library": str(tmp_path / "Refs.pretty")}
    out = await tools.ok(EXPORT, **args, name_from="reference", normalise=False)
    assert {"R1", "R2"} <= {w["name"] for w in out["written"]}
    back = parse_file(tmp_path / "Refs.pretty/R2.kicad_mod").root
    assert (back.value_of("layer"), reference_of(back)) == ("B.Cu", "R2")
    missing = await tools.fail(EXPORT, **args, references=["Z9"])
    assert (missing["kind"], missing["missing"]) == ("not_found", ["Z9"])


@pytest.mark.kicad
async def test_scn_sc_inv_lib_012_and_013_load_in_kicad(
    tools: Tools, kicad_install: SandboxInstall, tmp_path: Path
) -> None:
    kicad = Kicad(kicad_install, tmp_path)
    fixture = turned_board(tmp_path / "divider", kicad.major)
    target = tmp_path / "Saved.pretty"
    await tools.ok(EXPORT, board=str(fixture.board), library=str(target), name_from="reference")
    for name in ("R1", "J1"):
        path = str(target / f"{name}.kicad_mod")
        anchor = {"dx": 0.5, "dy": -0.25}
        await tools.ok(MANAGE, action="move_anchor", footprint=path, anchor=anchor)
    for name, theirs in kicad.rewrite(target).items():
        ours = parse_file(target / f"{name}.kicad_mod").root
        assert pads(theirs) == pads(ours)
        assert [n.head for n in theirs.nodes() if n.head.startswith("fp_")] == [
            n.head for n in ours.nodes() if n.head.startswith("fp_")
        ]
