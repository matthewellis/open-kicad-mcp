# SPDX-License-Identifier: Apache-2.0
"""The dead default-socket placeholder that lets a sandboxed KiCad 10 use its own socket."""

from __future__ import annotations

import shutil
import socket
import stat
import sys
import tempfile
from collections.abc import Iterator
from pathlib import Path

import pytest

from open_kicad_mcp.kicad.sandbox import _default_socket_placeholder

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="Unix sockets")


@pytest.fixture
def api_dir() -> Iterator[Path]:
    # Short path: a Unix socket path must stay under about 104 bytes on macOS.
    root = Path(tempfile.mkdtemp(prefix="okm-ph-", dir="/tmp"))
    yield root / "kicad"
    shutil.rmtree(root, ignore_errors=True)


def test_placeholder_is_a_dead_socket_while_held_and_gone_after(api_dir: Path) -> None:
    with _default_socket_placeholder(api_dir):
        placeholder = api_dir / "api.sock"
        assert stat.S_ISSOCK(placeholder.lstat().st_mode)
        with socket.socket(socket.AF_UNIX) as client, pytest.raises(ConnectionRefusedError):
            client.connect(str(placeholder))
    assert not (api_dir / "api.sock").exists()


def test_an_existing_default_socket_is_never_touched(api_dir: Path) -> None:
    api_dir.mkdir()
    real = api_dir / "api.sock"
    with socket.socket(socket.AF_UNIX) as server:
        server.bind(str(real))
        server.listen()
        before = real.lstat().st_ino
        with _default_socket_placeholder(api_dir):
            pass
        assert real.lstat().st_ino == before


@pytest.mark.skipif(
    sys.platform != "darwin",
    reason="the placeholder is used only on macOS; Linux reuses a freed inode number at once",
)
def test_a_replaced_socket_is_not_removed(api_dir: Path) -> None:
    real = api_dir / "api.sock"
    with socket.socket(socket.AF_UNIX) as server:
        with _default_socket_placeholder(api_dir):
            real.unlink()  # as a KiCad of the user's would on starting
            server.bind(str(real))
        assert real.exists()
