# SPDX-License-Identifier: Apache-2.0
"""Net classes, net colours and the net table."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

import pytest
from kipy.board import Board

from open_kicad_mcp.kicad.ipc import KiCadIpc, SeenLiveLatch, resolve_endpoint
from open_kicad_mcp.kicad.netclasses import NetClasses, read_project
from open_kicad_mcp.kicad.sandbox import SandboxInstall
from tests.helpers import Tools

from .boards import Maker, f_r2
from .kicad import drc

DEFAULT = {"name": "Default", "priority": 2147483647, "track_width": 0.2, "clearance": 0.2}


def settings(board: Path) -> dict[str, Any]:
    return json.loads(board.with_suffix(".kicad_pro").read_text())["net_settings"]


def stored(board: Path, name: str) -> dict[str, Any]:
    (found,) = [c for c in settings(board)["classes"] if c["name"] == name]
    return found


def digest(board: Path) -> list[str]:
    files = sorted(p for p in board.parent.glob(f"{board.stem}.*") if p.is_file())
    return [hashlib.sha256(p.read_bytes()).hexdigest() for p in files]


# add_net ----------------------------------------------------------------------------------------


async def test_scn_rte_001_add_net(tmp_path: Path) -> None:
    board = f_r2(9).write(tmp_path)
    tools = Tools(tmp_path)
    codes = {r["netcode"] for r in (await tools.ok("list_nets", board=str(board)))["nets"]}
    body = await tools.ok("add_net", board=str(board), net="VCC")
    assert (body["created"], body["netcode"]) == (True, max(codes) + 1)
    assert f'(net {body["netcode"]} "VCC")' in board.read_text()
    again = await tools.ok("add_net", board=str(board), net="VCC")
    assert (again["created"], again["netcode"]) == (False, body["netcode"])
    assert (again["changed"], again["revision"]) == (False, body["revision"])


async def test_add_net_with_class(tmp_path: Path) -> None:
    board = f_r2(9).write(tmp_path)
    tools, before = Tools(tmp_path), digest(board)
    error = await tools.fail("add_net", board=str(board), net="VCC", netclass="Nope")
    assert (error["kind"], digest(board)) == ("not_found", before)
    await tools.ok("create_netclass", board=str(board), name="Power")
    body = await tools.ok("add_net", board=str(board), net="VCC", netclass="Power")
    assert body["netclass_assignment"]["results"][0]["assigned"] is True
    assert body["outcome"] is None


async def test_scn_rte_002_add_net_kicad_10(tmp_path: Path) -> None:
    board = f_r2().write(tmp_path)
    before = digest(board)
    error = await Tools(tmp_path).fail("add_net", board=str(board), net="VCC")
    assert (error["kind"], error["capability"]) == ("unsupported_capability", "board_net_table")
    assert digest(board) == before


# Classes ----------------------------------------------------------------------------------------


async def test_scn_rte_030_create_and_get(tools: Tools, r2: Path) -> None:
    before = r2.read_bytes()
    args = {"board": str(r2), "name": "Power"}
    body = await tools.ok("create_netclass", **args, track_width=0.5)
    assert (body["created"], body["netclass"]["priority"]) == (True, 0)
    body = await tools.ok("create_netclass", **args, clearance=0.3, nets=["GND", "NOPE"])
    assert (body["created"], body["nets_assigned"]) == (False, ["GND"])
    assert body["nets_not_assigned"] == [{"net": "NOPE", "reason": "not_on_board"}]
    want = {"name": "Power", "priority": 0, "track_width": 0.5, "clearance": 0.3}
    assert stored(r2, "Power") == want
    again = await tools.ok("create_netclass", **args, clearance=0.3)
    assert (again["changed"], again["revision"]) == (False, body["revision"])
    assert r2.read_bytes() == before
    found = await tools.ok("get_netclasses", project=str(r2.with_suffix(".kicad_pro")))
    rows = {row["name"]: row for row in found["netclasses"]}
    power = rows["Power"]
    assert (power["track_width"], power["clearance"], power["via_diameter"]) == (0.5, 0.3, 0.6)
    assert {"via_diameter", "via_drill", "diff_pair_gap"} <= set(power["inherits"])
    assert (power["matched_nets"], power["patterns"]) == (["GND"], ["GND"])
    assert "+3V3" in rows["Default"]["matched_nets"]
    assert found["nets_on_board"] == 7
    second = await tools.ok("create_netclass", board=str(r2), name="HV")
    assert second["netclass"]["priority"] == 1
    error = await tools.fail("create_netclass", **args, via_drill=0.7)
    assert error["reason"] == "drill_too_large"
    error = await tools.fail("create_netclass", **args, clearance=1, expected_revision="r1:0")
    assert error["kind"] == "conflict"


async def test_scn_rte_031_default_completion(tmp_path: Path) -> None:
    board = f_r2().write(tmp_path, classes=[{**DEFAULT, "track_width": 0.33}])
    await Tools(tmp_path).ok("create_netclass", board=str(board), name="Default")
    default = stored(board, "Default")
    assert (default["diff_pair_gap"], default["track_width"]) == (0.25, 0.33)
    assert (default["wire_width"], default["priority"]) == (6, 2147483647)


async def test_scn_rte_032_orphans(tmp_path: Path) -> None:
    ghost = {"netclass": "Ghost", "pattern": "GND"}
    usb = {"netclass": "Power", "pattern": "USB_*"}
    board = f_r2().write(
        tmp_path,
        classes=[DEFAULT, {"name": "Power", "priority": 0}],
        netclass_patterns=[ghost, usb],
    )
    tools = Tools(tmp_path)
    body = await tools.ok("get_netclasses", board=str(board))
    assert (body["orphan_patterns"], body["unmatched_patterns"]) == ([ghost], [usb])
    assert "via_drill" in body["netclasses"][0]["missing_fields"]
    body = await tools.ok("get_netclasses", board=str(board), include_nets=False)
    assert (body["unmatched_patterns"], body["nets_on_board"]) == (None, None)


async def test_scn_rte_033_assign(tools: Tools, r2: Path) -> None:
    for name in ("Power", "HV"):
        await tools.ok("create_netclass", board=str(r2), name=name)

    async def assign(net: str, netclass: str, **more: Any) -> dict[str, Any]:
        args = {"board": str(r2), "net": net, "netclass": netclass, **more}
        return await tools.ok("assign_net_to_class", **args)

    body = await assign("GND", "Power")
    assert body["results"][0]["previous_class"] is None
    again = await assign("GND", "Power")
    assert (again["changed"], again["results"][0]["already_assigned"]) == (False, True)
    body = await assign("GND", "HV")
    assert body["results"][0]["previous_class"] == "Power"
    assert settings(r2)["netclass_patterns"] == [{"netclass": "HV", "pattern": "GND"}]
    body = await assign("SDA", "Power")
    assert body["results"][0]["net"] == "/SDA"
    assert "net_resolved" in [w["code"] for w in body["warnings"]]
    before = digest(r2)
    for args in (
        {"net": "GND", "netclass": "Nope"},
        {"net": "NEW_NET", "netclass": "Power"},
        {"nets": ["N1", "NEW_NET"], "netclass": "Power"},
    ):
        error = await tools.fail("assign_net_to_class", board=str(r2), **args)
        assert error["kind"] == "not_found"
    assert digest(r2) == before
    body = await assign("NEW_NET", "Power", allow_absent_net=True)
    assert body["results"][0]["assigned"] is True


async def test_scn_rte_034_escaping(tmp_path: Path) -> None:
    made = Maker(nets=())
    for i, net in enumerate(("HV+", "HV", "~{RESET}")):
        made.track(net, (5, 5 + i), (9, 5 + i))
    board = str(made.write(tmp_path, classes=[DEFAULT, {"name": "P", "priority": 0}]))
    tools = Tools(tmp_path)
    nets = ["HV+", "~{RESET}"]
    body = await tools.ok("assign_net_to_class", board=board, nets=nets, netclass="P")
    assert [r["pattern"] for r in body["results"]] == [r"HV\+", "~[{]RESET[}]"]
    found = await tools.ok("get_netclasses", board=board)
    assert found["netclasses"][1]["matched_nets"] == nets


async def test_explicit_assignment_warns(tmp_path: Path) -> None:
    board = f_r2().write(
        tmp_path,
        classes=[DEFAULT, {"name": "P", "priority": 0}, {"name": "S", "priority": 1}],
        netclass_assignments={"GND": ["S"]},
    )
    body = await Tools(tmp_path).ok(
        "assign_net_to_class", board=str(board), net="GND", netclass="P"
    )
    assert [w["code"] for w in body["warnings"]] == ["explicit_assignment_differs"]


async def test_scn_rte_035_net_color(tools: Tools, r2: Path) -> None:
    args = {"board": str(r2), "net": "GND"}
    project = r2.with_suffix(".kicad_pro")
    project.write_text(project.read_text().replace('"meta": {', '"net_colors": null,"meta": {', 1))
    body = await tools.ok("set_net_color", **args, color="#FF7D00")
    assert body["color"] == settings(r2)["net_colors"]["GND"] == "rgb(255, 125, 0)"
    body = await tools.ok("set_net_color", **args, clear=True)
    assert (body["color"], settings(r2)["net_colors"]) == (None, {})
    assert (await tools.ok("set_net_color", **args, clear=True))["changed"] is False
    for change in ({"color": "orange"}, {}, {"color": "#FF7D00", "clear": True}):
        assert (await tools.fail("set_net_color", **args, **change))["kind"] == "invalid_argument"
    project.unlink()
    assert (await tools.fail("set_net_color", **args, clear=True))["kind"] == "not_found"


async def test_project_text_is_kept(tools: Tools, r2: Path) -> None:
    """Only net_settings changes, and the rest keeps its order."""
    project = r2.with_suffix(".kicad_pro")
    before = project.read_text()
    await tools.ok("create_netclass", board=str(r2), name="Power")
    after = project.read_text()
    assert list(json.loads(after)) == list(json.loads(before))
    assert after.replace(
        ',\n      {\n        "name": "Power",\n        "priority": 0\n      }', ""
    ) == (before)


async def test_scn_inv_rte_024_style_and_profile(tmp_path: Path) -> None:
    board = f_r2().write(tmp_path)
    project = board.with_suffix(".kicad_pro")
    content = json.loads(project.read_text())
    rows = [{"profile_name": "HS50"}]
    content["tuning_profiles"] = {"tuning_profiles_impedance_geometric": rows}
    project.write_text(json.dumps(content))
    tools = Tools(tmp_path)
    args: dict[str, Any] = {
        "board": str(board),
        "name": "HS",
        "schematic": {"wire_width": 0.3048, "color": "#FF0000", "line_style": "dash"},
        "pcb_color": "#00FF0080",
        "tuning_profile": "HS50",
    }
    body = await tools.ok("create_netclass", **args)
    assert body["netclass"]["schematic"] == {
        "wire_width": 0.3048,
        "bus_width": 0.3048,
        "color": "rgb(255, 0, 0)",
        "line_style": "dash",
    }
    row = stored(board, "HS")
    assert (row["wire_width"], row["line_style"]) == (12, 1)
    assert (row["pcb_color"], row["tuning_profile"]) == ("rgba(0, 255, 0, 0.502)", "HS50")
    body = await tools.ok("create_netclass", **{**args, "schematic": {"wire_width": 0.3}})
    assert [w["code"] for w in body["warnings"]] == ["rounded_to_mils"]
    error = await tools.fail("create_netclass", **{**args, "tuning_profile": "Nope"})
    assert error["kind"] == "not_found"
    old = f_r2(9).write(tmp_path / "nine")
    error = await tools.fail("create_netclass", **{**args, "board": str(old)})
    assert (error["capability"], error["required_version"]) == ("fmt_tuning_profile", "10")


async def test_scn_inv_rte_025_patterns(tmp_path: Path) -> None:
    made = Maker(nets=())
    for i, net in enumerate(("SIG1", "SIG2", "GND")):
        made.track(net, (5, 5 + i), (9, 5 + i))
    board = str(made.write(tmp_path, classes=[DEFAULT, {"name": "POWER", "priority": 0}]))
    tools = Tools(tmp_path)
    args = {"board": board, "netclass": "POWER"}
    body = await tools.ok("assign_net_to_class", **args, pattern="SIG*")
    assert body["matched_nets"] == ["SIG1", "SIG2"]
    body = await tools.ok("assign_net_to_class", **args, pattern="^SIG[0-9]$", pattern_kind="regex")
    assert body["matched_nets"] == ["SIG1", "SIG2"]
    assert body["patterns"] == [{"netclass": "POWER", "pattern": "^SIG[0-9]$"}]
    error = await tools.fail("assign_net_to_class", **args, pattern="(", pattern_kind="regex")
    assert error["reason"] == "invalid_regex"
    error = await tools.fail("assign_net_to_class", **args, pattern="SIG[12]")
    assert error["reason"] == "not_a_wildcard"
    body = await tools.ok("assign_net_to_class", **args, pattern="XYZ*")
    assert [w["code"] for w in body["warnings"]] == ["pattern_matches_nothing"]
    await tools.ok("create_netclass", board=board, name="B")
    args["netclass"] = "B"
    await tools.ok("assign_net_to_class", **args, pattern="SIG*", replace_existing=True)
    stored_rows = settings(Path(board))["netclass_patterns"]
    assert [r["netclass"] for r in stored_rows if r["pattern"] == "SIG*"] == ["B"]


# With KiCad -------------------------------------------------------------------------------------

NETS = ("GND", "GND2", "+3V3", "HV+", "HVV", "~{RESET}", "A.B", "AxB", "/sub/D1", "BUS[3]", "US$")
PATTERNS = (
    ("P0", "GND"),
    ("P1", "+*"),
    ("P2", r"HV\+"),
    ("P3", "~[{]RESET[}]"),
    ("P4", r"A\.B"),
    ("P5", "/sub/*"),
    ("P6", r"BUS\[3\]"),
    ("P7", "US[$]"),
    ("P8", "A.B"),
    ("P9", "ND"),
    ("P10", "^.*[0-9]$"),
)


@pytest.mark.kicad
async def test_kicad_agrees_on_classes(kicad_install: SandboxInstall, tmp_path: Path) -> None:
    """A rule per class makes KiCad's DRC report every track whose net is in the class."""
    made = Maker(int(kicad_install.version.split(".")[0]), NETS)
    tracks = {made.track(net, (5, 5 + i), (9, 5 + i)): net for i, net in enumerate(NETS)}
    board = made.write(
        tmp_path,
        classes=[DEFAULT, *({"name": name, "priority": 0} for name, _ in PATTERNS)],
        netclass_patterns=[{"netclass": name, "pattern": text} for name, text in PATTERNS],
    )
    ours = NetClasses(read_project(board.with_suffix(".kicad_pro"))[0])
    for name, text in PATTERNS:
        rule = f"(version 1)\n(rule r (condition \"A.hasNetclass('{name}')\")"
        rules = f"{rule} (constraint track_width (min 9mm)))\n"
        board.with_suffix(".kicad_dru").write_text(rules)
        found = await drc(kicad_install, board, tmp_path / name)
        theirs = {tracks[i.uuid or ""] for v in found if v.rule == "track_width" for i in v.items}
        mine = {net for net in NETS if name in [c["name"] for c in ours.classes_of(net)]}
        assert theirs == mine, text


