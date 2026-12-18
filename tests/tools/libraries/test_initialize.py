# SPDX-License-Identifier: Apache-2.0
"""Global library tables, only ever in a private config folder (SC-INV-LIB-020)."""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from open_kicad_mcp.kicad import libraries, processes
from open_kicad_mcp.kicad.discovery import private_env
from open_kicad_mcp.kicad.sandbox import SandboxInstall
from open_kicad_mcp.tools.libraries import initialize
from tests.fixtures.generator import write_divider_project
from tests.helpers import Tools

from .conftest import World

OLD = (
    '(sym_lib_table\n  (lib (name "Device")(type "KiCad")'
    '(uri "${KICAD9_SYMBOL_DIR}/Device.kicad_sym")(options "")(descr "x"))\n'
    '  (lib (name Mine)(type KiCad)(uri ${KICAD9_MY_LIBS}/M.kicad_sym)(options "")(descr ""))\n)\n'
)
NAME = "initialize_library_tables"


@pytest.fixture(autouse=True)
def running(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    """The KiCad programs that the tool sees, instead of the developer's."""
    found: list[dict[str, Any]] = []
    monkeypatch.setattr(initialize, "kicad_processes", lambda: found)
    monkeypatch.setattr(
        initialize,
        "config_base_of",
        lambda pid: next(p["config_base"] for p in found if p["pid"] == pid),
    )
    return found


@pytest.fixture
def config(world: World) -> Path:
    shutil.rmtree(world.config)
    old = world.config.parent / "9.0"
    old.mkdir()
    (old / "sym-lib-table").write_text(OLD)
    return world.config


async def test_scn_sc_inv_lib_020(tools: Tools, config: Path) -> None:
    first = await tools.ok(NAME, mode="copy_previous_version", kicad_version="10.0")
    path = config / "sym-lib-table"
    assert first["tables"] == [
        {
            "kind": "symbol",
            "path": str(path),
            "source": str(config.parent / "9.0/sym-lib-table"),
            "rows": 2,
            "replaced": False,
            "backup_path": None,
        }
    ]
    assert path.read_text() == OLD.replace("KICAD9_SYMBOL_DIR", "KICAD10_SYMBOL_DIR")
    assert [w["code"] for w in first["warnings"]] == ["no_source_table"] * 2
    again = await tools.fail(NAME, mode="copy_previous_version", kicad_version="10.0")
    assert (again["kind"], again["reason"]) == ("conflict", "exists")
    written = path.read_bytes()
    empty = await tools.ok(NAME, mode="empty", kicad_version="10.0", replace=True)
    assert [t["replaced"] for t in empty["tables"]] == [True, False, False]
    assert Path(empty["tables"][0]["backup_path"]).read_bytes() == written
    assert path.read_text().startswith("(sym_lib_table")
    third = await tools.ok(
        NAME, mode="copy_previous_version", kind="symbol", kicad_version="10.0", replace=True
    )
    assert third["tables"][0]["backup_path"]
    assert path.read_bytes() == written


async def test_outside_the_allowed_roots(
    tools: Tools,
    config: Path,
    tmp_path_factory: pytest.TempPathFactory,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    elsewhere = tmp_path_factory.mktemp("elsewhere")
    monkeypatch.setenv("KICAD_CONFIG_HOME", str(elsewhere))
    error = await tools.fail(NAME, mode="empty", kicad_version="10.0")
    assert error["kind"] == "path_not_allowed"
    assert not list(elsewhere.iterdir())


async def test_defaults_and_missing_sources(tools: Tools, world: World, config: Path) -> None:
    error = await tools.fail(NAME, mode="defaults", kicad_version="77")
    assert error["kind"] == "not_found"
    assert not (config.parent / "77.0").exists()
    template = world.template / "fp-lib-table"
    template.write_text(
        '(fp_lib_table (lib (name "R")(type "KiCad")(uri "${KICAD10_FOOTPRINT_DIR}/R.pretty")))'
    )
    made = await tools.ok(NAME, mode="defaults", kind="footprint", kicad_version="10")
    assert made["tables"][0]["source"] == str(template)
    assert (config / "fp-lib-table").read_bytes() == template.read_bytes()
    assert (await tools.fail(NAME, mode="empty", kicad_version="8.0"))["kind"] == "invalid_argument"


async def test_refuses_while_kicad_runs(
    tools: Tools, config: Path, running: list[dict[str, Any]]
) -> None:
    running.append({"pid": 1, "name": "kicad", "executable": None, "config_base": config.parent})
    error = await tools.fail(NAME, mode="empty", kicad_version="10.0")
    assert (error["kind"], error["reason"]) == ("not_permitted", "file_open_in_kicad")
    assert not config.exists()


async def test_a_kicad_with_another_config_folder_is_no_obstacle(
    tools: Tools, config: Path, running: list[dict[str, Any]], tmp_path: Path
) -> None:
    """The user's own KiCad, on their default config, does not block a private config."""
    running.append({"pid": 1, "name": "kicad", "executable": None, "config_base": tmp_path})
    await tools.ok(NAME, mode="empty", kicad_version="10.0")
    assert (config / "sym-lib-table").is_file()


def test_a_kicad_s_config_folder_comes_from_its_environment(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    class Fake:
        def __init__(self, pid: int) -> None:
            self.pid = pid

        def environ(self) -> dict[str, str]:
            if self.pid == 2:
                raise processes.psutil.AccessDenied(self.pid)
            return {"KICAD_CONFIG_HOME": str(tmp_path)} if self.pid == 1 else {"HOME": "/h"}

    monkeypatch.setattr(processes.psutil, "Process", Fake)
    assert processes.config_base_of(1) == tmp_path
    default = libraries.config_base({}, sys.platform, Path("/h"))
    assert processes.config_base_of(3) == default
    assert processes.config_base_of(2) == libraries.config_base({}, sys.platform, Path.home())


async def test_a_quote_in_a_table_is_refused(tools: Tools, config: Path) -> None:
    old = config.parent / "9.0/sym-lib-table"
    old.write_text(OLD.replace('(descr "x")', '(descr "a \\"b\\"")'))
    error = await tools.fail(NAME, mode="copy_previous_version", kicad_version="10.0")
    assert error["reason"] == "unsupported_character"
    assert not config.exists()


@pytest.mark.kicad
async def test_scn_sc_inv_lib_020_kicad_reads_the_tables(
    kicad_install: SandboxInstall, world: World, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """ERC reports symbols whose library is in no table, so it shows what KiCad could read."""
    major = int(kicad_install.version.split(".")[0])
    monkeypatch.delenv("KICAD10_TEMPLATE_DIR")
    env = private_env(tmp_path / "env")
    for name in ("KICAD_CONFIG_HOME", "KICAD_DOCUMENTS_HOME"):
        monkeypatch.setenv(name, env[name])
    tools = Tools(tmp_path, kicad_cli=str(kicad_install.cli))
    fixture = write_divider_project(tmp_path / "divider", major=major)
    (fixture.folder / "sym-lib-table").unlink()

    def unknown_libraries() -> list[str]:
        report = tmp_path / "erc.json"
        command = [str(kicad_install.cli), "sch", "erc", "--format", "json", "-o", str(report)]
        subprocess.run(
            [*command, str(fixture.schematic)], env=env, check=True, timeout=90, capture_output=True
        )
        sheets = json.loads(report.read_text())["sheets"]
        found = [v for sheet in sheets for v in sheet["violations"]]
        return [v["description"] for v in found if v["type"] == "lib_symbol_issues"]

    made = await tools.ok(NAME, mode="defaults")
    assert {t["kind"] for t in made["tables"]} == {"symbol", "footprint"}
    assert all(t["rows"] > 100 for t in made["tables"])
    assert unknown_libraries()
    older = Path(env["KICAD_CONFIG_HOME"]) / "8.0"
    older.mkdir()
    table = (Path(made["tables"][0]["path"])).read_text()
    library = fixture.symbol_library
    row = f'(lib (name "{library.stem}")(type "KiCad")(uri "{library}")(options "")(descr ""))'
    (older / "sym-lib-table").write_text(f"{table.rstrip()[:-1]}{row})")
    copied = await tools.ok(NAME, mode="copy_previous_version", kind="symbol", replace=True)
    assert copied["tables"][0]["backup_path"]
    assert not unknown_libraries()
