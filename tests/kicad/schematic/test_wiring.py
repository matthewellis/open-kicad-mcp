# SPDX-License-Identifier: Apache-2.0
"""Splits, junctions, net safety and routes, checked against kicad-cli netlists."""

from __future__ import annotations

import itertools
import random
from pathlib import Path

import pytest

from open_kicad_mcp.errors import ErrorKind, OkmError
from open_kicad_mcp.kicad.cli import CliRunner
from open_kicad_mcp.kicad.netlist import export_netlist
from open_kicad_mcp.kicad.schematic import DesignTrace, SheetGraph, to_units, walk_hierarchy
from open_kicad_mcp.kicad.schematic.checks import net_merges, new_joins
from open_kicad_mcp.kicad.schematic.connectivity import Junction, Pin
from open_kicad_mcp.kicad.schematic.wiring import (
    FoundRoute,
    Obstacles,
    Settled,
    find_pin,
    find_route,
    settle_wiring,
    step,
    wire_node,
)
from open_kicad_mcp.kicad.sexpr import Document, Node, parse, parse_file
from tests.tools.schematic.builder import Design, Point

from .oracle import kicad_nets, random_sheet, traced_nets

Units = tuple[int, int]


def at(x: float, y: float) -> Units:
    return (to_units(x), to_units(y))


class Edited:
    """A written sheet with its graph before any change."""

    def __init__(self, design: Design) -> None:
        self.path = design.write()
        self.document: Document = parse_file(self.path)
        self.before = SheetGraph(parse(self.path.read_bytes()).root)

    @property
    def root(self) -> Node:
        return self.document.root

    def wire(self, *points: Point, head: str = "wire") -> Settled:
        for start, end in itertools.pairwise(points):
            node = wire_node(at(*start), at(*end), head="bus" if head == "bus" else "wire")
            self.root.insert_before(self.tail, node)
        return self.settle()

    @property
    def tail(self) -> Node:
        tail = self.root.find("sheet_instances")
        assert tail is not None
        return tail

    def settle(self) -> Settled:
        return settle_wiring(self.before, self.root)

    def remove(self, uuid: str) -> None:
        self.root.remove(next(n for n in self.root.nodes() if n.value_of("uuid") == uuid))


def ends(graph: SheetGraph) -> set[frozenset[Units]]:
    return {frozenset(w.ends) for w in graph.wires}


# Points and pins


def test_step() -> None:
    assert step(at(10, 10), 90, to_units(2.54)) == at(10, 7.46)


def test_find_pin(tmp_path: Path) -> None:
    design = Design(tmp_path)
    design.root.symbol("IC", "U1", (50.8, 50.8))
    graph = Edited(design).before
    assert find_pin(graph, "U1", "2").pin.number == "2"
    assert find_pin(graph, "U1", "C").pin.number == "3"
    for reference, pin, kind in (
        ("U1", "GND", ErrorKind.AMBIGUOUS_TARGET),
        ("U1", "99", ErrorKind.NOT_FOUND),
        ("U9", "1", ErrorKind.NOT_FOUND),
    ):
        with pytest.raises(OkmError) as info:
            find_pin(graph, reference, pin)
        assert info.value.kind is kind


# Splits and junctions


def test_t_splits_and_gets_a_junction_that_goes_with_the_branch(tmp_path: Path) -> None:
    design = Design(tmp_path)
    run = design.root.wire((40.64, 121.92), (60.96, 121.92))
    edited = Edited(design)
    settled = edited.wire((50.8, 111.76), (50.8, 121.92))
    assert settled.wires_split == 1
    assert settled.junctions_added == [at(50.8, 121.92)]
    assert [w.ends for w in settled.graph.wires if w.uuid == run] == [
        (at(40.64, 121.92), at(50.8, 121.92))
    ]
    assert len(settled.graph.wires) == 3
    assert len({w.uuid for w in settled.graph.wires}) == 3

    edited.before = settled.graph
    branch = next(w for w in settled.graph.wires if at(50.8, 111.76) in w.ends)
    edited.remove(branch.uuid)
    settled = edited.settle()
    assert settled.junctions_removed == [at(50.8, 121.92)]
    assert settled.junctions_added == []
    assert len(settled.graph.wires) == 2
    assert not settled.graph.junctions


