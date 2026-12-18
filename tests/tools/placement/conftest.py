# SPDX-License-Identifier: Apache-2.0
from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from open_kicad_mcp.kicad import ipc
from open_kicad_mcp.kicad.board import access
from open_kicad_mcp.kicad.cli import CliRunner, run_drc
from open_kicad_mcp.kicad.discovery import private_env
from open_kicad_mcp.kicad.sandbox import SandboxInstall
from tests.helpers import Tools


@pytest.fixture(autouse=True)
def _private(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(access, "SEEN_LIVE", ipc.SeenLiveLatch())
    for name, value in private_env(tmp_path / "env").items():
        monkeypatch.setenv(name, value)


@pytest.fixture
def tools(tmp_path: Path) -> Tools:
    """Without kicad-cli, so that DRC evidence is never available."""
    return Tools(tmp_path, kicad_cli=str(tmp_path / "no-kicad-cli"))


@pytest.fixture
def drc(kicad_install: SandboxInstall, tmp_path: Path) -> Any:
    runner = CliRunner(kicad_install.cli, env=private_env(tmp_path / "env"), concurrency=1)

    async def check(path: Path) -> list[Any]:
        report, _ = await run_drc(runner, path, extra_args=["--severity-all"], timeout_s=120)
        return [*(report.violations or ()), *(report.unconnected_items or ())]

    return check
