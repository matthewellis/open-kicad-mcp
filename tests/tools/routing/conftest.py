# SPDX-License-Identifier: Apache-2.0
"""A private KiCad of each version with the board F-R2 open."""

from __future__ import annotations

import asyncio
import time
from collections.abc import AsyncIterator, Iterator
from pathlib import Path

import pytest
from kipy.board import Board

from open_kicad_mcp.kicad import ipc
from open_kicad_mcp.kicad.board import access
from open_kicad_mcp.kicad.ipc import KiCadIpc, SeenLiveLatch, resolve_endpoint
from open_kicad_mcp.kicad.sandbox import KiCadSandbox, SandboxInstall, SandboxUnavailable
from tests.helpers import Tools

from .boards import f_r2


@pytest.fixture(autouse=True)
def _fresh_latch(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(access, "SEEN_LIVE", ipc.SeenLiveLatch())


@pytest.fixture(scope="session")
def _open_board(
    kicad_install: SandboxInstall, tmp_path_factory: pytest.TempPathFactory
) -> Iterator[KiCadSandbox]:
    major = int(kicad_install.version.split(".")[0])
    board = f_r2(major, copper=4).write(tmp_path_factory.mktemp("f-r2"))
    sandbox = KiCadSandbox(kicad_install, board)
    try:
        sandbox.start()
        yield sandbox
    except SandboxUnavailable as exc:
        pytest.skip(str(exc))
    finally:
        sandbox.stop()


@pytest.fixture
async def live_r2(
    _open_board: KiCadSandbox, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[Path]:
    """F-R2 with four copper layers, open and unchanged in KiCad."""
    for name, value in _open_board.client_env.items():
        monkeypatch.setenv(name, value)
    client = KiCadIpc(resolve_endpoint(), latch=SeenLiveLatch())
    # A KiCad that has just started may refuse the handshake for a while on a busy machine;
    # ping gives up on that at once, so keep asking until the minute is up.
    deadline = time.monotonic() + 60
    while not (ping := await client.ping(5)).responsive and time.monotonic() < deadline:
        await asyncio.sleep(1)
    assert ping.responsive, ping
    async with asyncio.timeout(60):
        while not (documents := await client.open_documents("pcb")):
            await asyncio.sleep(0.2)
    specifier = documents[0].specifier
    yield _open_board.board
    await client.call(lambda c: Board(c, specifier).revert())
    await client.close()


@pytest.fixture(params=[9, 10])
def r2(request: pytest.FixtureRequest, tmp_path: Path) -> Path:
    """F-R2 closed, in both file formats."""
    return f_r2(request.param).write(tmp_path)


@pytest.fixture
def tools(tmp_path: Path) -> Tools:
    return Tools(tmp_path)
