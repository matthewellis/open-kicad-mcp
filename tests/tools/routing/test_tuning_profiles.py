# SPDX-License-Identifier: Apache-2.0
"""set_tuning_profile (SC-INV-RTE-012), and KiCad 10 keeping what it writes."""

from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any

import pytest

from open_kicad_mcp.kicad.formats import inspect_file
from open_kicad_mcp.kicad.sandbox import KiCadSandbox, SandboxInstall, SandboxUnavailable
from open_kicad_mcp.kicad.sexpr import parse
from open_kicad_mcp.tools.calculators.line_models import microstrip, stripline
from tests.helpers import Tools

from .boards import f_r2
from .test_tracks import Scenario

STACKUP = b"""(stackup
  (layer "F.Cu" (type "copper") (thickness 0.035))
  (layer "dielectric 1" (type "prepreg") (thickness 0.2) (material "FR4") (epsilon_r 4.3)
    (loss_tangent 0.02))
  (layer "In1.Cu" (type "copper") (thickness 0.035))
  (layer "dielectric 2" (type "core") (thickness 1.0) (material "FR4") (epsilon_r 4.5)
    (loss_tangent 0.02))
  (layer "In2.Cu" (type "copper") (thickness 0.035))
  (layer "dielectric 3" (type "prepreg") (thickness 0.2) (material "FR4") (epsilon_r 4.3)
    (loss_tangent 0.02))
  (layer "B.Cu" (type "copper") (thickness 0.035))
  (copper_finish "None") (dielectric_constraints no))"""

HS50: dict[str, Any] = {
    "action": "upsert",
    "name": "HS50",
    "target_impedance": 50,
    "layers": [{"layer": "F.Cu"}, {"layer": "In1.Cu"}],
    "compute_from_stackup": "width_and_delay",
}


def four_layers(folder: Path, stackup: bool = True) -> Path:
    made = f_r2(10, copper=4)
    if stackup:
        setup = made.root.find("setup")
        assert setup is not None
        setup.insert(1, parse(STACKUP).root)
    return made.write(folder)


def stored(board: Path) -> list[dict[str, Any]]:
    project = json.loads(board.with_suffix(".kicad_pro").read_text())
    return project["tuning_profiles"]["tuning_profiles_impedance_geometric"]


async def test_sc_inv_rte_012_tuning_profiles(tools: Tools, tmp_path: Path) -> None:
    board = four_layers(tmp_path)
    body = await tools.ok("set_tuning_profile", board=str(board), **HS50)
    outer, inner = body["profile"]["layers"]
    assert (outer["model"], inner["model"]) == ("microstrip", "stripline")
    assert outer["computed"] == inner["computed"] == ["width", "delay_ps_per_mm"]
    assert microstrip(outer["width"], 0.2, 0.035, 4.3).z == pytest.approx(50, rel=0.01)
    assert stripline(inner["width"], 1.235, 0.035, 4.4).z == pytest.approx(50, rel=0.01)
    assert (outer["top_reference"], outer["bottom_reference"]) == (None, "In1.Cu")
    assert (inner["top_reference"], inner["bottom_reference"]) == ("F.Cu", "In2.Cu")
    # A stripline is wholly in its dielectric: about 7 ps/mm; a microstrip is faster.
    assert inner["delay_ps_per_mm"] == pytest.approx(4.4**0.5 / 0.299792458, rel=0.001)
    assert 5 < outer["delay_ps_per_mm"] < inner["delay_ps_per_mm"]
    assert "impedance_approximate" in [w["code"] for w in body["warnings"]]
    (profile,) = stored(board)
    assert set(profile) == {
        "profile_name", "type", "target_impedance", "enable_time_domain_tuning",
        "via_prop_delay", "layer_entries", "via_overrides",
    }  # fmt: skip
    entry = profile["layer_entries"][0]
    assert entry["width"] == round(outer["width"] * 1e6)
    assert entry["delay"] == round(outer["delay_ps_per_mm"] * 1e6)
    assert entry["top_reference_layer"] == "UNDEFINED"
    assert profile["type"] == 0
    again = await tools.ok("set_tuning_profile", board=str(board), **HS50)
    assert again["changed"] is False

    await tools.ok("create_netclass", board=str(board), name="HS", tuning_profile="HS50")
    delete = {"action": "delete", "name": "HS50"}
    error = await tools.fail("set_tuning_profile", board=str(board), **delete)
    assert (error["kind"], error["reason"]) == ("plan_blocked", "profile_in_use")
    body = await tools.ok("set_tuning_profile", board=str(board), **delete, force=True)
    assert body["cleared_netclasses"] == ["HS"]
    assert stored(board) == []
    error = await tools.fail("set_tuning_profile", board=str(board), **delete)
    assert error["kind"] == "not_found"


