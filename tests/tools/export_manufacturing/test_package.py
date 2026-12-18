# SPDX-License-Identifier: Apache-2.0
"""``export_manufacturing_package``: complete and consistent, or nothing at all."""

from __future__ import annotations

import csv
import io
import json
import math
from pathlib import Path

import pytest
from google.protobuf.message import Message
from kipy.proto.common import ApiRequest
from kipy.proto.common.commands import editor_commands_pb2 as commands

from open_kicad_mcp.kicad.board.footprint_model import to_board
from open_kicad_mcp.kicad.board.items import point_of
from open_kicad_mcp.kicad.discovery import private_env
from open_kicad_mcp.kicad.sandbox import SandboxInstall
from open_kicad_mcp.kicad.sexpr import Node, build, parse, sym
from tests.fixtures.generator import FixtureProject
from tests.helpers import Tools
from tests.kicad.board_fakes import serve_board
from tests.kicad.test_cli import fake_cli
from tests.kicad.test_ipc import FakeKiCad, fake

from .boards import footprint, write_fab_project
from .fixtures import edit, edit_project, symbol, uid

__all__ = ["fake"]


def write_package_project(folder: Path, *, major: int, name: str = "demo") -> FixtureProject:
    """The fab project, with its board-only R3 turned into a fiducial FID1 that no BOM lists."""
    project = write_fab_project(folder, major=major, name=name)

    def change(root: Node) -> None:
        part = footprint(root, "R3")
        for field in part.find_all("property"):
            if field.get(0) == "Reference":
                field.set(1, "FID1")
        attr = part.find("attr")
        assert attr is not None
        part.replace(attr, build("attr", sym("smd"), sym("exclude_from_bom")))

    edit(project.board, change)
    return project


def _rows(path: Path) -> list[dict[str, str]]:
    return list(csv.DictReader(io.StringIO(path.read_text("utf-8-sig"))))


