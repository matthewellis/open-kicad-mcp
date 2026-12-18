# SPDX-License-Identifier: Apache-2.0
"""Which net class a net has, and the sizes it gives."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from open_kicad_mcp.errors import OkmError
from open_kicad_mcp.kicad.netclasses import (
    NetClasses,
    exact_pattern,
    known_forms,
    pattern_matches,
    pick_size,
    read_project,
    size_source,
)
from open_kicad_mcp.kicad.sandbox import SandboxInstall
from tests.tools.export_manufacturing.conftest import private_tools
from tests.tools.export_manufacturing.fixtures import edit_project
from tests.tools.verification.fixtures import write_pair_project


def classes(**settings: Any) -> NetClasses:
    return NetClasses({"net_settings": settings})


SETTINGS: dict[str, Any] = {
    "classes": [
        {"name": "Default", "priority": 2147483647, "track_width": 0.2, "via_drill": 0.3},
        {"name": "Power", "priority": 1, "track_width": 0.5, "clearance": 0.3},
        {"name": "HV", "priority": 0, "clearance": 1.0},
    ],
    "netclass_patterns": [
        {"netclass": "Power", "pattern": "+*"},
        {"netclass": "HV", "pattern": r"\+3V[0-9]"},
        {"netclass": "Ghost", "pattern": "GND"},
    ],
    "netclass_assignments": {"VIN": ["HV"], "AUX": "Power", "NONE": None},
}


def test_resolution() -> None:
    """Each setting comes from the most important class that has it (A-RTE-09)."""
    found = classes(**SETTINGS)
    assert found.effective_name("+3V3") == "HV,Power"
    assert found.effective_name("+12V") == "Power"
    assert (found.effective_name("VIN"), found.effective_name("AUX")) == ("HV", "Power")
    assert found.effective_name("GND") == "Default"
    assert found.setting("+3V3", "clearance").value == 1.0
    width = pick_size(found, "+3V3", "track_width", None)
    assert (width.value, width.source) == (0.5, "netclass:Power")
    drill = pick_size(found, "+3V3", "via_drill", None)
    assert (drill.value, drill.source) == (0.3, "netclass:Default")
    hole = pick_size(found, "+3V3", "via_diameter", None)
    assert (hole.value, hole.source) == (0.8, "fallback")
    given = pick_size(found, "+3V3", "track_width", 0.1)
    assert (given.value, given.source) == (0.1, "explicit")
    assert size_source([given, drill]) == "netclass:Default"
    assert size_source([given]) == "explicit"


def test_no_project(tmp_path: Path) -> None:
    found = NetClasses.of_board(tmp_path / "none.kicad_pcb")
    assert found.effective_name("GND") is None
    assert pick_size(found, "GND", "track_width", None).source == "fallback"


@pytest.mark.parametrize(
    "net", ["GND", "HV+", "~{RESET}", "A.B", "BUS[3]", "/a/b-c", "US$", "X(1)|Y", "a\\b", "A^*?"]
)
def test_exact_pattern(net: str) -> None:
    """The pattern matches its own net and none of its neighbours (A-RTE-10)."""
    pattern = exact_pattern(net)
    assert pattern_matches(pattern, net)
    assert pattern in known_forms(net)
    others = [net + "x", "x" + net, net[:-1], net.replace("+", ""), net.replace(".", "x"), "BUS3"]
    assert not any(pattern_matches(pattern, other) for other in others if other != net)


def test_escapes() -> None:
    assert exact_pattern("HV+") == r"HV\+"
    assert exact_pattern("~{RESET}") == "~[{]RESET[}]"


@pytest.mark.parametrize("text", ["{", "[]", '{"net_settings": []}'])
def test_malformed_project(tmp_path: Path, text: str) -> None:
    path = tmp_path / "p.kicad_pro"
    path.write_text(text)
    with pytest.raises(OkmError) as error:
        read_project(path)
    assert error.value.reason == "parse_failed"
    assert json.dumps(error.value.to_dict())


def test_clearance_without_a_project_and_of_zero() -> None:
    """Every setting has a fallback, and a clearance of 0 is a value, not a gap."""
    nothing = NetClasses({})
    assert (nothing.setting("A", "clearance").value, nothing.setting("A", "clearance").source) == (
        0.2,
        "fallback",
    )
    zero = classes(
        classes=[
            {"name": "Default", "clearance": 0.2},
            {"name": "Z", "priority": 0, "clearance": 0},
        ],
        netclass_patterns=[{"netclass": "Z", "pattern": "B"}],
    )
    assert (zero.setting("B", "clearance").value, zero.setting("B", "clearance").source) == (
        0,
        "netclass:Z",
    )
    width = classes(classes=[{"name": "Default", "track_width": 0}])
    assert width.setting("B", "track_width").source == "fallback"


@pytest.mark.kicad
async def test_kicad_takes_a_clearance_of_zero(
    kicad_install: SandboxInstall, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """KiCad's DRC agrees that a class clearance of 0 asks for no gap at all."""
    tools = private_tools(kicad_install, tmp_path, monkeypatch)
    project = write_pair_project(tmp_path / "p", major=tools.major, gap=0.05, rules=None)

    def zero(data: dict[str, Any]) -> None:
        data["net_settings"]["classes"][1]["clearance"] = 0
        data["net_settings"]["classes"][0]["clearance"] = 0
        data["board"]["design_settings"]["rules"]["min_clearance"] = 0

    edit_project(project, zero)
    found = NetClasses(read_project(project.project)[0])
    assert found.setting("B", "clearance").value == 0
    drc = await tools.ok("run_drc", board=str(project.board))
    assert "clearance" not in drc["by_rule"], drc["by_rule"]


