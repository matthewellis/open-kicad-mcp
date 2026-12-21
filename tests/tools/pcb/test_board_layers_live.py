# SPDX-License-Identifier: Apache-2.0
"""Layer changes on a board open in a pretend KiCad: what the API cannot do is refused."""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Any

import pytest

from tests.helpers import Tools
from tests.kicad.board_fakes import serve_board
from tests.kicad.test_ipc import FakeKiCad, fake

from .test_board_tools import empty_board

__all__ = ["fake"]

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="uses Unix sockets")


def open_board(fake: FakeKiCad, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Tools:
    """A four-layer board with a stackup, open in ``fake``."""
    fake.board.write_bytes(empty_board(tmp_path, 10, layers=4).read_bytes())
    serve_board(fake, monkeypatch, fake.board.read_text())
    return Tools(tmp_path, allowed_roots=(tmp_path, fake.board.parent))


@pytest.mark.parametrize(
    ("tool", "arguments", "detail"),
    [
        ("add_layer", {"layer": "In5.Cu"}, "stackup"),
        ("add_layer", {"layer": "User.1", "user_name": "Glue"}, "name a layer"),
        ("add_layer", {"layer": "In5.Cu", "type": "power"}, "name a layer"),
        ("set_board_layers", {"copper_count": 6}, "stackup"),
        ("set_board_layers", {"copper_count": 2}, "only add layers"),
        ("set_board_layers", {"rename": {"F.Cu": "Top"}}, "only add layers"),
        ("set_board_layers", {"types": {"In1.Cu": "power"}}, "only add layers"),
        (
            "set_board_layers",
            {"off_board_user_layers": [{"layer": "User.1", "side": "front"}]},
            "only add layers",
        ),
    ],
)
async def test_refused_while_open(
    fake: FakeKiCad,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    tool: str,
    arguments: dict[str, Any],
    detail: str,
) -> None:
    tools = open_board(fake, monkeypatch, tmp_path)
    before = fake.board.read_bytes()
    error = await tools.fail(tool, board=str(fake.board), **arguments)
    assert (error["kind"], error["capability"]) == ("unsupported_capability", "ipc_board_layers")
    assert detail in error["message"]
    assert "SetEnabledLayers" not in fake.log
    assert fake.board.read_bytes() == before
