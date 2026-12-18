# SPDX-License-Identifier: Apache-2.0
from __future__ import annotations

import plistlib
from pathlib import Path

import pytest

from open_kicad_mcp.errors import ErrorKind, OkmError
from open_kicad_mcp.kicad import discovery


def _program(path: Path) -> str:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("#!/bin/sh\n")
    path.chmod(0o755)
    return str(path)


def test_environment_then_config_then_path(tmp_path: Path) -> None:
    by_env = _program(tmp_path / "env/kicad-cli")
    by_config = _program(tmp_path / "config/kicad-cli")
    by_path = _program(tmp_path / "bin/kicad-cli")
    env = {"OKM_KICAD_CLI": by_env, "PATH": str(tmp_path / "bin")}
    assert discovery.locate_cli(by_config, env=env).path == by_env
    del env["OKM_KICAD_CLI"]
    found = discovery.locate_cli(by_config, env=env)
    assert (found.path, found.source) == (by_config, "config")
    found = discovery.locate_cli(env=env)
    assert (found.path, found.source) == (by_path, "path")


def test_explicit_path_is_authoritative(tmp_path: Path) -> None:
    _program(tmp_path / "bin/kicad-cli")
    missing = str(tmp_path / "missing")
    found = discovery.locate_cli(env={"OKM_KICAD_CLI": missing, "PATH": str(tmp_path / "bin")})
    assert found.path is None
    assert found.searched == (missing,)
    with pytest.raises(OkmError) as caught:
        found.require()
    assert caught.value.kind is ErrorKind.EXTERNAL_TOOL_FAILED
    assert caught.value.reason == "kicad_cli_not_found"
    assert caught.value.fields["searched"] == [missing]


def test_macos_installs_newest_first_and_nightly_last(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "home"
    for folder, version in (("KiCad9", "9.0.6"), ("KiCadN", "10.99.0"), ("KiCad", "10.0.6")):
        app = home / "Applications" / folder / "KiCad.app"
        _program(app / "Contents/MacOS/kicad-cli")
        info = plistlib.dumps({"CFBundleShortVersionString": version})
        (app / "Contents/Info.plist").write_bytes(info)
    paths = discovery.platform_locations("kicad-cli", env={"HOME": str(home)}, platform="darwin")
    ours = [Path(p).parts[-5] for p in paths if p.startswith(str(home))]
    assert ours == ["KiCad", "KiCad9", "KiCadN"]


def test_gui_is_taken_from_beside_the_cli(tmp_path: Path) -> None:
    cli, gui = _program(tmp_path / "a/kicad-cli"), _program(tmp_path / "a/kicad")
    found = discovery.locate_gui(cli=cli, env={"PATH": ""})
    assert found.path
    assert Path(found.path).samefile(gui)


def test_private_env_hides_the_user_configuration(tmp_path: Path) -> None:
    env = discovery.private_env(tmp_path, {"KICAD_API_SOCKET": "x", "HOME": "/h", "PATH": "p"})
    assert "KICAD_API_SOCKET" not in env
    assert env["PATH"] == "p"
    for name in ("HOME", "KICAD_CONFIG_HOME", "KICAD_DOCUMENTS_HOME", "TMPDIR"):
        assert Path(env[name]).is_dir()
        assert Path(env[name]).is_relative_to(tmp_path)
