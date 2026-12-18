# SPDX-License-Identifier: Apache-2.0
"""Hand-written fabrication files with known geometry, and a small set that looks like KiCad's."""

from __future__ import annotations

import math
import zipfile
from dataclasses import dataclass
from pathlib import Path

HEAD = "%FSLAX46Y46*%\n%MOMM*%\n"
END = "M02*\n"


@dataclass(frozen=True)
class Expected:
    """flashes, draws, arcs, regions; bounding box in mm; dark area in mm2."""

    text: str
    counts: tuple[int, int, int, int]
    box: tuple[float, float, float, float]
    area: float
    warnings: frozenset[str] = frozenset()


def mm(value: float) -> str:
    return str(round(value * 1_000_000))


def at(x: float, y: float, code: str = "D03", i: float | None = None, j: float = 0) -> str:
    arc = "" if i is None else f"I{mm(i)}J{mm(j)}"
    return f"X{mm(x)}Y{mm(y)}{arc}{code}*\n"


HEXAGON = 3 * math.sqrt(3) / 2  # area for a circumradius of 1
DEPRECATED = frozenset({"deprecated_command"})

#: F-INV-gbr-hand
HAND: dict[str, Expected] = {
    "standard apertures": Expected(
        HEAD + "%ADD10C,2*%\n%ADD11R,3X1*%\n%ADD12O,3X1*%\n%ADD13P,2X6X0*%\n%ADD14C,2X1*%\n"
        "D10*\n" + at(0, 0) + "D11*\n" + at(10, 0) + "D12*\n" + at(20, 0)
        + "D13*\n" + at(30, 0) + "D14*\n" + at(40, 0) + END,
        (5, 0, 0, 0),
        (-1, -1, 41, 1),
        math.pi + 3 + (2 + math.pi / 4) + HEXAGON + math.pi * 0.75,
    ),
    "macro with arithmetic": Expected(
        # Primitives 21 (4 x $1), 20 (bar), 1, 4 (triangle), 5 (square) and a cleared circle.
        HEAD + "%AMTHING*\n0 a comment*\n$2=$1x2-1*\n21,1,4,$1,0,0,0*\n20,1,$2/3,10,0,12,0,0*\n"
        "1,1,2,20,0*\n4,1,3,30,0,32,0,30,2,30,0,0*\n5,1,4,40,0,2,0*\n1,0,1,0,0*%\n"
        "%ADD10THING,2*%\nD10*\n" + at(5, 5) + END,
        (1, 0, 0, 0),
        (3, 4, 46, 7),
        8 - math.pi / 4 + 2 * 1 + math.pi + 2 + 2,
    ),
    "macro thermal, turned": Expected(
        HEAD + "%AMT*7,0,0,4,2,0.5,45*%\n%ADD10T*%\nD10*\n" + at(0, 0) + END,
        (1, 0, 0, 0),
        # 45 degrees put the gaps on the diagonals, so the ring reaches its full extent.
        (-2, -2, 2, 2),
        # Ring minus four gaps: each is a 0.5 wide strip between the circles.
        math.pi * 3 - 4 * (
            (0.25 * math.sqrt(4 - 0.0625) + 4 * math.asin(0.125))
            - (0.25 * math.sqrt(1 - 0.0625) + math.asin(0.25))
        ),
    ),
    "lines and arcs": Expected(
        HEAD + "%ADD10C,1*%\nD10*\nG01*\n" + at(0, 0, "D02") + at(10, 0, "D01")
        + "G75*\nG03*\n" + at(20, 0, "D02") + at(25, 5, "D01", 0, 5)
        + "G02*\n" + at(40, 0, "D02") + at(40, 0, "D01", 3, 0) + END,
        (0, 1, 2, 0),
        (-0.5, -3.5, 46.5, 5.5),
        (10 + math.pi / 4) + (math.pi / 2 * 5 + math.pi / 4) + 2 * math.pi * 3,
    ),
    "single quadrant": Expected(
        HEAD + "%ADD10C,1*%\nD10*\nG74*\nG03*\n" + at(5, 0, "D02") + at(0, 5, "D01", 5, 0) + END,
        (0, 0, 1, 0),
        (-0.5, -0.5, 5.5, 5.5),
        math.pi / 2 * 5 + math.pi / 4,
        DEPRECATED,
    ),
    "region with an arc and a clear hole": Expected(
        HEAD + "%ADD10C,2*%\nG36*\nG01*\n" + at(0, 0, "D02") + at(10, 0, "D01") + at(10, 10, "D01")
        + "G75*\nG03*\n" + at(0, 10, "D01", -5, 0) + "G01*\n" + at(0, 0, "D01") + "G37*\n"
        "%LPC*%\nD10*\n" + at(5, 5) + "%LPD*%\n" + at(5, 5 - 4.5) + END,
        (2, 0, 0, 1),
        (0, -0.5, 10, 15),
        # The last dark flash sticks out below the region by a circle segment.
        100 + math.pi * 25 / 2 - math.pi + math.acos(0.5) - 0.5 * math.sqrt(0.75),
    ),
    "step and repeat": Expected(
        HEAD + "%ADD10C,1*%\n%ADD11R,1X1*%\n%SRX3Y2I10J20*%\nD10*\n" + at(0, 0) + "D11*\n"
        + at(2, 0) + "%SR*%\n" + END,
        (12, 0, 0, 0),
        (-0.5, -0.5, 22.5, 20.5),
        6 * (math.pi / 4 + 1),
    ),
    "block aperture, transformed": Expected(
        # A 2 x 1 pad at (3, 0) in the block: mirrored to (-3, 0), then turned to (0, -3).
        HEAD + "%ADD10R,2X1*%\n%ABD11*%\nD10*\n" + at(3, 0) + "%AB*%\nD11*\n%LMX*%\n%LR90*%\n"
        "%LS2*%\n" + at(0, 0) + END,
        (1, 0, 0, 0),
        (-1, -8, 1, -4),
        8,
    ),
    "rotated flash": Expected(
        HEAD + "%ADD10R,4X2*%\nD10*\n%LR90*%\n" + at(0, 0) + "%LR0*%\n%LS0.5*%\n" + at(10, 0) + END,
        (2, 0, 0, 0),
        (-1, -2, 11, 2),
        10,
    ),
    "deprecated inch file": Expected(
        "G04 old*\n%FSLAX24Y24*%\nG70*\n%IPPOS*%\n%LNTOP*%\n%ADD10C,0.1*%\nG54D10*\n"
        "X0Y0D02*\nX10000D01*\nX20000*\n" + END,
        (0, 2, 0, 0),
        (-1.27, -1.27, 52.07, 1.27),
        50.8 * 2.54 + math.pi * 1.27**2,
        DEPRECATED,
    ),
    "trailing zeros, image offset and rotation": Expected(
        "%FSTAX23Y23*%\n%MOMM*%\n%IR90*%\n%OFA1B0*%\n%ADD10R,2X1*%\nD10*\nX1Y0D03*\n" + END,
        (1, 0, 0, 0),
        # "1" is 10 mm; moved to x = 11, then turned onto the Y axis.
        (-0.5, 10, 0.5, 12),
        2,
        DEPRECATED,
    ),
    "square aperture draw": Expected(
        HEAD + "%ADD10R,1X1*%\nD10*\n" + at(0, 0, "D02") + at(3, 3, "D01") + END,
        (0, 1, 0, 0),
        (-0.5, -0.5, 3.5, 3.5),
        1 + 2 * 3,
        DEPRECATED,
    ),
}  # fmt: skip