def test_new_wire_breaks_at_what_it_passes_over(tmp_path: Path) -> None:
    design = Design(tmp_path)
    design.root.symbol("R", "R1", (50.8, 54.61))  # pin 1 at (50.8, 50.8)
    design.root.wire((60.96, 50.8), (60.96, 40.64))
    design.root.wire((71.12, 40.64), (71.12, 60.96))  # only crossed
    settled = Edited(design).wire((40.64, 50.8), (81.28, 50.8))
    assert settled.wires_split == 2
    assert settled.junctions_added == [at(50.8, 50.8), at(60.96, 50.8)]
    net = settled.graph.group_of(find_pin(settled.graph, "R1", "1"))
    assert net is not None
    assert len(net.wires) == 4


def test_untouched_places_stay_as_they_are(tmp_path: Path) -> None:
    design = Design(tmp_path)
    design.root.wire((50.8, 50.8), (71.12, 50.8))
    design.root.wire((60.96, 50.8), (60.96, 40.64))  # no junction: not joined in KiCad
    dot = design.root.junction((100, 100))
    settled = Edited(design).wire((10.16, 10.16), (20.32, 10.16))
    assert settled.wires_split == 0
    assert not settled.junctions_added
    assert [j.uuid for j in settled.graph.junctions] == [dot]
    assert len(new_joins(settled.graph, settled.graph)) == 0


def test_bus_t_gets_a_junction_but_wires_pass_it(tmp_path: Path) -> None:
    design = Design(tmp_path)
    design.root.bus((50.8, 50.8), (71.12, 50.8))
    edited = Edited(design)
    edited.wire((55.88, 50.8), (55.88, 40.64))
    assert len(edited.settle().graph.buses) == 1
    settled = edited.wire((60.96, 50.8), (60.96, 60.96), head="bus")
    assert len(settled.graph.buses) == 3
    assert [j.at for j in settled.graph.junctions] == [at(60.96, 50.8)]


# Net safety


def test_net_merges(tmp_path: Path) -> None:
    design = Design(tmp_path)
    for x, name in ((50.8, "A"), (71.12, "B"), (91.44, None), (111.76, None)):
        design.root.wire((x, 50.8), (x, 40.64))
        if name:
            design.root.label(name, (x, 50.8))

    def add(start: Point, end: Point) -> tuple[SheetGraph, SheetGraph]:
        edited = Edited(design)
        return edited.before, edited.wire(start, end).graph

    (merge,) = net_merges(*add((50.8, 40.64), (71.12, 40.64)))
    assert merge.names == ("A", "B")
    assert merge.at in (at(50.8, 40.64), at(71.12, 40.64))
    for start, end in (((71.12, 40.64), (91.44, 40.64)), ((91.44, 40.64), (111.76, 40.64))):
        before, after = add(start, end)
        assert net_merges(before, after) == []
        assert len(new_joins(before, after)) == 1
        assert new_joins(before, after)[0].at in (at(*start), at(*end))
        assert len(new_joins(after, before)) == 0


def test_a_new_name_on_a_named_net_is_a_merge(tmp_path: Path) -> None:
    def graph(*names: str) -> SheetGraph:
        design = Design(tmp_path)
        design.root.wire((50.8, 50.8), (71.12, 50.8))
        for i, name in enumerate(names):
            design.root.label(name, (50.8 + 5.08 * i, 50.8))
        return Edited(design).before

    (merge,) = net_merges(graph("GND"), graph("GND", "VCC"))
    assert merge.names == ("GND", "VCC")
    assert merge.at == at(55.88, 50.8)
    assert net_merges(graph("A", "B"), graph("A", "B", "A")) == []  # already so
    assert net_merges(graph("A", "B"), graph("A", "B", "C"))


def test_bus_merges(tmp_path: Path) -> None:
    design = Design(tmp_path)
    for y, name in ((50.8, "D[0..7]"), (71.12, "A[0..7]")):
        design.root.bus((50.8, y), (71.12, y))
        design.root.label(name, (55.88, y))
    edited = Edited(design)
    settled = edited.wire((60.96, 50.8), (60.96, 71.12), head="bus")
    (merge,) = net_merges(edited.before, settled.graph)
    assert merge.names == ("A[0..7]", "D[0..7]")


