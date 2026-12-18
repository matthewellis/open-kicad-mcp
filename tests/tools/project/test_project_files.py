# SPDX-License-Identifier: Apache-2.0
"""Renaming, copying, archiving, templates and undo, without KiCad."""

from __future__ import annotations

import json
import os
import stat
import zipfile
from pathlib import Path
from typing import Any

import pytest

from tests.fixtures.generator import FixtureProject
from tests.helpers import Tools

from .demo import tree, without_state, write_demo

# A PNG signature and header for 64 x 64 pixels, which is all that is checked.
ICON = b"\x89PNG\r\n\x1a\n\x00\x00\x00\x0dIHDR\x00\x00\x00\x40\x00\x00\x00\x40\x08\x06\x00\x00\x00"


@pytest.fixture
def tools(tmp_path: Path) -> Tools:
    return Tools(tmp_path, kicad_cli=str(tmp_path / "no-kicad-cli"))


@pytest.fixture
def demo(tmp_path: Path) -> FixtureProject:
    return write_demo(tmp_path / "demo")


async def rename(tools: Tools, project: Path, name: str, **extra: Any) -> dict[str, Any]:
    args: dict[str, Any] = {"project": str(project), "new_name": name, **extra}
    plan = await tools.ok("rename_project", **args)
    return await tools.ok(
        "rename_project", **args, dry_run=False, expected_plan_revision=plan["plan_revision"]
    )


async def test_scn_sc_prj_014(tools: Tools, demo: FixtureProject) -> None:
    before = tree(demo.folder)
    error = await tools.fail("save_board", board=str(demo.board))
    assert error["kind"] == "kicad_unavailable"
    assert tree(demo.folder) == before


async def test_scn_sc_prj_016(tools: Tools, demo: FixtureProject, tmp_path: Path) -> None:
    copy = tmp_path / "copy.kicad_pcb"
    args: dict[str, Any] = {"board": str(demo.board), "output": str(copy)}
    result = await tools.ok("save_board_as", **args)
    assert result["source"] == "saved"
    assert copy.read_bytes() == demo.board.read_bytes()
    error = await tools.fail("save_board_as", **args)
    assert (error["kind"], error["reason"]) == ("conflict", "target_exists")
    await tools.ok("save_board_as", **args, overwrite=True, include_project=True)
    meta = json.loads(copy.with_suffix(".kicad_pro").read_bytes())["meta"]
    assert meta["filename"] == "copy.kicad_pro"
    assert copy.with_suffix(".kicad_dru").is_file()
    error = await tools.fail("save_board_as", board=str(demo.board), output=str(demo.board))
    assert error["kind"] == "invalid_argument"


async def test_scn_sc_prj_018(tools: Tools, demo: FixtureProject) -> None:
    before = tree(demo.folder)
    plan = await tools.ok("rename_project", project=str(demo.project), new_name="board2")
    assert plan["dry_run"]
    assert not plan["changed"]
    assert plan["plan_revision"]
    assert {"board2.kicad_pro", "board2.kicad_sch", "board2.kicad_pcb"} <= {
        Path(f["to"]).name for f in plan["files"]
    }
    counts = {(Path(r["file"]).name, r["kind"]): r["count"] for r in plan["content_rewrites"]}
    assert counts["demo.kicad_sch", "symbol_instance_project"] >= 1
    assert tree(demo.folder) == before


async def test_scn_sc_prj_020(tools: Tools, demo: FixtureProject) -> None:
    result = await rename(tools, demo.project, "board2")
    assert result["renamed"]
    assert result["changed"]
    names = set(without_state(demo.folder))
    assert {"board2.kicad_dru", "board2.kicad_prl", "child.kicad_sch"} <= names
    assert not [n for n in names if n.startswith("demo.")]
    for name in ("child.kicad_sch", "board2.kicad_sch"):
        text = (demo.folder / name).read_text()
        assert '(project "board2"' in text
        assert '(project "demo"' not in text
    for suffix in ("pro", "prl"):
        meta = json.loads((demo.folder / f"board2.kicad_{suffix}").read_bytes())["meta"]
        assert meta["filename"] == f"board2.kicad_{suffix}"


