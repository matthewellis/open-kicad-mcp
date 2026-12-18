# SPDX-License-Identifier: Apache-2.0
from __future__ import annotations

import functools
import re
import subprocess
from pathlib import Path

import pytest

from open_kicad_mcp.kicad.discovery import private_env, temporary_private_env
from open_kicad_mcp.kicad.sandbox import SandboxInstall
from tests.helpers import Tools


class KiCadTools(Tools):
    major: int
    cli: str


@functools.cache
def occt_version(cli: str) -> tuple[int, ...]:
    """The Open CASCADE release a kicad-cli was built with, from ``version --format about``."""
    with temporary_private_env() as env:
        about = subprocess.run(
            [cli, "version", "--format", "about"],
            env=env,
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        ).stdout
    found = re.search(r"^\s*OCC: (\d+(?:\.\d+)*)", about, re.MULTILINE)
    return tuple(int(n) for n in found.group(1).split(".")) if found else ()


def has_ply_export(cli: str) -> bool:
    """kicad-cli refuses PLY export when built with Open CASCADE before 7.7."""
    return occt_version(cli) >= (7, 7)


PLY_SKIP = "this KiCad was built with Open CASCADE before 7.7, which cannot export PLY"


def private_tools(
    install: SandboxInstall, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> KiCadTools:
    """Tools that run a real kicad-cli with a home, config and documents folder of its own."""
    for name, value in private_env(tmp_path / "env").items():
        monkeypatch.setenv(name, value)
    tools = KiCadTools(tmp_path, kicad_cli=str(install.cli))
    tools.major = int(install.version.split(".")[0])
    tools.cli = str(install.cli)
    return tools


@pytest.fixture
def tools(
    kicad_install: SandboxInstall, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> KiCadTools:
    return private_tools(kicad_install, tmp_path, monkeypatch)
