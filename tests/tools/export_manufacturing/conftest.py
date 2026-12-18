# SPDX-License-Identifier: Apache-2.0
from __future__ import annotations

from pathlib import Path

import pytest

from open_kicad_mcp.kicad.discovery import private_env
from open_kicad_mcp.kicad.sandbox import SandboxInstall
from tests.helpers import Tools


class KiCadTools(Tools):
    major: int


def private_tools(
    install: SandboxInstall, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> KiCadTools:
    """Tools that run a real kicad-cli with a home, config and documents folder of its own."""
    for name, value in private_env(tmp_path / "env").items():
        monkeypatch.setenv(name, value)
    tools = KiCadTools(tmp_path, kicad_cli=str(install.cli))
    tools.major = int(install.version.split(".")[0])
    return tools


@pytest.fixture
def tools(
    kicad_install: SandboxInstall, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> KiCadTools:
    return private_tools(kicad_install, tmp_path, monkeypatch)
