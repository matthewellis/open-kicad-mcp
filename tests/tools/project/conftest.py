# SPDX-License-Identifier: Apache-2.0
from __future__ import annotations

import os
import subprocess
from collections.abc import Callable, Iterator
from pathlib import Path

import pynng
import pytest

from open_kicad_mcp.kicad import processes
from open_kicad_mcp.kicad.discovery import private_env
from open_kicad_mcp.kicad.ipc import default_socket_paths
from open_kicad_mcp.kicad.sandbox import SandboxInstall
from tests.helpers import Tools


class KiCadTools(Tools):
    major: int
    cli: Callable[..., str]


@pytest.fixture
def kicad_tools(
    kicad_install: SandboxInstall, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> KiCadTools:
    """Tools that run a real kicad-cli with a home, config and documents folder of its own."""
    for name, value in private_env(tmp_path / "env").items():
        monkeypatch.setenv(name, value)
    tools = KiCadTools(tmp_path, kicad_cli=str(kicad_install.cli))
    tools.major = int(kicad_install.version.split(".")[0])

    def cli(*args: object, code: int | None = 0) -> str:
        command = [str(kicad_install.cli), *map(str, args)]
        done = subprocess.run(command, capture_output=True, text=True, timeout=100, check=False)
        assert code is None or done.returncode == code, done.stdout + done.stderr
        return done.stdout + done.stderr

    tools.cli = cli
    return tools


@pytest.fixture
def guard_user_kicad(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Fail the test if it dials KiCad's default socket or signals a KiCad it did not start."""
    defaults = {os.path.realpath(p) for p in default_socket_paths()}
    theirs = {p["pid"] for p in processes.kicad_processes()}
    reached: list[str] = []
    real_dial, real_kill, real_killpg = pynng.Req0, os.kill, os.killpg

    def dial(*args: object, **kwargs: object) -> pynng.Req0:
        address = str(kwargs.get("dial") or "").removeprefix("ipc://")
        if address and os.path.realpath(address) in defaults:
            reached.append(address)
            raise AssertionError(f"a test dialled the user's KiCad at {address}")
        return real_dial(*args, **kwargs)  # pyright: ignore[reportArgumentType]

    def kill(pid: int, sig: int) -> None:
        if pid in theirs:
            reached.append(f"pid {pid}")
            raise AssertionError(f"a test signalled KiCad {pid}, which it did not start")
        real_kill(pid, sig)

    def killpg(group: int, sig: int) -> None:
        if group in theirs:
            reached.append(f"group {group}")
            raise AssertionError(f"a test signalled KiCad group {group}")
        real_killpg(group, sig)

    monkeypatch.setattr(pynng, "Req0", dial)
    monkeypatch.setattr(os, "kill", kill)
    monkeypatch.setattr(os, "killpg", killpg)
    yield
    assert not reached, reached
