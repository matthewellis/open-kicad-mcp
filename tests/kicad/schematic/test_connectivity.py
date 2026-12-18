# SPDX-License-Identifier: Apache-2.0
"""Pins, sheet graphs and the design trace, checked against kicad-cli netlists."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from open_kicad_mcp.kicad.cli import CliRunner
from open_kicad_mcp.kicad.netlist import export_netlist
from open_kicad_mcp.kicad.schematic import (
    DesignTrace,
    SheetGraph,
    read_symbols,
    to_units,
    walk_hierarchy,
)
from open_kicad_mcp.kicad.schematic.connectivity import is_bus_name, resolve_name
from open_kicad_mcp.kicad.schematic.hierarchy import unescape
from open_kicad_mcp.kicad.schematic.symbols import stacked_numbers
from open_kicad_mcp.kicad.sexpr import parse
from tests.tools.schematic import builder
from tests.tools.schematic.builder import Design, P, Point, Sheet

from .oracle import assert_same_nets, kicad_nets, pin_points, random_sheet, traced_nets

ORIENTATIONS = [(r, m) for r in (0, 90, 180, 270) for m in (None, "x", "y")]


def units(x: float, y: float) -> tuple[int, int]:
    return (to_units(x), to_units(y))


def graph_of(design: Design) -> SheetGraph:
    return SheetGraph(walk_hierarchy(design.write()).root.root)


def group_refs(graph: SheetGraph, text: str) -> set[str]:
    group = graph.named(text)
    assert group is not None
    return {p.symbol.stored_reference for p in group.component_pins}


# Names


def test_names() -> None:
    assert unescape("a{slash}b{brace}c}") == "a/b{c}"
    assert resolve_name("${RAIL}_A{slash}B ${NO}", {"RAIL": "V5"}) == "V5_A/B ${NO}"
    for name in ("D[0..7]", "USB{DP DM}", "{A B}", "X{slash}D[1..0]"):
        assert is_bus_name(name), name
    for name in ("D0", "~{RST}", "V_{IN}", "a^{2}", "a{slash}b", "${VAR}", "A[1]"):
        assert not is_bus_name(name), name
    assert stacked_numbers("7") == ("7",)
    assert stacked_numbers("[1,3-5]") == ("1", "3", "4", "5")
    assert stacked_numbers("[A1-A3]") == ("A1", "A2", "A3")


# Pins


def test_pin_transform_reference_values(tmp_path: Path) -> None:
    design = Design(tmp_path)
    design.root.symbol("R", "R1", (100.33, 49.53))
    design.root.symbol("R", "C1", (139.7, 49.53), 90)
    design.write()
    r, c = read_symbols(walk_hierarchy(design.root.path).root.root)
    assert [(p.at, p.outward) for p in r.pins] == [
        (units(100.33, 45.72), 90),
        (units(100.33, 53.34), 270),
    ]
    assert [(p.at, p.outward) for p in c.pins] == [
        (units(135.89, 49.53), 180),
        (units(143.51, 49.53), 0),
    ]


def test_outward_is_away_from_the_body(tmp_path: Path) -> None:
    design = Design(tmp_path)
    for i, (rotation, mirror) in enumerate(ORIENTATIONS):
        design.root.symbol("ASYM", f"U{i}", (50.8 + 25.4 * i, 50.8), rotation, mirror)
    design.write()
    step = {0: (1, 0), 90: (0, -1), 180: (-1, 0), 270: (0, 1)}
    for symbol in read_symbols(walk_hierarchy(design.root.path).root.root):
        a, b, c, _ = (p for p in symbol.pins)
        # A and B are on one side of the body, C on the other.
        assert a.outward == b.outward == (c.outward + 180) % 360
        dx, dy = step[a.outward]
        assert (a.at[0] - c.at[0]) * dx + (a.at[1] - c.at[1]) * dy > 0


def test_units_styles_and_alternates(tmp_path: Path) -> None:
    design = Design(tmp_path)
    design.root.symbol("OPAMP2", "U1", (50.8, 50.8), unit=2)
    design.root.symbol("SHARED", "U2", (76.2, 50.8), unit=2)
    design.root.symbol("R", "U3", (101.6, 50.8))
    design.root.missing_definitions.add("R")
    design.write()
    opamp, shared, unknown = read_symbols(walk_hierarchy(design.root.path).root.root)
    assert [p.number for p in opamp.pins] == ["5", "6", "7"]
    assert sorted(p.number for p in shared.pins) == ["2", "9"]
    assert unknown.definition is None
    assert unknown.pins == ()
    sheet = parse("""(kicad_sch (lib_symbols (symbol "t:U"
        (symbol "U_1_1" (pin input line (at 0 0 0) (length 1) (name "PA0") (number "1")
          (alternate "TX" output line)))
        (symbol "U_1_2" (pin input line (at 5 0 0) (length 1) (name "PB0") (number "1")))))
      (symbol (lib_id "t:U") (at 10 10 0) (unit 1) (pin "1" (alternate "TX")))
      (symbol (lib_id "x:other") (lib_name "t:U") (at 10 10 0) (unit 1) (body_style 2)))""").root
    first, second = read_symbols(sheet)
    assert [(p.name, p.type, p.at) for p in first.pins] == [("TX", "output", units(10, 10))]
    assert [(p.name, p.at) for p in second.pins] == [("PB0", units(15, 10))]


@pytest.mark.kicad
async def test_pin_positions_match_kicad(runner: CliRunner, major: int, tmp_path: Path) -> None:
    design = Design(tmp_path / "p", major=major)
    for i, (rotation, mirror) in enumerate(ORIENTATIONS):
        at = (50.8 + 38.1 * (i % 6), 50.8 + 50.8 * (i // 6))
        design.root.symbol("ASYM", f"U{i}", at, rotation, mirror)
        design.root.symbol("OPAMP2", f"A{i}", (at[0], at[1] + 101.6), rotation, mirror, unit=2)
    design.write()
    expected: dict[frozenset[tuple[str, str]], str] = {}
    for symbol in read_symbols(walk_hierarchy(design.root.path).root.root):
        for pin in symbol.pins:
            key = (symbol.stored_reference, pin.number)
            expected[frozenset({key})] = f"/{key[0]}_{key[1]}"
            design.root.label(f"{key[0]}_{key[1]}", (pin.at[0] / 1e4, pin.at[1] / 1e4))
    found = kicad_nets(await export_netlist(runner, design.write()))
    assert len(expected) == 12 * 7
    assert found == expected


# One sheet


def contact(sheet: Sheet, x: float, reference: str) -> Point:
    """A part on the lower end of a vertical wire; returns the middle of the wire."""
    sheet.symbol("R", reference, (x, 54.61))
    sheet.wire((x, 50.8), (x, 40.64))
    return (x, 45.72)


def test_contacts_on_a_wire_span(tmp_path: Path) -> None:
    design = Design(tmp_path)
    sheet = design.root
    bare, joined, labelled = (contact(sheet, x, f"R{i}") for i, x in enumerate((50.8, 76.2, 101.6)))
    for i, point in enumerate((bare, joined)):
        sheet.wire(point, (point[0] + 10.16, point[1]))
        sheet.label(f"T{i}", (point[0] + 10.16, point[1]))
    sheet.junction(joined)
    sheet.label("ON", labelled)
    graph = graph_of(design)
    assert group_refs(graph, "T0") == set()
    assert group_refs(graph, "T1") == {"R1"}
    assert group_refs(graph, "ON") == {"R2"}
    assert graph.unclear_points == [units(*joined)]  # Eeschema would have split the wire


def test_label_where_wires_meet_is_reported(tmp_path: Path) -> None:
    design = Design(tmp_path)
    point = contact(design.root, 50.8, "R1")
    design.root.wire(point, (60.96, point[1]))
    design.root.label("N", point)
    graph = graph_of(design)
    assert group_refs(graph, "N") == {"R1"}
    assert graph.unclear_points == [units(*point)]


def test_names_join_and_rank(tmp_path: Path) -> None:
    design = Design(tmp_path)
    for i, name in enumerate(("R1", "R2", "R3", "R4")):
        design.root.symbol("R", name, (50.8 + 12.7 * i, 54.61))
    design.root.label("A", (50.8, 50.8))
    design.root.power("A", (63.5, 50.8))
    design.root.hlabel("H", (63.5, 50.8))
    design.root.label("H", (76.2, 50.8))
    design.root.power("PWR_FLAG", (88.9, 50.8))
    graph = graph_of(design)
    group = graph.named("H")
    assert group is not None
    assert group.name == "A"
    assert len(group.pieces) == 3
    assert group_refs(graph, "A") == {"R1", "R2", "R3"}
    assert group.leaves_sheet
    flag = graph.at(units(88.9, 50.8))
    assert graph.group_of(flag[0]) is graph.group_of(flag[1])
    assert {g.name for g in graph.groups if g.pins} == {"A", None}


SHEET_CASES = 40


@pytest.mark.kicad
async def test_random_sheets_match_kicad(runner: CliRunner, major: int, tmp_path: Path) -> None:
    compared = 0
    for seed in range(SHEET_CASES):
        root = random_sheet(tmp_path / str(seed), seed, major).write()
        trace = DesignTrace(walk_hierarchy(root))
        if any(g.unclear_points for g in trace.graphs.values()):
            continue
        ours, kicad = traced_nets(trace), kicad_nets(await export_netlist(runner, root))
        assert ours.keys() == kicad.keys(), seed
        # Which of two equally strong names wins depends on KiCad's version.
        for net in trace.nets:
            names = {n.text for part in net.parts for n in part.group.names}
            pins = frozenset((trace.reference(s, p), p.pin.number) for s, p in net.pins)
            if pins and len(names) < 2:
                assert ours[pins] == kicad[pins], seed
        compared += 1
    assert compared >= 15


@pytest.mark.kicad
async def test_sheet_matches_kicad(runner: CliRunner, major: int, tmp_path: Path) -> None:
    design = Design(tmp_path / "p", major=major)
    sheet = design.root
    # Crossing wires without a junction, and the same with wires broken at a junction.
    sheet.symbol("R", "R1", (50.8, 54.61))
    sheet.symbol("R", "R2", (60.96, 49.53))
    sheet.wire((50.8, 50.8), (50.8, 38.1))
    sheet.wire((45.72, 45.72), (60.96, 45.72))
    for end in ((76.2, 50.8), (76.2, 40.64), (71.12, 45.72), (86.36, 45.72)):
        sheet.wire((76.2, 45.72), end)
    sheet.junction((76.2, 45.72))
    sheet.symbol("R", "R3", (76.2, 54.61))
    sheet.symbol("R", "R4", (86.36, 49.53))
    # Pin on pin, a pin on a wire span, and a no-connect flag.
    sheet.symbol("R", "R5", (101.6, 54.61))
    sheet.symbol("R", "R6", (101.6, 46.99))
    sheet.no_connect((101.6, 43.18))
    sheet.symbol("R", "R7", (114.3, 54.61))
    sheet.wire((109.22, 50.8), (119.38, 50.8))
    sheet.label("SPAN", (109.22, 50.8))
    # Multi-unit parts, a shared pin, an invisible power pin and a power symbol flag.
    sheet.symbol("OPAMP2", "U1", (139.7, 50.8))
    sheet.symbol("OPAMP2", "U1", (139.7, 76.2), 180, "x", unit=2)
    sheet.wire((147.32, 50.8), (147.32, 73.66))
    sheet.label("V+", (137.16, 99.06))
    sheet.symbol("HIDDEN", "U2", (50.8, 101.6))
    sheet.symbol("HIDDEN", "U3", (76.2, 101.6))
    sheet.power("VDD", (101.6, 101.6))
    sheet.symbol("R", "R8", (101.6, 105.41))
    sheet.power("PWR_FLAG", (101.6, 101.6))
    # A bus with two members that meet again by name, and an escaped name with a variable.
    sheet.bus((165.1, 50.8), (165.1, 76.2))
    sheet.label("D[0..1]", (165.1, 50.8))
    for i, (name, y) in enumerate((("D0", 55.88), ("D1", 60.96), ("D0", 66.04))):
        sheet.entry((165.1, y - 2.54), (2.54, 2.54))
        sheet.wire((167.64, y), (172.72 + 7.62 * i, y))
        sheet.label(name, (170.18, y))
        sheet.symbol("R", f"R{10 + i}", (172.72 + 7.62 * i, y + 3.81))
    sheet.symbol("R", "R20", (203.2, 54.61))
    sheet.label("~{RST}{slash}${RAIL}", (203.2, 50.8))
    sheet.symbol("R", "R21", (215.9, 54.61))
    sheet.label("~{RST}{slash}V5", (215.9, 50.8))
    root = design.write()
    project = root.with_suffix(".kicad_pro")
    settings = {**json.loads(project.read_text()), "text_variables": {"RAIL": "V5"}}
    project.write_text(json.dumps(settings))
    trace = await assert_same_nets(runner, root)
    nets = {name: {r for r, _ in pins} for pins, name in traced_nets(trace).items() if name}
    assert nets["/D0"] == {"R10", "R12"}
    assert nets["/~{RST}/V5"] == {"R20", "R21"}
    assert nets["VDD"] == {"U2", "U3", "R8"}
    assert "/SPAN" not in nets


@pytest.mark.kicad
async def test_stacked_pins(
    runner: CliRunner, major: int, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    if major < 10:
        pytest.skip("stacked pin numbers are new in KiCad 10")
    monkeypatch.setitem(builder.SYMBOLS, "STACK", [P("[1,3-5]", (0, 0, 0)), P("2", (0, 5.08, 0))])
    design = Design(tmp_path / "p", major=major)
    design.root.symbol("STACK", "U1", (50.8, 50.8))
    design.root.label("S", (50.8, 50.8))
    await assert_same_nets(runner, design.write())


# Several sheets


def hierarchy_design(folder: Path, major: int = 10) -> Design:
    """Two uses of ``amp`` with ``deep`` inside, and every kind of name crossing them."""
    design = Design(folder, major=major)
    root, amp, deep = design.root, design.sheet("amp.kicad_sch"), design.sheet("deep.kicad_sch")
    for i, y in enumerate((50.8, 101.6)):
        right = 45.72
        pins = [("IN", (right, y + 5.08)), ("OUT", (right, y + 10.16)), ("AUX", (right, y + 15.24))]
        root.box(f"Amp {i + 1}", amp, (25.4, y), pins, page=str(2 + 2 * i))
        for j, offset in enumerate((5.08, 10.16, 15.24)):
            x = 58.42 + 15.24 * j
            root.wire((right, y + offset), (x, y + offset))
            root.symbol("R", f"R{10 * i + j + 1}", (x, round(y + offset + 3.81, 4)))
    root.label("DRIVE", (50.8, 55.88))
    root.glabel("SUPPLY", (50.8, 61.0 - 0.04))
    amp.symbol("R", ("R101", "R201"), (50.8, 54.61))
    amp.hlabel("IN", (50.8, 50.8))
    amp.label("EN", (50.8, 58.42))
    amp.symbol("R", ("R102", "R202"), (76.2, 54.61))
    amp.hlabel("OUT", (76.2, 50.8))
    amp.power("GND", (76.2, 58.42))
    amp.symbol("R", ("R103", "R203"), (101.6, 54.61))
    amp.hlabel("AUX", (101.6, 50.8))
    amp.box("Deep", deep, (127, 50.8), [("X", (127, 55.88))], page="3")
    amp.wire((101.6, 50.8), (114.3, 50.8))
    amp.wire((114.3, 50.8), (114.3, 55.88))
    amp.wire((114.3, 55.88), (127, 55.88))
    deep.symbol("R", ("R301", "R401"), (50.8, 54.61))
    deep.hlabel("X", (50.8, 50.8))
    deep.power("GND", (50.8, 58.42))
    root.symbol("R", "R50", (152.4, 54.61))
    root.label("EN", (152.4, 50.8))
    root.power("GND", (152.4, 58.42))
    return design


@pytest.mark.kicad
async def test_hierarchy_matches_kicad(runner: CliRunner, major: int, tmp_path: Path) -> None:
    trace = await assert_same_nets(runner, hierarchy_design(tmp_path / "p", major).write())
    nets = {name: {r for r, _ in pins} for pins, name in traced_nets(trace).items() if name}
    assert nets["/DRIVE"] == {"R1", "R101"}
    assert nets["SUPPLY"] == {"R2", "R102"}
    assert nets["/Amp 2/AUX"] == {"R13", "R203", "R401"}
    assert nets["/Amp 1/EN"] == {"R101"}
    assert nets["/EN"] == {"R50"}
    assert nets["GND"] == {"R50", "R102", "R202", "R301", "R401"}


@pytest.mark.kicad
async def test_sheet_pin_names_match_kicad(runner: CliRunner, major: int, tmp_path: Path) -> None:
    """The name of a sheet pin, alone and beside a net that has it as its second name."""
    design = Design(tmp_path / "p", major=major)
    root = design.root
    for i, labels in enumerate(([], ["global_label", "label"])):
        child = design.sheet(f"c{i}.kicad_sch")
        y = 50.8 + 50.8 * i
        root.box(f"S{i}", child, (25.4, y), [(f"P{i}", (45.72, y + 5.08))], page=str(i + 2))
        root.wire((45.72, y + 5.08), (58.42, y + 5.08))
        root.symbol("R", f"R{i}", (58.42, round(y + 8.89, 4)))
        root.symbol("R", f"R1{i}", (101.6, y))
        for kind, text in zip(labels, ("MAIN", f"P{i}"), strict=False):
            root.label(text, (101.6, round(y - 3.81, 4)), kind=kind)
        child.symbol("R", f"R2{i}", (50.8, 54.61))
        if labels:
            child.hlabel(f"P{i}", (50.8, 50.8))
    trace = await assert_same_nets(runner, design.write())
    names = {name for name in traced_nets(trace).values() if name}
    assert names == {"/P0", "MAIN"}


@pytest.mark.kicad
async def test_local_power(runner: CliRunner, major: int, tmp_path: Path) -> None:
    if major < 10:
        pytest.skip("local power symbols are new in KiCad 10")
    design = Design(tmp_path / "p", major=major)
    child = design.sheet("c.kicad_sch")
    design.root.box("C", child, (101.6, 50.8))
    for sheet, reference in ((design.root, "R1"), (child, "R2")):
        sheet.symbol("R", reference, (50.8, 54.61))
        sheet.power("local:VL", (50.8, 50.8))
    trace = await assert_same_nets(runner, design.write())
    assert {"/VL", "/C/VL"} <= set(traced_nets(trace).values())


def test_buses_between_sheets_are_reported(tmp_path: Path) -> None:
    design = hierarchy_design(tmp_path / "a")
    assert not DesignTrace(walk_hierarchy(design.write())).untraced_buses
    design.root.glabel("D[0..3]", (200, 200))
    assert DesignTrace(walk_hierarchy(design.write())).untraced_buses


def test_pin_points_helper(tmp_path: Path) -> None:
    design = Design(tmp_path)
    design.root.symbol("R", "R1", (50.8, 50.8))
    assert pin_points(design) == [(50.8, 46.99), (50.8, 54.61)]


def bus_entries(folder: Path, major: int = 10) -> Design:
    """Two entries that meet on a bus, two that meet with a wire, and two that only meet."""
    design = Design(folder, major=major)
    sheet = design.root
    sheet.bus((50.8, 50.8), (101.6, 50.8))
    sheet.label("D[0..7]", (50.8, 50.8))
    for i, (x, y, turn, size) in enumerate(
        ((60.96, 64.77, 0, (2.54, -2.54)), (66.04, 36.83, 180, (-2.54, 2.54)))
    ):
        toward = -1 if turn == 0 else 1
        pin, entry = (x, round(y + toward * 3.81, 2)), (x, round(y + toward * 11.43, 2))
        sheet.symbol("R", f"R{i + 1}", (x, y), turn)
        sheet.wire(pin, entry)
        sheet.entry(entry, size)
        sheet.label(f"D{i}", pin)
    for i, x in enumerate((101.6, 121.92)):
        sheet.symbol("R", f"R{2 * i + 3}", (x, 80.01))
        sheet.symbol("R", f"R{2 * i + 4}", (x + 5.08, 80.01))
        sheet.entry((x, 76.2), (2.54, -2.54))
        sheet.entry((x + 2.54, 73.66), (2.54, 2.54))
    sheet.wire((124.46, 73.66), (124.46, 66.04))
    return design


def test_bus_entries_do_not_join_each_other(tmp_path: Path) -> None:
    trace = DesignTrace(walk_hierarchy(bus_entries(tmp_path).write()))
    joined = {pins for pins in traced_nets(trace) if len(pins) > 1}
    assert joined == {frozenset({("R5", "1"), ("R6", "1")})}


@pytest.mark.kicad
async def test_kicad_agrees_on_bus_entries(tmp_path: Path, runner: CliRunner, major: int) -> None:
    await assert_same_nets(runner, bus_entries(tmp_path, major).write())
