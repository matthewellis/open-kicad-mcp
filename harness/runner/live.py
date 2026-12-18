# SPDX-License-Identifier: Apache-2.0
"""A private KiCad for one server run, reachable only through a relay in that run's folder.

Servers have no access to ``/tmp/kicad``, where KiCad puts its socket on macOS, and the isolation
profile stays that way. The harness listens inside the case folder instead, and passes the bytes
on to the instance it launched, so a server cannot reach any other KiCad.
"""

from __future__ import annotations

import asyncio
import contextlib
import time
from collections.abc import AsyncIterator, Iterator
from pathlib import Path

from kipy import KiCad
from kipy.errors import ApiError, ConnectionError
from kipy.proto.common.types import DocumentType

from open_kicad_mcp.kicad.sandbox import KiCadSandbox, SandboxInstall, SandboxUnavailable

LOAD_TIMEOUT_S = 60.0


async def _pump(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
    with contextlib.suppress(OSError):
        while data := await reader.read(65536):
            writer.write(data)
            await writer.drain()
    with contextlib.suppress(OSError):
        writer.close()


@contextlib.asynccontextmanager
async def relay(source: Path, target: Path) -> AsyncIterator[None]:
    """Serve ``source`` and connect every client to ``target``."""

    async def serve(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            far_reader, far_writer = await asyncio.open_unix_connection(str(target))
        except OSError:
            writer.close()
            return
        await asyncio.gather(_pump(reader, far_writer), _pump(far_reader, writer))

    server = await asyncio.start_unix_server(serve, str(source))
    try:
        yield
    finally:
        server.close()
        source.unlink(missing_ok=True)


def _wait_for_board(sandbox: KiCadSandbox) -> None:
    """KiCad opens its socket before it has loaded the board."""
    deadline = time.monotonic() + LOAD_TIMEOUT_S
    while time.monotonic() < deadline:
        with contextlib.suppress(ApiError, ConnectionError):
            kicad = KiCad(socket_path=sandbox.endpoint, timeout_ms=5000)
            if kicad.get_open_documents(DocumentType.DOCTYPE_PCB):
                return
        time.sleep(0.2)
    raise SandboxUnavailable("KiCad did not load the board in time")


@contextlib.contextmanager
def _running(install: SandboxInstall, board: Path) -> Iterator[KiCadSandbox]:
    sandbox = KiCadSandbox(install, board)
    # The case's own file instead of the sandbox's copy, so KiCad and the server share it.
    sandbox.board = board
    try:
        sandbox.start()
        _wait_for_board(sandbox)
        yield sandbox
    finally:
        sandbox.stop()


@contextlib.asynccontextmanager
async def private_kicad(
    install: SandboxInstall | None, board: Path, root: Path
) -> AsyncIterator[Path]:
    """Launch KiCad with ``board`` open and yield the socket that servers may use."""
    if install is None:
        raise SandboxUnavailable("no KiCad is installed")
    socket = root / "kicad.sock"
    with _running(install, board) as sandbox:
        assert sandbox.socket_path is not None
        async with relay(socket, sandbox.socket_path):
            yield socket
