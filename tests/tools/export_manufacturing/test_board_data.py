# SPDX-License-Identifier: Apache-2.0
"""Drill, position, exchange and 3D files of a saved board."""

from __future__ import annotations

import csv
import json
import re
import zipfile
from pathlib import Path
from typing import Any

import pytest

from open_kicad_mcp.kicad.cli import CliProbe
from open_kicad_mcp.kicad.sexpr import Node, build
from tests.helpers import Tools

from .boards import (
    PLATED,
    UNPLATED,
    add_models,
    footprint,
    write_fab_project,
    write_fab_variant_project,
)
from .conftest import PLY_SKIP, KiCadTools, has_ply_export
from .fixtures import edit
from .test_board_plots import codes, counts, names, read_excellon, tree, with_origin

# Drill files ------------------------------------------------------------------------------------


@pytest.mark.kicad
async def test_scn_sc_exp_008(tools: KiCadTools, tmp_path: Path) -> None:
    board = str(write_fab_project(tmp_path / "p", major=tools.major).board)
    output = tmp_path / "drill"
    args = {"board": board, "output": str(output)}
    done = await tools.ok("export_drill", **args, generate_map=True, map_format="pdf")
    assert names(done["drill_files"]) == ["demo-NPTH.drl", "demo-PTH.drl"]
    assert len(done["map_files"]) == 2
    assert all(Path(f).read_bytes().startswith(b"%PDF") for f in done["map_files"])
    assert counts(output / "demo-PTH.drl") == PLATED
    assert counts(output / "demo-NPTH.drl") == UNPLATED
    error = await tools.fail("export_drill", **args, format="gerber", excellon_units="in")
    assert (error["kind"], error["field"]) == ("invalid_argument", "excellon_units")


@pytest.mark.kicad
async def test_drill_units_origin_and_one_file(tools: KiCadTools, tmp_path: Path) -> None:
    project = write_fab_project(tmp_path / "p", major=tools.major)
    edit(project.board, with_origin)
    output = tmp_path / "drill"
    args = {"board": str(project.board), "output": str(output)}
    done = await tools.ok(
        "export_drill", **args, separate_plated=False, excellon_units="in", origin="plot"
    )
    assert done["units"] == "in"
    (file,) = done["drill_files"]
    holes, unit = read_excellon(Path(file))
    assert unit == "INCH"
    assert {round(size * 25.4, 1): len(hits) for size, hits in holes.items()} == {
        **PLATED,
        **UNPLATED,
    }
    via = holes[min(holes)][0]
    assert (via[0] * 25.4, via[1] * 25.4) == pytest.approx((10, 21.92), abs=0.005)
    gerber = await tools.ok("export_drill", **args, format="gerber", gerber_precision=5)
    assert names(gerber["drill_files"]) == ["demo-NPTH-drl.gbr", "demo-PTH-drl.gbr"]
    assert gerber["units"] == "mm"


@pytest.mark.kicad
async def test_scn_sc_inv_exp_020(tools: KiCadTools, tmp_path: Path) -> None:
    project = write_fab_project(tmp_path / "p", major=tools.major)
    output = tmp_path / "drill"
    args = {"board": str(project.board), "output": str(output)}
    if tools.major < 10:
        # Refused where this KiCad 9 lacks the flag (9.0.9 has --generate-report).
        probe = CliProbe(tools.cli)
        for name, flag in (
            ("generate_report", "--generate-report"),
            ("generate_tenting", "--generate-tenting"),
        ):
            if await probe.has_flag("pcb export drill", flag):
                continue
            error = await tools.fail("export_drill", **args, **{name: True})
            assert (error["kind"], error["required_version"]) == ("unsupported_capability", "10")
        assert not output.exists()
        return
    done = await tools.ok("export_drill", **args, generate_report=True, generate_tenting=True)
    report = Path(done["report_file"]).read_text()
    assert Path(done["report_file"]) == output / "demo-drl.rpt"
    found = {float(s): int(n) for s, n in re.findall(r"T\d+\s+([\d.]+)mm.*?\((\d+) hole", report)}
    assert found == {**PLATED, **UNPLATED}
    assert done["tenting_files"] == []
    assert "no_tenting_files" in codes(done)

    def tent(root: Node) -> None:
        via = next(root.find_all("via"))
        own = build("tenting", build("front", True), build("back", False))
        via.insert_before(next(via.find_all("uuid")), own)

    edit(project.board, tent)
    again = tmp_path / "tented"
    done = await tools.ok(
        "export_drill", board=args["board"], output=str(again), generate_tenting=True
    )
    assert done["tenting_files"]
    # The Gerber drill files that come with them are not left beside the Excellon ones.
    assert {p.name for p in again.iterdir()} == {
        *names(done["drill_files"]),
        *names(done["tenting_files"]),
    }
    error = await tools.fail("export_drill", **args, generate_report=True, report_path="../r.rpt")
    assert error["reason"] == "outside_output"