async def test_scn_sc_prj_021(tools: Tools, demo: FixtureProject, tmp_path: Path) -> None:
    result = await rename(tools, demo.project, "board2", rename_directory=True)
    assert (tmp_path / "board2/board2.kicad_pro").is_file()
    assert not demo.folder.exists()
    assert result["directory"]["to"].endswith("board2")
    work = write_demo(tmp_path / "work")
    result = await rename(tools, work.project, "other", rename_directory=True)
    assert result["directory"]["skipped_reason"]
    assert (tmp_path / "work/other.kicad_pcb").is_file()


async def test_scn_sc_prj_022(tools: Tools, demo: FixtureProject) -> None:
    collision = demo.folder / "board2.kicad_sch"
    collision.write_bytes(b"")
    before = tree(demo.folder)
    args: dict[str, Any] = {"project": str(demo.project), "new_name": "board2"}
    error = await tools.fail("rename_project", **args)
    assert (error["kind"], error["reason"]) == ("conflict", "target_exists")
    assert tree(demo.folder) == before
    collision.unlink()

    plan = await tools.ok("rename_project", **args)
    demo.schematic.write_bytes(demo.schematic.read_bytes() + b"\n")
    before = tree(demo.folder)
    error = await tools.fail(
        "rename_project", **args, dry_run=False, expected_plan_revision=plan["plan_revision"]
    )
    assert error["kind"] == "stale_target"
    error = await tools.fail("rename_project", **args, dry_run=False)
    assert error["reason"] == "plan_revision_required"
    assert tree(demo.folder) == before


async def test_scn_sc_prj_023(tools: Tools, demo: FixtureProject) -> None:
    (demo.folder / "~demo.kicad_sch.lck").write_text("{}")
    before = tree(demo.folder)
    error = await tools.fail("rename_project", project=str(demo.project), new_name="board2")
    assert (error["kind"], error["reason"]) == ("not_permitted", "file_open_in_kicad")
    assert tree(demo.folder) == before


@pytest.mark.skipif(os.name == "nt" or os.geteuid() == 0, reason="needs POSIX permissions")
async def test_scn_sc_prj_024(tools: Tools, demo: FixtureProject) -> None:
    args: dict[str, Any] = {"project": str(demo.project), "new_name": "board2"}
    plan = await tools.ok("rename_project", **args)
    before = tree(demo.folder)
    demo.folder.chmod(0o500)
    try:
        await tools.fail(
            "rename_project", **args, dry_run=False, expected_plan_revision=plan["plan_revision"]
        )
    finally:
        demo.folder.chmod(0o700)
    assert without_state(demo.folder) == before


async def test_rename_is_one_undo_step(tools: Tools, demo: FixtureProject) -> None:
    before = without_state(demo.folder)
    await rename(tools, demo.project, "board2")
    project = str(demo.folder / "board2.kicad_pro")
    plan = await tools.ok("undo_last_edit", project=project)
    assert plan["dry_run"]
    assert plan["reverted"][0]["tool"] == "rename_project"
    done = await tools.ok("undo_last_edit", project=project, dry_run=False)
    assert done["remaining_undo_depth"] == 0
    assert without_state(demo.folder) == before


async def test_undo_leaves_the_changes_of_others(tools: Tools, demo: FixtureProject) -> None:
    args: dict[str, Any] = {"project": str(demo.project), "section": "text_variables"}
    for value in ("A", "B"):
        await tools.ok("set_kicad_project_settings", **args, values={"REV": value})
    await tools.ok("undo_last_edit", project=str(demo.project), dry_run=False)
    assert json.loads(demo.project.read_bytes())["text_variables"]["REV"] == "A"
    demo.project.write_bytes(demo.project.read_bytes() + b"\n")
    before = demo.project.read_bytes()
    error = await tools.fail("undo_last_edit", project=str(demo.project), dry_run=False)
    assert error["kind"] == "conflict"
    assert demo.project.read_bytes() == before