@pytest.fixture
def cli(kicad_install: SandboxInstall, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> str:
    for name, value in private_env(tmp_path / "env").items():
        monkeypatch.setenv(name, value)
    return str(kicad_install.cli)


def _major(install: SandboxInstall) -> int:
    return int(install.version.split(".")[0])


# Saved file -------------------------------------------------------------------------------------


@pytest.mark.kicad
async def test_scn_sc_exp_041(kicad_install: SandboxInstall, cli: str, tmp_path: Path) -> None:
    project = write_package_project(tmp_path / "p", major=_major(kicad_install))
    before = project.board.read_bytes()
    tools = Tools(tmp_path, kicad_cli=cli)
    out = tmp_path / "out"
    done = await tools.ok(
        "export_manufacturing_package",
        board=str(project.board),
        output_dir=str(out),
        fab_house="generic",
    )
    assert done["complete"]
    assert done["board_source"] == "saved_file"
    assert (done["fab_house"], done["fab_house_source"]) == ("generic", "argument")
    assert done["files"] == sorted(done["files"])
    names = {Path(f).name for f in done["files"]}
    for layer in ("F_Cu", "B_Cu", "F_Mask", "B_Mask", "F_Silkscreen", "B_Silkscreen", "Edge_Cuts"):
        assert any(layer in n for n in names), layer
    assert {"demo-PTH.drl", "demo-NPTH.drl", "positions.csv", "bom.csv"} <= names
    assert not any("Paste" in n for n in names)
    for relative in done["files"]:
        assert (out / relative).stat().st_size > 0
    check = done["designator_check"]
    assert check == {"bom_only": [], "placement_only_excluded_from_bom": ["FID1"], "matched": 3}
    assert {r["Ref"] for r in _rows(out / "positions.csv")} == {"FID1", "J1", "R1", "R2"}
    assert done["placement_evidence"] is None
    assert project.board.read_bytes() == before
    kinds = {p["kind"]: p for p in done["parts"]}
    assert kinds["drill"]["details"] == {"separate_plated": True}
    assert kinds["bom"]["details"]["designator_count"] == 3


@pytest.mark.kicad
async def test_scn_sc_exp_049(kicad_install: SandboxInstall, cli: str, tmp_path: Path) -> None:
    """R3 is on the board but in no BOM, and is not excluded from it: nothing is published."""
    project = write_fab_project(tmp_path / "p", major=_major(kicad_install))
    tools = Tools(tmp_path, kicad_cli=cli)
    out = tmp_path / "out"
    error = await tools.fail(
        "export_manufacturing_package",
        board=str(project.board),
        output_dir=str(out),
        fab_house="pcbway",
    )
    assert error["kind"] == "plan_blocked"
    assert "placement_only:R3" in error["reasons"]
    assert not out.exists() or not any(out.iterdir())


def _unused_cli(tmp_path: Path) -> str:
    """A kicad-cli for checks that refuse before any export runs."""
    return fake_cli(tmp_path, "sys.exit('kicad-cli must not run')\n")


async def test_scn_sc_exp_042_048_and_policy_refusals(tmp_path: Path) -> None:
    project = write_package_project(tmp_path / "p", major=10)
    tools = Tools(tmp_path, kicad_cli=_unused_cli(tmp_path))
    out = tmp_path / "out"
    args = {"board": str(project.board), "output_dir": str(out)}
    project.schematic.unlink()
    error = await tools.fail("export_manufacturing_package", **args, fab_house="generic")
    assert (error["kind"], error["field"]) == ("invalid_argument", "schematic")
    error = await tools.fail(
        "export_manufacturing_package", **args, fab_house="jlcpcb", position_units="in"
    )
    assert (error["kind"], error["field"]) == ("invalid_argument", "position_units")
    policy = tmp_path / "policy.json"
    policy.write_text('{"okm_cpl_corrections": 1, "id": "p", "source": "s"}')
    error = await tools.fail(
        "export_manufacturing_package", **args, fab_house="pcbway", cpl_corrections=str(policy)
    )
    assert (error["kind"], error["field"]) == ("invalid_argument", "cpl_corrections")
    error = await tools.fail("export_manufacturing_package", **args, fab_house="acme")
    assert (error["field"], error["source"]) == ("fab_house", "argument")
    error = await tools.fail(
        "export_manufacturing_package", **args, fab_house="oshpark", include_assembly=True
    )
    assert error["field"] == "include_assembly"
    error = await tools.fail(
        "export_manufacturing_package",
        **args,
        fab_house="generic",
        include_assembly=False,
        expected_revision="r1:0",
    )
    assert (error["kind"], error["reason"]) == ("conflict", "revision_mismatch")
    assert not out.exists()


BAD_POLICIES = {
    "version": ('{"okm_cpl_corrections": 2, "id": "p", "source": "s"}', "/okm_cpl_corrections"),
    "rule_id": (
        (
            '{"okm_cpl_corrections": 1, "id": "p", "source": "s", "by_designator": [{'
            '"rule_id": "a", "designator": "U1", "rotate_deg": 0, "shift_x_mm": 0, "shift_y_mm": 0'
            '}], "by_footprint": [{"rule_id": "a", "footprint_starts_with": "SOIC",'
            ' "rotate_deg": 0, "shift_x_mm": 0, "shift_y_mm": 0}]}'
        ),
        "/by_footprint/0/rule_id",
    ),
    "unknown": (
        (
            '{"okm_cpl_corrections": 1, "id": "p", "source": "s", "by_footprint": [{"rule_id": "a",'
            ' "footprint_starts_with": "SOIC", "rotation": 90, "shift_x_mm": 0, "shift_y_mm": 0}]}'
        ),
        "/by_footprint/0/rotation",
    ),
    "infinite": (
        (
            '{"okm_cpl_corrections": 1, "id": "p", "source": "s", "by_footprint": [{"rule_id": "a",'
            ' "footprint_starts_with": "SOIC", "rotate_deg": 1e999, "shift_x_mm": 0,'
            ' "shift_y_mm": 0}]}'
        ),
        "/",
    ),
    "duplicate": ('{"okm_cpl_corrections": 1, "id": "p", "id": "q", "source": "s"}', "/"),
}


@pytest.mark.parametrize("case", sorted(BAD_POLICIES))
async def test_scn_sc_exp_047(tmp_path: Path, case: str) -> None:
    project = write_package_project(tmp_path / "p", major=10)
    text, pointer = BAD_POLICIES[case]
    policy = tmp_path / "policy.json"
    policy.write_text(text)
    out = tmp_path / "out"
    error = await Tools(tmp_path).fail(
        "export_manufacturing_package",
        board=str(project.board),
        output_dir=str(out),
        fab_house="jlcpcb",
        cpl_corrections=str(policy),
    )
    assert (error["kind"], error["field"]) == ("invalid_argument", "cpl_corrections")
    assert error["pointer"] == pointer
    assert error["reason"].startswith(pointer)
    assert not out.exists()


async def test_scn_sc_exp_043(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("KICAD_API_SOCKET", raising=False)
    project = write_package_project(tmp_path / "p", major=10)
    out = tmp_path / "out"
    error = await Tools(tmp_path, kicad_cli=_unused_cli(tmp_path)).fail(
        "export_manufacturing_package",
        board=str(project.board),
        output_dir=str(out),
        fab_house="jlcpcb",
    )
    assert error["kind"] == "kicad_unavailable"
    assert not out.exists()


# JLCPCB from a pretend KiCad, with kicad-cli for the files --------------------------------------


def _pad_boxes(text: str) -> dict[str, tuple[int, int, int, int]]:
    """What KiCad would answer: each pad's board-space box, in nanometres (0 and 180 degrees)."""
    boxes: dict[str, tuple[int, int, int, int]] = {}
    for part in parse(text.encode()).root.find_all("footprint"):
        for pad in part.find_all("pad"):
            cx, cy = to_board(part, point_of(pad, "at"))
            size = pad.find("size")
            assert size is not None
            w, h = (size.get_float(0) or 0) / 2, (size.get_float(1) or 0) / 2
            uuid = pad.value_of("uuid") or ""
            boxes[uuid] = tuple(  # type: ignore[assignment]
                round(v * 1_000_000) for v in (cx - w, cy - h, cx + w, cy + h)
            )
    return boxes


def serve_package(held: FakeKiCad, monkeypatch: pytest.MonkeyPatch, text: str) -> list[str]:
    serve_board(held, monkeypatch, text)
    boxes = _pad_boxes(text)
    asked: list[str] = []

    def answer(request: Message) -> Message:
        command = commands.GetBoundingBox()
        assert isinstance(request, ApiRequest)
        request.message.Unpack(command)
        reply = commands.GetBoundingBoxResponse()
        for item in command.items:
            asked.append(item.value)
            if item.value in boxes:
                left, top, right, bottom = boxes[item.value]
                reply.items.add().value = item.value
                box = reply.boxes.add()
                box.position.x_nm, box.position.y_nm = left, top
                box.size.x_nm, box.size.y_nm = right - left, bottom - top
        return reply

    held.handlers["GetBoundingBox"] = answer
    return asked


def _jlc_board(root: Node, name: str) -> None:
    """J1 keeps its anchor on pin 1; R2 becomes DNP; a REF** logo is left out of positions."""
    r2 = footprint(root, "R2")
    attr = r2.find("attr")
    assert attr is not None
    r2.replace(attr, build("attr", sym("smd"), sym("dnp")))
    logo = build(
        "footprint",
        "okm_fixture:Logo",
        build("layer", "F.Cu"),
        build("uuid", uid(name, "logo")),
        build("at", 108, 96),
        build("property", "Reference", "REF**", build("at", 0, 0, 0), build("layer", "F.SilkS")),
        build("property", "Value", "Logo", build("at", 0, 0, 0), build("layer", "F.Fab")),
        build("attr", sym("exclude_from_pos_files"), sym("exclude_from_bom")),
    )
    tail = root.find("embedded_fonts")
    assert tail is not None
    root.insert_before(tail, logo)


def _jlc_project(folder: Path, major: int) -> FixtureProject:
    project = write_package_project(folder, major=major, name="B")
    edit(project.board, lambda root: _jlc_board(root, "B"))
    sch = project.schematic.read_text()
    # R2 is DNP in the schematic as well, so the BOM leaves it out.
    edit(project.schematic, _dnp_r2)
    assert project.schematic.read_text() != sch
    return project


def _dnp_r2(root: Node) -> None:
    for part in root.find_all("symbol"):
        if any(p.get(0) == "Reference" and p.get(1) == "R2" for p in part.find_all("property")):
            dnp = part.find("dnp")
            if dnp is None:
                part.append(build("dnp", sym("yes")))
            else:
                part.replace(dnp, build("dnp", sym("yes")))


def _cpl(path: Path) -> dict[str, dict[str, str]]:
    return {r["Designator"]: r for r in _rows(path)}


@pytest.mark.kicad
async def test_scn_sc_exp_044(
    kicad_install: SandboxInstall, cli: str, fake: FakeKiCad, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = fake.board.parent
    project = _jlc_project(root, _major(kicad_install))
    saved = project.board.read_bytes()
    asked = serve_package(fake, monkeypatch, saved.decode())
    out = root / "out"
    done = await Tools(root, kicad_cli=cli).ok(
        "export_manufacturing_package", board=str(project.board), output_dir=str(out)
    )
    assert done["board_source"] == "live_snapshot"
    assert done["fab_house_source"] == "default"
    assert {"CPL-B.csv", "BOM-B.csv"} <= set(done["files"])
    header = (out / "CPL-B.csv").read_text().splitlines()[0]
    assert header == "Designator,Mid X,Mid Y,Layer,Rotation"
    rows = _cpl(out / "CPL-B.csv")
    assert sorted(rows) == ["FID1", "J1", "R1"]  # R2 is DNP, the logo is not placed
    # J1's anchor is pin 1 at (110, 100); its three pads are 2.54 mm apart downwards.
    j1 = rows["J1"]
    assert math.isclose(float(j1["Mid X"]), 110, abs_tol=1e-3)
    assert math.isclose(float(j1["Mid Y"]), -102.54, abs_tol=1e-3)
    evidence = done["placement_evidence"]
    assert evidence["status"] == "PREVIEW_REQUIRED"
    assert evidence["physical_validation"] is False
    assert evidence["policies"] == [
        {"id": "okm.builtin.v1", "origin": "built_in", "path": None, "precedence": 1}
    ]
    geometry = {g["designator"]: g for g in evidence["geometry"]}
    assert geometry["J1"]["anchor"] == {"x": 110, "y": 100}
    assert geometry["J1"]["method"] == "pad_bbox_union"
    bom = _rows(out / "BOM-B.csv")
    assert {r["Designator"] for r in bom} == {"J1", "R1"}
    assert all("," not in r["Designator"] and "-" not in r["Designator"] for r in bom)
    assert project.board.read_bytes() == saved
    assert asked
    assert "SaveDocument" not in fake.log


@pytest.mark.kicad
async def test_scn_sc_exp_050(
    kicad_install: SandboxInstall, cli: str, fake: FakeKiCad, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = fake.board.parent
    project = _jlc_project(root, _major(kicad_install))
    text = project.board.read_text()
    serve_package(fake, monkeypatch, text)
    calls = iter([text, text.replace("(at 110 100", "(at 111 100", 1)])

    def snapshot(_: Message) -> Message:
        return commands.SavedDocumentResponse(contents=next(calls))

    fake.handlers["SaveDocumentToString"] = snapshot
    out = root / "out"
    error = await Tools(root, kicad_cli=cli).fail(
        "export_manufacturing_package", board=str(project.board), output_dir=str(out)
    )
    assert (error["kind"], error["reason"]) == ("stale_target", "board_changed_during_capture")
    assert not out.exists()


def _soic(
    root: Node, name: str, reference: str, at: tuple[float, float, float], back: bool
) -> None:
    side = "B" if back else "F"
    pads = [
        build(
            "pad",
            str(i + 1),
            sym("smd"),
            sym("rect"),
            build("at", -2.7 if i < 4 else 2.7, -1.905 + 1.27 * (i % 4)),
            build("size", 1.5, 0.6),
            build("layers", f"{side}.Cu", f"{side}.Mask", f"{side}.Paste"),
            build("uuid", uid(name, reference, "pad", i)),
        )
        for i in range(8)
    ]
    part = build(
        "footprint",
        "Package_SO:SOIC-8_3.9x4.9mm_P1.27mm",
        build("layer", f"{side}.Cu"),
        build("uuid", uid(name, reference)),
        build("at", *at),
        build(
            "property",
            "Reference",
            reference,
            build("at", 0, 0, 0),
            build("layer", f"{side}.SilkS"),
        ),
        build("property", "Value", "LM358", build("at", 0, 0, 0), build("layer", f"{side}.Fab")),
        build("attr", sym("smd"), sym("exclude_from_bom")),
        *pads,
    )
    tail = root.find("embedded_fonts")
    assert tail is not None
    root.insert_before(tail, part)


def _rotations_project(folder: Path, major: int) -> FixtureProject:
    project = _jlc_project(folder, major)

    def change(root: Node) -> None:
        _soic(root, "B", "U2", (112, 107, 0), back=False)
        _soic(root, "B", "U3", (122, 97, 0), back=False)
        _soic(root, "B", "U4", (108, 107, 0), back=True)
        _soic(root, "B", "U7", (116, 107, 0), back=False)
        fid = footprint(root, "FID1")
        fid.replace(fid.find("at"), build("at", 115, 97, 90))  # pyright: ignore[reportArgumentType]

    edit(project.board, change)
    return project


@pytest.mark.kicad
async def test_scn_sc_exp_045_046(
    kicad_install: SandboxInstall, cli: str, fake: FakeKiCad, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = fake.board.parent
    project = _rotations_project(root, _major(kicad_install))
    serve_package(fake, monkeypatch, project.board.read_text())
    tools = Tools(root, kicad_cli=cli)
    out = root / "out"
    args = {"board": str(project.board), "output_dir": str(out), "fab_house": "jlcpcb"}
    done = await tools.ok("export_manufacturing_package", **args)
    rows = _cpl(out / "CPL-B.csv")
    assert rows["U2"]["Rotation"] == "270"
    assert rows["U4"]["Rotation"] == "90"
    assert rows["U4"]["Layer"] == "bottom"
    assert rows["FID1"]["Rotation"] == "90"  # bottom side, 90 degrees, no rule
    evidence = done["placement_evidence"]
    applied = {a["designator"]: a for a in evidence["applied_corrections"]}
    assert applied["U2"]["match"] == "built_in_footprint_rule"
    assert (applied["U2"]["rotation_before"], applied["U2"]["rotation_after"]) == (0, 270)
    assert "FID1" in evidence["unmatched_footprints"]

    policy = root / ".okm" / "cpl-corrections.json"
    policy.parent.mkdir()
    policy.write_text(
        json.dumps(
            {
                "okm_cpl_corrections": 1,
                "id": "bench",
                "source": "checked against the preview",
                "by_designator": [
                    {
                        "rule_id": "u3",
                        "designator": "U3",
                        "rotate_deg": 0,
                        "shift_x_mm": 0.5,
                        "shift_y_mm": 0,
                    },
                    {
                        "rule_id": "u7",
                        "designator": "U7",
                        "rotate_deg": 180,
                        "shift_x_mm": 0,
                        "shift_y_mm": 0,
                    },
                ],
                "by_footprint": [
                    {
                        "rule_id": "soic",
                        "footprint_starts_with": "SOIC-8_",
                        "rotate_deg": 90,
                        "shift_x_mm": 0,
                        "shift_y_mm": 0,
                    }
                ],
            }
        )
    )
    done = await tools.ok("export_manufacturing_package", **args)
    rows = _cpl(out / "CPL-B.csv")
    evidence = done["placement_evidence"]
    applied = {a["designator"]: a for a in evidence["applied_corrections"]}
    assert applied["U3"]["match"] == "designator_override"
    assert math.isclose(float(rows["U3"]["Mid X"]), applied["U3"]["x_before"] + 0.5, abs_tol=1e-6)
    assert rows["U3"]["Rotation"] == "0"
    assert rows["U7"]["Rotation"] == "180"
    assert rows["U2"]["Rotation"] == "90"
    assert applied["U2"]["match"] == "project_footprint_rule"
    assert [p["origin"] for p in evidence["policies"]] == ["project", "built_in"]
    assert evidence["policies"][0]["path"] == str(policy.resolve())


@pytest.mark.kicad
async def test_scn_sc_exp_052(kicad_install: SandboxInstall, cli: str, tmp_path: Path) -> None:
    major = _major(kicad_install)
    project = write_package_project(tmp_path / "p", major=major)

    def clause(root: Node) -> None:
        path = next(n for n in symbol(root, "R1").walk() if n.head == "path")
        path.append(build("variant", build("name", "Lite"), build("dnp", True)))

    edit(project.schematic, clause)
    edit_project(project, lambda data: data["schematic"].update(variants=[{"name": "Lite"}]))
    out = tmp_path / "out"
    args = {"board": str(project.board), "output_dir": str(out), "fab_house": "generic"}
    tools = Tools(tmp_path, kicad_cli=cli)
    if major == 9:
        error = await tools.fail("export_manufacturing_package", **args, variant="Lite")
        assert error["kind"] == "unsupported_capability"
        return
    error = await tools.fail("export_manufacturing_package", **args, variant="Full")
    assert error["reason"] == "unknown_variant"
    done = await tools.ok("export_manufacturing_package", **args, variant="Lite")
    bom = (out / "bom.csv").read_text()
    assert "R1" not in bom
    assert "R2" in bom
    assert {r["Ref"] for r in _rows(out / "positions.csv")} == {"FID1", "J1", "R2"}
    assert done["designator_check"]["bom_only"] == []
    assert next(p for p in done["parts"] if p["kind"] == "bom")["details"]["variant"] == "Lite"