@pytest.mark.parametrize(
    ("more", "field"),
    [
        ({"map_format": "pdf"}, "map_format"),
        ({"report_path": "x"}, "report_path"),
        ({"gerber_precision": 5}, "gerber_precision"),
        ({"format": "gerber", "separate_plated": False}, "separate_plated"),
    ],
)
async def test_drill_options_that_do_not_fit(
    tmp_path: Path, more: dict[str, Any], field: str
) -> None:
    board = write_fab_project(tmp_path / "p").board
    tools = Tools(tmp_path, kicad_cli=tmp_path / "none")
    error = await tools.fail("export_drill", board=str(board), output=str(tmp_path / "o"), **more)
    assert (error["kind"], error["field"]) == ("invalid_argument", field)


# Position file ----------------------------------------------------------------------------------


def positions(path: Path) -> dict[str, tuple[float, float, str]]:
    with path.open() as handle:
        return {
            row["Ref"]: (float(row["PosX"]), float(row["PosY"]), row["Side"])
            for row in csv.DictReader(handle)
        }


@pytest.mark.kicad
async def test_scn_sc_exp_026(tools: KiCadTools, tmp_path: Path) -> None:
    project = write_fab_project(tmp_path / "p", major=tools.major)
    output = tmp_path / "pos.csv"
    args = {"board": str(project.board), "output": str(output)}
    done = await tools.ok("export_position_file", **args)
    rows = positions(output)
    assert rows == {
        "R1": (120, -100, "top"),
        "R2": (120, -105.08, "top"),
        "R3": (115, -97, "bottom"),
        "J1": (110, -100, "top"),
    }
    assert (done["row_count"], done["units"]) == (4, "mm")
    done = await tools.ok("export_position_file", **args, side="front", units="in")
    rows = positions(output)
    assert set(rows) == {"R1", "R2", "J1"}
    assert rows["R1"][:2] == pytest.approx((120 / 25.4, -100 / 25.4), abs=1e-3)
    assert (done["row_count"], done["units"]) == (3, "in")
    done = await tools.ok("export_position_file", **args, smd_only=True, format="ascii")
    assert done["row_count"] == 3
    assert "J1" not in output.read_text()
    edit(project.board, with_origin)
    await tools.ok("export_position_file", **args, use_drill_file_origin=True)
    assert positions(output)["R1"][:2] == (15, 27)
    await tools.ok("export_position_file", **args, bottom_negate_x=True)
    assert positions(output)["R3"][0] == -115


@pytest.mark.kicad
async def test_gerber_position_file(tools: KiCadTools, tmp_path: Path) -> None:
    board = str(write_fab_project(tmp_path / "p", major=tools.major).board)
    output = tmp_path / "pos.gbr"
    args = {"board": board, "output": str(output), "format": "gerber"}
    done = await tools.ok("export_position_file", **args, side="front", gerber_board_edge=True)
    assert "%TF.FileFunction,Component,L1,Top*%" in output.read_text()
    assert (done["row_count"], done["units"]) == (None, None)


