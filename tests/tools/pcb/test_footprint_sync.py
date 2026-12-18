# SPDX-License-Identifier: Apache-2.0
"""update_pcb_from_schematic and backannotate_footprints, with kicad-cli for the netlist."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from open_kicad_mcp.kicad import ipc
from open_kicad_mcp.kicad.board import access
from open_kicad_mcp.kicad.discovery import private_env
from open_kicad_mcp.kicad.sandbox import SandboxInstall
from open_kicad_mcp.kicad.sexpr import Node
from tests.fixtures.generator import FixtureProject, write_divider_project
from tests.helpers import Tools

from .test_footprint_tools import change, footprint, refused
from .test_placed_pads import unroute

pytestmark = pytest.mark.kicad
SYNC = "update_pcb_from_schematic"
BACK = "backannotate_footprints"


@pytest.fixture(autouse=True)
def _private(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(access, "SEEN_LIVE", ipc.SeenLiveLatch())
    for name, value in private_env(tmp_path / "env").items():
        monkeypatch.setenv(name, value)


@pytest.fixture
def tools(tmp_path: Path, kicad_install: SandboxInstall) -> Tools:
    return Tools(tmp_path, kicad_cli=str(kicad_install.cli))


@pytest.fixture
def project(tmp_path: Path, kicad_install: SandboxInstall) -> FixtureProject:
    return write_divider_project(tmp_path / "p", major=int(kicad_install.version.split(".")[0]))


def where(project: FixtureProject) -> dict[str, str]:
    return {"schematic": str(project.schematic), "board": str(project.board)}


def edit_schematic(project: FixtureProject, *edits: tuple[str, str]) -> None:
    text = project.schematic.read_text("utf-8")
    for old, new in edits:
        assert text.count(old) == 1, old
        text = text.replace(old, new)
    project.schematic.write_text(text, "utf-8")


def symbol_of(project: FixtureProject, reference: str) -> str:
    """The text of one placed symbol in the root sheet."""
    text = project.schematic.read_text("utf-8")
    start = text.index(f'(property "Reference" "{reference}"')
    begin = text.rindex("\t(symbol\n", 0, start)
    return text[begin : text.index("\n\t)\n", start)]


def library(project: FixtureProject, name: str, *edits: tuple[str, str]) -> None:
    folder = project.board.parent / "okm_fixture.pretty"
    text = (folder / "R_0805.kicad_mod").read_text("utf-8").replace("R_0805", name, 1)
    for old, new in edits:
        text = text.replace(old, new)
    (folder / f"{name}.kicad_mod").write_text(text, "utf-8")


async def apply(tools: Tools, plan: dict[str, Any], **arguments: Any) -> dict[str, Any]:
    return await tools.ok(
        SYNC, **arguments, dry_run=False, expected_plan_revision=plan["plan_revision"]
    )


async def footprints(tools: Tools, board: Path) -> dict[str, dict[str, Any]]:
    found = await tools.ok("list_footprints", board=str(board), include_pads=True)
    return {f["reference"]: f for f in found["footprints"]}


async def test_scn_pcb_053_054_first_sync(tools: Tools, project: FixtureProject) -> None:
    await tools.ok("delete_footprint", board=str(project.board), reference="R2")
    plan = await tools.ok(SYNC, **where(project))
    assert plan["status"] == "ready"
    assert plan["dry_run"] is True
    added = [c for c in plan["changes"] if c["kind"] == "add"]
    assert [c["reference"] for c in added] == ["R2"]
    assert added[0]["pad_nets"]
    assert added[0]["footprint_id"] == "okm_fixture:R_0805"
    assert plan["coverage"]["hierarchy_files"] == [project.schematic.name]
    saved = project.board.read_bytes()
    assert (await tools.ok(SYNC, **where(project)))["plan_revision"] == plan["plan_revision"]

    body = await apply(tools, plan, **where(project))
    assert body["status"] == "applied"
    assert body["coverage"]["footprints_added"]["applied"] == 1
    assert project.board.read_bytes() != saved
    placed = await footprints(tools, project.board)
    content = max(f["x"] for n, f in placed.items() if n != "R2")
    assert placed["R2"]["x"] >= content + 10 - 3  # right of the content box
    netlist = {c["reference"]: c["pad_nets"] for c in added}
    pads = await tools.ok("get_footprint_pads", board=str(project.board), reference="R2")
    assert {p["number"]: p["net"] for p in pads["pads"]} == netlist["R2"]

    again = await tools.ok(SYNC, **where(project))
    assert (again["status"], again["changes"]) == ("noop", [])


async def test_scn_pcb_055_plan_and_apply(tools: Tools, project: FixtureProject) -> None:
    await apply(tools, await tools.ok(SYNC, **where(project)), **where(project))
    edit_schematic(project, ('(property "Value" "10k"', '(property "Value" "22k"'))
    saved = project.board.read_bytes()
    plan = await tools.ok(SYNC, **where(project))
    assert [(c["kind"], c["reference"], c["fields"]) for c in plan["changes"]] == [
        ("update", "R1", {"Value": "22k"})
    ]
    assert project.board.read_bytes() == saved
    await tools.ok("move_footprint", board=str(project.board), reference="J1", x=90, y=90)
    error = await refused(
        tools, str(project.board), SYNC, schematic=str(project.schematic), dry_run=False,
        expected_plan_revision=plan["plan_revision"],
    )  # fmt: skip
    assert (error["kind"], error["reason"]) == ("stale_target", "stale_plan_revision")
    error = await tools.fail(SYNC, **where(project), dry_run=False)
    assert error["kind"] == "invalid_argument"


async def test_scn_pcb_056_reannotation(tools: Tools, project: FixtureProject) -> None:
    edit_schematic(
        project,
        ('(property "Reference" "R1"', '(property "Reference" "R5"'),
        ('(reference "R1")', '(reference "R5")'),
    )
    plan = await tools.ok(SYNC, **where(project))
    kinds = {c["kind"] for c in plan["changes"]}
    assert "add" not in kinds
    assert "delete" not in kinds
    assert [(c["from"], c["to"]) for c in plan["changes"] if c["kind"] == "rename"] == [
        ("R1", "R5")
    ]
    body = await apply(tools, plan, **where(project))
    assert "R5" in await footprints(tools, project.board)

    edit_schematic(
        project,
        ('(property "Reference" "R5"', '(property "Reference" "R1"'),
        ('(reference "R5")', '(reference "R1")'),
    )
    await tools.ok(
        "place_footprint", board=str(project.board), footprint="okm_fixture:R_0805",
        reference="R1", x=150, y=150,
    )  # fmt: skip
    plan = await tools.ok(SYNC, **where(project))
    codes = [d["code"] for d in plan["diagnostics"]]
    assert plan["status"] == "conflict"
    assert "reference_rename_collision" in codes
    assert body["changed"] is True


async def test_scn_pcb_057_differing_footprint(tools: Tools, project: FixtureProject) -> None:
    library(project, "R_big", ("(at -1 0)", "(at -1.4 0)"))
    edit_schematic(
        project,
        (
            symbol_of(project, "R1"),
            symbol_of(project, "R1").replace("okm_fixture:R_0805", "okm_fixture:R_big"),
        ),
    )
    plan = await tools.ok(SYNC, **where(project))
    assert [k["reference"] for k in plan["kept_footprints"]] == ["R1"]
    assert "footprint_id_changed" in [d["code"] for d in plan["diagnostics"]]
    # The divider starts in sync, so keeping R1 leaves nothing to do.
    assert plan["status"] == "noop"

    replace = {**where(project), "differing_footprints": "replace"}
    plan = await tools.ok(SYNC, **replace)
    assert plan["status"] == "conflict"
    assert "routed_pad_moved" in [d["code"] for d in plan["diagnostics"]]
    before = (await footprints(tools, project.board))["R1"]
    plan = await tools.ok(SYNC, **replace, allow_routed_pad_changes=True)
    assert next(c["kind"] for c in plan["changes"] if c["reference"] == "R1") == "replace"
    await apply(tools, plan, **replace, allow_routed_pad_changes=True)
    after = (await footprints(tools, project.board))["R1"]
    assert after["footprint"] == "okm_fixture:R_big"
    for name in ("x", "y", "rotation", "layer", "uuid"):
        assert after[name] == before[name], name


async def test_scn_pcb_058_delete_unused(tools: Tools, project: FixtureProject) -> None:
    board = str(project.board)
    for i, name in enumerate(("X9", "X10", "X11")):
        await tools.ok(
            "place_footprint", board=board, footprint="okm_fixture:R_0805", reference=name,
            x=150 + 5 * i, y=150,
        )  # fmt: skip
    await tools.ok("edit_footprint", board=board, reference="X10", locked=True)
    await tools.ok("set_footprint_attributes", board=board, reference="X11", board_only=True)
    plan = await tools.ok(SYNC, **where(project))
    assert not [c for c in plan["changes"] if c["kind"] == "delete"]
    delete = {**where(project), "delete_unused_footprints": True}
    plan = await tools.ok(SYNC, **delete)
    assert [c["reference"] for c in plan["changes"] if c["kind"] == "delete"] == ["X9"]
    assert "X10" in [d.get("reference") for d in plan["diagnostics"]]
    await apply(tools, plan, **delete)
    assert {"X10", "X11"} <= set(await footprints(tools, project.board))
    assert "X9" not in await footprints(tools, project.board)


async def test_scn_pcb_059_missing_library_and_excluded(
    tools: Tools, project: FixtureProject
) -> None:
    change(str(project.board), unroute)
    await tools.ok("delete_footprint", board=str(project.board), reference="R2")
    edit_schematic(
        project,
        (
            symbol_of(project, "R2"),
            symbol_of(project, "R2").replace("okm_fixture:R_0805", "nowhere:R_0805"),
        ),
    )
    plan = await tools.ok(SYNC, **where(project))
    assert plan["status"] == "conflict"
    assert [d["code"] for d in plan["diagnostics"]] == ["footprint_library_resolution_failed"]
    error = await refused(
        tools, str(project.board), SYNC, schematic=str(project.schematic), dry_run=False,
        expected_plan_revision=plan["plan_revision"],
    )  # fmt: skip
    assert error["kind"] == "plan_blocked"

    skip = {**where(project), "skip_missing_footprints": True}
    plan = await tools.ok(SYNC, **skip)
    # The divider starts in sync, so skipping R2 leaves nothing to do.
    assert plan["status"] == "noop"
    assert "R2" not in [c.get("reference") for c in plan["changes"]]
    assert [d["code"] for d in plan["diagnostics"]] == ["missing_footprint_skipped"]
    assert plan["coverage"]["skipped_missing_footprint"]["planned"] == 1
    assert "missing_footprint_skipped" in [w["code"] for w in plan["warnings"]]
    await apply(tools, plan, **skip)
    assert "R2" not in await footprints(tools, project.board)

    r1 = symbol_of(project, "R1")
    edit_schematic(project, (r1, r1.replace("(on_board yes)", "(on_board no)", 1)))
    plan = await tools.ok(SYNC, **where(project))
    assert "on_board_exclusion_conflict" in [d["code"] for d in plan["diagnostics"]]


async def test_scn_pcb_060_create_board(tools: Tools, project: FixtureProject) -> None:
    fresh = project.board.with_name("fresh.kicad_pcb")
    arguments = {"schematic": str(project.schematic), "board": str(fresh)}
    error = await tools.fail(SYNC, **arguments)
    assert error["kind"] == "not_found"
    plan = await tools.ok(SYNC, **arguments, create_board=True)
    assert plan["status"] == "ready"
    assert not fresh.exists()
    assert [c["reference"] for c in plan["changes"]] == ["J1", "R1", "R2"]
    body = await apply(tools, plan, **arguments, create_board=True)
    assert body["board_created"] is True
    assert fresh.is_file()
    assert set(await footprints(tools, fresh)) == {"J1", "R1", "R2"}
    again = await tools.ok(SYNC, **arguments, create_board=True)
    assert again["status"] == "noop"
    assert again["board_created"] is False


async def test_scn_pcb_062_backannotate(tools: Tools, project: FixtureProject) -> None:
    library(project, "R_same")
    board = str(project.board)
    await tools.ok("replace_footprint", board=board, reference="R1", footprint="R_same")
    saved = project.schematic.read_bytes()
    plan = await tools.ok(BACK, board=board)
    assert plan["status"] == "ready"
    assert plan["sheets_scanned"] == 1
    assert [(c["reference"], c["from"], c["to"], c["action"]) for c in plan["changes"]] == [
        ("R1", "okm_fixture:R_0805", "okm_fixture:R_same", "updated")
    ]
    assert project.schematic.read_bytes() == saved
    error = await tools.fail(BACK, board=board, dry_run=False, expected_plan_revision="p1:x")
    assert error["kind"] == "stale_target"
    before = symbol_of(project, "R1")
    body = await tools.ok(
        BACK, board=board, dry_run=False, expected_plan_revision=plan["plan_revision"]
    )
    assert body["status"] == "applied"
    assert body["updated_files"] == [str(project.schematic)]
    assert symbol_of(project, "R1") == before.replace("okm_fixture:R_0805", "okm_fixture:R_same")
    assert (await tools.ok(BACK, board=board))["status"] == "noop"


async def test_scn_pcb_063_missing_field(tools: Tools, project: FixtureProject) -> None:
    r2 = symbol_of(project, "R2")
    start = r2.index('\t\t(property "Footprint"')
    end = r2.index('\t\t(property "Datasheet"')
    edit_schematic(project, (r2, r2[:start] + r2[end:]))
    board = str(project.board)
    plan = await tools.ok(BACK, board=board, add_missing=False)
    assert [(s["reference"], s["reason"]) for s in plan["skipped"]] == [("R2", "no_field")]
    plan = await tools.ok(BACK, board=board)
    assert [(c["reference"], c["action"], c["from"]) for c in plan["changes"]] == [
        ("R2", "added", None)
    ]
    await tools.ok(BACK, board=board, dry_run=False, expected_plan_revision=plan["plan_revision"])
    field = symbol_of(project, "R2").split('(property "Footprint" "okm_fixture:R_0805"')[1]
    assert field.split("\n")[1].strip() == "(at 107.95 92.71 0)"  # where Value is
    assert "(hide yes)" in field.split("(property")[0]


async def test_scn_pcb_064_backannotate_conflicts(tools: Tools, project: FixtureProject) -> None:
    board = str(project.board)
    for name, x in (("X8", 150), ("X7", 155)):
        await tools.ok(
            "place_footprint", board=board, footprint="okm_fixture:R_0805", reference=name,
            x=x, y=150,
        )  # fmt: skip

    def twin(root: Node) -> None:  # a second R2, which the tools would refuse to make
        field = footprint(root, "X8").find("property")
        assert field is not None
        assert field.get(1) == "X8"
        field.set(1, "R2")

    change(board, twin)
    plan = await tools.ok(BACK, board=board)
    assert plan["status"] == "conflict"
    assert [c["reason"] for c in plan["conflicts"]] == ["duplicate_board_reference"]
    assert plan["not_in_schematic"] == ["X7"]
    error = await tools.fail(
        BACK, board=board, schematic=str(project.board.with_name("x.kicad_sch"))
    )
    assert error["kind"] == "not_found"


async def test_skipping_missing_footprints_never_skips_a_replacement(
    tools: Tools, project: FixtureProject
) -> None:
    change(str(project.board), unroute)
    r1 = symbol_of(project, "R1")
    edit_schematic(project, (r1, r1.replace("okm_fixture:R_0805", "nowhere:R_0805")))
    replace = {**where(project), "differing_footprints": "replace", "skip_missing_footprints": True}
    plan = await tools.ok(SYNC, **replace)
    assert plan["status"] == "conflict"
    assert [d["code"] for d in plan["diagnostics"]] == ["footprint_library_resolution_failed"]
