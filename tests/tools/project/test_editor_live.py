# SPDX-License-Identifier: Apache-2.0
"""The editor toolset against a private KiCad that has the demo board open."""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from open_kicad_mcp.kicad.editor import read_saved
from open_kicad_mcp.kicad.sandbox import KiCadSandbox, SandboxInstall, SandboxUnavailable
from tests.helpers import Tools

from .demo import write_demo
from .test_project_live import until_ready

pytestmark = [pytest.mark.kicad, pytest.mark.usefixtures("guard_user_kicad")]


@pytest.fixture
def live(
    kicad_install: SandboxInstall, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Iterator[KiCadSandbox]:
    sandbox = KiCadSandbox(kicad_install, write_demo(tmp_path / "demo", major=9).board)
    try:
        sandbox.start()
        for name, value in sandbox.client_env.items():
            monkeypatch.setenv(name, value)
        yield sandbox
    except SandboxUnavailable as exc:
        pytest.skip(str(exc))
    finally:
        sandbox.stop()


async def test_editor_tools_live(live: KiCadSandbox, tmp_path: Path) -> None:
    board, folder = live.board, live.project_dir
    tools = Tools(tmp_path, allowed_roots=(tmp_path, folder))
    major = int(live.install.version.split(".")[0])
    await until_ready(tools, board)

    state = await tools.ok("get_editor_state")
    assert state["kicad_version"]["major"] == major
    pcb, schematic = state["editors"]
    assert pcb["addressable"]
    assert not schematic["addressable"]
    [document] = pcb["documents"]
    assert Path(document["document_path"]).resolve() == board.resolve()
    assert state["capabilities"]["read_selection"]["available"] is True
    assert state["capabilities"]["cross_probe"]["available"] is False
    assert state["active_editor"] is None
    assert not state["capabilities"]["reveal_object"]["available"]

    args: dict[str, Any] = {
        "editor": "pcb",
        "project_name": document["project_name"],
        "project_path": document["project_path"],
        "document_path": str(board),
    }
    saved = read_saved(board, "pcb", "demo", None).objects
    refs = {o.reference: k for k, o in saved.items() if o.kind == "footprint"}
    pad = next(k for k, o in saved.items() if o.kind == "pad")
    body = await tools.ok("get_editor_selection", **args)
    assert body["items"] == []
    steps = (("add", [refs["R1"]]), ("replace", [refs["R2"]]), ("clear", []))
    for operation, kiids in steps:
        body = await tools.ok(
            "set_editor_selection", **args, operation=operation, object_kiids=kiids
        )
        assert body["mutation"]["verified"]
        assert body["mutation"]["after"] == kiids
        read = await tools.ok("get_editor_selection", **args)
        assert [(i["kiid"], i["reference"]) for i in read["items"]] == [
            (k, saved[k].reference) for k in kiids
        ]
    if major < 10:
        error = await tools.fail(
            "set_editor_selection", **args, operation="add", object_kiids=[pad]
        )
        assert (error["kind"], error["required_version"]) == ("unsupported_capability", "10")
    else:
        await tools.ok("set_editor_selection", **args, operation="add", object_kiids=[pad])
        await tools.ok("set_editor_selection", **args, operation="clear", object_kiids=[])
    # KiCad still answers at once afterwards.
    assert (await tools.ok("get_editor_selection", **args))["items"] == []

    body = await tools.ok("resolve_navigation_target", **args, reference="R1")
    assert (body["target"]["kiid"], body["matched_by"]) == (refs["R1"], "reference")
    error = await tools.fail("resolve_navigation_target", **args, reference="R99")
    assert error["kind"] == "not_found"

    sheet = [
        str(
            read_saved(board.with_suffix(".kicad_sch"), "schematic", "demo", None).root.value_of(
                "uuid"
            )
        )
    ]
    error = await tools.fail(
        "get_editor_selection",
        **{**args, "editor": "schematic", "document_path": None, "sheet_instance_path": sheet},
    )
    assert (error["kind"], error["required_version"]) == ("unsupported_capability", "11")
    error = await tools.fail(
        "resolve_cross_probe_target",
        source_editor="pcb",
        project_name=args["project_name"],
        project_path=args["project_path"],
        schematic_document_path=str(board.with_suffix(".kicad_sch")),
        pcb_document_path=str(board),
        schematic_sheet_instance_path=sheet,
        source_object_kiid=refs["R1"],
    )
    assert (error["kind"], error["capability"]) == ("unsupported_capability", "cross_probe")
