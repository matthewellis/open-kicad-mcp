# SPDX-License-Identifier: Apache-2.0
"""apply_specctra_ses and autoroute: the DRC gate, the import and the one-shot flow.

The DRC gate needs kicad-cli, so most tests here run KiCad 9 and 10. Freerouting is the
``FakeRouter`` stand-in.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from open_kicad_mcp.kicad import freerouting as fr
from open_kicad_mcp.kicad.board import BoardDoc
from open_kicad_mcp.kicad.discovery import private_env
from open_kicad_mcp.kicad.ipc import KiCadIpc, SeenLiveLatch, resolve_endpoint
from open_kicad_mcp.kicad.sandbox import KiCadSandbox, SandboxInstall, SandboxUnavailable
from tests.helpers import Tools

from .autoroute_fixtures import (
    DIVIDER_ROUTES,
    FakeRouter,
    engine,
    exported,
    routable,
    session,
    wire,
)

APPLY, PLAN = "apply_specctra_ses", "plan_specctra_ses_import"
#: /VIN reaches down to 0.08 mm from R2's /GND pad.
TOO_CLOSE = {
    **DIVIDER_ROUTES,
    "/VIN": [*DIVIDER_ROUTES["/VIN"], wire("F.Cu", [(119, 100), (119, 104.2)])],
}


class KTools(Tools):
    major: int


@pytest.fixture
def fake(monkeypatch: pytest.MonkeyPatch) -> FakeRouter:
    router = FakeRouter(ses=session())
    monkeypatch.setattr(fr, "LAUNCH", [router])
    monkeypatch.setattr(fr, "search_roots", lambda *a, **k: [])  # pyright: ignore[reportUnknownLambdaType]
    return router


@pytest.fixture
def ktools(
    kicad_install: SandboxInstall, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> KTools:
    for name, value in private_env(tmp_path / "env").items():
        monkeypatch.setenv(name, value)
    tools = KTools(tmp_path, kicad_cli=str(kicad_install.cli), **engine(tmp_path / "engine"))
    tools.major = int(kicad_install.version.split(".")[0])
    return tools


def routing(board: Path) -> tuple[int, int]:
    doc = BoardDoc.parse(board.read_bytes(), lambda _: "")
    return sum(1 for _ in doc.root.find_all("segment")), sum(1 for _ in doc.root.find_all("via"))


# apply_specctra_ses -----------------------------------------------------------------------------


async def test_scn_sc_rte_047(tools: Tools, tmp_path: Path) -> None:
    files = await exported(tools, tmp_path)
    before = files.project.board.read_bytes()
    plan = await tools.ok(PLAN, **files.args())
    taken = tmp_path / "candidate.kicad_pcb"
    taken.write_text("x")
    error = await tools.fail(
        APPLY,
        **files.args(expected_plan_revision=plan["plan_revision"], candidate_output=str(taken)),
    )
    assert error["kind"] == "conflict"
    (tmp_path / "c2.drc.json").write_text("{}")
    error = await tools.fail(
        APPLY,
        **files.args(
            expected_plan_revision=plan["plan_revision"],
            candidate_output=str(tmp_path / "c2.kicad_pcb"),
        ),
    )
    assert error["kind"] == "conflict"
    error = await tools.fail(APPLY, **files.args(expected_plan_revision="p1:" + "0" * 32))
    assert error["kind"] == "stale_target"
    assert error["reason"] == "plan_revision_changed"
    assert files.project.board.read_bytes() == before


@pytest.mark.kicad
async def test_scn_sc_rte_041_on_a_file(ktools: KTools, tmp_path: Path, fake: FakeRouter) -> None:
    files = await exported(ktools, tmp_path, ktools.major)
    files.ses.unlink()
    await ktools.ok("route_specctra_dsn", dsn=str(files.dsn), ses_output=str(files.ses))
    plan = await ktools.ok(PLAN, **files.args())
    assert plan["mutated"] is False
    assert plan["track_count"] > 0
    result = await ktools.ok(APPLY, **files.args(expected_plan_revision=plan["plan_revision"]))
    assert result["readback"] == "exact_count_match"
    assert result["created_count"] == 7
    assert len(set(result["created_uuids"])) == 7
    assert result["drc"]["clean"] is True
    assert result["drc"]["imported_item_errors"] == []
    assert result["source"] == "file"
    assert result["next_step"] == "run_drc"
    assert routing(files.project.board) == (6, 1)
    drc = await ktools.ok("run_drc", board=str(files.project.board))
    assert drc["unconnected_items"] == 0, drc["violations"]
    assert drc["status"] == "clean", drc["violations"]
    again = await ktools.fail(APPLY, **files.args(expected_plan_revision=plan["plan_revision"]))
    assert again["kind"] == "stale_target"


@pytest.mark.kicad
async def test_scn_sc_rte_048_on_a_file(ktools: KTools, tmp_path: Path) -> None:
    files = await exported(ktools, tmp_path, ktools.major, ses=session(TOO_CLOSE))
    before = files.project.board.read_bytes()
    plan = await ktools.ok(PLAN, **files.args())
    candidate = tmp_path / "candidate.kicad_pcb"
    error = await ktools.fail(
        APPLY,
        **files.args(expected_plan_revision=plan["plan_revision"], candidate_output=str(candidate)),
    )
    assert error["kind"] == "plan_blocked"
    assert error["reason"] == "drc_gate_failed"
    assert any(v["rule"] == "clearance" and v["uuids"] for v in error["violations"])
    assert files.project.board.read_bytes() == before
    assert candidate.is_file()
    assert candidate.with_suffix(".kicad_pro").is_file()
    report = json.loads((tmp_path / "candidate.drc.json").read_text())
    assert any(v["rule"] == "clearance" for v in report["violations"])

    # The gate can be switched off; the import then goes in with its fault.
    result = await ktools.ok(
        APPLY, **files.args(expected_plan_revision=plan["plan_revision"], drc_gate="none")
    )
    assert result["drc"]["clean"] is False
    assert result["drc"]["imported_item_errors"]
    assert routing(files.project.board) == (7, 1)


@pytest.mark.kicad
async def test_scn_sc_rte_041_and_048_live(
    kicad_install: SandboxInstall,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    fake: FakeRouter,
) -> None:
    major = int(kicad_install.version.split(".")[0])
    project = routable(tmp_path / "p", major)
    for name, value in private_env(tmp_path / "env").items():
        monkeypatch.setenv(name, value)
    sandbox = KiCadSandbox(kicad_install, project.board)  # of a copy of the project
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
            **engine(tmp_path / "engine"),
        )
        board = str(sandbox.board)
        on_disk = sandbox.board.read_bytes()
        out = tmp_path / "live"
        out.mkdir()
        exported_live = await tools.ok(
            "export_specctra_dsn", board=board, output=str(out / "out.dsn")
        )
        assert exported_live["source"] in ("live_editor", "live")
        args: dict[str, Any] = {
            "board": board,
            "ses": str(out / "bad.ses"),
            "manifest": str(out / "out.dsn.okm.json"),
        }

        # SC-RTE-048: the gate fails, so the open board is not touched.
        (out / "bad.ses").write_text(session(TOO_CLOSE))
        plan = await tools.ok(PLAN, **args)
        error = await tools.fail(APPLY, **args, expected_plan_revision=plan["plan_revision"])
        assert error["reason"] == "drc_gate_failed"
        again = await tools.ok(PLAN, **args)
        assert again["plan_revision"] == plan["plan_revision"]  # the board did not change

        # SC-RTE-041: route, plan and apply; KiCad has the tracks, the file does not.
        args["ses"] = str(out / "out.ses")
        await tools.ok("route_specctra_dsn", dsn=str(out / "out.dsn"), ses_output=args["ses"])
        plan = await tools.ok(PLAN, **args)
        result = await tools.ok(APPLY, **args, expected_plan_revision=plan["plan_revision"])
        assert result["readback"] == "exact_count_match"
        assert result["created_count"] == 7
        assert result["saved"] is False
        assert result["undo"] is not None
        assert sandbox.board.read_bytes() == on_disk
        drc = await tools.ok("run_drc", board=board, sync_live_board=True)
        assert drc["unconnected_items"] == 0, drc["violations"]
    finally:
        sandbox.stop()


# autoroute ---------------------------------------------------------------------------------------


@pytest.mark.kicad
async def test_scn_sc_rte_049(ktools: KTools, tmp_path: Path, fake: FakeRouter) -> None:
    project = routable(tmp_path / "p", ktools.major)
    result = await ktools.ok("autoroute", board=str(project.board))
    assert result["applied"] is True
    assert result["best_attempt"] == 1
    assert result["apply_result"]["readback"] == "exact_count_match"
    assert routing(project.board) == (6, 1)
    staged = Path(fake.routing_commands()[0][fake.routing_commands()[0].index("-de") + 1])
    assert not staged.parent.exists()
    drc = await ktools.ok("run_drc", board=str(project.board))
    assert drc["unconnected_items"] == 0


async def test_scn_sc_rte_049_best_of_three(
    tools: Tools, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    router = FakeRouter(
        sessions=[
            session({"/VIN": DIVIDER_ROUTES["/VIN"]}),
            session(),
            session({"/VIN": DIVIDER_ROUTES["/VIN"], "/GND": DIVIDER_ROUTES["/GND"]}),
        ]
    )
    monkeypatch.setattr(fr, "LAUNCH", [router])
    monkeypatch.setattr(fr, "search_roots", lambda *a, **k: [])  # pyright: ignore[reportUnknownLambdaType]
    tools = Tools(tmp_path, **engine(tmp_path / "engine"))
    project = routable(tmp_path / "p")
    before = project.board.read_bytes()
    keep = tmp_path / "keep"
    keep.mkdir()
    result = await tools.ok(
        "autoroute", board=str(project.board), attempts=3, apply=False, keep_artifacts=str(keep)
    )
    scores = [a["score"] for a in result["attempts"]]
    assert len(scores) == 3
    assert result["best_attempt"] == 2
    assert result["best_score"] == max(scores) == scores[1]
    assert [a["max_passes"] for a in result["attempts"]] == [50, 60, 65]
    assert all("-mt" in c and c[c.index("-mt") + 1] == "1" for c in router.routing_commands())
    assert result["applied"] is False
    assert result["apply_result"] is None
    assert project.board.read_bytes() == before
    assert sorted(p.name for p in keep.iterdir()) == [
        "attempt_1.ses",
        "attempt_2.ses",
        "attempt_3.ses",
        "divider.best.ses",
        "divider.dsn",
        "divider.dsn.okm.json",
    ]
    plan = await tools.ok(
        PLAN,
        board=str(project.board),
        ses=result["artifacts"]["ses"],
        manifest=result["artifacts"]["manifest"],
    )
    assert plan["plan_revision"] == result["plan_revision"]


async def test_scn_sc_rte_050(
    tools: Tools, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    router = FakeRouter(ses=session({"/VIN": DIVIDER_ROUTES["/VIN"]}))
    monkeypatch.setattr(fr, "LAUNCH", [router])
    monkeypatch.setattr(fr, "search_roots", lambda *a, **k: [])  # pyright: ignore[reportUnknownLambdaType]
    tools = Tools(tmp_path, **engine(tmp_path / "engine"))
    project = routable(tmp_path / "p")
    board = str(project.board)

    result = await tools.ok("autoroute", board=board, apply=False, exclude_nets=["/GND", "/OUT"])
    assert result["nets_left_out"] == ["/GND", "/OUT"]
    assert result["plan"]["nets_routed"] == ["/VIN"]

    for extra in (
        {"signal_layers": ["In9.Cu"]},
        {"router_settings": {"max_passes": 5}},
        {"router_settings": {"Bad Key": 1}},
        {"router_settings": {"x": []}},
        {"attempts": 2, "router_settings": {"max_threads": 4}},
    ):
        error = await tools.fail("autoroute", board=board, apply=False, **extra)
        assert error["kind"] == "invalid_argument", (extra, error)
    assert len(router.routing_commands()) == 1  # none of them reached Freerouting

    for timeout, budget in ((300, "00:04:00"), (1800, "00:28:00"), (100, None)):
        await tools.ok("autoroute", board=board, apply=False, attempt_timeout_seconds=timeout)
        command = router.routing_commands()[-1]
        found = [c.split("=", 1)[1] for c in command if c.startswith("--router.job_timeout=")]
        assert found == ([budget] if budget else [])

    await tools.ok("autoroute", board=board, apply=False, signal_layers=["F.Cu"])
    rules = router.routing_commands()[-1]
    assert "-dr" in rules


async def test_a_timed_out_attempt_is_recorded_and_skipped(
    tools: Tools, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[int] = []
    good = FakeRouter(ses=session())

    def router(command: Any, env: Any, cwd: Path, timeout_s: float) -> fr.Ran:
        if "-de" in command:
            calls.append(1)
            if len(calls) == 1:
                return fr.Ran(None, b"", b"", timed_out=True, elapsed=timeout_s)
        return good(command, env, cwd, timeout_s)

    monkeypatch.setattr(fr, "LAUNCH", [router])
    monkeypatch.setattr(fr, "search_roots", lambda *a, **k: [])  # pyright: ignore[reportUnknownLambdaType]
    tools = Tools(tmp_path, **engine(tmp_path / "engine"))
    project = routable(tmp_path / "p")
    result = await tools.ok("autoroute", board=str(project.board), attempts=2, apply=False)
    first, second = result["attempts"]
    assert first["ok"] is False
    assert "did not finish" in first["error"]
    assert second["ok"] is True
    assert result["best_attempt"] == 2

    calls.clear()
    good.timed_out = True
    error = await tools.fail("autoroute", board=str(project.board), attempts=2, apply=False)
    assert error["kind"] == "external_tool_failed"
    assert error["reason"] == "all_attempts_failed"


async def test_a_blocked_best_attempt_falls_back(
    tools: Tools, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    narrow = {
        **DIVIDER_ROUTES,
        "/VIN": [wire("F.Cu", [(110, 100), (119, 100)], width=0.1)],
    }
    router = FakeRouter(sessions=[session({"/VIN": DIVIDER_ROUTES["/VIN"]}), session(narrow)])
    monkeypatch.setattr(fr, "LAUNCH", [router])
    monkeypatch.setattr(fr, "search_roots", lambda *a, **k: [])  # pyright: ignore[reportUnknownLambdaType]
    tools = Tools(tmp_path, **engine(tmp_path / "engine"))
    project = routable(tmp_path / "p")
    result = await tools.ok("autoroute", board=str(project.board), attempts=2, apply=False)
    assert result["best_attempt"] == 1
    assert result["attempts"][1]["rejected"]


async def test_autoroute_needs_freerouting(
    tools: Tools, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(fr, "search_roots", lambda *a, **k: [])  # pyright: ignore[reportUnknownLambdaType]
    project = routable(tmp_path / "p")
    error = await tools.fail("autoroute", board=str(project.board))
    assert error["kind"] == "not_found"
    assert error["what"] == "freerouting"
