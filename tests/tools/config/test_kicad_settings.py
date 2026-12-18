# SPDX-License-Identifier: Apache-2.0
"""KiCad's own settings. Every test uses a private config folder and a faked process list."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any

import pytest

from open_kicad_mcp.kicad import app_settings
from open_kicad_mcp.kicad.app_settings import CURATED, Key
from open_kicad_mcp.kicad.discovery import private_env
from open_kicad_mcp.kicad.json_file import MISSING, get_at
from open_kicad_mcp.kicad.sandbox import KiCadSandbox, SandboxInstall
from open_kicad_mcp.tools.config import kicad_settings
from tests.fixtures.generator import write_empty_project
from tests.helpers import Tools

ACTIONS = frozenset(
    {"eeschema.InteractiveEdit.properties", "eeschema.InteractiveEdit.mirrorH", "common.Control.x"}
)
COMMON = {
    "api": {"enable_server": False, "interpreter_path": ""},
    "auto_backup": {"enabled": True, "format": 1, "limit_total_size": 104857600},
    "environment": {"vars": None},
    "future": {"kept": [1, 2.5, None]},
}
EESCHEMA = {"appearance": {"show_hidden_pins": False, "zoom": 1.5}, "drawing": {}}


class Processes:
    """Stands in for the machine's process list."""

    def __init__(self) -> None:
        self.rows: list[dict[str, Any]] = []
        self.majors: dict[str | None, int | None] = {}
        self.bases: dict[int, Path] = {}
        #: The config base a fake KiCad uses unless told otherwise: the one under test.
        self.base = Path("/unset")

    def add(self, executable: str | None, major: int | None, base: Path | None = None) -> None:
        pid = 4242 + len(self.rows)
        self.rows.append({"pid": pid, "name": "kicad", "executable": executable})
        self.majors[executable] = major
        self.bases[pid] = base or self.base

    async def major(self, executable: str | None) -> int | None:
        return self.majors[executable]

    def config_base_of(self, pid: int) -> Path:
        return self.bases[pid]


@pytest.fixture
def processes(monkeypatch: pytest.MonkeyPatch) -> Processes:
    fake = Processes()
    monkeypatch.setattr(kicad_settings, "kicad_processes", lambda: fake.rows)
    monkeypatch.setattr(kicad_settings, "config_base_of", fake.config_base_of)
    return fake


@pytest.fixture
def config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, processes: Processes) -> Path:
    for name, value in private_env(tmp_path / "env").items():
        monkeypatch.setenv(name, value)
    assert processes.rows == []
    folder = tmp_path / "env/config"
    processes.base = folder
    for major in (9, 10):
        (folder / f"{major}.0").mkdir()
        for name, body in (("kicad_common", COMMON), ("eeschema", EESCHEMA)):
            (folder / f"{major}.0/{name}.json").write_text(json.dumps(body, indent=2))
    return folder


@pytest.fixture
def tools(
    config: Path, tmp_path: Path, processes: Processes, monkeypatch: pytest.MonkeyPatch
) -> Tools:
    async def actions(*_: object) -> frozenset[str]:
        return ACTIONS

    monkeypatch.setattr(kicad_settings, "program_major", processes.major)
    monkeypatch.setattr(app_settings, "known_actions", actions)
    return Tools(tmp_path, kicad_cli=str(tmp_path / "no-kicad-cli"))


def codes(result: dict[str, Any]) -> set[str]:
    return {w["code"] for w in result.get("warnings", [])}


async def test_scn_sc_inv_cfg_001(tools: Tools, config: Path) -> None:
    result = await tools.ok(
        "get_kicad_settings", file="eeschema", key_path="appearance.show_hidden_pins"
    )
    assert result["value"] is False
    assert result["curated"]["type"] == "boolean"
    assert result["config_dir"] == {
        "path": str(config / "10.0"),
        "source": "env",
        "version": "10.0",
    }
    result = await tools.ok("get_kicad_settings", file="hotkeys")
    assert result["file"]["exists"] is False
    assert result["value"] is None
    (config / "10.0/user.hotkeys").write_text("common.Control.x\tCtrl+X\n")
    result = await tools.ok("get_kicad_settings", file="hotkeys")
    assert result["value"] == ["common.Control.x\tCtrl+X"]
    result = await tools.ok("get_kicad_settings", file="hotkeys", key_path="common.Control.x")
    assert result["value"] == "Ctrl+X"
    error = await tools.fail("get_kicad_settings", file="eeschema", key_path="appearance.nope")
    assert error["kind"] == "not_found"
    result = await tools.ok("get_kicad_settings", file="pcbnew", key_path="nope")
    assert result["file"]["exists"] is False
    assert result["value"] is None
    assert not (config / "10.0/pcbnew.json").exists()


