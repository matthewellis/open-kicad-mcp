# SPDX-License-Identifier: Apache-2.0
from __future__ import annotations

from pathlib import Path

import pytest

from open_kicad_mcp.kicad.cli import CliRunner
from open_kicad_mcp.kicad.discovery import private_env
from open_kicad_mcp.kicad.sandbox import SandboxInstall


@pytest.fixture
def major(kicad_install: SandboxInstall) -> int:
    return int(kicad_install.version.split(".")[0])


@pytest.fixture
def runner(kicad_install: SandboxInstall, tmp_path: Path) -> CliRunner:
    return CliRunner(kicad_install.cli, timeout_s=90, env=private_env(tmp_path / "env"))
