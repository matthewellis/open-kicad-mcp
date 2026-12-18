# SPDX-License-Identifier: Apache-2.0
"""check_clearance. What it requires is compared with KiCad's DRC."""

from __future__ import annotations

import math
from pathlib import Path
from typing import Any

import pytest

from open_kicad_mcp.kicad.board import BoardDoc
from open_kicad_mcp.kicad.board.contact import Stroke, reference_of
from open_kicad_mcp.kicad.netclasses import NetClasses
from open_kicad_mcp.kicad.rule_conditions import RuleItem, Unknown, evaluate
from open_kicad_mcp.kicad.sexpr import Node, build, sym
from open_kicad_mcp.tools.verification.measure_copper import closest_points
from tests.fixtures.generator import write_divider_project
from tests.helpers import Tools
from tests.tools.export_manufacturing.conftest import KiCadTools
from tests.tools.export_manufacturing.fixtures import edit_project

from .fixtures import edit_board_file, track, uid, write_pair_project, zone


def footprint(doc: BoardDoc, reference: str) -> Node:
    return next(f for f in doc.footprints() if reference_of(f) == reference)


def courtyard(doc: BoardDoc, reference: str, half: float) -> None:
    part = footprint(doc, reference)
    for node in list(part.nodes()):
        if node.value_of("layer") == "F.CrtYd":
            part.remove(node)
    if half:
        part.append(
            build(
                "fp_rect",
                build("start", -half, -half),
                build("end", half, half),
                build("stroke", build("width", 0.05), build("type", sym("solid"))),
                build("fill", False),
                build("layer", "F.CrtYd"),
                build("uuid", uid(reference + "courtyard")),
            )
        )


async def test_scn_sc_ver_019(tmp_path: Path) -> None:
    tools, project = Tools(tmp_path), write_divider_project(tmp_path / "p")
    board = str(project.board)
    ends = {"item1": {"reference": "R1"}, "item2": {"reference": "R2"}}

    async def yard() -> dict[str, Any]:
        return await tools.ok("check_clearance", board=board, mode="courtyard", **ends)

    anchor = await tools.ok("check_clearance", board=board, **ends)
    assert anchor["anchor_distance"] == 5.08
    assert anchor["source"] == "saved_file"

    def sized(half: float) -> None:
        def change(doc: BoardDoc) -> None:
            courtyard(doc, "R1", half)
            courtyard(doc, "R2", half)

        edit_board_file(project.board, change)

    sized(2)
    result = await yard()
    assert (result["overlaps"], result["courtyard_clearance"]) == (False, 1.08)
    sized(3)
    result = await yard()
    assert (result["overlaps"], result["courtyard_clearance"]) == (True, 0)
    edit_board_file(project.board, lambda d: courtyard(d, "R2", 0))
    result = await yard()
    assert result["available"] is False
    assert result["courtyard_clearance"] is None
    assert (result["reason_code"], result["unavailable_reference"]) == ("no_courtyard", "R2")

    def flip(doc: BoardDoc) -> None:
        part = footprint(doc, "R2")
        courtyard(doc, "R2", 2)
        for node in part.walk():
            if node.head == "layer":
                node.set(0, (node.get(0) or "").replace("F.", "B."))

    edit_board_file(project.board, flip)
    result = await yard()
    assert (result["applicable"], result["reason_code"]) == (False, "opposite_sides")
    assert result["side2"] == "back"


