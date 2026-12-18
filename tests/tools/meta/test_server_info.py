# SPDX-License-Identifier: Apache-2.0
"""Server info, `okm doctor` and `okm transaction`."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from open_kicad_mcp import __main__ as cli
from open_kicad_mcp import __version__
from open_kicad_mcp.kicad.sandbox import SandboxInstall
from open_kicad_mcp.settings import load_settings
from tests.helpers import Tools


@pytest.mark.kicad
async def test_scn_sc_meta_015(kicad_install: SandboxInstall, tmp_path: Path) -> None:
    info = await Tools(tmp_path, kicad_cli=str(kicad_install.cli)).ok("get_server_info")
    assert info["server"]["version"] == __version__
    assert info["configuration"]["source"] == "defaults"
    assert info["kicad_cli"]["version"] == kicad_install.version
    assert info["ipc"]["reachable"] is False
    assert info["ipc"]["ipc_failure"]["kind"] in {"no_listener", "not_configured"}
    assert not {"guidance", "newer_binary"} & set(info)
    older = "kicad_cli_older_than_baseline" in str(info.get("warnings"))
    assert older is kicad_install.version.startswith("9.")


async def test_scn_sc_meta_016(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("OKM_SANDBOX_SOCKETS", str(tmp_path / "k.sock"))
    endpoint = f"ipc://user:secret@{tmp_path}/k.sock?token=secret"
    tools = Tools(tmp_path, ipc_endpoint=endpoint)
    info = await tools.ok("get_server_info", probe=False)
    assert info["ipc"]["origin"] == "config_file"
    assert "~" in info["ipc"]["endpoint"]
    assert "secret" not in json.dumps(info)
    assert "user" not in info["ipc"]["endpoint"]


async def test_scn_sc_meta_017(tmp_path: Path) -> None:
    info = await Tools(tmp_path, kicad_cli=str(tmp_path / "gone")).ok("get_server_info")
    assert info["kicad_cli"]["probe_status"] == "not_found"


def test_doctor(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("OKM_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("OKM_KICAD_CLI", str(tmp_path / "gone"))
    monkeypatch.chdir(tmp_path)
    cli.main(["doctor", "--json"])
    assert json.loads(capsys.readouterr().out)["kicad_cli"]["probe_status"] == "not_found"
    cli.main(["doctor"])
    assert "kicad_cli: not_found" in capsys.readouterr().out


async def test_scn_sc_x_007(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    tools = Tools(tmp_path)
    settings = load_settings(
        env={"OKM_ALLOWED_ROOTS": str(tmp_path), "OKM_DATA_DIR": str(tools.data_dir)},
        cwd=tmp_path,
    )

    async def crash(name: str) -> Path:
        folder = tmp_path / name
        with monkeypatch.context() as patch:
            patch.setenv("OKM_TEST_FAULT", "journal_after_first")
            error = await tools.fail("create_project", directory=str(folder), name=name)
        assert error["kind"] == "outcome_uncertain"
        return folder

    def run(*args: str) -> tuple[int, str]:
        code = cli.transaction(list(args), settings)
        output = capsys.readouterr()
        return code, output.out or output.err

    first = await crash("first")
    code, output = run("status", str(first))
    states = [t["state"] for t in json.loads(output)[0]["targets"]]
    assert code == 0
    assert states[0] == "applied"
    assert set(states[1:]) == {"pending"}
    assert run("recover", str(first))[0] == 0
    described = await tools.ok("open_project", project=str(first), check_live=False)
    assert described["pending_transactions"] == []
    assert all(described["files"][r]["exists"] for r in ("project_file", "root_schematic", "board"))

    second = await crash("second")
    described = await tools.ok("open_project", project=str(second), check_live=False)
    [transaction_id] = described["pending_transactions"]
    target = second / "second.kicad_pro"
    target.write_text('{"mine": 1}')
    assert run("recover", str(second))[0] != 0
    assert run("status", str(second))[1].count("divergent") == 1
    assert run("abandon", str(second), transaction_id, "--force")[0] == 0
    assert target.read_text() == '{"mine": 1}'
    assert list((second / ".okm").rglob("*.abandoned.json"))