@dataclass(frozen=True)
class ExpectedDrill:
    text: str
    units: str
    zeros: str
    #: tool -> (diameter in mm, hits, slots, plated)
    tools: dict[int, tuple[float, int, int, bool | None]]
    box: tuple[float, float, float, float]


#: F-INV-drl-hand
DRILLS: dict[str, ExpectedDrill] = {
    "decimal metric": ExpectedDrill(
        "M48\n; #@! TF.FileFunction,MixedPlating,1,2\nFMAT,2\nMETRIC\n"
        "; #@! TA.AperFunction,Plated,PTH,ViaDrill\nT1C0.3\n"
        "; #@! TA.AperFunction,NonPlated,NPTH,ComponentDrill\nT2C3.0\n%\nG90\nG05\n"
        "T1\nX1.0Y2.0\nX5.0\nT2\nX10.0Y-5.0\nM30\n",
        "mm", "none",
        {1: (0.3, 2, 0, True), 2: (3.0, 1, 0, False)},
        (0.85, -6.5, 11.5, 2.15),
    ),
    "inch, leading zeros left out": ExpectedDrill(
        "M48\nINCH,TZ\n;TYPE=PLATED\nT01C0.0400F200S65\n;TYPE=NON_PLATED\nT02C0.1\n%\n"
        "T01\nX10000Y5000\nX020000\nT02\nY0\nM30\n",
        "in", "leading",
        {1: (1.016, 2, 0, True), 2: (2.54, 1, 0, False)},
        (25.4 - 0.508, -1.27, 50.8 + 1.27, 12.7 + 0.508),
    ),
    "metric, trailing zeros left out": ExpectedDrill(
        "M48\nMETRIC,LZ,000.000\nT1C1.0\n%\nT1\nX01Y02\nX-0105\nT0\nM30\n",
        "mm", "trailing",
        {1: (1.0, 2, 0, None)},
        (-11, 19.5, 10.5, 20.5),
    ),
    "slots": ExpectedDrill(
        "M48\nMETRIC\n; FORMAT={3:3/ absolute / metric / suppress leading zeros}\nT1C1.0\n%\n"
        "G90\nG05\nT1\nX0Y0G85X5000Y0\nG00X10000Y0\nM15\nG01X10000Y5000\nG01X15000Y5000\nM16\n"
        "G05\nX20000Y0\nG00X30000Y0\nM15\nG03X28000Y0A1000\nM16\nG05\nM30\n",
        "mm", "leading",
        {1: (1.0, 1, 3, None)},
        (-0.5, -0.5, 30.5, 5.5),
    ),
    "repeated hole": ExpectedDrill(
        "M48\nMETRIC\nT1C1.0\n%\nT1\nX0.0Y0.0\nR3X2.0\nM30\n",
        "mm", "none",
        {1: (1.0, 4, 0, None)},
        (-0.5, -0.5, 6.5, 0.5),
    ),
}  # fmt: skip


