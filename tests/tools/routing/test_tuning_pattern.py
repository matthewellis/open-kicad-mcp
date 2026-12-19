# SPDX-License-Identifier: Apache-2.0
"""set_tuning_pattern (SC-INV-RTE-010, SC-INV-RTE-011), KiCad 10 loading it, and live."""

from __future__ import annotations

import math
import time
from pathlib import Path
from typing import Any

import pytest

from open_kicad_mcp.kicad.board.items import point_of
from open_kicad_mcp.kicad.board.model import BoardDoc
from open_kicad_mcp.kicad.formats import inspect, inspect_file
from open_kicad_mcp.kicad.sandbox import KiCadSandbox, SandboxInstall, SandboxUnavailable
from open_kicad_mcp.kicad.sexpr import Node, parse
from tests.helpers import Tools

from .boards import Maker
from .kicad import drc
from .test_tracks import Scenario, route
from .test_tuning_profiles import STACKUP

NETS = ("SIG1", "USB_P", "USB_N", "GND")


def two_layers() -> tuple[Maker, str]:
    """F-inv-rte-2L: a 20 mm SIG1 segment with 10 mm of free space on each side."""
    made = Maker(10, NETS)
    made.outline(0, 0, 60, 50)
    return made, made.track("SIG1", (20, 25), (40, 25))


def four_layers(skew: float = 0) -> tuple[Maker, str, str]:
    """F-inv-rte-4L with a stackup and a 30 mm USB pair, 0.2 mm wide with a 0.15 mm gap."""
    made = Maker(10, NETS, copper=4)
    setup = made.root.find("setup")
    assert setup is not None
    setup.insert(1, parse(STACKUP).root)
    made.outline(0, 0, 70, 50)
    p = made.track("USB_P", (15, 30), (45, 30), width=0.2)
    n = made.track("USB_N", (15, 30.35), (45 + skew, 30.35), width=0.2)
    return made, p, n


def loaded(board: Path) -> BoardDoc:
    doc = parse(board.read_bytes())
    return BoardDoc(doc, inspect(doc), "")


def generators(board: Path) -> list[Node]:
    return list(loaded(board).root.find_all("generated"))


def copper(board: Path, net: str) -> list[Node]:
    doc = loaded(board)
    return [n for n in doc.root.nodes() if n.head in ("segment", "arc") and doc.net_of(n) == net]


async def total(tools: Tools, board: Path, net: str) -> float:
    body = await tools.ok("get_net_lengths", board=str(board), nets=[net])
    return body["nets"][0]["total_length"]


async def tune(tools: Tools, board: Path, **args: Any) -> dict[str, Any]:
    return await tools.ok("set_tuning_pattern", board=str(board), **args)


async def test_sc_inv_rte_010_single_track(tools: Tools, tmp_path: Path) -> None:
    made, seg = two_layers()
    board = made.write(tmp_path)
    body = await tune(
        tools, board, action="create", track=seg, target={"length": 30}, tolerance=0.1
    )
    pattern = body["pattern"]
    assert pattern["status"] == "tuned"
    assert pattern["meander_count"] > 1
    assert 0.2 <= pattern["amplitude"] <= 2
    assert await total(tools, board, "SIG1") == pytest.approx(30, abs=0.1)
    (gen,) = generators(board)
    members = {a.value for a in gen.find("members").atoms()}  # pyright: ignore[reportOptionalMemberAccess]
    tracks = copper(board, "SIG1")
    assert members == {n.value_of("uuid") for n in tracks}
    assert any(n.head == "arc" for n in tracks)
    assert (gen.value_of("type"), gen.value_of("tuning_mode")) == ("tuning_pattern", "single")
    assert gen.value_of("target_length") == "30"

    body = await tune(tools, board, action="update", uuid=pattern["uuid"], target={"length": 26})
    assert body["pattern"]["status"] == "tuned"
    assert await total(tools, board, "SIG1") == pytest.approx(26, abs=0.1)
    (gen,) = generators(board)

    body = await tune(tools, board, action="delete", uuid=body["pattern"]["uuid"])
    assert generators(board) == []
    (straight,) = copper(board, "SIG1")
    assert straight.head == "segment"
    ends = {point_of(straight, "start"), point_of(straight, "end")}
    assert ends == {(20, 25), (40, 25)}