#: A KiCad 10 tuning profile in the form KiCad 10.0.6 writes it.
PROFILE = {
    "profile_name": "HS50",
    "type": 0,
    "target_impedance": 50.0,
    "enable_time_domain_tuning": True,
    "via_prop_delay": 0,
    "layer_entries": [],
    "via_overrides": [],
}


def test_blank_project_net_settings_version() -> None:
    from open_kicad_mcp.kicad.documents import blank_project

    def version(major: int) -> int:
        return json.loads(blank_project("p", major=major))["net_settings"]["meta"]["version"]

    assert (version(9), version(10)) == (4, 5)


def test_tuning_profile_settles_version_4() -> None:
    old = classes(classes=[{"name": "HS", "tuning_profile": "HS50"}], meta={"version": 4})
    assert old.settle_version()
    assert old.project["net_settings"]["meta"]["version"] == 5
    plain = classes(classes=[{"name": "HS", "tuning_profile": ""}], meta={"version": 4})
    assert not plain.settle_version()


async def test_create_netclass_upgrades_version_4(tmp_path: Path) -> None:
    from tests.helpers import Tools
    from tests.tools.routing.boards import f_r2

    board = f_r2().write(tmp_path)
    project = board.with_suffix(".kicad_pro")
    content = json.loads(project.read_text())
    content["net_settings"]["meta"]["version"] = 4
    content["tuning_profiles"] = {"tuning_profiles_impedance_geometric": [PROFILE]}
    project.write_text(json.dumps(content))
    body = await Tools(tmp_path).ok(
        "create_netclass", board=str(board), name="HS", tuning_profile="HS50"
    )
    assert [w["code"] for w in body["warnings"]] == ["net_settings_upgraded"]
    assert json.loads(project.read_text())["net_settings"]["meta"]["version"] == 5


@pytest.mark.kicad
def test_kicad_10_keeps_a_net_class_tuning_profile(
    kicad_install: SandboxInstall, tmp_path: Path
) -> None:
    """Regression: KiCad 10 saving the project keeps what blank_project and we write."""
    import time

    from kipy import KiCad

    from open_kicad_mcp.kicad.sandbox import KiCadSandbox, SandboxUnavailable
    from tests.tools.routing.boards import f_r2

    if not kicad_install.version.startswith("10."):
        pytest.skip("tuning profiles need KiCad 10")
    board = f_r2(10).write(tmp_path / "src")
    project = board.with_suffix(".kicad_pro")
    content = json.loads(project.read_text())
    content["tuning_profiles"] = {"tuning_profiles_impedance_geometric": [PROFILE]}
    content["net_settings"]["classes"].append(
        {"name": "HS", "priority": 0, "tuning_profile": "HS50"}
    )
    project.write_text(json.dumps(content))
    sandbox = KiCadSandbox(kicad_install, board)
    try:
        sandbox.start()
        kicad = KiCad(socket_path=sandbox.endpoint, timeout_ms=30000)
        deadline = time.monotonic() + 60
        while True:
            try:
                live = kicad.get_board()
                break
            except Exception:
                if time.monotonic() > deadline:
                    raise
                time.sleep(0.3)
        live.save()
        saved = json.loads((sandbox.project_dir / project.name).read_text())
    except SandboxUnavailable as exc:
        pytest.skip(str(exc))
    finally:
        sandbox.stop()
    assert saved["net_settings"]["meta"]["version"] == 5
    found = {c["name"]: c.get("tuning_profile") for c in saved["net_settings"]["classes"]}
    assert found["HS"] == "HS50"
    profiles = saved["tuning_profiles"]["tuning_profiles_impedance_geometric"]
    assert [p["profile_name"] for p in profiles] == ["HS50"]