def release(install: SandboxInstall) -> tuple[int, ...]:
    return tuple(int(n) for n in install.version.split("."))


@pytest.mark.kicad
async def test_scn_inv_rte_026_open_files(live_r2: Path, kicad_install: SandboxInstall) -> None:
    """Neither the board nor its project is written while KiCad has the board open."""
    tools, before = Tools(live_r2.parent), digest(live_r2)
    calls: list[tuple[str, dict[str, Any]]] = [
        ("assign_net_to_class", {"net": "GND", "netclass": "Default"}),
        ("set_net_color", {"net": "GND", "color": "#FF0000"}),
        # Microvia sizes are not in KiCad's API, so this stays refused on every release.
        ("create_netclass", {"name": "Power", "microvia_drill": 0.1}),
    ]
    if release(kicad_install) < (10, 0, 9):
        # Saving after SetNetClasses hung KiCad 10.0.6 (docs/decision-log.md, 2026-12-19).
        calls.append(("create_netclass", {"name": "Power"}))
    for name, args in calls:
        error = await tools.fail(name, board=str(live_r2), **args)
        assert (error["kind"], error["reason"]) == ("not_permitted", "file_open_in_kicad"), name
        assert error["path"].startswith(str(live_r2.with_suffix("")))
    # A KiCad 10 board has no net table, open or closed, so add_net says that instead.
    error = await tools.fail("add_net", board=str(live_r2), net="VCC")
    assert (error["kind"], error["capability"]) == ("unsupported_capability", "board_net_table")
    assert digest(live_r2) == before