async def test_given_values_and_refusals(tools: Tools, tmp_path: Path) -> None:
    board = four_layers(tmp_path)
    args: dict[str, Any] = {
        "action": "upsert",
        "name": "USB",
        "kind": "differential",
        "target_impedance": 90,
        "layers": [{"layer": "F.Cu", "width": 0.2, "gap": 0.15, "delay_ps_per_mm": 6.1}],
        "via_delays": [{"from_layer": "F.Cu", "to_layer": "B.Cu", "delay_ps": 9}],
        "via_delay_ps_per_mm": 7,
    }
    body = await tools.ok("set_tuning_profile", board=str(board), **args)
    (row,) = body["profile"]["layers"]
    assert (row["width"], row["gap"], row["delay_ps_per_mm"]) == (0.2, 0.15, 6.1)
    assert body["profile"]["via_delays"][0]["delay_ps"] == 9
    (profile,) = stored(board)
    assert (profile["type"], profile["via_prop_delay"]) == (1, 7000000)
    assert profile["layer_entries"][0]["diff_pair_gap"] == 150000
    assert profile["via_overrides"][0]["delay"] == 9000000
    for change, field, reason in (
        ({"layers": [{"layer": "F.Cu", "width": 0.2}]}, "layers", "gap_required"),
        ({"layers": [{"layer": "Foo.Cu", "width": 0.2, "gap": 0.1}]}, "layers", None),
        ({"layers": [{"layer": "F.SilkS", "width": 0.2, "gap": 0.1}]}, "layers", None),
        (
            {"layers": [{"layer": "F.Cu", "gap": 0.1}], "target_impedance": 500,
             "compute_from_stackup": "width_and_delay"},
            "target_impedance",
            "target_unreachable",
        ),
        ({"layers": [{"layer": "F.Cu", "width": -1, "gap": 0.1}]}, None, None),
    ):  # fmt: skip
        error = await tools.fail("set_tuning_profile", board=str(board), **{**args, **change})
        assert error["kind"] == "invalid_argument", change
        assert field is None or error["field"].startswith(field), (change, error)
        assert reason is None or error["reason"] == reason, (change, error)
    plain = four_layers(tmp_path / "plain", stackup=False)
    error = await tools.fail("set_tuning_profile", board=str(plain), **HS50)
    assert (error["kind"], error["reason"]) == ("plan_blocked", "no_stackup")
    old = f_r2(9).write(tmp_path / "nine")
    error = await tools.fail("set_tuning_profile", board=str(old), **HS50)
    assert (error["kind"], error["capability"]) == ("unsupported_capability", "fmt_tuning_profile")


@pytest.mark.kicad
def test_kicad_10_keeps_the_profile(kicad_install: SandboxInstall, tmp_path: Path) -> None:
    """The project round-trips through a sandboxed KiCad 10 with the profile unchanged."""
    import asyncio

    from kipy import KiCad

    if not kicad_install.version.startswith("10."):
        pytest.skip("tuning profiles need KiCad 10")
    board = four_layers(tmp_path / "src")
    tools = Tools(board.parent)
    asyncio.run(tools.ok("set_tuning_profile", board=str(board), **HS50))
    asyncio.run(tools.ok("create_netclass", board=str(board), name="HS", tuning_profile="HS50"))
    written = stored(board)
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
        saved = json.loads((sandbox.project_dir / f"{board.stem}.kicad_pro").read_text())
    except SandboxUnavailable as exc:
        pytest.skip(str(exc))
    finally:
        sandbox.stop()
    assert saved["tuning_profiles"]["tuning_profiles_impedance_geometric"] == written
    classes = {c["name"]: c.get("tuning_profile") for c in saved["net_settings"]["classes"]}
    assert classes["HS"] == "HS50"


async def live_refused(tools: Tools, board: Path) -> None:
    error = await tools.fail("set_tuning_profile", board=str(board), **HS50)
    if inspect_file(board).major == 9:
        assert (error["kind"], error["capability"]) == (
            "unsupported_capability",
            "fmt_tuning_profile",
        )
        return
    assert (error["kind"], error["reason"]) == ("not_permitted", "file_open_in_kicad")


LIVE: list[Scenario] = [live_refused]


@pytest.mark.kicad
@pytest.mark.parametrize("scenario", LIVE, ids=lambda s: s.__name__)
async def test_live(scenario: Scenario, live_r2: Path) -> None:
    data = live_r2.with_suffix(".kicad_pro").read_bytes()
    await scenario(Tools(live_r2.parent), live_r2)
    assert live_r2.with_suffix(".kicad_pro").read_bytes() == data
