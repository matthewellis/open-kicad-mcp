# SPDX-License-Identifier: Apache-2.0
from __future__ import annotations

from pathlib import Path

import pytest

from open_kicad_mcp.kicad.discovery import private_env
from open_kicad_mcp.kicad.sandbox import SandboxInstall
from tests.helpers import Tools


class KiCadTools(Tools):
    major: int


@pytest.fixture
def tools(tmp_path: Path) -> Tools:
    """Tools that never find a kicad-cli."""
    return Tools(tmp_path, kicad_cli=str(tmp_path / "no-kicad-cli"))


@pytest.fixture
def kicad_tools(
    kicad_install: SandboxInstall, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> KiCadTools:
    """Tools that run a real kicad-cli with a home, config and documents folder of its own."""
    for name, value in private_env(tmp_path / "env").items():
        monkeypatch.setenv(name, value)
    found = KiCadTools(tmp_path, kicad_cli=str(kicad_install.cli))
    found.major = int(kicad_install.version.split(".")[0])
    return found