async def test_scn_sc_exp_027(tmp_path: Path) -> None:
    board = write_fab_project(tmp_path / "p").board
    tools = Tools(tmp_path, kicad_cli=tmp_path / "none")
    args = {"board": str(board), "output": str(tmp_path / "p.gbr")}
    error = await tools.fail("export_position_file", **args, format="gerber", side="both")
    assert (error["kind"], error["field"]) == ("invalid_argument", "side")
    error = await tools.fail("export_position_file", **args, gerber_board_edge=True)
    assert error["field"] == "gerber_board_edge"


@pytest.mark.kicad
async def test_scn_sc_inv_exp_016_positions(tools: KiCadTools, tmp_path: Path) -> None:
    if tools.major < 10:
        board = write_fab_project(tmp_path / "p", major=9).board
    else:
        board = write_fab_variant_project(tmp_path / "p").board
    output = tmp_path / "pos-${VARIANT}.csv"
    args = {"board": str(board), "output": str(output)}
    if tools.major < 10:
        error = await tools.fail("export_position_file", **args, variant="Lite")
        assert (error["capability"], error["required_version"]) == ("cli_variant", "10")
        return
    base = tmp_path / "base.csv"
    await tools.ok("export_position_file", board=str(board), output=str(base))
    done = await tools.ok("export_position_file", **args, variant="Lite")
    assert done["output"] == str(tmp_path / "pos-Lite.csv")
    assert set(positions(base)) - set(positions(Path(done["output"]))) == {"R2"}
    assert (await tools.fail("export_position_file", **args, variant="Pro"))["registered"] == [
        "Lite"
    ]


# Exchange formats -------------------------------------------------------------------------------


@pytest.mark.kicad
async def test_scn_sc_exp_025(tools: KiCadTools, tmp_path: Path) -> None:
    board = str(write_fab_project(tmp_path / "p", major=tools.major).board)
    one, two = tmp_path / "a.d356", tmp_path / "b.d356"
    await tools.ok("export_ipcd356", board=board, output=str(one))
    await tools.ok("export_netlist", board=board, output=str(two), format="ipcd356")
    text = one.read_text()
    assert text == two.read_text()
    tests = [line for line in text.splitlines() if line.startswith(("317", "327"))]
    assert {line[3:17].strip().lstrip("/") for line in tests} >= {"VIN", "OUT", "GND"}
    # J1 pin 1 at (110, -100) mm, in 0.0001 inch.
    (pin,) = [x for x in tests if re.match(r"317\S+\s+J1\s+-1\b", x)]
    place = re.search(r"X([+-]\d+)Y([+-]\d+)", pin)
    assert place is not None
    assert (int(place[1]), int(place[2])) == pytest.approx((43307, -39370), abs=1)
    error = await tools.fail("export_netlist", board=board, output=str(two), format="spice")
    assert error["kind"] == "invalid_argument"


@pytest.mark.kicad
async def test_scn_sc_exp_028_and_030(tools: KiCadTools, tmp_path: Path) -> None:
    board = str(write_fab_project(tmp_path / "p", major=tools.major).board)
    gencad = tmp_path / "a.cad"
    await tools.ok("export_gencad", board=board, output=str(gencad), use_drill_origin=True)
    text = gencad.read_text()
    assert text.startswith("$HEADER")
    assert "COMPONENT" in text
    assert "R3" in text
    xml = tmp_path / "a.xml"
    done = await tools.ok("export_ipc2581", board=board, output=str(xml))
    assert done["compressed"] is False
    assert 'units="MILLIMETER"' in xml.read_text()
    packed = tmp_path / "a.zip"
    done = await tools.ok("export_ipc2581", board=board, output=str(packed), compress=True)
    assert done["compressed"] is True
    assert zipfile.ZipFile(packed).namelist() == ["a.xml"]
    odb = tmp_path / "odb.zip"
    await tools.ok("export_odb", board=board, output=str(odb))
    assert any(n.endswith("matrix/matrix") for n in zipfile.ZipFile(odb).namelist())
    folder = tmp_path / "odb"
    done = await tools.ok("export_odb", board=board, output=str(folder), compression="none")
    assert (folder / "matrix" / "matrix").is_file()
    assert {f["path"] for f in done["files"]} == {str(p) for p in folder.rglob("*") if p.is_file()}


