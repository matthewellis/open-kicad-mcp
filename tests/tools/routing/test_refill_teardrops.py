# SPDX-License-Identifier: Apache-2.0
"""refill_zones on boards with teardrops, which KiCad 10 remakes and saves without a uuid."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest

from open_kicad_mcp.handles import file_revision
from open_kicad_mcp.kicad.board import BoardDoc, item_id
from open_kicad_mcp.kicad.ipc import KiCadIpc, SeenLiveLatch, resolve_endpoint
from open_kicad_mcp.kicad.sandbox import KiCadSandbox, SandboxInstall, SandboxUnavailable
from open_kicad_mcp.kicad.sexpr import Node, build, sym
from open_kicad_mcp.tools.routing import zones as zone_tools
from tests.helpers import Tools
from tests.kicad.test_cli import fake_cli

from ..export_manufacturing.conftest import private_tools
from .test_teardrops import apply, routed
from .test_zones import pour


def _teardrops(board: Path) -> list[Node]:
    doc = BoardDoc.parse(board.read_bytes(), file_revision, path=str(board))
    return [z for z in doc.root.find_all("zone") if z.find("attr") is not None]


def _uuidless_teardrop(zone: Node) -> Node:
    """A copy of ``zone`` as KiCad 10 saves a teardrop it made: no uuid, no name."""
    made = zone.copy()
    for child in [c for c in made.nodes() if c.head in ("uuid", "name")]:
        made.remove(child)
    layer = made.find("layer")
    assert layer is not None
    made.insert_after(layer, build("attr", build("teardrop", build("type", sym("padvia")))))
    return made


async def test_uuidless_teardrops_from_a_fill(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The rebuild of complex_hierarchy: every new teardrop had no uuid, so read-back failed."""
    # The fill itself is replaced below, so the kicad-cli the tool finds is never run.
    tools = Tools(tmp_path, kicad_cli=fake_cli(tmp_path, "sys.exit('kicad-cli must not run')\n"))
    made, _ = routed(10)
    pour(made)
    board = made.write(tmp_path)

    async def filled(_runner: Any, path: Path, doc: BoardDoc, _timeout: float) -> BoardDoc:
        copy = BoardDoc.parse(doc.document.to_bytes(), file_revision, path=str(path))
        [ground] = [z for z in copy.root.find_all("zone") if z.find("attr") is None]
        for zone in [z for z in copy.root.find_all("zone") if z.find("attr") is not None]:
            copy.root.remove(zone)
        copy.root.append(_uuidless_teardrop(ground))
        copy.root.append(_uuidless_teardrop(ground))
        return copy

    monkeypatch.setattr(zone_tools, "filled_copy", filled)
    # Start as KiCad 10 saves a filled board: the teardrops it made have no uuid.
    text = board.read_bytes()
    doc = BoardDoc.parse(text, file_revision, path=str(board))
    [ground] = [z for z in doc.root.find_all("zone") if z.find("attr") is None]
    doc.root.append(_uuidless_teardrop(ground))
    board.write_bytes(doc.document.to_bytes())
    assert [item_id(z) for z in _teardrops(board)] == [None]
    for _ in range(2):  # the second fill replaces the teardrops of the first
        body = await tools.ok("refill_zones", board=str(board))
        assert (body["method"], body["changed"]) == ("kicad_cli", True)
        ids = [item_id(z) for z in _teardrops(board)]
        assert len(ids) == 2
        assert None not in ids
        assert len(set(ids)) == 2
    zones = (await tools.ok("list_zones", board=str(board)))["zones"]
    assert all(z["uuid"] for z in zones)


@pytest.mark.kicad
async def test_kicad_cli_refills_teardrops(
    kicad_install: SandboxInstall, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    tools = private_tools(kicad_install, tmp_path, monkeypatch)
    made, _ = routed(tools.major)
    pour(made)
    board = made.write(tmp_path / "p")
    await apply(tools, board, action="add", params={"curve_points": 3})
    if tools.major < 10:
        # kicad-cli 9's DRC has no --refill-zones or --save-board.
        error = await tools.fail("refill_zones", board=str(board))
        assert (error["kind"], error["capability"]) == (
            "unsupported_capability",
            "cli_zone_fill_save",
        )
        return
    seen: list[set[str | None]] = []
    for _ in range(2):
        body = await tools.ok("refill_zones", board=str(board))
        assert body["method"] == "kicad_cli"
        ids = [item_id(z) for z in _teardrops(board)]
        assert ids
        assert None not in ids
        assert len(set(ids)) == len(ids)
        seen.append(set(ids))
    assert len(seen[1]) == len(seen[0])


@pytest.mark.kicad
async def test_live_refill_with_teardrops(
    kicad_install: SandboxInstall, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    closed = private_tools(kicad_install, tmp_path / "cli", monkeypatch)
    made, _ = routed(closed.major)
    pour(made)
    board = made.write(tmp_path / "cli" / "p")
    await apply(closed, board, action="add", params={"curve_points": 3})
    if closed.major >= 10:
        await closed.ok("refill_zones", board=str(board))
    sandbox = KiCadSandbox(kicad_install, board, start_timeout_s=120)
    try:
        try:
            sandbox.start()
        except SandboxUnavailable as exc:
            pytest.skip(str(exc))
        for name, value in sandbox.client_env.items():
            monkeypatch.setenv(name, value)
        client = KiCadIpc(resolve_endpoint(), latch=SeenLiveLatch())
        assert (await client.ping(180)).responsive
        async with asyncio.timeout(120):
            while (await client.identify_board(sandbox.board)).document is None:
                await asyncio.sleep(0.2)
        await client.close()
        tools = Tools(tmp_path, allowed_roots=(tmp_path, sandbox.project_dir))
        before = sandbox.board.read_bytes()
        for _ in range(2):
            body = await tools.ok("refill_zones", board=str(sandbox.board))
            assert (body["method"], body["source"]) == ("ipc", "live")
        zones = (await tools.ok("list_zones", board=str(sandbox.board)))["zones"]
        # KiCad 10 gives the teardrops it made no uuid in the board it hands over, as in the
        # files it saves, so only the pour has one; KiCad 9 gives every one a uuid. Either way
        # they are listed, not hidden.
        with_uuid = [z["net"] for z in zones if z["uuid"]]
        if closed.major >= 10:
            assert with_uuid == ["GND"]
        else:
            assert len(with_uuid) == len(zones)
            assert "GND" in with_uuid
        assert len(zones) > 1
        assert sandbox.board.read_bytes() == before
    finally:
        sandbox.stop()
