# SPDX-License-Identifier: Apache-2.0
"""Against a private KiCad schematic editor: reads warn, writes name the schematic editor."""

from __future__ import annotations

import asyncio
import dataclasses
import time
from collections.abc import Iterator
from pathlib import Path

import pytest

from open_kicad_mcp.kicad.sandbox import KiCadSandbox, SandboxInstall, SandboxUnavailable
from open_kicad_mcp.kicad.schematic.edit import UNSAVED_NOT_INCLUDED
from tests.fixtures.generator import write_divider_project
from tests.helpers import Tools
from tests.tools.project.conftest import guard_user_kicad

__all__ = ["guard_user_kicad"]

pytestmark = [pytest.mark.kicad, pytest.mark.usefixtures("guard_user_kicad")]


@pytest.fixture
def eeschema(
    kicad_install: SandboxInstall, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Iterator[KiCadSandbox]:
    """A private schematic editor with the divider schematic open, as the only KiCad."""
    editor = kicad_install.editor
    # macOS: KiCad.app/Contents/Applications/pcbnew.app/...; Linux: beside pcbnew in bin/.
    places = [editor.with_name("eeschema")]
    if len(editor.parents) > 3:
        places.insert(0, editor.parents[3] / "eeschema.app/Contents/MacOS/eeschema")
    app = next((place for place in places if place.is_file()), None)
    if app is None:
        pytest.skip("this platform's install has no separate schematic editor here")
    install = dataclasses.replace(kicad_install, editor=app)
    schematic = write_divider_project(tmp_path / "divider", major=kicad_install.major).schematic
    sandbox = KiCadSandbox(install, schematic, start_timeout_s=90)
    try:
        sandbox.start()
        for name, value in sandbox.client_env.items():
            monkeypatch.setenv(name, value)
        yield sandbox
    except SandboxUnavailable as exc:
        pytest.skip(str(exc))
    finally:
        sandbox.stop()


async def test_open_schematic_warns_and_refuses(eeschema: KiCadSandbox, tmp_path: Path) -> None:
    folder = eeschema.project_dir
    schematic = eeschema.board  # the document the sandbox opened
    tools = Tools(tmp_path, allowed_roots=(tmp_path, folder))
    started = time.monotonic()
    while True:
        body = await tools.ok("list_schematic_components", schematic=str(schematic))
        codes = [w["code"] for w in body["warnings"]]
        if UNSAVED_NOT_INCLUDED in codes and "lock file" not in body["warnings"][0]["message"]:
            break  # the editor answered, not just its lock file
        assert time.monotonic() - started < 90, body["warnings"]
        await asyncio.sleep(2)
    assert codes == [UNSAVED_NOT_INCLUDED]
    assert "schematic editor" in body["warnings"][0]["message"]

    before = schematic.read_bytes()
    call = {"schematic": str(schematic), "text": "hello", "x": 10.16, "y": 10.16}
    error = await tools.fail("add_schematic_text", **call)
    assert (error["kind"], error["reason"]) == ("not_permitted", "file_open_in_kicad")
    assert "schematic editor" in error["message"]
    assert "PCB editor can stay open" in error["hint"]
    assert schematic.read_bytes() == before
