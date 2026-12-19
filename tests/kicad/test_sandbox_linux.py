# SPDX-License-Identifier: Apache-2.0
"""How the sandbox finds and starts a Linux KiCad (the CI path), checked on any Unix."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

from open_kicad_mcp.kicad import sandbox
from open_kicad_mcp.kicad.sandbox import KiCadSandbox, SandboxInstall, SandboxUnavailable

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="the fake KiCad is a script")


def fake_kicad(folder: Path, printed: str) -> Path:
    folder.mkdir(parents=True, exist_ok=True)
    for name, text in (("kicad-cli", f'echo "{printed}"'), ("pcbnew", "sleep 30")):
        script = folder / name
        script.write_text(f"#!/bin/sh\n{text}\n")
        script.chmod(0o755)
    return folder


@pytest.mark.parametrize(
    ("printed", "release"),
    [
        ("10.0.6", "10.0.6"),
        ("10.99.0-2215-g3c1f5e2a8b~ubuntu24.04.1", "10.99.0"),
        ("10.0.6-1~ubuntu24.04.1", "10.0.6"),
        ("10.0.6+dfsg-1", "10.0.6"),
        ("Version: 10.0", "10.0"),
        ("no version", ""),
    ],
)
def test_release_of(printed: str, release: str) -> None:
    assert sandbox.release_of(printed) == release


@pytest.mark.parametrize(
    ("version", "major", "series"),
    [("9.0.6", 9, 9), ("10.0.9", 10, 10), ("10.99.0", 10, 11), ("11.0.0", 11, 11)],
)
def test_a_nightly_counts_as_the_next_release(version: str, major: int, series: int) -> None:
    install = SandboxInstall(version, Path("pcbnew"), Path("kicad-cli"))
    assert (install.major, install.series) == (major, series)


def test_a_packaged_install_is_found(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    bin_dir = fake_kicad(tmp_path / "bin", "10.0.6-1~ubuntu24.04.1")
    monkeypatch.setenv("PATH", str(bin_dir))
    monkeypatch.setattr(sandbox.sys, "platform", "linux")
    (found,) = sandbox.find_sandbox_installs()
    assert found == SandboxInstall("10.0.6", bin_dir / "pcbnew", bin_dir / "kicad-cli")
    assert found.major_minor == "10.0"


def test_usr_bin_is_searched_without_path(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[str] = []

    def locations(program: str, **options: object) -> list[str]:
        seen.append(program)
        assert options == {"platform": "linux"}
        return [f"/usr/bin/{program}", f"/usr/local/bin/{program}", "/var/lib/flatpak/x"]

    monkeypatch.setattr(sandbox, "platform_locations", locations)
    monkeypatch.setattr(sandbox.shutil, "which", lambda _name: None)
    sandbox._linux_program("pcbnew")  # pyright: ignore[reportPrivateUsage]
    assert seen == ["pcbnew"]


def test_no_install_without_both_programs(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    bin_dir = fake_kicad(tmp_path / "bin", "10.0.6")
    (bin_dir / "pcbnew").unlink()
    monkeypatch.setenv("PATH", str(bin_dir))
    monkeypatch.setattr(sandbox.sys, "platform", "linux")
    monkeypatch.setattr(sandbox, "platform_locations", lambda *_a, **_k: [])
    assert sandbox.find_sandbox_installs() == []


def test_linux_needs_a_display_and_waits_only_in_its_folder(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bin_dir = fake_kicad(tmp_path / "bin", "10.0.6")
    board = tmp_path / "board" / "b.kicad_pcb"
    board.parent.mkdir()
    board.write_text("(kicad_pcb)\n")
    install = SandboxInstall("10.0.6", bin_dir / "pcbnew", bin_dir / "kicad-cli")
    monkeypatch.setattr(sandbox.sys, "platform", "linux")
    for name in ("DISPLAY", "WAYLAND_DISPLAY"):
        monkeypatch.delenv(name, raising=False)
    box = KiCadSandbox(install, board, start_timeout_s=1)
    try:
        with pytest.raises(SandboxUnavailable, match="no display"):
            box.start()
        monkeypatch.setenv("DISPLAY", ":99")
        with pytest.raises(SandboxUnavailable, match="private API socket"):
            box.start()  # the fake never makes a socket
        assert box.env["TMPDIR"] == str(box.root / "tmp")
        expected = box._expected_sockets()  # pyright: ignore[reportPrivateUsage]
        assert all(box.root in path.parents for path in expected)
    finally:
        box.stop()
