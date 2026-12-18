# SPDX-License-Identifier: Apache-2.0
"""launch_kicad. No test starts a real KiCad: a positive launch is checked by hand only (P6).

The started program here is a shell script standing in for KiCad, and every test stops it.
"""

from __future__ import annotations

import contextlib
import os
import signal
import stat
import sys
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from open_kicad_mcp.kicad import discovery, processes
from open_kicad_mcp.tools.project import launch
from tests.helpers import Tools

from .demo import write_demo

pytestmark = [
    pytest.mark.usefixtures("guard_user_kicad"),
    pytest.mark.skipif(sys.platform == "win32", reason="uses a shell script as KiCad"),
]


async def test_scn_sc_prj_033_refused_in_sandbox_mode(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    started: list[object] = []
    monkeypatch.setattr(launch, "_spawn", lambda *a: started.append(a))
    error = await Tools(tmp_path).fail("launch_kicad")
    assert (error["kind"], error["reason"]) == ("not_permitted", "test_sandbox")
    # The environment alone is enough, whatever the settings say.
    error = await Tools(tmp_path, test_sandbox=False).fail("launch_kicad")
    assert error["kind"] == "not_permitted"
    assert started == []


@pytest.fixture
def unguarded(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    """Sandbox mode off, no KiCad anywhere, and KiCad's default socket moved to ``tmp_path``."""
    monkeypatch.delenv("OKM_TEST_SANDBOX")
    for name in ("OKM_KICAD_BINARY", "OKM_KICAD_CLI"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("PATH", "")
    monkeypatch.setattr(discovery, "platform_locations", lambda *a, **k: [])
    monkeypatch.setattr(processes, "kicad_processes", list)
    sockets = tmp_path / "sock"
    sockets.mkdir()
    monkeypatch.setattr(launch, "_sockets", lambda: [str(sockets / "api.sock")])
    return sockets


async def test_scn_sc_prj_032_not_found(unguarded: Path, tmp_path: Path) -> None:
    error = await Tools(tmp_path, test_sandbox=False).fail("launch_kicad")
    assert (error["kind"], error["what"]) == ("not_found", "kicad_executable")
    missing = tmp_path / "nowhere" / "kicad"
    tools = Tools(tmp_path, test_sandbox=False, kicad_binary=missing)
    error = await tools.fail("launch_kicad")
    assert error["searched"] == [str(missing)]


@pytest.fixture
def fake_kicad(unguarded: Path, tmp_path: Path) -> Iterator[tuple[Tools, list[int]]]:
    """A stand-in KiCad that makes its pid-named socket, as KiCad does when the default is taken."""
    script = tmp_path / "bin" / "kicad"
    script.parent.mkdir()
    script.write_text(
        "#!/bin/sh\n"
        'case "$1" in */fail) echo broken >&2; exit 3;; esac\n'
        f'echo "$@" > "{unguarded}/args-$$"\n'
        f'case "$1" in */quiet) ;; *) /usr/bin/touch "{unguarded}/api-$$.sock";; esac\n'
        "exec /bin/sleep 30\n"
    )
    script.chmod(script.stat().st_mode | stat.S_IXUSR)
    started: list[int] = []
    yield Tools(tmp_path, test_sandbox=False, kicad_binary=script), started
    for pid in started:
        with contextlib.suppress(ProcessLookupError):
            os.kill(pid, signal.SIGTERM)


async def answers(path: str) -> bool:
    return Path(path).exists()


async def test_starts_detached_and_finds_its_own_socket(
    fake_kicad: tuple[Tools, list[int]],
    unguarded: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tools, started = fake_kicad
    monkeypatch.setattr(launch, "_answers", answers)
    project = write_demo(tmp_path / "demo").project
    # Another KiCad already holds the default socket; it must never be taken for ours.
    (unguarded / "api.sock").touch()
    body = await tools.ok("launch_kicad", project=str(project), if_running="launch")
    started.append(body["pid"])
    assert body["launched"]
    assert body["ipc_ready"]
    assert not body["already_running"]
    assert body["endpoint"] == str(unguarded / f"api-{body['pid']}.sock")
    assert body["executable_source"] == "config"
    assert body["project"] == str(project)
    assert (unguarded / f"args-{body['pid']}").read_text().strip() == str(project)
    assert os.getsid(body["pid"]) == body["pid"]  # its own session


async def test_reports_a_running_kicad_and_starts_nothing(
    fake_kicad: tuple[Tools, list[int]], monkeypatch: pytest.MonkeyPatch, unguarded: Path
) -> None:
    tools, _ = fake_kicad
    running: list[dict[str, Any]] = [{"pid": 1, "name": "kicad", "executable": "x"}]
    monkeypatch.setattr(processes, "kicad_processes", lambda: running)
    body = await tools.ok("launch_kicad")
    assert (body["launched"], body["already_running"], body["pid"]) == (False, True, None)
    assert not list(unguarded.glob("args-*"))


async def test_api_that_never_answers_and_early_exit(
    fake_kicad: tuple[Tools, list[int]],
    unguarded: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tools, started = fake_kicad
    monkeypatch.setattr(launch, "_answers", answers)
    (tmp_path / "quiet").write_text("")
    body = await tools.ok("launch_kicad", documents=[str(tmp_path / "quiet")], timeout_seconds=1)
    started.append(body["pid"])
    assert body["ipc_ready"] is False
    assert body["endpoint"] is None
    assert "ipc_never_answered" in {w["code"] for w in body["warnings"]}
    (tmp_path / "fail").write_text("")
    error = await tools.fail("launch_kicad", documents=[str(tmp_path / "fail")])
    assert (error["kind"], error["exit_code"]) == ("external_tool_failed", 3)
    assert "broken" in error["stderr_tail"]
    error = await tools.fail("launch_kicad", app="pcbnew")
    assert (error["kind"], error["what"]) == ("not_found", "kicad_program")


async def test_inputs_are_checked_before_starting(
    fake_kicad: tuple[Tools, list[int]], unguarded: Path, tmp_path: Path
) -> None:
    tools, _ = fake_kicad
    error = await tools.fail("launch_kicad", project=str(tmp_path / "none.kicad_pro"))
    assert (error["kind"], error["what"]) == ("not_found", "file")
    error = await tools.fail("launch_kicad", project="/elsewhere/x.kicad_pro")
    assert error["kind"] == "path_not_allowed"
    (tmp_path / "a.txt").write_text("")
    error = await tools.fail("launch_kicad", project=str(tmp_path / "a.txt"))
    assert error["reason"] == "unsupported_extension"
    error = await tools.fail("launch_kicad", app="cvpcb")
    assert error["kind"] == "invalid_argument"
    assert not list(unguarded.glob("args-*"))
