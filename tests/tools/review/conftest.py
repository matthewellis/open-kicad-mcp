# SPDX-License-Identifier: Apache-2.0
"""Runs every circuit on our own trace, and again with the netlists of KiCad 9 and 10."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from open_kicad_mcp.kicad.discovery import private_env
from open_kicad_mcp.kicad.sandbox import find_sandbox_installs
from open_kicad_mcp.tools.review import model
from tests.helpers import Tools

Json = dict[str, Any]
INSTALLS = {int(i.version.split(".")[0]): i for i in find_sandbox_installs()}


class Reviewer:
    def __init__(self, folder: Path, major: int, *, kicad: bool) -> None:
        self.folder, self.major, self.kicad = folder, major, kicad
        cli = str(INSTALLS[major].cli) if kicad else str(folder / "no-kicad-cli")
        self.tools = Tools(folder, kicad_cli=cli)

    async def ok(self, tool: str, path: Path, /, **arguments: Any) -> Json:
        return await self.tools.ok(tool, schematic=str(path), **arguments)

    async def fail(self, tool: str, path: Path, /, **arguments: Any) -> Json:
        return await self.tools.fail(tool, schematic=str(path), **arguments)


@pytest.fixture(
    params=[
        pytest.param(None, id="trace"),
        *(pytest.param(major, id=f"kicad-{major}", marks=pytest.mark.kicad) for major in (9, 10)),
    ]
)
def review(
    request: pytest.FixtureRequest, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Reviewer:
    for name, value in private_env(tmp_path / "env").items():
        monkeypatch.setenv(name, value)
    if request.param is None:
        monkeypatch.setattr(model, "NET_SOURCE", "file_trace")
        return Reviewer(tmp_path, 10, kicad=False)
    if request.param not in INSTALLS:
        pytest.skip(f"no KiCad {request.param} installed")
    return Reviewer(tmp_path, request.param, kicad=True)


def codes(body: Json, code: str) -> list[Json]:
    return [f for f in body["findings"] if f["code"] == code]
