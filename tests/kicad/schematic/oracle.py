# SPDX-License-Identifier: Apache-2.0
"""Compares our trace of a design with KiCad's netlist of it."""

from __future__ import annotations

import random
from pathlib import Path

from open_kicad_mcp.kicad.cli import CliRunner
from open_kicad_mcp.kicad.netlist import Netlist, export_netlist
from open_kicad_mcp.kicad.schematic import DesignTrace, walk_hierarchy
from open_kicad_mcp.kicad.schematic.symbols import mm, read_symbols, stacked_numbers
from tests.tools.schematic.builder import Design, Point

Nets = dict[frozenset[tuple[str, str]], str | None]


def kicad_nets(netlist: Netlist) -> Nets:
    """Component pins per net, with the name KiCad shows unless it made the name up."""
    return {
        frozenset((n.reference, n.pin) for n in net.nodes): net.name if net.named else None
        for net in netlist.nets
    }


def traced_nets(trace: DesignTrace) -> Nets:
    found: Nets = {}
    for net in trace.nets:
        pins = frozenset(
            (trace.reference(sheet, pin), number)
            for sheet, pin in net.pins
            for number in stacked_numbers(pin.pin.number)
        )
        if pins:
            found[pins] = net.name if net.named else None
    return found


async def assert_same_nets(runner: CliRunner, root: Path) -> DesignTrace:
    trace = DesignTrace(walk_hierarchy(root))
    assert traced_nets(trace) == kicad_nets(await export_netlist(runner, root))
    return trace


def pin_points(design: Design) -> list[Point]:
    """Where the pins of the root sheet are."""
    design.write()
    root = walk_hierarchy(design.root.path).root.root
    return [(mm(p.at[0]), mm(p.at[1])) for s in read_symbols(root) for p in s.pins]


def random_sheet(folder: Path, seed: int, major: int) -> Design:
    """One crowded sheet: turned and mirrored parts, and wires and names in random places."""
    rnd = random.Random(seed)
    design = Design(folder, major=major)
    sheet = design.root

    def somewhere() -> Point:
        return (50.8 + 2.54 * rnd.randrange(14), 50.8 + 2.54 * rnd.randrange(12))

    for i in range(rnd.randrange(4, 9)):
        name = rnd.choice(["R", "R", "ASYM", "HIDDEN", "SHARED"])
        x, y = somewhere()
        sheet.symbol(
            name,
            f"U{i + 1}",
            (x, round(y + rnd.choice([0, 1.27]), 4)),
            rnd.choice([0, 90, 180, 270]),
            rnd.choice([None, None, "x", "y"]),
            unit=rnd.choice([1, 2]) if name == "SHARED" else 1,
        )
    pins = pin_points(design)
    spots = list(pins)
    for _ in range(rnd.randrange(3, 10)):
        start = rnd.choice(pins) if rnd.random() < 0.6 else somewhere()
        end = rnd.choice([rnd.choice(pins), (start[0], somewhere()[1]), (somewhere()[0], start[1])])
        if start != end:
            middle = (round((start[0] + end[0]) / 2, 4), round((start[1] + end[1]) / 2, 4))
            sheet.wire(start, end)
            spots += [start, end, middle]
    names = ["AA", "BB", "CC", "DD"]
    for _ in range(rnd.randrange(2, 7)):
        kind = rnd.choice(["label", "label", "global_label", "hierarchical_label"])
        sheet.label(rnd.choice(names), rnd.choice(spots), kind=kind)
    for _ in range(rnd.randrange(4)):
        sheet.power(rnd.choice([*names, "PWR_FLAG"]), rnd.choice(spots))
    for _ in range(rnd.randrange(4)):
        sheet.junction(rnd.choice(spots))
    if rnd.random() < 0.5:
        sheet.no_connect(rnd.choice(spots))
    return design
