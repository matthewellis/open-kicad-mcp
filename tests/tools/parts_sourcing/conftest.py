# SPDX-License-Identifier: Apache-2.0
from __future__ import annotations

import socket
from collections.abc import Awaitable, Callable, Iterator
from pathlib import Path
from typing import Any

import pytest

from open_kicad_mcp.providers import http
from tests.helpers import Tools

from .feeds import FeedServer, Row, feed_server


@pytest.fixture(autouse=True)
def _loopback_only(monkeypatch: pytest.MonkeyPatch) -> None:  # pyright: ignore[reportUnusedFunction]
    """No test may reach a real service, whatever the code under test does."""
    connect = socket.create_connection

    def guarded(address: tuple[str, int], *args: Any, **kwargs: Any) -> socket.socket:
        assert address[0] in ("127.0.0.1", "localhost"), f"a test tried to reach {address}"
        return connect(address, *args, **kwargs)

    monkeypatch.setattr(socket, "create_connection", guarded)
    monkeypatch.setattr(http, "BACKOFF_S", 0.001)


@pytest.fixture
def server() -> Iterator[FeedServer]:
    with feed_server() as running:
        yield running


@pytest.fixture
def online(tmp_path: Path, server: FeedServer) -> Tools:
    """Tools whose catalogue download is switched on and points at the loopback server."""
    return Tools(tmp_path, providers=frozenset({"jlcpcb"}), jlcpcb_feed_url=server.url)


@pytest.fixture
def stocked(
    tmp_path: Path, server: FeedServer, online: Tools
) -> Callable[[list[Row]], Awaitable[Tools]]:
    """Builds a catalogue from rows; returns tools on which every provider is off."""

    async def build(rows: list[Row]) -> Tools:
        server.publish(tmp_path, rows)
        await online.ok("download_jlcpcb_database", force=True)
        server.requests.clear()
        return Tools(tmp_path)

    return build
