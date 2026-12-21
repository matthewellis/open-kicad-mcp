# SPDX-License-Identifier: Apache-2.0
"""A project that a private KiCad has open: saving for DRC, and writers that keep out."""

from __future__ import annotations

import tempfile
from collections import Counter
from pathlib import Path
from typing import Any

import pytest

from open_kicad_mcp.kicad.board import edit_board
from open_kicad_mcp.kicad.discovery import private_env
from open_kicad_mcp.kicad.ipc import KiCadIpc, SeenLiveLatch, resolve_endpoint
from open_kicad_mcp.kicad.sandbox import KiCadSandbox, SandboxInstall, SandboxUnavailable
from open_kicad_mcp.kicad.sexpr import build
from tests.fixtures.generator import write_divider_project
from tests.helpers import Tools
from tests.kicad.board_fakes import context

from .fixtures import edit_board_file, uid, via, write_pair_project, zone


def mentions(result: dict[str, Any], uuid: str) -> bool:
    return any(uuid in (i.get("uuid") for i in v["items"]) for v in result["violations"])


@pytest.mark.kicad
async def test_scn_sc_ver_010_and_sc_inv_ver_012(
    kicad_install: SandboxInstall, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    major = int(kicad_install.version.split(".")[0])
    project = write_pair_project(tmp_path / "p", major=major, gap=0.35)
    # Its edge is 0.1 mm from the track on net A.
    edit_board_file(project.board, lambda d: void(via(d, "/GND", (115, 107.5), "close")))
    other = write_divider_project(tmp_path / "other", major=major)
    for name, value in private_env(tmp_path / "env").items():
        monkeypatch.setenv(name, value)
    sandbox = KiCadSandbox(kicad_install, project.board)  # of a copy of the project
    board, pro = str(sandbox.board), sandbox.board.with_suffix(".kicad_pro")
    files = (pro, sandbox.board.with_suffix(".kicad_dru"))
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
        roots = (tmp_path, sandbox.project_dir)
        tools = Tools(tmp_path, allowed_roots=roots, kicad_cli=str(kicad_install.cli))

        # Once KiCad has saved, the file's result is the board's.
        await tools.ok("run_drc", board=board, sync_live_board=True)
        result = await tools.ok("run_drc", board=board)
        assert mentions(result, uid("close"))
        assert not result["live_board_synced"]
        stale = "unsaved_editor_changes_not_checked"
        assert stale not in {w["code"] for w in result["warnings"]}, result["warnings"]

        def delete(edit: Any) -> None:
            edit.delete([edit.board.item(uid("close"))])

        clash = next(v for v in result["violations"] if v["rule"] == "clearance")
        await edit_board(context(sandbox.project_dir), board, delete, operation="delete_via")
        # The check reads a copy of the board in KiCad, so the unsaved delete counts.
        result = await tools.ok("run_drc", board=board)
        assert result["checked_source"] == "live_copy"
        assert not mentions(result, uid("close"))
        assert stale not in {w["code"] for w in result["warnings"]}
        assert uid("close").encode() in sandbox.board.read_bytes()

        found = {"rule": "clearance", "items": [{"uuid": i["uuid"]} for i in clash["items"]]}

        # Every writer stays out while KiCad could overwrite its work.
        before = [f.read_bytes() for f in files]
        rule = {"name": "r", "constraints": [{"type": "clearance", "min": 0.2}]}
        calls: list[tuple[str, dict[str, Any]]] = [
            ("set_check_settings", {"kind": "drc", "severities": {"clearance": "warning"}}),
            (
                "manage_exclusions",
                {"kind": "drc", "action": "add", "violations": [found]},
            ),
            ("set_custom_rules", {"action": "upsert", "rules": [rule], "dry_run": False}),
        ]
        for name, arguments in calls:
            target = {"board": board} if name == "set_custom_rules" else {"project": str(pro)}
            if name == "set_custom_rules":
                plan = await tools.ok(name, **target, **arguments | {"dry_run": True})
                arguments["expected_plan_revision"] = plan["plan_revision"]
            error = await tools.fail(name, **target, **arguments)
            assert (error["kind"], error["reason"]) == ("not_permitted", "file_open_in_kicad")
        assert [f.read_bytes() for f in files] == before

        result = await tools.ok("run_drc", board=board, sync_live_board=True)
        assert result["live_board_synced"]
        assert result["checked_source"] == "saved_file"
        assert not mentions(result, uid("close"))
        assert uid("close").encode() not in sandbox.board.read_bytes()
        assert stale not in {w["code"] for w in result["warnings"]}

        error = await tools.fail("run_drc", board=str(other.board), sync_live_board=True)
        assert error["kind"] in ("wrong_document", "kicad_unavailable")
    finally:
        sandbox.stop()


@pytest.mark.kicad
async def test_readiness_reads_the_board_named_by_board_source(
    kicad_install: SandboxInstall, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """board_outline and zones_filled look at the editor's board, unsaved edits included, unless
    the saved file is asked for."""
    major = int(kicad_install.version.split(".")[0])
    project = write_divider_project(tmp_path / "p", major=major)
    corners = [(106.0, 96.0), (126.0, 96.0), (126.0, 109.0), (106.0, 109.0)]
    edit_board_file(project.board, lambda d: void(zone(d, "GND", corners, "pour")))
    for name, value in private_env(tmp_path / "env").items():
        monkeypatch.setenv(name, value)
    sandbox = KiCadSandbox(kicad_install, project.board)
    board = str(sandbox.board)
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

        def remove(edit: Any) -> None:
            edges = [n for n in edit.board.root.nodes() if n.value_of("layer") == "Edge.Cuts"]
            edit.delete([*edges, edit.board.item(uid("pour"))])

        # Unsaved in KiCad: no outline and no zone. The saved file still has both.
        await edit_board(context(sandbox.project_dir), board, remove, operation="delete_items")
        saved_before = sandbox.board.read_bytes()
        project_file = str(sandbox.board.with_suffix(".kicad_pro"))
        checks = ["board_outline", "zones_filled"]

        async def readiness(source: str) -> dict[str, dict[str, Any]]:
            result = await tools.ok(
                "check_pcb_readiness", project=project_file, checks=checks, board_source=source
            )
            return {c["id"]: c for c in result["checks"]}

        for source in ("auto", "live"):
            live = await readiness(source)
            outline, zones = live["board_outline"], live["zones_filled"]
            assert outline["status"] == "fail", outline
            assert [b["code"] for b in outline["blockers"]] == ["outline_missing"]
            assert zones["status"] == "pass"
            assert zones["evidence"]["counts"]["zones"] == 0
            assert outline["evidence"]["tool"] == zones["evidence"]["tool"] == "kicad_ipc"
            assert outline["warnings"]
            assert zones["warnings"]

        saved = await readiness("saved")
        outline, zones = saved["board_outline"], saved["zones_filled"]
        assert outline["status"] == "pass", outline
        assert zones["status"] == "fail"
        assert zones["evidence"]["counts"]["unfilled"] == 1
        assert outline["evidence"]["tool"] == zones["evidence"]["tool"] == "board_file"
        assert sandbox.board.read_bytes() == saved_before
    finally:
        sandbox.stop()


def live_folders() -> set[Path]:
    return set(Path(tempfile.gettempdir()).glob("okm-live-*"))


@pytest.mark.kicad
async def test_checks_read_a_copy_with_unsaved_changes(
    kicad_install: SandboxInstall, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An unsaved via that breaks a clearance is found by DRC, readiness and the fab check, from a
    copy of the board in KiCad; the user's files stay as they were and no copy is left behind."""
    major = int(kicad_install.version.split(".")[0])
    project = write_pair_project(tmp_path / "p", major=major, gap=0.35)
    for name, value in private_env(tmp_path / "env").items():
        monkeypatch.setenv(name, value)
    sandbox = KiCadSandbox(kicad_install, project.board)
    board = str(sandbox.board)
    pro = sandbox.board.with_suffix(".kicad_pro")
    stale = "unsaved_editor_changes_not_checked"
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
        first = await tools.ok("run_drc", board=board, limit=1000)
        assert first["checked_source"] == "live_copy"
        assert stale not in {w["code"] for w in first["warnings"]}

        def add(edit: Any) -> None:
            # Its edge is 0.1 mm from the track on net A.
            node = build(
                "via",
                build("at", 115, 107.5),
                build("size", 0.6),
                build("drill", 0.3),
                build("layers", "F.Cu", "B.Cu"),
                edit.board.net_node("/GND"),
                build("uuid", uid("close")),
            )
            edit.add(node)

        await edit_board(context(sandbox.project_dir), board, add, operation="add_via")
        saved = {p.name: p.read_bytes() for p in sandbox.project_dir.iterdir() if p.is_file()}
        folders = live_folders()

        out = tmp_path / "reports" / "drc.json"
        result = await tools.ok("run_drc", board=board, limit=1000, output=str(out))
        assert result["checked_source"] == "live_copy"
        assert result["board"] == board
        assert stale not in {w["code"] for w in result["warnings"]}
        # KiCad pairs items differently from run to run, so the rules are counted.
        before = Counter(v["rule"] for v in first["violations"])
        after = Counter(v["rule"] for v in result["violations"])
        assert after["clearance"] > before["clearance"], (before, after)
        assert all(str(tempfile.gettempdir()) not in str(w) for w in result["warnings"])

        # A report of a copy is compared with a new copy: nothing has changed since.
        again = await tools.ok("get_drc_violations", board=board, from_report=str(out))
        assert again["report_source"] == "report_file"
        assert {"stale_report", stale}.isdisjoint(w["code"] for w in again["warnings"])

        ready = await tools.ok("check_pcb_readiness", project=str(pro), checks=["drc"])
        drc = next(c for c in ready["checks"] if c["id"] == "drc")
        assert drc["evidence"]["checked_source"] == "live_copy"
        assert drc["status"] == "fail"
        saved_ready = await tools.ok(
            "check_pcb_readiness", project=str(pro), checks=["drc"], board_source="saved"
        )
        drc = next(c for c in saved_ready["checks"] if c["id"] == "drc")
        assert drc["evidence"]["checked_source"] == "saved_file"
        assert drc["status"] == "blocked"
        assert stale in {b["code"] for b in drc["blockers"]}

        fab = await tools.ok("validate_for_manufacturing", board=board)
        assert fab["checked_source"] == "live_copy"
        assert "open_in_kicad" not in {w["code"] for w in fab["warnings"]}

        audit = await tools.ok("audit_via_nets", board=board, reference=str(project.board))
        assert audit["checked_source"] == "live_copy"
        assert audit["added_count"] == 1

        # The board file is untouched. KiCad may rewrite .kicad_prl (and an unformatted
        # .kicad_pro), which the owner accepted.
        now = {p.name: p.read_bytes() for p in sandbox.project_dir.iterdir() if p.is_file()}
        assert now[sandbox.board.name] == saved[sandbox.board.name]
        changed = {n for n in saved if now.get(n) != saved[n]}
        assert changed <= {f"{sandbox.board.stem}.kicad_prl", pro.name}, changed
        assert live_folders() <= folders
    finally:
        sandbox.stop()


def void(_: object) -> None:
    return None