@pytest.mark.kicad
async def test_scn_sc_exp_029_and_inv_024(tools: KiCadTools, tmp_path: Path) -> None:
    project = write_fab_project(tmp_path / "p", major=tools.major)

    def part_number(root: Node) -> None:
        part = footprint(root, "R1")
        value = next(p for p in part.find_all("property") if p.get(0) == "Value").copy()
        value.set(0, "MPN")
        value.set(1, "RC0805-10K")
        part.insert_before(next(part.find_all("pad")), value)

    edit(project.board, part_number)
    xml = tmp_path / "a.xml"
    args = {"board": str(project.board), "output": str(xml)}
    done = await tools.ok("export_ipc2581", **args, bom_mfg_pn_field="MPN")
    argv = done["kicad_cli"]["argv"]
    assert argv[argv.index("--bom-col-mfg-pn") + 1] == "MPN"
    assert "RC0805-10K" in xml.read_text()
    odb = {"board": args["board"], "output": str(tmp_path / "o.zip"), "check_zones": True}
    if tools.major < 10:
        for name, more in (("export_ipc2581", {**args, "bom_revision": "B"}), ("export_odb", odb)):
            error = await tools.fail(name, **more)
            assert (error["kind"], error["required_version"]) == ("unsupported_capability", "10")
        return
    await tools.ok("export_ipc2581", **args, bom_revision="B")
    header = re.search(r"<BomHeader[^>]*>", xml.read_text())
    assert header is not None
    assert 'revision="B"' in header[0]
    done = await tools.ok("export_odb", **odb)
    assert "zones_not_filled" not in codes(done)


# 3D ---------------------------------------------------------------------------------------------

CUBE = """#VRML V2.0 utf8
Shape { geometry Box { size 1 1 1 } }
"""


@pytest.mark.kicad
async def test_scn_sc_exp_013_to_015(tools: KiCadTools, tmp_path: Path) -> None:
    project = write_fab_project(tmp_path / "p", major=tools.major)
    (project.folder / "cube.wrl").write_text(CUBE)
    add_models(project, {"R1": "${KIPRJMOD}/cube.wrl"})
    board = str(project.board)
    step = tmp_path / "a.step"
    done = await tools.ok("export_3d", board=board, output=str(step), board_only=True)
    text = step.read_text("utf-8", "replace")
    assert text.startswith("ISO-10303-21;")
    assert "END-ISO-10303-21;" in text
    assert (done["format"], done["complete"]) == ("step", True)
    for name in ("dwg", "obj"):
        error = await tools.fail("export_3d", board=board, output=str(step), format=name)
        assert error["kind"] == "invalid_argument"
        assert "step" in json.dumps(error)
        assert "vrml" in json.dumps(error)
    folder = tmp_path / "wrl"
    args = {"board": board, "output": str(folder / "a.wrl"), "format": "vrml"}
    done = await tools.ok(
        "export_3d", **args, vrml_models_dir="shapes3D", vrml_models_relative=True
    )
    tail = "--units mm --models-dir shapes3D --models-relative --force"
    assert tail in " ".join(done["kicad_cli"]["argv"])
    text = (folder / "a.wrl").read_text()
    assert (folder / "shapes3D" / "cube.wrl").is_file()
    assert '"shapes3D/cube.wrl"' in text
    await tools.ok("export_3d", **args, vrml_models_dir="shapes3D")
    assert str(folder / "shapes3D" / "cube.wrl") in (folder / "a.wrl").read_text()
    assert {p.name for p in folder.iterdir()} == {"a.wrl", "shapes3D"}
    error = await tools.fail("export_3d", **args, include_tracks=True)
    assert (error["kind"], error["field"]) == ("invalid_argument", "include_tracks")
    assert "step" in error["applies_to"]
    error = await tools.fail("export_3d", **args, vrml_models_dir="../x")
    assert error["reason"] == "not_relative"