def board_set(
    folder: Path,
    *,
    offset: tuple[float, float] = (0, 0),
    via: tuple[float, float] = (15, 5),
    via_drill: float = 0.3,
    edge: float = 20,
    date: str = "2026-01-01",
    net: str = "/GND",
) -> Path:
    """A 20 x 10 mm board: one resistor, one GND track to a via, outline, silkscreen, drill."""
    folder.mkdir(parents=True)
    dx, dy = offset

    def place(x: float, y: float, code: str = "D03") -> str:
        return at(x + dx, y + dy, code)

    def write(name: str, function: str, body: str) -> None:
        head = f"%TF.CreationDate,{date}*%\n%TF.FileFunction,{function}*%\n"
        head += "%TF.FilePolarity,Positive*%\n" + HEAD
        (folder / name).write_text(head + body + END)

    via_pad = f"%TO.N,{net}*%\nD11*\n" + place(*via) + "%TD*%\n"
    apertures = (
        "%TA.AperFunction,SMDPad,CuDef*%\n%ADD10R,1X1.4*%\n%TD*%\n"
        "%TA.AperFunction,ViaPad*%\n%ADD11C,0.6*%\n%TD*%\n"
        "%TA.AperFunction,Conductor*%\n%ADD12C,0.25*%\n%TD*%\n"
    )
    write(
        "demo-F_Cu.gtl",
        "Copper,L1,Top",
        apertures + "D10*\n%TO.P,R1,1*%\n%TO.N,/VIN*%\n" + place(4, 5)
        + f"%TO.P,R1,2*%\n%TO.N,{net}*%\n" + place(6, 5) + "%TD*%\n"
        + via_pad + f"%TO.N,{net}*%\nD12*\n" + place(6, 5, "D02") + place(15, 5, "D01") + "%TD*%\n",
    )  # fmt: skip
    write("demo-B_Cu.gbl", "Copper,L2,Bot", apertures + via_pad)
    legend = "%ADD10C,0.15*%\n%TO.C,R1*%\nD10*\n" + place(4, 7, "D02") + place(6, 7, "D01")
    write("demo-F_Silkscreen.gto", "Legend,Top", legend + "%TD*%\n")
    corners = [(0, 0), (edge, 0), (edge, 10), (0, 10), (0, 0)]
    path = "".join(place(x, y, "D01" if i else "D02") for i, (x, y) in enumerate(corners))
    write("demo-Edge_Cuts.gm1", "Profile,NP", "%ADD10C,0.05*%\nD10*\nG01*\n" + path)
    (folder / "demo-PTH.drl").write_text(
        f"M48\n; DRILL file date {date}\n; #@! TF.FileFunction,Plated,1,2,PTH\nFMAT,2\nMETRIC\n"
        f"T1C{via_drill}\n%\nG90\nG05\nT1\nX{via[0] + dx:.3f}Y{via[1] + dy:.3f}\nM30\n"
    )
    return folder


def evil_zip(path: Path, entry: str, mode: int = 0o100644) -> Path:
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr("demo-F_Cu.gtl", HEAD + END)
        info = zipfile.ZipInfo(entry)
        info.external_attr = mode << 16
        archive.writestr(info, "/etc/passwd")
    return path