async def test_targets_and_refusals(tools: Tools, tmp_path: Path) -> None:
    made, seg = two_layers()
    other = made.track("GND", (10, 25.5), (50, 25.5))
    board = made.write(tmp_path / "tight")
    error = await tools.fail(
        "set_tuning_pattern", board=str(board), action="create", track=seg, target={"length": 30}
    )
    assert (error["kind"], error["reason"]) == ("plan_blocked", "no_room")
    del other

    made, seg = two_layers()
    board = made.write(tmp_path / "plain")
    body = await tune(tools, board, action="create", track=seg, target={"length": 15})
    assert body["pattern"]["status"] == "too_long"
    assert body["changed"] is False
    error = await tools.fail("set_tuning_pattern", board=str(board), action="create", track=seg)
    assert (error["kind"], error["field"]) == ("invalid_argument", "target")
    # Out of reach: like KiCad, the longest meander is made and reported short.
    body = await tune(tools, board, action="create", track=seg, target={"length": 200})
    assert body["pattern"]["status"] == "too_short"
    assert body["pattern"]["amplitude"] == 2

    made, seg = two_layers()
    arc = made.track("SIG1", (40, 25), (45, 30), mid=(43.5, 26.5))
    rules = '(version 1)\n(rule "len" (condition "A.NetName == \'SIG1\'")\n'
    rules += "  (constraint length (min 27.9mm) (opt 28mm) (max 28.1mm)))\n"
    board = made.write(tmp_path / "rule")
    board.with_suffix(".kicad_dru").write_text(rules)
    error = await tools.fail("set_tuning_pattern", board=str(board), action="create", track=arc)
    assert (error["kind"], error["reason"]) == ("invalid_argument", "track_not_straight")
    body = await tune(tools, board, action="create", track=seg)
    assert body["pattern"]["target"]["length"] == 28
    assert "target_from_rule" in [w["code"] for w in body["warnings"]]
    assert await total(tools, board, "SIG1") == pytest.approx(28, abs=0.1)

    error = await tools.fail("set_tuning_pattern", board=str(board), action="delete", uuid="x")
    assert error["kind"] == "not_found"


async def test_sc_inv_rte_011_pairs(tools: Tools, tmp_path: Path) -> None:
    made, p, n = four_layers()
    board = made.write(tmp_path / "pair")
    body = await tune(
        tools, board, action="create", kind="diff_pair", pair_tracks=[p, n], target={"length": 40}
    )
    assert body["pattern"]["status"] == "tuned"
    lengths = [await total(tools, board, net) for net in ("USB_P", "USB_N")]
    assert sum(lengths) / 2 == pytest.approx(40, abs=0.1)
    (gen,) = generators(board)
    assert gen.value_of("tuning_mode") == "diff_pair"
    assert gen.find("base_line_coupled") is not None

    made, p, n = four_layers(skew=1.2)
    board = made.write(tmp_path / "skew")
    body = await tune(tools, board, action="create", kind="skew", track=p, target={"skew": 0})
    pattern = body["pattern"]
    assert pattern["status"] == "tuned"
    assert abs(pattern["achieved_skew"]) <= 0.05
    lengths = [await total(tools, board, net) for net in ("USB_P", "USB_N")]
    assert lengths[0] == pytest.approx(lengths[1], abs=0.05)

    made, p, n = four_layers()
    sig = made.track("SIG1", (15, 15), (45, 15))
    board = made.write(tmp_path / "delay")
    profile = {
        "action": "upsert",
        "name": "HS50",
        "target_impedance": 50,
        "layers": [{"layer": "F.Cu", "width": 0.25, "delay_ps_per_mm": 6}],
    }
    await tools.ok("set_tuning_profile", board=str(board), **profile)
    await tools.ok(
        "create_netclass", board=str(board), name="HS", nets=["SIG1"], tuning_profile="HS50"
    )
    body = await tune(tools, board, action="create", track=sig, target={"delay": 250})
    pattern = body["pattern"]
    assert pattern["status"] == "tuned"
    assert pattern["achieved_delay"] == pytest.approx(250, abs=1)
    assert await total(tools, board, "SIG1") == pytest.approx(250 / 6, abs=1 / 6)
    (gen,) = generators(board)
    assert gen.value_of("is_time_domain") == "yes"

    made, seg = two_layers()
    error = await tools.fail(
        "set_tuning_pattern",
        board=str(made.write(tmp_path / "no-profile")),
        action="create",
        track=seg,
        target={"delay": 250},
    )
    assert (error["kind"], error["reason"]) == ("invalid_argument", "no_tuning_profile")
    nine = Maker(9, NETS)
    nine.outline(0, 0, 60, 50)
    old = nine.track("SIG1", (20, 25), (40, 25))
    error = await tools.fail(
        "set_tuning_pattern",
        board=str(nine.write(tmp_path / "nine")),
        action="create",
        track=old,
        target={"delay": 250},
    )
    assert (error["kind"], error["capability"]) == ("unsupported_capability", "fmt_tuning_profile")


async def test_rebuild_all(tools: Tools, tmp_path: Path) -> None:
    made, seg = two_layers()
    board = made.write(tmp_path)
    await tune(tools, board, action="create", track=seg, target={"length": 30})
    body = await tune(tools, board, action="rebuild_all")
    (rebuilt,) = body["rebuilt"]
    assert rebuilt["status"] == "tuned"
    assert rebuilt["target"]["length"] == 30
    assert await total(tools, board, "SIG1") == pytest.approx(30, abs=0.1)
    assert len(generators(board)) == 1