@pytest.mark.kicad
async def test_create_netclass_live(
    live_r2: Path, kicad_install: SandboxInstall, tmp_path: Path
) -> None:
    """KiCad 10.0.9 and later take a class into the open project; a save writes it."""
    if release(kicad_install) < (10, 0, 9):
        pytest.skip(f"KiCad {kicad_install.version} refuses live net classes (see the test above)")
    tools, before = Tools(tmp_path, allowed_roots=(tmp_path, live_r2.parent)), digest(live_r2)
    args: dict[str, Any] = {
        "board": str(live_r2),
        "name": "LiveHS",
        "clearance": 0.15,
        "track_width": 0.3,
        "via_diameter": 0.7,
        "via_drill": 0.35,
        "diff_pair_width": 0.21,
        "diff_pair_gap": 0.26,
        "diff_pair_via_gap": 0.31,
        "pcb_color": "#00FF0080",
        "schematic": {"wire_width": 0.3048, "bus_width": 0.381, "color": "#FF0000"},
    }
    body = await tools.ok("create_netclass", **args)
    assert (body["source"], body["created"], body["changed"]) == ("live", True, True)
    assert digest(live_r2) == before
    # A second call edits the class in KiCad, and one that changes nothing sends nothing.
    body = await tools.ok("create_netclass", board=str(live_r2), name="LiveHS", track_width=0.32)
    assert (body["created"], body["netclass"]["track_width"]) == (False, 0.32)
    assert body["netclass"]["clearance"] == 0.15
    again = await tools.ok("create_netclass", board=str(live_r2), name="LiveHS", track_width=0.32)
    assert (again["changed"], again["revision"]) == (False, body["revision"])
    assert digest(live_r2) == before
    # Checks and exports of the open board leave the project alone, though KiCad's project now
    # holds an unsaved class (KiCad's own save-a-copy would write it into the .kicad_pro).
    drc = await tools.ok("run_drc", board=str(live_r2))
    assert drc["checked_source"] == "live_copy"
    gerbers = await tools.ok("export_gerbers", board=str(live_r2), output=str(tmp_path / "g"))
    assert gerbers["checked_source"] == "live_copy"
    assert digest(live_r2) == before
    # A copy with the project shows what a save in KiCad would write.
    client = KiCadIpc(resolve_endpoint(), latch=SeenLiveLatch())
    (document,) = await client.open_documents("pcb")
    copy = tmp_path / "copy" / "copy.kicad_pcb"
    copy.parent.mkdir()
    await client.call(lambda c: Board(c, document.specifier).save_as(str(copy), overwrite=True))
    await client.close()
    saved = settings(copy)
    (row,) = [c for c in saved["classes"] if c["name"] == "LiveHS"]
    assert row["track_width"] == 0.32
    assert (row["clearance"], row["via_diameter"], row["via_drill"]) == (0.15, 0.7, 0.35)
    assert (row["diff_pair_width"], row["diff_pair_gap"], row["diff_pair_via_gap"]) == (
        0.21,
        0.26,
        0.31,
    )
    assert (row["wire_width"], row["bus_width"]) == (12, 15)
    assert (row["pcb_color"], row["schematic_color"]) == (
        "rgba(0, 255, 0, 0.502)",
        "rgb(255, 0, 0)",
    )
    # Measured on 10.0.9: a copy that includes the project also rewrites the project's own
    # .kicad_pro from KiCad's settings, so the class reaches the file (docs/decision-log.md, L1).
    assert "LiveHS" in {c["name"] for c in settings(live_r2)["classes"]}
