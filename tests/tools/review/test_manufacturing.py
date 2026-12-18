# SPDX-License-Identifier: Apache-2.0
"""The audit of a saved board against a fab house."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from open_kicad_mcp.handles import file_revision
from open_kicad_mcp.kicad.board import BoardDoc
from open_kicad_mcp.kicad.sexpr import Node
from tests.fixtures.generator import FixtureProject, write_divider_project
from tests.helpers import Tools

Json = dict[str, Any]


class Board:
    def __init__(self, folder: Path, major: int) -> None:
        self.project: FixtureProject = write_divider_project(folder, major=major)
        self.tools = Tools(folder.parent)
        self.doc = BoardDoc.parse(self.project.board.read_bytes(), file_revision)

    def rule(self, width: float | None) -> None:
        data = json.loads(self.project.project.read_bytes())
        rules = data["board"]["design_settings"].setdefault("rules", {})
        rules.pop("min_track_width", None)
        if width is not None:
            rules["min_track_width"] = width
        self.project.project.write_text(json.dumps(data))

    def footprint(self, reference: str) -> Node:
        for node in self.doc.footprints():
            for prop in node.find_all("property"):
                if prop.get(0) == "Reference" and prop.get(1) == reference:
                    return node
        raise KeyError(reference)

    async def audit(self, **arguments: Any) -> Json:
        self.project.board.write_bytes(self.doc.document.to_bytes())
        before = self.project.board.read_bytes()
        body = await self.tools.ok(
            "audit_manufacturing", board=str(self.project.board), **arguments
        )
        assert self.project.board.read_bytes() == before
        return body


@pytest.fixture(params=[9, 10])
def board(request: pytest.FixtureRequest, tmp_path: Path) -> Board:
    return Board(tmp_path / "p", request.param)


def found(body: Json) -> dict[str, str]:
    return {f["code"]: f["severity"] for f in body["findings"]}


async def test_good_board(board: Board) -> None:
    board.rule(0.2)
    body = await board.audit()
    assert (body["status"], body["findings"], body["diagnostics"]) == ("complete", [], [])
    assert (body["fab_house"], body["fab_house_source"]) == ("jlcpcb", "default")
    assert body["components"] == {"front": 3, "back": 0}
    assert body["min_track_width_on_board_mm"] == 0.25
    assert body["fab_capability"] == {"min_track_width_mm": 0.127}
    assert "silkscreen_text_over_pads" in {e["check"] for e in body["not_checked"]}


async def test_scn_sc_rev_009(board: Board) -> None:
    board.rule(0.2)
    (outline,) = board.doc.graphics()
    board.doc.root.remove(outline)
    board.footprint("R2").find("layer").set(0, "B.Cu")  # pyright: ignore[reportOptionalMemberAccess]
    place = board.footprint("R1").find("at")
    other = board.footprint("J1").find("at")
    assert place
    assert other
    other.set(0, (place.get_float(0) or 0) + 0.3)
    other.set(1, (place.get_float(1) or 0) - 0.4)
    body = await board.audit()
    assert found(body) == {
        "missing_outline": "error",
        "two_sided_assembly": "info",
        "footprint_origins_close": "warning",
    }
    close = next(f for f in body["findings"] if f["code"] == "footprint_origins_close")
    assert close["references"] == ["J1", "R1"]
    assert body["components"] == {"front": 2, "back": 1}


async def test_outline_inside_a_footprint_counts(board: Board) -> None:
    (outline,) = board.doc.graphics()
    board.doc.root.remove(outline)
    silk = next(n for n in board.footprint("J1").nodes() if n.head.startswith("fp_"))
    edge = silk.find("layer")
    assert edge is not None
    edge.set(0, "Edge.Cuts")
    assert "missing_outline" not in found(await board.audit())


async def test_scn_sc_rev_010(board: Board) -> None:
    board.rule(None)
    track = next(n for n in board.doc.items() if n.head == "segment")
    width = track.find("width")
    assert width is not None
    width.set(0, 0.1)
    body = await board.audit(fab_house="jlcpcb")
    assert found(body) == {"track_below_fab_minimum": "error"}
    (finding,) = body["findings"]
    assert (finding["net"], finding["location"]) == ("/VIN", {"x": 110.0, "y": 100.0})
    assert body["min_track_width_on_board_mm"] == 0.1
    assert found(await board.audit(fab_house="PCBWay")) == {}
    width.set(0, 0.2)
    board.rule(0.1)
    assert found(await board.audit(fab_house="jlcpcb")) == {"rule_below_fab_minimum": "warning"}
    path = str(board.project.board)
    error = await board.tools.fail("audit_manufacturing", board=path, fab_house="acme")
    assert (error["kind"], error["reason"]) == ("invalid_argument", "unknown_fab_house")


async def test_fab_house_comes_from_the_preferences(board: Board) -> None:
    tools, project = board.tools, str(board.project.project)
    key = "fab_constraints.fab_house"
    await tools.ok("set_user_config", key_path=key, value="pcbway")
    body = await board.audit()
    assert (body["fab_house"], body["fab_house_source"]) == ("pcbway", "user_config")
    await tools.ok("set_project_config", project=project, key_path=key, value="oshpark")
    body = await board.audit()
    assert (body["fab_house"], body["fab_house_source"]) == ("oshpark", "project_config")
    await tools.ok("set_project_config", project=project, key_path=key, value="acme")
    error = await tools.fail("audit_manufacturing", board=str(board.project.board))
    assert (error["reason"], error["source"]) == ("unknown_fab_house", "project_config")


async def test_unset_rule_is_declared(board: Board) -> None:
    board.rule(0)
    body = await board.audit()
    assert found(body) == {}
    assert "minimum_track_rule" in {e["check"] for e in body["not_checked"]}


async def test_unreadable_project_makes_the_audit_partial(board: Board) -> None:
    board.project.project.write_text("{")
    body = await board.audit(fab_house="jlcpcb")
    assert body["status"] == "partial"
    assert [d["code"] for d in body["diagnostics"]] == ["project_unreadable"]


def pad_of(board: Board, reference: str, number: str) -> tuple[float, float]:
    from open_kicad_mcp.kicad.board.contact import pads_of

    pads = pads_of(board.footprint(reference), board.doc.layers.copper)
    return next(p.position for p in pads if p.number == number)


def later(body: Json) -> dict[str, list[Json]]:
    found: dict[str, list[Json]] = {}
    for f in body["findings"]:
        if f["code"] in ("via_in_pad", "acid_trap", "silkscreen_over_pad"):
            found.setdefault(f["code"], []).append(f)
    return found


async def test_copper_and_silk_of_a_good_board(board: Board) -> None:
    board.rule(0.2)
    body = await board.audit()
    assert later(body) == {}
    listed = {e["check"] for e in body["not_checked"]}
    assert not {"via_in_pad", "acid_traps", "silkscreen_over_pads"} & listed


async def test_via_in_pad(board: Board) -> None:
    from tests.tools.verification.fixtures import via

    x, y = pad_of(board, "R1", "1")
    via(board.doc, "/VIN", (x + 4, y), "outside")
    good = later(await board.audit())
    assert "via_in_pad" not in good
    via(board.doc, "/VIN", (x, y), "inside")
    (finding,) = later(await board.audit())["via_in_pad"]
    assert (finding["references"], finding["net"]) == (["R1"], "/VIN")
    assert finding["location"] == {"x": x, "y": y}


async def test_acid_trap(board: Board) -> None:
    from tests.tools.verification.fixtures import track

    track(board.doc, "/OUT", (130, 120), (135, 120), name="a")
    track(board.doc, "/OUT", (135, 120), (135, 125), name="b")  # 90 degrees
    assert "acid_trap" not in later(await board.audit())
    track(board.doc, "/OUT", (130, 120), (134, 118), name="c")  # about 22 degrees
    (finding,) = later(await board.audit())["acid_trap"]
    assert (finding["net"], finding["location"]) == ("/OUT", {"x": 130.0, "y": 120.0})


async def test_silkscreen_over_pad(board: Board) -> None:
    from open_kicad_mcp.kicad.sexpr import build, sym

    x, y = pad_of(board, "R2", "2")

    def line(start: tuple[float, float], end: tuple[float, float], name: str) -> None:
        board.doc.add(
            build(
                "gr_line",
                build("start", *start),
                build("end", *end),
                build("stroke", build("width", 0.12), build("type", sym("default"))),
                build("layer", "F.SilkS"),
                build("uuid", f"00000000-0000-4000-a000-{name:0>12}"),
            )
        )

    line((x - 1, y - 3), (x + 1, y - 3), "1")
    assert "silkscreen_over_pad" not in later(await board.audit())
    line((x - 1, y), (x + 1, y), "2")
    (finding,) = later(await board.audit())["silkscreen_over_pad"]
    assert finding["references"] == ["R2"]


async def test_via_and_silk_checks_scale_to_many_pads(tmp_path: Path) -> None:
    """Regression: each via and silk shape was tested against every pad, rebuilding the pad's
    shape each time; a real 2,000-pad board took minutes. The findings must stay the same."""
    import time

    from open_kicad_mcp.kicad.sexpr import build, sym
    from tests.tools.verification.fixtures import via

    board = Board(tmp_path / "p", 10)
    original = board.footprint("R1")
    x0, y0 = pad_of(board, "R1", "1")
    for i in range(900):
        copy = original.copy()
        for prop in copy.find_all("property"):
            if prop.get(0) == "Reference":
                prop.set(1, f"RX{i}")
        at = copy.find("at")
        assert at is not None
        at.set(0, 200 + (i % 30) * 5.0)
        at.set(1, 200 + (i // 30) * 5.0)
        for node in copy.walk():
            if node.head == "uuid":
                node.set(0, f"00000000-0000-4000-b000-{i:0>12}")
        board.doc.add(copy)
        # A via beside every copy, clear of its pads.
        via(board.doc, "/VIN", (200 + (i % 30) * 5.0 + 2.5, 200 + (i // 30) * 5.0 + 2.5), f"v{i}")
    target = pad_of(board, "RX500", "1")
    via(board.doc, "/VIN", target, "in-pad")
    sx, sy = pad_of(board, "RX700", "2")
    board.doc.add(
        build(
            "gr_line",
            build("start", sx - 1, sy),
            build("end", sx + 1, sy),
            build("stroke", build("width", 0.12), build("type", sym("default"))),
            build("layer", "F.SilkS"),
            build("uuid", "00000000-0000-4000-c000-000000000001"),
        )
    )
    started = time.perf_counter()
    found = later(await board.audit())
    assert time.perf_counter() - started < 10  # about 1 s now; it took 20 s or more before
    assert [f["references"] for f in found["via_in_pad"]] == [["RX500"]]
    assert ["RX700"] in [f["references"][:1] for f in found["silkscreen_over_pad"]]
    del x0, y0