async def test_scn_sc_inv_cfg_002(tools: Tools, config: Path, tmp_path: Path) -> None:
    path = config / "10.0/eeschema.json"
    before = path.read_text()
    result = await tools.ok(
        "set_kicad_settings", file="eeschema", key_path="appearance.show_hidden_pins", value=True
    )
    assert (result["before"], result["after"], result["changed"]) == (False, True, True)
    assert path.read_text() == before.replace(
        '"show_hidden_pins": false', '"show_hidden_pins": true'
    )

    hotkeys = config / "10.0/user.hotkeys"
    hotkeys.write_text("# mine\neeschema.Other.thing\tF5\n")
    edit = "eeschema.InteractiveEdit.properties"
    result = await tools.ok("set_kicad_settings", file="hotkeys", hotkeys={edit: "Ctrl+Shift+E"})
    assert result["conflicts"] == []
    assert hotkeys.read_text() == f"# mine\neeschema.Other.thing\tF5\n{edit}\tCtrl+Shift+E\n"
    shared = tmp_path / "team.hotkeys"
    shared.write_text("eeschema.InteractiveEdit.mirrorH\tCtrl+Shift+E\n")
    result = await tools.ok("set_kicad_settings", file="hotkeys", import_hotkeys=str(shared))
    assert "hotkey_conflict" in codes(result)
    assert result["conflicts"] == [
        {"key": "Ctrl+Shift+E", "actions": ["eeschema.InteractiveEdit.mirrorH", edit]}
    ]
    await tools.ok("set_kicad_settings", file="hotkeys", hotkeys={edit: None})
    assert edit not in hotkeys.read_text()
    for bad in ({"eeschema.No.action": "F1"}, {edit: "Ctrl+"}, {edit: "Hyper+A"}):
        error = await tools.fail("set_kicad_settings", file="hotkeys", hotkeys=bad)
        assert error["kind"] == "invalid_argument", bad


async def test_scn_sc_inv_cfg_003(tools: Tools, config: Path, processes: Processes) -> None:
    processes.add("/opt/ten/kicad", 10)
    args: dict[str, Any] = {"file": "common", "key_path": "api.enable_server", "value": True}
    ten = config / "10.0/kicad_common.json"
    before = ten.read_bytes()
    error = await tools.fail("set_kicad_settings", **args, kicad_version=10)
    assert (error["kind"], error["reason"]) == ("not_permitted", "file_open_in_kicad")
    assert "KiCad 10" in error["hint"]
    assert ten.read_bytes() == before
    await tools.ok("set_kicad_settings", **args, kicad_version=9)
    assert json.loads((config / "9.0/kicad_common.json").read_bytes())["api"]["enable_server"]


async def test_a_kicad_on_another_config_folder_is_no_obstacle(
    tools: Tools, config: Path, processes: Processes, tmp_path: Path
) -> None:
    """The user's own KiCad, on their default config, does not block a private config."""
    processes.add("/opt/ten/kicad", 10, base=tmp_path / "theirs")
    processes.add(None, None, base=tmp_path / "theirs")
    args: dict[str, Any] = {"file": "common", "key_path": "api.enable_server", "value": True}
    await tools.ok("set_kicad_settings", **args, kicad_version=10)
    assert json.loads((config / "10.0/kicad_common.json").read_bytes())["api"]["enable_server"]


@pytest.mark.parametrize("executable", [None, "/somewhere/else/kicad"])
async def test_a_kicad_of_unknown_version_counts_as_the_same(
    tools: Tools, config: Path, processes: Processes, executable: str | None
) -> None:
    processes.add("/opt/nine/kicad", 9)
    processes.add(executable, None)
    for major in (9, 10):
        error = await tools.fail(
            "set_kicad_settings",
            file="common",
            key_path="api.enable_server",
            value=True,
            kicad_version=major,
        )
        assert (error["kind"], error["reason"]) == ("not_permitted", "file_open_in_kicad")
        stored = json.loads((config / f"{major}.0/kicad_common.json").read_bytes())
        assert stored == COMMON


