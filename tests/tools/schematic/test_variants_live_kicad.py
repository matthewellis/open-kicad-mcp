# SPDX-License-Identifier: Apache-2.0
"""The variant tools on a board open in a sandboxed KiCad, and the board list on the file route.

KiCad 10.0.9's PCB editor has the variant commands; 10.0.6 does not, so there the live target is
``unsupported_capability`` and nothing changes.
"""

from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any

import pytest
from kipy import KiCad

from open_kicad_mcp.kicad.sandbox import KiCadSandbox, SandboxInstall
from open_kicad_mcp.kicad.sexpr import build, parse
from tests.fixtures.generator import write_divider_project
from tests.helpers import Tools

pytestmark = pytest.mark.kicad


def release(install: SandboxInstall) -> tuple[int, ...]:
    return tuple(int(n) for n in install.version.split(".")[:3])


def variant_project(folder: Path) -> Path:
    """The divider with LITE (R2 not fitted) and FULL, in the project, schematic and board."""
    fixture = write_divider_project(folder / "divider", major=10)
    data = json.loads(fixture.project.read_text())
    data.setdefault("schematic", {})["variants"] = [
        {"name": "LITE", "description": "cheap"},
        {"name": "FULL", "description": ""},
    ]
    fixture.project.write_text(json.dumps(data, indent=2) + "\n")
    document = parse(fixture.board.read_bytes())
    rows = build(
        "variants",
        build("variant", build("name", "LITE"), build("description", "cheap")),
        build("variant", build("name", "FULL"), build("description", "")),
    )
    document.root.insert_before(next(document.root.find_all("footprint")), rows)
    for node in document.root.find_all("footprint"):
        if any(p.get(0) == "Reference" and p.get(1) == "R2" for p in node.find_all("property")):
            clause = build("variant", build("name", "LITE"), build("dnp", True))
            anchor = node.find("embedded_fonts")
            assert anchor is not None
            node.insert_before(anchor, clause)
    fixture.board.write_bytes(document.to_bytes())
    return fixture.board


def wait_for_board(sandbox: KiCadSandbox) -> KiCad:
    """KiCad answers before it has loaded the board: wait until it shows the three footprints."""
    kicad = KiCad(socket_path=sandbox.endpoint, kicad_token="", timeout_ms=10000)
    deadline = time.monotonic() + 180
    while True:
        try:
            if len(kicad.get_board().get_footprints()) == 3:
                return kicad
        except Exception:
            if time.monotonic() > deadline:
                raise
        if time.monotonic() > deadline:
            pytest.fail("KiCad did not load the board")
        time.sleep(1)


def files(folder: Path) -> dict[str, bytes]:
    return {p.name: p.read_bytes() for p in folder.glob("divider.*")}


async def test_variants_on_the_live_board(
    kicad_install: SandboxInstall, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    if not kicad_install.version.startswith("10."):
        pytest.skip("design variants need KiCad 10")
    source = variant_project(tmp_path / "src")
    # The file route, with KiCad closed, keeps the board's own list in step.
    tools = Tools(tmp_path)
    args = {"project": str(source.parent), "action": "rename", "variant": "FULL"}
    plan = await tools.ok("edit_variant", **args, new_name="ALL")
    token = plan["plan_revision"]
    await tools.ok(
        "edit_variant", **args, new_name="ALL", dry_run=False, expected_plan_revision=token
    )
    sandbox = KiCadSandbox(kicad_install, source, start_timeout_s=120)
    try:
        sandbox.start()
        for name, value in sandbox.client_env.items():
            monkeypatch.setenv(name, value)
        kicad = wait_for_board(sandbox)
        folder = sandbox.board.parent
        tools = Tools(folder)
        live = {"project": str(folder), "target": "live_board"}
        before = files(folder)
        if release(kicad_install) < (10, 0, 9):
            # KiCad 10.0.6 has no handler for the variant commands.
            error = await tools.fail("create_variant", **live, name="PRO")
            assert (error["kind"], error["capability"]) == (
                "unsupported_capability",
                "ipc_board_variants",
            )
            error = await tools.fail("edit_variant", **live, action="delete", variant="LITE")
            assert error["capability"] == "ipc_board_variants"
            assert files(folder) == before
            return
        board = kicad.get_board()
        assert [(v.name, v.description) for v in board.get_variants()] == [
            ("LITE", "cheap"),
            ("ALL", ""),
        ]
        # The project file stays KiCad's while it has the project open.
        error = await tools.fail("create_variant", project=str(folder), name="PRO")
        assert error["reason"] == "file_open_in_kicad"
        assert "live_board" in error["hint"]

        body = await tools.ok("create_variant", **live, name="PRO", description="all parts")
        assert body["variant"] == {"name": "PRO", "description": "all parts"}
        assert "variant_changed_on_board_only" in [w["code"] for w in body["warnings"]]

        async def apply(**more: Any) -> dict[str, Any]:
            plan = await tools.ok("edit_variant", **live, **more)
            assert plan["dry_run"]
            token = plan["plan_revision"]
            return await tools.ok(
                "edit_variant", **live, **more, dry_run=False, expected_plan_revision=token
            )

        plan = await tools.ok("edit_variant", **live, action="rename", variant="LITE", new_name="B")
        assert plan["plan"] == [{"file": str(sandbox.board), "clauses_changed": 1}]
        await apply(action="rename", variant="LITE", new_name="BASIC")
        await apply(action="copy", variant="BASIC", new_name="SPARE")
        body = await tools.ok(
            "edit_variant", **live, action="describe", variant="SPARE", description="spare"
        )
        assert body["changed"]
        body = await tools.ok("edit_variant", **live, action="set_current", variant="spare")
        assert body["current_variant"] == "SPARE"
        body = await apply(action="delete", variant="SPARE")
        assert body["current_variant"] == "< Default >"
        assert [(v["name"], v["description"]) for v in body["variants"]] == [
            ("BASIC", "cheap"),
            ("ALL", ""),
            ("PRO", "all parts"),
        ]
        r2 = next(f for f in board.get_footprints() if f.reference_field.text.value == "R2")
        assert [(v.name, v.do_not_populate) for v in r2.variants] == [("BASIC", True)]
        error = await tools.fail(
            "edit_variant", **live, action="copy", variant="BASIC", new_name="pro"
        )
        assert error["reason"] == "name_in_use"
        assert files(folder) == before
        # A save in KiCad writes the board's list, and leaves the project's list alone.
        board.save()
        saved = parse((folder / "divider.kicad_pcb").read_bytes()).root
        listed = saved.find("variants")
        assert listed is not None
        assert [v.value_of("name") for v in listed.find_all("variant")] == ["BASIC", "ALL", "PRO"]
        project = json.loads((folder / "divider.kicad_pro").read_text())
        assert [v["name"] for v in project["schematic"]["variants"]] == ["LITE", "ALL"]
    finally:
        sandbox.stop()