async def test_snapshot_of_design_files(tools: Tools, demo: FixtureProject) -> None:
    before = without_state(demo.folder)
    result = await tools.ok(
        "snapshot_project", project=str(demo.project), include=["design_files"], label="pre edit"
    )
    folder = Path(result["snapshot_dir"])
    assert folder.parent == demo.folder / ".okm/snapshots"
    assert folder.name.endswith("_pre_edit")
    manifest = json.loads((folder / "snapshot.json").read_bytes())
    assert manifest["label"] == "pre edit"
    opened = await tools.ok("open_project", project=str(demo.project), check_live=False)
    revisions = {s["path"]: s["revision"] for s in manifest["sources"]}
    assert revisions["demo.kicad_pcb"] == opened["files"]["board"]["revision"]
    for name in ("demo.kicad_sch", "child.kicad_sch", "demo.kicad_dru"):
        assert (folder / name).read_bytes() == before[name]
    assert without_state(demo.folder) == before
    error = await tools.fail("snapshot_project", project=str(demo.project))
    assert error["kind"] == "unsupported_capability"


async def test_scn_sc_prj_027(tmp_path: Path, demo: FixtureProject) -> None:
    stub = tmp_path / "kicad-cli"
    stub.write_text(
        "#!/bin/sh\n"
        'case "$*" in\n'
        "*version*) echo 10.0.6;;\n"
        "*pdf*--help*) printf 'Optional arguments:\\n  --output\\n  --layers\\n';;\n"
        "*--help*) printf 'Subcommands:\\n  sch\\n  pcb\\n  export\\n  pdf\\n';;\n"
        "*) echo broken >&2; exit 1;;\n"
        "esac\n"
    )
    stub.chmod(0o755)
    tools = Tools(tmp_path, kicad_cli=str(stub))
    error = await tools.fail("snapshot_project", project=str(demo.project))
    assert error["kind"] == "external_tool_failed", error
    assert not list((demo.folder / ".okm/snapshots").iterdir())


# Templates --------------------------------------------------------------------------------------


async def save_template(tools: Tools, demo: FixtureProject) -> dict[str, Any]:
    icon = tools.root / "icon.png"
    icon.write_bytes(ICON)
    return await tools.ok(
        "save_project_as_template",
        project=str(demo.project),
        name="demo_tpl",
        template_dir=str(tools.root / "templates"),
        icon=str(icon),
        description_html='<p onclick="x()">Hi</p><script>bad()</script>',
    )


async def test_scn_sc_inv_prj_001(tools: Tools, demo: FixtureProject) -> None:
    args: dict[str, Any] = {"project": str(demo.project), "section": "text_variables"}
    await tools.ok("set_kicad_project_settings", **args, values={"A": "1"})  # makes .okm
    before = without_state(demo.folder)
    result = await save_template(tools, demo)
    folder = Path(result["template"]["path"])
    names = set(tree(folder))
    assert {
        "demo.kicad_pro",
        "demo.kicad_sch",
        "child.kicad_sch",
        "demo.kicad_pcb",
        "demo.kicad_dru",
        "okm_fixture.kicad_sym",
        "meta/info.html",
        "meta/icon.png",
    } <= names
    assert not [n for n in names if ".okm" in n or n.endswith(".kicad_prl")]
    page = (folder / "meta/info.html").read_text()
    assert "<p>Hi</p>" in page
    assert "script" not in page
    assert "bad" not in page
    assert without_state(demo.folder) == before
    again: dict[str, Any] = {"name": "demo_tpl", "template_dir": str(folder.parent)}
    error = await tools.fail("save_project_as_template", project=str(demo.project), **again)
    assert error["kind"] == "conflict"
    await tools.ok("save_project_as_template", project=str(demo.project), **again, overwrite=True)
    assert set(tree(folder)) == names - {"meta/icon.png"}
    assert [p.name for p in folder.parent.iterdir()] == ["demo_tpl"]