async def test_scn_sc_inv_cfg_004(
    tools: Tools, config: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    libs, stock = tmp_path / "libs", tmp_path / "stock"
    for folder in (libs, stock):
        folder.mkdir()
        (folder / "My.kicad_sym").write_text("(kicad_symbol_lib (version 20251024))")
    monkeypatch.setenv("KICAD10_SYMBOL_DIR", str(stock))
    monkeypatch.setenv("KICAD_STOCK_DATA_HOME", str(stock))
    (config / "10.0/sym-lib-table").write_text(
        "(sym_lib_table (version 7)\n"
        '(lib (name "a")(type "KiCad")(uri "${MY_LIBS}/My.kicad_sym")(options "")(descr ""))\n'
        '(lib (name "b")(type "KiCad")(uri "${KICAD9_SYMBOL_DIR}/My.kicad_sym")'
        '(options "")(descr "")))\n'
    )
    result = await tools.ok(
        "set_kicad_settings", file="common", path_variables={"MY_LIBS": str(libs)}
    )
    assert result["after"] == {"MY_LIBS": str(libs)}
    assert not codes(result)
    read = await tools.ok("get_kicad_settings", file="common", view="path_variables")
    rows = {v["name"]: v for v in read["variables"]}
    assert (rows["MY_LIBS"]["source"], rows["MY_LIBS"]["exists"]) == ("user", True)
    assert rows["KICAD9_SYMBOL_DIR"]["fallback_from"] == "KICAD10_SYMBOL_DIR"
    assert rows["KICAD9_SYMBOL_DIR"]["value"] == str(stock)
    assert rows["KIPRJMOD"]["source"] == "builtin"
    for name in ("KICAD_STOCK_DATA_HOME", "KICAD_CONFIG_HOME"):
        assert rows[name]["source"] == "environment"
        assert rows[name]["exists"]
    listed = await tools.ok("list_symbol_libraries")
    assert {"a", "b"} <= {lib["nickname"] for lib in listed["libraries"]}, listed
    for name in ("KIPRJMOD", "KICAD10_SYMBOL_DIR", "lower"):
        error = await tools.fail("set_kicad_settings", file="common", path_variables={name: "/x"})
        assert error["kind"] == "invalid_argument", name
    result = await tools.ok(
        "set_kicad_settings", file="common", path_variables={"GONE": "/no/such"}
    )
    assert codes(result) == {"path_does_not_exist"}
    await tools.ok(
        "set_kicad_settings", file="common", path_variables={"GONE": None, "MY_LIBS": None}
    )
    stored = json.loads((config / "10.0/kicad_common.json").read_bytes())
    assert stored["environment"]["vars"] == {}
    assert stored["future"] == COMMON["future"]


async def test_scn_sc_inv_cfg_005(tools: Tools) -> None:
    args: dict[str, Any] = {"file": "eeschema", "key_path": "appearance.zoom"}
    error = await tools.fail("set_kicad_settings", **args, value=2)
    assert (error["kind"], error["reason"]) == ("invalid_argument", "unlisted_key")
    error = await tools.fail("set_kicad_settings", **args, value="big", allow_unlisted_key=True)
    assert (error["kind"], error["field"]) == ("invalid_argument", "value")
    result = await tools.ok("set_kicad_settings", **args, value=2, allow_unlisted_key=True)
    assert result["after"] == 2
    args = {"file": "common", "key_path": "common.backup.format", "value": "incremental"}
    error = await tools.fail("set_kicad_settings", **args, kicad_version=9)
    assert (error["kind"], error["required_version"]) == ("unsupported_capability", "10")
    assert error["capability"] == "settings_key:common.auto_backup.format"
    result = await tools.ok("set_kicad_settings", **args, kicad_version=10)
    assert (result["before"], result["after"]) == (1, 0)


async def test_requests_are_checked(tools: Tools, config: Path) -> None:
    before = {p: p.read_bytes() for p in config.rglob("*.json")}
    key: dict[str, Any] = {"file": "common", "key_path": "api.enable_server"}
    for args, field in (
        ({"file": "common"}, "key_path"),
        (key, "value"),
        ({**key, "value": True, "unset": True}, "value"),
        ({**key, "value": "yes"}, "value"),
        ({**key, "value": True, "path_variables": {"A": "x"}}, "path_variables"),
        ({"file": "eeschema", "path_variables": {"A": "x"}}, "file"),
        ({"file": "project_local", "key_path": "a", "value": 1}, "project"),
        ({**key, "value": True, "project": "x"}, "project"),
        ({"file": "common", "key_path": "auto_backup.limit_total_size", "value": -1}, "value"),
        ({"file": "common", "key_path": "a..b", "value": 1}, "key_path"),
    ):
        error = await tools.fail("set_kicad_settings", **args)
        assert (error["kind"], error["field"]) == ("invalid_argument", field), args
    error = await tools.fail(
        "set_kicad_settings", **key, value=True, expected_revision="r1:0000000000000000"
    )
    assert error["kind"] == "conflict"
    assert {p: p.read_bytes() for p in config.rglob("*.json")} == before


async def test_missing_broken_and_outside_files(
    tools: Tools, config: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    args: dict[str, Any] = {
        "file": "pcbnew",
        "key_path": "editing.magnetic_pads",
        "value": "always",
    }
    error = await tools.fail("set_kicad_settings", **args)
    assert error["kind"] == "not_found"
    await tools.ok("set_kicad_settings", **args, create_missing=True)
    path = config / "10.0/pcbnew.json"
    assert json.loads(path.read_bytes()) == {"editing": {"magnetic_pads": 2}}
    await tools.ok(
        "set_kicad_settings", file="pcbnew", key_path="editing.magnetic_pads", unset=True
    )
    assert json.loads(path.read_bytes()) == {"editing": {}}
    path.write_text("{ broken")
    error = await tools.fail("set_kicad_settings", **args)
    assert error["kind"] == "invalid_configuration"
    assert path.read_text() == "{ broken"
    error = await tools.fail("get_kicad_settings", file="pcbnew")
    assert (error["kind"], error["reason"]) == ("invalid_argument", "parse_failed")

    other = Tools(tmp_path / "data", kicad_cli=str(tmp_path / "no-kicad-cli"))
    error = await other.fail(
        "set_kicad_settings", file="common", key_path="api.enable_server", value=True
    )
    assert error["kind"] == "path_not_allowed"


async def test_lengths_and_advanced_settings(tools: Tools, config: Path) -> None:
    result = await tools.ok(
        "set_kicad_settings", file="eeschema", key_path="drawing.default_text_size", value="1.27 mm"
    )
    assert result["after"] == 50
    path = config / "10.0/kicad_advanced"
    path.write_text("# notes\nOther=1\n")
    result = await tools.ok(
        "set_kicad_settings", file="advanced", key_path="EnableAPILogging", value=True
    )
    assert result["after"] == "1"
    assert codes(result) == {"unknown_key_preserved"}
    assert path.read_text() == "# notes\nOther=1\nEnableAPILogging=1\n"


async def test_project_local_settings(tools: Tools, tmp_path: Path, processes: Processes) -> None:
    demo = write_empty_project(tmp_path / "demo", name="demo")
    prl = demo.folder / "demo.kicad_prl"
    prl.write_text(json.dumps({"board": {"active_layer": 0}}, indent=2))
    processes.add("/opt/ten/kicad", 10)  # KiCad may run, as long as it has not this project
    args: dict[str, Any] = {
        "file": "project_local",
        "project": str(demo.project),
        "key_path": "board.active_layer",
        "value": 2,
        "allow_unlisted_key": True,
    }
    await tools.ok("set_kicad_settings", **args)
    assert json.loads(prl.read_bytes()) == {"board": {"active_layer": 2}}
    (demo.folder / "~demo.kicad_pro.lck").write_text("{}")
    error = await tools.fail("set_kicad_settings", **{**args, "value": 3})
    assert (error["kind"], error["reason"]) == ("not_permitted", "file_open_in_kicad")
    assert "Close the project" in error["hint"]


# Real KiCad files -------------------------------------------------------------------------------


def run_cli(install: SandboxInstall, tmp_path: Path) -> None:
    """Any kicad-cli run loads the private settings and writes them back on exit."""
    major = int(install.version.split(".")[0])
    files = write_empty_project(tmp_path / "any", major=major, name="any")
    for kind, layers, path in (
        ("pcb", ("-l", "F.Cu"), files.board),
        ("sch", (), files.schematic),
    ):
        output = str(tmp_path / f"{kind}.pdf")
        command = [str(install.cli), kind, "export", "pdf", *layers, "-o", output, str(path)]
        done = subprocess.run(command, capture_output=True, text=True, timeout=100, check=False)
        assert done.returncode == 0, done.stdout + done.stderr


@pytest.fixture
def real(
    kicad_install: SandboxInstall,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    processes: Processes,
) -> Tools:
    for name, value in private_env(tmp_path / "env").items():
        monkeypatch.setenv(name, value)
    run_cli(kicad_install, tmp_path)
    assert not processes.rows
    processes.base = tmp_path / "env/config"
    return Tools(tmp_path, kicad_cli=str(kicad_install.cli))


@pytest.mark.kicad
async def test_curated_keys_are_what_kicad_writes(
    real: Tools, kicad_install: SandboxInstall
) -> None:
    major = int(kicad_install.version.split(".")[0])
    checked = 0
    for file, keys in CURATED.items():
        result = await real.ok("get_kicad_settings", file=file)
        assert result["file"]["exists"], file
        for name, key in keys.items():
            value = get_at(result["value"], tuple(name.split(".")))
            assert (value is not MISSING) == key.in_version(major), (file, name)
            if value is not MISSING and value is not None:
                assert key.stored(value, name) == value
                checked += 1
    assert checked > 60


@pytest.mark.kicad
async def test_scn_sc_inv_cfg_002_survives_kicad(
    real: Tools, kicad_install: SandboxInstall, tmp_path: Path
) -> None:
    eeschema: dict[str, Any] = {"file": "eeschema", "key_path": "appearance.show_hidden_pins"}
    common: dict[str, Any] = {"file": "common", "key_path": "system.file_history_size"}
    await real.ok("set_kicad_settings", **eeschema, value=True)
    await real.ok("set_kicad_settings", **common, value=17)
    await real.ok("set_kicad_settings", file="common", path_variables={"MY_LIBS": str(tmp_path)})
    edit = "eeschema.InteractiveEdit.properties"
    result = await real.ok("set_kicad_settings", file="hotkeys", hotkeys={edit: "Ctrl+Shift+E"})
    assert not result.get("warnings")  # the installed release was found and knows the action
    error = await real.fail("set_kicad_settings", file="hotkeys", hotkeys={"eeschema.A.b": "F1"})
    assert error["reason"] == "unknown_action"
    run_cli(kicad_install, tmp_path)
    assert (await real.ok("get_kicad_settings", **eeschema))["value"] is True
    assert (await real.ok("get_kicad_settings", **common))["value"] == 17
    read = await real.ok("get_kicad_settings", file="common", key_path="environment.vars")
    assert read["value"]["MY_LIBS"] == str(tmp_path)
    read = await real.ok("get_kicad_settings", file="hotkeys", key_path=edit)
    assert read["value"].split("\t")[0] == "Ctrl+Shift+E"


@pytest.mark.kicad
async def test_scn_sc_inv_cfg_003_real_programs(
    real: Tools, kicad_install: SandboxInstall, processes: Processes
) -> None:
    """The release of a program is read from the installation that it belongs to."""
    major = int(kicad_install.version.split(".")[0])
    processes.rows.append({"pid": 1, "name": "pcbnew", "executable": str(kicad_install.editor)})
    processes.bases[1] = processes.base
    args: dict[str, Any] = {"file": "common", "key_path": "api.enable_server", "value": True}
    error = await real.fail("set_kicad_settings", **args)
    assert error["reason"] == "file_open_in_kicad"
    assert f"KiCad {major}" in error["message"]
    await real.ok("set_kicad_settings", **args, kicad_version=19 - major, create_missing=True)


@pytest.mark.kicad
async def test_kicad_seen_only_through_its_api(
    config: Path, kicad_sandbox: KiCadSandbox, tmp_path: Path
) -> None:
    tools = Tools(tmp_path, kicad_cli=str(kicad_sandbox.install.cli))
    major = int(kicad_sandbox.install.version.split(".")[0])
    args: dict[str, Any] = {"file": "common", "key_path": "api.enable_server", "value": True}
    error = await tools.fail("set_kicad_settings", **args, kicad_version=major)
    assert error["reason"] == "file_open_in_kicad"
    await tools.ok("set_kicad_settings", **args, kicad_version=19 - major)


def test_key_descriptions() -> None:
    key = Key(int, "Size.", (10,), minimum=1, unit="mil")
    assert key.to_dict() == {
        "type": "integer",
        "versions": [10],
        "description": "Size.",
        "minimum": 1,
        "unit": "mil",
    }
    assert key.in_version(11)
    assert not key.in_version(9)
