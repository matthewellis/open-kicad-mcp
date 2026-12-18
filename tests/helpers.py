# SPDX-License-Identifier: Apache-2.0
"""Runs tools through the server's own dispatch, as a current-revision stdio client would."""

from __future__ import annotations

import socket
import threading
from pathlib import Path
from typing import Any

from mcp.types import CallToolRequestParams

from open_kicad_mcp.server import OkmServer, build_server
from open_kicad_mcp.settings import Settings


class _Request:
    request = None
    protocol_version = "2026-07-28"
    meta = None
    request_id = 1


class Tools:
    def __init__(self, root: Path, **settings: Any) -> None:
        self.root = root
        self.data_dir = root / "data"
        values: dict[str, Any] = {
            "allowed_roots": (root,),
            "data_dir": self.data_dir,
            "eager_toolsets": True,
            "test_sandbox": True,
        }
        self.server: OkmServer = build_server(Settings(**{**values, **settings}))

    async def raw(self, name: str, /, **arguments: Any) -> tuple[bool, dict[str, Any]]:
        params = CallToolRequestParams(name=name, arguments=arguments)
        result = await self.server.call_tool(_Request(), params)  # pyright: ignore[reportArgumentType]
        assert result.structured_content is not None
        return bool(result.is_error), result.structured_content

    async def schema(self, name: str) -> dict[str, Any]:
        """The input schema that tools/list publishes for a tool."""
        listed = await self.server.list_tools(_Request(), None)  # pyright: ignore[reportArgumentType]
        return next(t.input_schema for t in listed.tools if t.name == name)

    async def ok(self, name: str, /, **arguments: Any) -> dict[str, Any]:
        failed, body = await self.raw(name, **arguments)
        assert not failed, body
        return body

    async def fail(self, name: str, /, **arguments: Any) -> dict[str, Any]:
        failed, body = await self.raw(name, **arguments)
        assert failed, body
        return body["error"]


class Listener:
    """Accepts connections and never speaks."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self.connections: list[socket.socket] = []
        self._socket = socket.socket(socket.AF_UNIX)
        self._socket.bind(str(path))
        self._socket.listen()
        threading.Thread(target=self._accept, daemon=True).start()

    def _accept(self) -> None:
        while True:
            try:
                self.connections.append(self._socket.accept()[0])
            except OSError:
                return

    def close(self) -> None:
        self._socket.close()
        for connection in self.connections:
            connection.close()