async def test_scn_sc_inv_prj_002(
    tools: Tools, demo: FixtureProject, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("KICAD_USER_TEMPLATE_DIR", str(tmp_path / "templates"))
    await save_template(tools, demo)
    args: dict[str, Any] = {
        "directory": str(tmp_path),
        "template": "demo_tpl",
        "create_subdirectory": True,
    }
    result = await tools.ok("create_project", **args, name="amp")
    names = set(without_state(tmp_path / "amp"))
    assert {"amp.kicad_pro", "amp.kicad_sch", "amp.kicad_pcb", "amp.kicad_dru"} <= names
    assert "okm_fixture.kicad_sym" in names
    assert not [n for n in names if "meta" in n]
    assert len(result["template"]["renamed"]) == 4
    error = await tools.fail("create_project", **args, name="two", template_board=str(demo.board))
    assert error["kind"] == "invalid_argument"
    assert not (tmp_path / "two").exists()


# Archives ---------------------------------------------------------------------------------------


async def test_scn_sc_inv_prj_003(tools: Tools, demo: FixtureProject, tmp_path: Path) -> None:
    for name in ("gerbers/demo-F_Cu.gtl", "part.step", ".okm/private"):
        (demo.folder / name).parent.mkdir(exist_ok=True)
        (demo.folder / name).write_text("x")
    board = demo.board.read_bytes()
    model = b'(model "${KIPRJMOD}/part.step" (offset (xyz 0 0 0)) (scale (xyz 1 1 1)) '
    model += b"(rotate (xyz 0 0 0)))"
    at = board.index(b'(pad "1"')
    demo.board.write_bytes(board[:at] + model + board[at:])
    archive, out = tmp_path / "demo.zip", tmp_path / "out"
    args: dict[str, Any] = {"project": str(demo.project), "output": str(archive)}
    packed = await tools.ok("archive_project", action="archive", **args)
    kinds = {e["name"]: e["category"] for e in packed["entries"]}
    assert kinds["part.step"] == "models"
    assert kinds["gerbers/demo-F_Cu.gtl"] == "fabrication"
    assert not [n for n in kinds if ".okm" in n]
    unpacked = await tools.ok(
        "archive_project", action="unarchive", archive=str(archive), extract_to=str(out)
    )
    assert unpacked["project"]["name"] == "demo"
    original = without_state(demo.folder)
    assert without_state(out) == {name: original[name] for name in kinds}
    error = await tools.fail("archive_project", action="archive", **args)
    assert error["kind"] == "conflict"


async def test_scn_sc_inv_prj_004(tools: Tools, tmp_path: Path) -> None:
    link = zipfile.ZipInfo("link")
    link.external_attr = (stat.S_IFLNK | 0o777) << 16
    cases: list[tuple[Any, bytes, str]] = [
        ("../evil.txt", b"x", "unsafe_entry"),
        ("/evil.txt", b"x", "unsafe_entry"),
        ("C:\\evil.txt", b"x", "unsafe_entry"),
        (link, b"/etc/passwd", "unsafe_entry"),
        ("big.txt", b"\0" * 5_000_000, "zip_bomb_suspected"),
    ]
    for index, (entry, data, reason) in enumerate(cases):
        archive = tmp_path / f"{index}.zip"
        with zipfile.ZipFile(archive, "w", zipfile.ZIP_DEFLATED) as packed:
            packed.writestr("fine.txt", b"fine")
            packed.writestr(entry, data)
        before = tree(tmp_path)
        error = await tools.fail(
            "archive_project",
            action="unarchive",
            archive=str(archive),
            extract_to=str(tmp_path / "out"),
        )
        assert (error["kind"], error["reason"]) == ("invalid_argument", reason)
        assert tree(tmp_path) == before


async def test_archive_reports_a_missing_sheet(tools: Tools, demo: FixtureProject) -> None:
    (demo.folder / "child.kicad_sch").unlink()
    result = await tools.ok("archive_project", action="archive", project=str(demo.project))
    assert [Path(m["path"]).name for m in result["missing_references"]] == ["child.kicad_sch"]


async def test_scn_sc_inv_prj_021(tools: Tools, demo: FixtureProject) -> None:
    for name in ("docs/readme.pdf", ".git/config", ".okm/x"):
        (demo.folder / name).parent.mkdir(exist_ok=True)
        (demo.folder / name).write_bytes(b"x")
    args: dict[str, Any] = {"project": str(demo.project), "check_live": False, "list_files": True}
    result = await tools.ok("open_project", **args)
    kinds = {f["path"]: f["kind"] for f in result["files_tree"]}
    assert kinds["docs/readme.pdf"] == "document"
    assert kinds["demo.kicad_pcb"] == "board"
    assert kinds["child.kicad_sch"] == "schematic"
    assert not [p for p in kinds if p.startswith(".")]
    result = await tools.ok("open_project", **args, max_files=2)
    assert len(result["files_tree"]) == 2
    assert result["files_tree_truncated"]
