# SPDX-License-Identifier: Apache-2.0
"""Small circuits with known faults for the review tools."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from pathlib import Path

from open_kicad_mcp.kicad.sexpr import Node, build
from tests.tools.schematic.builder import SYMBOLS, Design, P, Sheet

AUDITED = ["VCC", "VDDA", "GND", "SDA", "SCL", "~{NRST}", "RESET_OUT", "IO"]
_TYPES = {"VCC": "power_in", "VDDA": "power_in", "GND": "power_in"}
#: Symbols that the other tests do not need. Pins of MCU: 1 VCC, 2 VDDA, 3 GND, 4 SDA, 5 SCL,
#: 6 NRST, 7 RESET_OUT, 8 IO.
EXTRA = {
    "MCU": [
        P(str(i + 1), (-7.62, -5.08 * i, 0), name, _TYPES.get(name, "bidirectional"))
        for i, name in enumerate(AUDITED)
    ],
    "C": [P("1", (0, 3.81, 270)), P("2", (0, -3.81, 90))],
    "CONN": [P("1", (-5.08, 0, 0), "VBUS"), P("2", (-5.08, -2.54, 0), "Pin_2")],
    "TP": [P("1", (0, 0, 90))],
    "LDO": [
        P("1", (-7.62, 0, 0), "IN", "power_in"),
        P("2", (0, -7.62, 90), "GND", "power_in"),
        P("3", (7.62, 0, 180), "OUT", "power_out"),
    ],
    "LED": [P("1", (-3.81, 0, 0), "K"), P("2", (3.81, 0, 180), "A")],
    "BUF": [P("1", (-7.62, 0, 0), "IN", "input"), P("2", (7.62, 0, 180), "OUT", "output")],
    "PACK": [
        P("1", (-5.08, 0, 0), "R1.1"),
        P("2", (-5.08, -5.08, 0), "R2.1"),
        P("3", (5.08, -5.08, 180), "R2.2"),
        P("4", (5.08, 0, 180), "R1.2"),
    ],
}
SYMBOLS.update(EXTRA)


def place(
    sheet: Sheet,
    symbol: str,
    reference: str | Sequence[str],
    at: tuple[float, float],
    nets: Mapping[str, str],
    *,
    value: str | None = None,
    fields: Mapping[str, str] | None = None,
    **flags: bool,
) -> None:
    """Place a part. ``nets`` maps pin numbers to names: ``+5V`` and ``GND`` are power symbols,
    ``g:X`` is a global label, ``nc`` a no-connect flag and anything else a local label."""
    sheet.symbol(symbol, reference, at, 0, None, value=value, **flags)
    node = sheet.symbols[-1].node
    for name, text in (fields or {}).items():
        node.append(_property(name, text))
    for pin in SYMBOLS[symbol]:
        if (net := nets.get(pin.number)) is None:
            continue
        point = (round(at[0] + pin.at[0], 4), round(at[1] - pin.at[1], 4))
        if net == "nc":
            sheet.no_connect(point)
        elif net.startswith("+") or net == "GND":
            sheet.power(net, point)
        elif net.startswith("g:"):
            sheet.glabel(net[2:], point)
        else:
            sheet.label(net, point)


def _property(name: str, text: str) -> Node:
    font = build("effects", build("font", build("size", 1.27, 1.27)))
    return build("property", name, text, build("at", 0, 0, 0), font)


MCU_NETS = {
    "1": "+3V3",
    "2": "VDDA",
    "3": "GND",
    "4": "SDA",
    "5": "SCL",
    "6": "NRST",
    "7": "RESET_OUT",
    "8": "nc",
}


def audited(folder: Path, *, major: int = 10, **changes: Mapping[str, str]) -> Design:
    """F-audit. VDDA has no capacitor, SCL and NRST no pull-up, and +5V only 100 nF.

    ``changes`` replaces nets of a part, for example ``R1={"2": "GND"}``.
    """
    design = Design(folder, major=major, name="audit")
    nets: dict[str, dict[str, str]] = {
        "U1": MCU_NETS,
        "C1": {"1": "+3V3", "2": "GND"},
        "R1": {"1": "+3V3", "2": "SDA"},
        "R9": {"1": "VDDA", "2": "+5V"},
        "J1": {"1": "VBUS_IN", "2": "SCL"},
        "J2": {"1": "NRST", "2": "RESET_OUT"},
        "C5": {"1": "+5V", "2": "GND"},
    }
    for reference, change in changes.items():
        nets[reference] = {**nets[reference], **change}
    root = design.root
    place(root, "MCU", "U1", (101.6, 50.8), nets["U1"])
    place(root, "C", "C1", (50.8, 50.8), nets["C1"], value="100nF")
    place(root, "C", "C5", (63.5, 50.8), nets["C5"], value="100nF")
    place(root, "R", "R1", (50.8, 76.2), nets["R1"], value="4k7")
    place(root, "R", "R9", (63.5, 76.2), nets["R9"], value="0R")
    place(root, "CONN", "J1", (50.8, 101.6), nets["J1"])
    place(root, "CONN", "J2", (76.2, 101.6), nets["J2"])
    return design


def clean(folder: Path, *, major: int = 10) -> Design:
    """The same circuit without faults: one supply, with everything an audit asks for."""
    design = Design(folder, major=major, name="clean")
    root = design.root
    fields = {"Footprint": "lib:X", "MPN": "X1"}
    nets = {**MCU_NETS, "2": "+3V3", "7": "nc"}
    place(root, "MCU", "U1", (101.6, 50.8), nets, fields=fields)
    supply = {"1": "+3V3", "2": "GND"}
    place(root, "C", "C1", (50.8, 50.8), supply, value="100nF", fields=fields)
    place(root, "C", "C2", (63.5, 50.8), supply, value="10uF 16V", fields=fields)
    for i, net in enumerate(("SDA", "SCL", "NRST")):
        at = (50.8 + 12.7 * i, 76.2)
        place(root, "R", f"R{i + 1}", at, {"1": "+3V3", "2": net}, value="4k7", fields=fields)
    place(root, "TP", "TP1", (101.6, 101.6), {"1": "+3V3"}, fields=fields)
    return design


def tree(folder: Path, *, major: int = 10) -> Design:
    """F-sch-hier: ``ch`` is used twice, and the only +3V3 capacitor is on ``pw``."""
    design = Design(folder, major=major, name="tree")
    ch, pw = design.sheet("ch.kicad_sch"), design.sheet("pw.kicad_sch")
    root = design.root
    root.box("A", ch, (50.8, 50.8), page="2")
    root.box("B", ch, (101.6, 50.8), page="3")
    root.box("P", pw, (152.4, 50.8), page="4")
    place(root, "R", "R1", (25.4, 50.8), {"1": "+3V3", "2": "GND"}, value="10k")
    nets = {"1": "+3V3", "2": "+3V3", "3": "GND", "8": "nc", "7": "nc", "6": "nc", "5": "nc"}
    place(ch, "MCU", ("U1", "U2"), (101.6, 50.8), {**nets, "4": "SIG"})
    place(ch, "R", ("R2", "R3"), (50.8, 50.8), {"1": "+3V3", "2": "SIG"}, value="10k")
    place(pw, "C", "C1", (50.8, 50.8), {"1": "+3V3", "2": "GND"}, value="100nF")
    return design