async def test_scn_sc_ver_020(tmp_path: Path) -> None:
    tools, project = Tools(tmp_path), write_divider_project(tmp_path / "p")

    def lines(doc: BoardDoc) -> None:
        track(doc, "A", (110, 107), (116, 107), width=0.2, name="a")
        track(doc, "B", (110, 108.2), (116, 108.2), width=0.2, name="b")
        track(doc, "C", (117.2, 107.6), (120, 109.9), width=0.2, name="c")
        bare = track(doc, "D", (106, 96), (107, 96), name="d")
        uuid = bare.find("uuid")
        assert uuid is not None
        bare.remove(uuid)

    edit_board_file(project.board, lines)

    async def gap(one: dict[str, str], two: dict[str, str], **more: Any) -> dict[str, Any]:
        arguments = {"board": str(project.board), "mode": "copper", "item1": one, "item2": two}
        return await tools.ok("check_clearance", **arguments, **more)

    a, b, c = ({"uuid": uid(name)} for name in "abc")
    result = await gap(a, b)
    assert result["distance"] == pytest.approx(1.0, abs=1e-6)
    assert result["layer"] == "F.Cu"
    points = [(p["x"], p["y"]) for p in result["closest_points"]]
    assert math.dist(*points) == pytest.approx(1.0)
    assert {p[1] for p in points} == {107.1, 108.1}
    assert (result["required_clearance"], result["meets_requirement"]) == (0.2, True)
    assert result["required_source"] == "netclass:Default"
    assert "not evaluated" in result["note"]
    diagonal = await gap(a, c)
    boxes = math.hypot(117.1 - 116.1, 107.5 - 107.1)
    assert diagonal["distance"] == pytest.approx(math.hypot(1.2, 0.6) - 0.2)
    assert diagonal["distance"] >= boxes
    pad = await gap({"reference": "R1", "pin": "1"}, {"reference": "R1", "pin": "2"})
    assert pad["distance"] > 0
    assert not pad["same_net"]
    same = await gap({"reference": "R1", "pin": "1"}, {"reference": "J1", "pin": "1"})
    assert same["same_net"]
    assert same["meets_requirement"] is None

    async def refused(one: dict[str, str], kind: str, mode: str = "copper") -> None:
        error = await tools.fail(
            "check_clearance", board=str(project.board), mode=mode, item1=one, item2=b
        )
        assert error["kind"] == kind

    await refused({"uuid": uid("nothing")}, "not_found")
    await refused({"reference": "R1", "pin": "77"}, "not_found")
    await refused({}, "invalid_argument")
    await refused({"reference": "R1"}, "invalid_argument")
    await refused(b, "invalid_argument")
    await refused({"reference": "R1"}, "invalid_argument", "anchor")

    corners = [(106.0, 106.5), (126.0, 106.5), (126.0, 109.0), (106.0, 109.0)]
    edit_board_file(project.board, lambda d: void(zone(d, "/GND", corners, "pour")))
    error = await tools.fail(
        "check_clearance",
        board=str(project.board),
        mode="copper",
        item1={"uuid": uid("pour")},
        item2=b,
    )
    assert error["reason"] == "zone_unfilled"


def void(_: object) -> None:
    return None


HV = '(rule "hv_clear" (condition "A.NetClass == \'HV\'") (constraint clearance (min 0.5mm)))\n'
AREA = (
    '(rule "area" (condition "A.intersectsArea(\'zone1\')") (constraint clearance (min 0.4mm)))\n'
)


@pytest.mark.kicad
async def test_scn_sc_inv_ver_011(tools: KiCadTools, tmp_path: Path) -> None:
    project = write_pair_project(
        tmp_path / "p", major=tools.major, gap=0.35, rules="(version 1)\n" + HV + AREA
    )
    edit_project(project, lambda d: d["net_settings"]["classes"][1].update(clearance=0.3))
    board = str(project.board)
    arguments = {"item1": {"uuid": uid("a")}, "item2": {"uuid": uid("b")}, "mode": "copper"}
    result = await tools.ok("check_clearance", board=board, explain_rules=True, **arguments)
    found = result["resolution"]
    assert (found["winning_source"], found["winning_rule"]) == ("custom_rule", "hv_clear")
    assert found["required_clearance"] == result["required_clearance"] == 0.5
    classes = {c["name"]: c["value"] for c in found["candidates"] if c["source"] == "netclass"}
    assert classes == {"Default": 0.2, "HV": 0.3}
    assert found["unevaluated"] == [{"rule": "area", "reason": "needs_kicad_geometry"}]
    assert found["complete"] is False
    assert result["meets_requirement"] is False
    drc = await tools.ok("run_drc", board=board)
    clash = [v for v in drc["violations"] if v["rule"] == "clearance"]
    assert len(clash) == 1
    assert "0.5000 mm" in clash[0]["description"]

    # 0.35 is enough for the net classes, but there are rules that nobody weighed.
    plain = await tools.ok("check_clearance", board=board, **arguments)
    assert plain["required_clearance"] == 0.3
    assert plain["meets_requirement"] is None
    project.board.with_suffix(".kicad_dru").write_text("(version 1)\n(rule")
    broken = await tools.ok("check_clearance", board=board, explain_rules=True, **arguments)
    assert broken["resolution"]["reason"] == "rules_file_unparseable"
    assert broken["resolution"]["complete"] is False
    assert broken["meets_requirement"] is None


LOW = "(rule low (constraint clearance (min 0.1mm)))\n"
HIGH = "(rule high (constraint clearance (min 0.5mm)))\n"