# Routes


def test_route_avoids_what_it_would_touch(tmp_path: Path) -> None:
    design = Design(tmp_path)
    start, end = at(50.8, 54.61), at(76.2, 46.99)
    graph = Edited(design).before
    found = find_route(Obstacles(graph), start, end)
    assert found == FoundRoute("hv", [start, at(76.2, 54.61), end])

    design.root.symbol("R", "R3", (63.5, 50.8))  # pin 2 on the horizontal leg
    graph = Edited(design).before
    found = find_route(Obstacles(graph), start, end, "hv")
    assert isinstance(found, list)
    assert [(r["item"], r["at"]) for r in found] == [
        ({"kind": "pin", "reference": "R3", "pin": "2"}, {"x": 63.5, "y": 54.61})
    ]
    # The other way is blocked by pin 1 of the same part, at y 46.99.
    found = find_route(Obstacles(graph), start, end)
    assert isinstance(found, list)
    assert {r["route"] for r in found} == {"hv", "vh"}


def test_contacts(tmp_path: Path) -> None:
    design = Design(tmp_path)
    design.root.wire((50.8, 50.8), (71.12, 50.8))
    design.root.label("N", (60.96, 50.8))
    obstacles = Obstacles(Edited(design).before)
    assert obstacles.contacts([at(55.88, 40.64), at(55.88, 60.96)]) == []
    assert len(obstacles.contacts([at(55.88, 40.64), at(55.88, 50.8)])) == 1
    assert len(obstacles.contacts([at(60.96, 40.64), at(60.96, 60.96)])) == 1
    assert len(obstacles.contacts([at(55.88, 50.8)])) == 1
    overlap = [at(40.64, 50.8), at(55.88, 50.8)]
    assert {c.at for c in obstacles.contacts(overlap)} == {at(50.8, 50.8), at(55.88, 50.8)}
    assert [c.at for c in obstacles.contacts(overlap, allowed=overlap)] == [at(50.8, 50.8)]
    assert obstacles.contacts([at(50.8, 50.8), at(40.64, 50.8)], allowed=[at(50.8, 50.8)]) == []


# Against KiCad

CASES = 30


@pytest.mark.kicad
async def test_random_edits_match_kicad(runner: CliRunner, major: int, tmp_path: Path) -> None:
    """Adds and deletes wires, then compares what joined with KiCad's own netlists."""
    compared = joined = 0
    for seed in range(CASES):
        rnd = random.Random(1000 + seed)
        edited = Edited(random_sheet(tmp_path / str(seed), seed, major))
        unclear = bool(edited.before.unclear_points)
        before = kicad_nets(await export_netlist(runner, edited.path))
        for wire in rnd.sample(edited.before.wires, min(2, len(edited.before.wires))):
            edited.remove(wire.uuid)
        edited.before = edited.settle().graph
        removed = edited.before
        pins = [p.at for p in removed.pins]
        added: set[str | None] = set()
        for _ in range(3):
            start, other = rnd.choice(pins), rnd.choice(pins)
            end = rnd.choice([(start[0], other[1]), (other[0], start[1])])
            if start != end:
                node = edited.root.insert_before(edited.tail, wire_node(start, end))
                added.add(node.value_of("uuid"))
        settled = edited.settle()
        for wire in settled.graph.wires:
            if wire.uuid in added:
                assert not any(
                    isinstance(i, (Pin, Junction)) and wire.passes(i.at)
                    for i in (*settled.graph.pins, *settled.graph.junctions)
                ), seed
        edited.path.write_bytes(edited.document.to_bytes())
        trace = DesignTrace(walk_hierarchy(edited.path))
        # Here KiCad's answer depends on its version (see SheetGraph).
        if unclear or any(g.unclear_points for g in trace.graphs.values()):
            continue
        after = kicad_nets(await export_netlist(runner, edited.path))
        assert traced_nets(trace).keys() == after.keys(), seed
        if not new_joins(removed, settled.graph):
            assert all(any(net <= old for old in before) for net in after), seed
        else:
            joined += 1
        compared += 1
    assert compared >= 12
    assert joined >= 5