@pytest.mark.kicad
async def test_scn_sc_exp_016(tools: KiCadTools, tmp_path: Path) -> None:
    project = write_fab_project(tmp_path / "p", major=tools.major)
    (project.folder / "cube.wrl").write_text(CUBE)
    add_models(project, {"R1": "${KIPRJMOD}/cube.wrl", "J1": "${KIPRJMOD}/nope.step"})
    solid = tmp_path / "a.step"
    args = {"board": str(project.board), "output": str(solid)}
    done = await tools.ok("export_3d", **args)
    assert done["complete"] is False
    assert {s["reference"]: s["reason"] for s in done["skipped_models"]} == {
        "R1": "vrml_only",
        "J1": "missing_file",
    }
    assert "models_skipped" in codes(done)
    # Any solid serves as the twin of the VRML model: here a board.
    await tools.ok("export_3d", **args, board_only=True)
    (project.folder / "cube.step").write_bytes(solid.read_bytes())
    done = await tools.ok("export_3d", **args, substitute_models=True)
    assert [s["reference"] for s in done["skipped_models"]] == ["J1"]
    done = await tools.ok("export_3d", **args, component_filter="R2")
    assert done["complete"] is True


@pytest.mark.kicad
async def test_scn_sc_inv_exp_017_and_022(tools: KiCadTools, tmp_path: Path) -> None:
    board = str(write_fab_project(tmp_path / "p", major=tools.major).board)
    args = {"board": board, "output": str(tmp_path / "a.out")}
    for form, option in (("u3d", {"variant": "Lite"}), ("vrml", {"no_extra_pad_thickness": True})):
        error = await tools.fail("export_3d", **args, format=form, **option)
        assert (error["kind"], error["field"]) == ("invalid_argument", next(iter(option)))
        assert "step" in error["applies_to"]
    pads = {"include_pads": True, "no_extra_pad_thickness": True}
    if tools.major < 10:
        error = await tools.fail("export_3d", **args, **pads)
        assert (error["kind"], error["required_version"]) == ("unsupported_capability", "10")
        return
    done = await tools.ok("export_3d", **args, **pads)
    assert "--no-extra-pad-thickness" in done["kicad_cli"]["argv"]


@pytest.mark.kicad
@pytest.mark.parametrize(
    "form", ["stpz", "brep", "xao", "glb", "stl", "ply", "vrml", "u3d", "pdf3d"]
)
async def test_every_3d_format(tools: KiCadTools, tmp_path: Path, form: str) -> None:
    if form == "ply" and not has_ply_export(tools.cli):
        pytest.skip(PLY_SKIP)
    board = str(write_fab_project(tmp_path / "p", major=tools.major).board)
    args = {"board": board, "output": str(tmp_path / "model"), "format": form}
    if tools.major < 10 and form in ("stpz", "u3d", "pdf3d"):
        assert (await tools.fail("export_3d", **args))["kind"] == "unsupported_capability"
        return
    done = await tools.ok("export_3d", **args, user_origin={"x": -5.5, "y": 10})
    assert [f["path"] for f in done["files"]] == [args["output"]]
    starts = {
        "stpz": b"\x1f\x8b",
        "glb": b"glTF",
        "vrml": b"#VRML",
        "u3d": b"U3D",
        "pdf3d": b"%PDF",
    }
    assert (tmp_path / "model").read_bytes().startswith(starts.get(form, b""))


@pytest.mark.kicad
async def test_exports_change_no_design_file(tools: KiCadTools, tmp_path: Path) -> None:
    project = write_fab_project(tmp_path / "p", major=tools.major)
    before = tree(project.folder)
    args = {"board": str(project.board)}
    for name in ("export_drill", "export_odb", "export_3d", "export_position_file"):
        await tools.ok(name, **args, output=str(tmp_path / name))
    assert tree(project.folder) == before