@pytest.mark.kicad
@pytest.mark.parametrize(
    ("rules", "minimum", "pad", "part"),
    [
        ("", 0.0, None, None),
        ("", 0.3, None, None),
        (LOW, 0.3, None, None),
        (HIGH + LOW, 0.0, None, None),
        (LOW + HIGH, 0.0, None, None),
        (HIGH, 0.0, 0.1, None),
        ("", 0.3, 0.1, None),
        (LOW, 0.0, 0.5, None),
        ("", 0.0, None, 0.5),
        ("", 0.0, 0.1, 0.5),
        (HIGH.replace("(constraint", "(severity ignore) (constraint"), 0.0, None, None),
    ],
)
async def test_the_order_of_settings_is_kicads(
    tools: KiCadTools,
    tmp_path: Path,
    rules: str,
    minimum: float,
    pad: float | None,
    part: float | None,
) -> None:
    """A track near a pad, with KiCad's DRC as the judge of what is required."""
    project = write_divider_project(tmp_path / "p", major=tools.major)

    def change(doc: BoardDoc) -> None:
        owner = footprint(doc, "J1")
        first = next(owner.find_all("pad"))
        size, mark, attributes = first.find("size"), first.find("uuid"), owner.find("attr")
        assert size is not None
        assert mark is not None
        assert attributes is not None
        y = 100 - (size.get_float(1) or 0) / 2 - 0.25 - 0.1
        track(doc, "A", (109, y), (111, y), width=0.2, name="a")
        if pad is not None:
            first.insert_after(mark, build("clearance", pad))
        if part is not None:
            owner.insert_before(attributes, build("clearance", part))

    edit_board_file(project.board, change)
    edit_project(
        project, lambda d: d["board"]["design_settings"]["rules"].update(min_clearance=minimum)
    )
    if rules:
        project.board.with_suffix(".kicad_dru").write_text("(version 1)\n" + rules)
    ours = await tools.ok(
        "check_clearance",
        board=str(project.board),
        mode="copper",
        explain_rules=True,
        item1={"reference": "J1", "pin": "1"},
        item2={"uuid": uid("a")},
    )
    assert ours["distance"] == pytest.approx(0.25)
    assert ours["resolution"]["complete"]
    drc = await tools.ok("run_drc", board=str(project.board))
    clash = [v["description"] for v in drc["violations"] if v["rule"] == "clearance"]
    assert ours["meets_requirement"] == (not clash)
    if clash:
        assert f"clearance {ours['required_clearance']:.4f} mm" in clash[0]


def test_closest_points() -> None:
    def disc(x: float, y: float, r: float) -> tuple[Stroke, ...]:
        return (Stroke(((x, y),), r),)

    square = (Stroke(((0, 0), (2, 0), (2, 2), (0, 2)), 0, True),)
    assert closest_points(square, disc(4, 1, 0.5)) == (1.5, (2, 1), (3.5, 1))
    assert closest_points(square, disc(1, 1, 0.5))[0] == 0
    assert closest_points(disc(0, 0, 1), disc(1.5, 0, 1))[0] == 0
    cross = (Stroke(((-1, 1), (3, 1)), 0.1),)
    assert closest_points(square, cross)[0] == 0


def test_conditions_have_three_answers() -> None:
    classes = NetClasses(
        {
            "net_settings": {
                "classes": [{"name": "Default"}, {"name": "HV", "priority": 0}],
                "netclass_assignments": {"B": ["HV"]},
            }
        }
    )
    segment = build("segment", build("width", 0.2))
    a = RuleItem(segment, "track", "A", frozenset({"F.Cu"}))
    b = RuleItem(build("via", build("drill", 0.3)), "via", "B", frozenset({"F.Cu", "B.Cu"}))

    def ask(text: str) -> bool | None:
        answer = evaluate(text, a, b, "F.Cu", classes)
        return None if isinstance(answer, Unknown) else answer

    expected: dict[str, bool | None] = {
        "A.NetClass == 'HV'": True,
        "A.NetClass == 'hv' && B.NetClass == 'Default'": True,
        "A.hasNetclass('H*') && B.Type == 'Track'": True,
        "A.NetName == 'C'": False,
        "A.Width > 0.1mm": True,
        "A.Type == 'Track' && A.Width > 10mil": False,
        "A.Type == 'Via' && A.Hole_Size <= 0.3mm": True,
        "!(A.Type == 'Via' || A.Type == 'Track')": False,
        "A.existsOnLayer('B.Cu') && L == 'F.Cu'": True,
        "A.insideArea('x')": None,
        "A.insideArea('x') && A.NetName == 'C'": False,
        "A.insideArea('x') || A.NetName == 'A'": True,
        # || comes before &&, so this is ... && (false || true)
        "A.NetName == 'C' && A.Type == 'Pad' || A.Type == 'Track'": False,
        "A.noSuch('x')": None,
        "A.Width > 3": None,
        "A.Width + 1mm > 1mm": None,
        "A.Type == ": None,
    }
    assert {text: ask(text) for text in expected} == expected
