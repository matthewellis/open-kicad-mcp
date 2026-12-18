# SPDX-License-Identifier: Apache-2.0
"""The test_sandbox setting alone keeps the server away from the user's own KiCad.

A script that builds its own settings, without the pytest environment, must not reach it either.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from open_kicad_mcp.errors import OkmError
from open_kicad_mcp.kicad import ipc
from open_kicad_mcp.kicad_access import KiCadAccess
from open_kicad_mcp.settings import Settings


@pytest.fixture
def outside_pytest(monkeypatch: pytest.MonkeyPatch) -> pytest.MonkeyPatch:
    for name in (ipc.SANDBOX_ENV, ipc.SANDBOX_SOCKETS_ENV, ipc.ENDPOINT_ENV, "KICAD_API_SOCKET"):
        monkeypatch.delenv(name, raising=False)
    return monkeypatch


def test_a_named_socket_is_refused(outside_pytest: pytest.MonkeyPatch, tmp_path: Path) -> None:
    outside_pytest.setenv("KICAD_API_SOCKET", str(tmp_path / "api.sock"))
    with pytest.raises(OkmError) as caught:
        KiCadAccess(Settings(test_sandbox=True)).endpoint()
    assert caught.value.reason == "socket_not_in_sandbox"


def test_the_default_socket_is_never_adopted(outside_pytest: pytest.MonkeyPatch) -> None:
    # Pretend the user's KiCad is running; the check never opens the socket.
    outside_pytest.setattr(ipc, "_is_own_socket", lambda path: True)
    assert KiCadAccess(Settings(test_sandbox=True)).endpoint().path is None
    assert KiCadAccess(Settings()).endpoint().path is not None  # the guard is what stops it