def _pair_gap(board: Path) -> float:
    """The smallest distance between the P and N pieces, minus their width."""
    from open_kicad_mcp.kicad.board.contact import gap, track_shape

    p = [track_shape(n) for n in copper(board, "USB_P")]
    n = [track_shape(x) for x in copper(board, "USB_N")]
    return min(gap(a, b) for a in p for b in n)


async def test_pair_gap_is_kept(tools: Tools, tmp_path: Path) -> None:
    made, p, n = four_layers()
    board = made.write(tmp_path)
    await tune(
        tools, board, action="create", kind="diff_pair", pair_tracks=[p, n], target={"length": 40}
    )
    assert _pair_gap(board) == pytest.approx(0.15, abs=0.001)


@pytest.mark.kicad
async def test_kicad_10_loads_and_keeps_the_pattern(
    tools: Tools, kicad_install: SandboxInstall, tmp_path: Path
) -> None:
    if not kicad_install.version.startswith("10."):
        pytest.skip("tuning patterns are checked with KiCad 10")
    made, seg = two_layers()
    board = made.write(tmp_path / "src")
    before = await drc(kicad_install, board, tmp_path / "before")
    await tune(tools, board, action="create", track=seg, target={"length": 30})
    after = await drc(kicad_install, board, tmp_path / "after")

    def clearance(found: list[Any]) -> list[str]:
        return sorted(v.rule for v in found if v.rule in ("clearance", "shorting_items"))

    assert clearance(after) == clearance(before) == []
    written = generators(board)
    members = sorted(a.value for a in written[0].find("members").atoms())  # pyright: ignore[reportOptionalMemberAccess]
    doc = parse(_saved_by_kicad(kicad_install, board))
    (gen,) = doc.root.find_all("generated")
    assert sorted(a.value for a in gen.find("members").atoms()) == members  # pyright: ignore[reportOptionalMemberAccess]
    for head in ("tuning_mode", "target_length", "min_spacing", "max_amplitude", "single_sided"):
        assert gen.value_of(head) == written[0].value_of(head), head

    made, p, n = four_layers()
    pair = made.write(tmp_path / "pair")
    await tune(
        tools, pair, action="create", kind="diff_pair", pair_tracks=[p, n], target={"length": 40}
    )
    found = await drc(kicad_install, pair, tmp_path / "pair-drc")
    assert [v.rule for v in found if v.rule in ("shorting_items", "tracks_crossing")] == []
    doc = parse(_saved_by_kicad(kicad_install, pair))
    (gen,) = doc.root.find_all("generated")
    assert gen.value_of("tuning_mode") == "diff_pair"


def _saved_by_kicad(install: SandboxInstall, board: Path) -> bytes:
    """The board as a sandboxed KiCad writes it after loading it."""
    from kipy import KiCad

    sandbox = KiCadSandbox(install, board)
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
        return (sandbox.project_dir / board.name).read_bytes()
    except SandboxUnavailable as exc:
        pytest.skip(str(exc))
    finally:
        sandbox.stop()


async def live_grouped(tools: Tools, board: Path) -> None:
    track = await route(tools, board, (20, 33), (40, 33), net="N1")
    error = await tools.fail(
        "set_tuning_pattern",
        board=str(board),
        action="create",
        track=track["uuid"],
        target={"length": 30},
        require_generator=True,
    )
    assert (error["kind"], error["reason"]) == ("not_permitted", "file_open_in_kicad")
    if inspect_file(board).major == 9:
        # KiCad 9's API cannot make groups, and a tuning pattern is one.
        error = await tools.fail(
            "set_tuning_pattern", board=str(board), action="create", track=track["uuid"],
            target={"length": 30},
        )  # fmt: skip
        assert error["kind"] == "plan_blocked"
        assert [r["code"] for r in error["reasons"]] == ["api_unrepresentable_item"]
        return
    body = await tune(tools, board, action="create", track=track["uuid"], target={"length": 30})
    assert body["source"] == "live"
    assert body["pattern"]["status"] == "tuned"
    assert "generator_not_created" in [w["code"] for w in body["warnings"]]
    assert await total(tools, board, "N1") == pytest.approx(30, abs=0.1)
    body = await tune(tools, board, action="delete", uuid=body["pattern"]["uuid"])
    assert await total(tools, board, "N1") == pytest.approx(20, abs=0.001)
    assert math.isfinite(body["pattern"]["amplitude"])


LIVE: list[Scenario] = [live_grouped]


@pytest.mark.kicad
@pytest.mark.parametrize("scenario", LIVE, ids=lambda s: s.__name__)
async def test_live(scenario: Scenario, live_r2: Path) -> None:
    data = live_r2.read_bytes()
    await scenario(Tools(live_r2.parent), live_r2)
    assert live_r2.read_bytes() == data
