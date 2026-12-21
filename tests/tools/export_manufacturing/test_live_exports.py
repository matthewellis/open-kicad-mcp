# SPDX-License-Identifier: Apache-2.0
"""Exports of a board that a private KiCad has open, with a change that KiCad has not saved."""

from __future__ import annotations

import json
import re
import tempfile
import zipfile
from pathlib import Path
from typing import Any

import pytest

from open_kicad_mcp.handles import file_revision
from open_kicad_mcp.kicad.board import edit_board
from open_kicad_mcp.kicad.discovery import private_env
from open_kicad_mcp.kicad.ipc import KiCadIpc, SeenLiveLatch, resolve_endpoint
from open_kicad_mcp.kicad.sandbox import KiCadSandbox, SandboxInstall, SandboxUnavailable
from open_kicad_mcp.kicad.sexpr import build
from tests.helpers import Tools
from tests.kicad.board_fakes import context
from tests.tools.verification.fixtures import uid, write_pair_project

#: What every temporary folder of a copy is called.
COPY_MARK = b"okm-live-"


def live_folders() -> set[Path]:
    return set(Path(tempfile.gettempdir()).glob("okm-live-*"))


def holes(folder: Path) -> int:
    """The holes in the plated Excellon file of a folder."""
    (drill,) = folder.glob("*-PTH.drl")
    return sum(1 for line in drill.read_text().splitlines() if re.match(r"X-?\d", line))


def tree(folder: Path) -> dict[str, bytes]:
    found = {str(p): p.read_bytes() for p in folder.rglob("*") if p.is_file()}
    for name in [n for n in found if n.endswith(".zip")]:
        with zipfile.ZipFile(name) as archive:
            found.update({f"{name}/{n}": archive.read(n) for n in archive.namelist()})
    return found


def no_copy_named(result: dict[str, Any], folder: Path) -> None:
    assert COPY_MARK.decode() not in json.dumps(result), result
    for name, data in tree(folder).items():
        assert COPY_MARK not in data, name


@pytest.mark.kicad
async def test_exports_include_unsaved_changes(
    kicad_install: SandboxInstall, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An unsaved via reaches Gerbers, drill files, GenCAD, a board report and a jobset run, all
    made from a copy of the board in KiCad; the user's files stay as they were, the outputs never
    name the copy, and no copy is left behind."""
    major = int(kicad_install.version.split(".")[0])
    project = write_pair_project(tmp_path / "p", major=major, gap=0.35)
    for name, value in private_env(tmp_path / "env").items():
        monkeypatch.setenv(name, value)
    setup = Tools(tmp_path, kicad_cli=str(kicad_install.cli))
    jobset = {"path": "fab.kicad_jobset", "project": str(project.project)}
    await setup.ok("manage_jobset", **jobset, action="create")
    await setup.ok("manage_jobset", **jobset, action="add_job", job={"type": "drill"})
    await setup.ok(
        "manage_jobset",
        **jobset,
        action="add_destination",
        destination={"type": "folder", "output_path": "fab"},
    )
    sandbox = KiCadSandbox(kicad_install, project.board)
    board = str(sandbox.board)
    out = tmp_path / "out"
    try:
        try:
            sandbox.start()
        except SandboxUnavailable as exc:
            pytest.skip(str(exc))
        for name, value in sandbox.client_env.items():
            monkeypatch.setenv(name, value)
        ipc = KiCadIpc(resolve_endpoint(), latch=SeenLiveLatch())
        assert (await ipc.ping(30)).responsive
        await ipc.close()
        tools = Tools(
            tmp_path,
            allowed_roots=(tmp_path, sandbox.project_dir),
            kicad_cli=str(kicad_install.cli),
        )

        async def exports(name: str) -> list[dict[str, Any]]:
            folder = out / name
            return [
                await tools.ok(
                    "export_gerbers", board=board, output=str(folder / "g"), include_drill=True
                ),
                await tools.ok("export_gencad", board=board, output=str(folder / "b.cad")),
                await tools.ok(
                    "export_board_report",
                    board=board,
                    format="hyperlynx",
                    output=str(folder / "b.hyp"),
                ),
            ]

        before = await exports("before")
        assert [r["checked_source"] for r in before] == ["live_copy"] * 3

        def add(edit: Any) -> None:
            node = build(
                "via",
                build("at", 112, 110),
                build("size", 0.6),
                build("drill", 0.3),
                build("layers", "F.Cu", "B.Cu"),
                edit.board.net_node("/GND"),
                build("uuid", uid("unsaved")),
            )
            edit.add(node)

        await edit_board(context(sandbox.project_dir), board, add, operation="add_via")
        saved = {p.name: p.read_bytes() for p in sandbox.project_dir.iterdir() if p.is_file()}
        folders = live_folders()

        after = await exports("after")
        for result in after:
            assert result["checked_source"] == "live_copy"
            assert result["source"]["path"] == board
            codes = {w["code"] for w in result["warnings"]}
            assert {"open_in_kicad", "unsaved_editor_changes_not_checked"}.isdisjoint(codes)
        assert holes(out / "after" / "g") == holes(out / "before" / "g") + 1
        gencad = [(out / n / "b.cad").read_text() for n in ("before", "after")]
        assert gencad[1].count("VIA") > gencad[0].count("VIA")
        # GenCAD names the board it was made from: the user's, not the copy.
        assert f'"{board}"' in gencad[1]
        reports = [(out / n / "b.hyp").read_text() for n in ("before", "after")]
        assert reports[1].count("VIA") > reports[0].count("VIA")

        ran = await tools.ok("run_jobset", project=str(sandbox.board.with_suffix(".kicad_pro")),
                             jobset="fab.kicad_jobset")  # fmt: skip
        assert ran["checked_source"] == "live_copy"
        assert ran["outcome"]["status"] == "complete"
        assert holes(sandbox.project_dir / "fab") == holes(out / "after" / "g")
        assert "open_in_kicad" not in {w["code"] for w in ran["warnings"]}

        package = await tools.ok(
            "export_manufacturing_package",
            board=board,
            output_dir=str(out / "package"),
            fab_house="generic",
            include_assembly=False,
        )
        assert package["board_source"] == "live_copy"
        assert holes(out / "package" / "gerbers") == holes(out / "after" / "g")
        saved_package = await tools.ok(
            "export_manufacturing_package",
            board=board,
            output_dir=str(out / "saved"),
            fab_house="generic",
            include_assembly=False,
            expected_revision=file_revision(saved[sandbox.board.name]),
        )
        assert saved_package["board_source"] == "saved_file"
        assert holes(out / "saved" / "gerbers") == holes(out / "before" / "g")
        assert "open_in_kicad" in {w["code"] for w in saved_package["warnings"]}

        for result in (*after, ran, package):
            no_copy_named(result, out)
        no_copy_named(ran, sandbox.project_dir / "fab")

        # The board file is untouched. KiCad may rewrite .kicad_prl (and an unformatted
        # .kicad_pro), which the owner accepted.
        now = {p.name: p.read_bytes() for p in sandbox.project_dir.iterdir() if p.is_file()}
        assert now[sandbox.board.name] == saved[sandbox.board.name]
        assert uid("unsaved").encode() not in now[sandbox.board.name]
        changed = {n for n in saved if now.get(n) != saved[n]}
        assert changed <= {f"{sandbox.board.stem}.kicad_prl", sandbox.board.stem + ".kicad_pro"}
        assert live_folders() <= folders
    finally:
        sandbox.stop()
