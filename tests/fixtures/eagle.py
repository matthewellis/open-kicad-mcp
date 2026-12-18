# SPDX-License-Identifier: Apache-2.0
"""Small Eagle XML designs written for these tests; no third-party design is used.

Sheet 1: R1 from VIN to the + input of op-amp gate A, which is a follower (FB); the op-amp's
power gate on VIN and GND. Sheet 2: R2, mirrored and turned (MR90), from VIN to GND, and gate B
as a follower whose + input is on VIN. VIN is on both sheets.
"""

from __future__ import annotations

import itertools
from pathlib import Path

LAYERS = """<layers>
<layer number="1" name="Top" color="4" fill="1" visible="yes" active="yes"/>
<layer number="16" name="Bottom" color="1" fill="1" visible="yes" active="yes"/>
<layer number="20" name="Dimension" color="15" fill="1" visible="yes" active="yes"/>
<layer number="21" name="tPlace" color="7" fill="1" visible="yes" active="yes"/>
<layer number="25" name="tNames" color="7" fill="1" visible="yes" active="yes"/>
<layer number="91" name="Nets" color="2" fill="1" visible="yes" active="yes"/>
<layer number="94" name="Symbols" color="4" fill="1" visible="yes" active="yes"/>
<layer number="95" name="Names" color="7" fill="1" visible="yes" active="yes"/>
<layer number="96" name="Values" color="7" fill="1" visible="yes" active="yes"/>
</layers>"""

PACKAGES = """<packages>
<package name="R0805">
<smd name="1" x="-0.95" y="0" dx="1.3" dy="1.5" layer="1"/>
<smd name="2" x="0.95" y="0" dx="1.3" dy="1.5" layer="1"/>
</package>
<package name="SO8">
<smd name="1" x="-2.7" y="1.905" dx="1.5" dy="0.6" layer="1"/>
<smd name="2" x="-2.7" y="0.635" dx="1.5" dy="0.6" layer="1"/>
<smd name="3" x="-2.7" y="-0.635" dx="1.5" dy="0.6" layer="1"/>
<smd name="4" x="-2.7" y="-1.905" dx="1.5" dy="0.6" layer="1"/>
<smd name="5" x="2.7" y="-1.905" dx="1.5" dy="0.6" layer="1"/>
<smd name="6" x="2.7" y="-0.635" dx="1.5" dy="0.6" layer="1"/>
<smd name="7" x="2.7" y="0.635" dx="1.5" dy="0.6" layer="1"/>
<smd name="8" x="2.7" y="1.905" dx="1.5" dy="0.6" layer="1"/>
</package>
</packages>"""

SYMBOLS = """<symbols>
<symbol name="R">
<wire x1="-2.54" y1="-0.889" x2="2.54" y2="-0.889" width="0.254" layer="94"/>
<wire x1="2.54" y1="0.889" x2="-2.54" y2="0.889" width="0.254" layer="94"/>
<wire x1="2.54" y1="-0.889" x2="2.54" y2="0.889" width="0.254" layer="94"/>
<wire x1="-2.54" y1="-0.889" x2="-2.54" y2="0.889" width="0.254" layer="94"/>
<text x="-2.54" y="1.524" size="1.778" layer="95">&gt;NAME</text>
<text x="-2.54" y="-3.302" size="1.778" layer="96">&gt;VALUE</text>
<pin name="1" x="-5.08" y="0" visible="off" length="short" direction="pas"/>
<pin name="2" x="5.08" y="0" visible="off" length="short" direction="pas" rot="R180"/>
</symbol>
<symbol name="OPAMP">
<wire x1="-5.08" y1="5.08" x2="-5.08" y2="-5.08" width="0.4064" layer="94"/>
<wire x1="-5.08" y1="-5.08" x2="5.08" y2="0" width="0.4064" layer="94"/>
<wire x1="5.08" y1="0" x2="-5.08" y2="5.08" width="0.4064" layer="94"/>
<text x="2.54" y="3.81" size="1.778" layer="95">&gt;NAME</text>
<pin name="+IN" x="-7.62" y="2.54" visible="pad" length="short" direction="in"/>
<pin name="-IN" x="-7.62" y="-2.54" visible="pad" length="short" direction="in"/>
<pin name="OUT" x="7.62" y="0" visible="pad" length="short" direction="out" rot="R180"/>
</symbol>
<symbol name="PWR">
<text x="1.27" y="0" size="1.778" layer="95">&gt;NAME</text>
<pin name="V+" x="0" y="2.54" visible="pad" length="short" direction="pwr" rot="R270"/>
<pin name="V-" x="0" y="-2.54" visible="pad" length="short" direction="pwr" rot="R90"/>
</symbol>
<symbol name="GND">
<wire x1="-1.905" y1="0" x2="1.905" y2="0" width="0.254" layer="94"/>
<text x="-2.54" y="-2.54" size="1.778" layer="96">&gt;VALUE</text>
<pin name="GND" x="0" y="0" visible="off" length="point" direction="sup" rot="R90"/>
</symbol>
<symbol name="FRAME">
<frame x1="0" y1="0" x2="100" y2="80" columns="4" rows="4" layer="94"/>
</symbol>
</symbols>"""

DEVICESETS = """<devicesets>
<deviceset name="R" prefix="R">
<gates><gate name="G$1" symbol="R" x="0" y="0"/></gates>
<devices><device name="" package="R0805">
<connects><connect gate="G$1" pin="1" pad="1"/><connect gate="G$1" pin="2" pad="2"/></connects>
</device></devices>
</deviceset>
<deviceset name="LM358" prefix="U">
<gates>
<gate name="A" symbol="OPAMP" x="0" y="0"/>
<gate name="B" symbol="OPAMP" x="0" y="-12.7"/>
<gate name="P" symbol="PWR" x="0" y="10"/>
</gates>
<devices><device name="" package="SO8">
<connects>
<connect gate="A" pin="+IN" pad="3"/><connect gate="A" pin="-IN" pad="2"/>
<connect gate="A" pin="OUT" pad="1"/>
<connect gate="B" pin="+IN" pad="5"/><connect gate="B" pin="-IN" pad="6"/>
<connect gate="B" pin="OUT" pad="7"/>
<connect gate="P" pin="V+" pad="8"/><connect gate="P" pin="V-" pad="4"/>
</connects>
</device></devices>
</deviceset>
<deviceset name="GND">
<gates><gate name="1" symbol="GND" x="0" y="0"/></gates>
<devices><device name=""/></devices>
</deviceset>
<deviceset name="A4L-LOC">
<gates><gate name="G$1" symbol="FRAME" x="0" y="0"/></gates>
<devices><device name=""/></devices>
</deviceset>
</devicesets>"""


def _wires(*points: tuple[float, float]) -> str:
    return "".join(
        f'<wire x1="{a[0]}" y1="{a[1]}" x2="{b[0]}" y2="{b[1]}" width="0.1524" layer="91"/>'
        for a, b in itertools.pairwise(points)
    )


def _pin(part: str, gate: str, pin: str) -> str:
    return f'<pinref part="{part}" gate="{gate}" pin="{pin}"/>'


def _label(x: float, y: float) -> str:
    return f'<label x="{x}" y="{y}" size="1.778" layer="95"/>'


SHEET_1 = f"""<sheet>
<instances>
<instance part="FRAME1" gate="G$1" x="0" y="0"/>
<instance part="R1" gate="G$1" x="12.7" y="25.4"/>
<instance part="U1" gate="A" x="30.48" y="22.86"/>
<instance part="U1" gate="P" x="30.48" y="38.1"/>
<instance part="GND1" gate="1" x="30.48" y="30.48"/>
</instances>
<nets>
<net name="VIN" class="0">
<segment>{_pin("R1", "G$1", "1")}{_wires((7.62, 25.4), (2.54, 25.4))}{_label(2.54, 25.4)}</segment>
<segment>{_pin("U1", "P", "V+")}{_wires((30.48, 40.64), (30.48, 45.72))}</segment>
</net>
<net name="N$1" class="0">
<segment>{_pin("R1", "G$1", "2")}{_pin("U1", "A", "+IN")}{
    _wires((17.78, 25.4), (22.86, 25.4))
}</segment>
</net>
<net name="FB" class="0">
<segment>{_pin("U1", "A", "-IN")}{_pin("U1", "A", "OUT")}{
    _wires(
        (22.86, 20.32),
        (20.32, 20.32),
        (20.32, 15.24),
        (40.64, 15.24),
        (40.64, 22.86),
        (38.1, 22.86),
    )
}</segment>
</net>
<net name="GND" class="0">
<segment>{_pin("U1", "P", "V-")}{_pin("GND1", "1", "GND")}{
    _wires((30.48, 35.56), (30.48, 30.48))
}</segment>
</net>
</nets>
</sheet>"""

SHEET_2 = f"""<sheet>
<instances>
<instance part="R2" gate="G$1" x="12.7" y="25.4" rot="MR90"/>
<instance part="U1" gate="B" x="30.48" y="25.4"/>
<instance part="GND2" gate="1" x="12.7" y="15.24"/>
</instances>
<nets>
<net name="VIN" class="0">
<segment>{_pin("R2", "G$1", "1")}{_wires((12.7, 30.48), (12.7, 35.56))}{
    _label(12.7, 35.56)
}</segment>
<segment>{_pin("U1", "B", "+IN")}{_wires((22.86, 27.94), (17.78, 27.94))}{
    _label(17.78, 27.94)
}</segment>
</net>
<net name="GND" class="0">
<segment>{_pin("R2", "G$1", "2")}{_pin("GND2", "1", "GND")}{
    _wires((12.7, 20.32), (12.7, 15.24))
}</segment>
</net>
<net name="OUT2" class="0">
<segment>{_pin("U1", "B", "-IN")}{_pin("U1", "B", "OUT")}{
    _wires(
        (22.86, 22.86), (20.32, 22.86), (20.32, 17.78), (40.64, 17.78), (40.64, 25.4), (38.1, 25.4)
    )
}</segment>
</net>
</nets>
</sheet>"""

SCHEMATIC = f"""<?xml version="1.0" encoding="utf-8"?>
<!DOCTYPE eagle SYSTEM "eagle.dtd">
<!-- SPDX-License-Identifier: Apache-2.0 -->
<eagle version="9.6.2">
<drawing>
{LAYERS}
<schematic>
<libraries>
<library name="okm">
{PACKAGES}
{SYMBOLS}
{DEVICESETS}
</library>
</libraries>
<parts>
<part name="FRAME1" library="okm" deviceset="A4L-LOC" device=""/>
<part name="R1" library="okm" deviceset="R" device="" value="10k"/>
<part name="R2" library="okm" deviceset="R" device="" value="4k7"/>
<part name="U1" library="okm" deviceset="LM358" device="" value="LM358"/>
<part name="GND1" library="okm" deviceset="GND" device=""/>
<part name="GND2" library="okm" deviceset="GND" device=""/>
</parts>
<sheets>
{SHEET_1}
{SHEET_2}
</sheets>
</schematic>
</drawing>
</eagle>
"""

BOARD = f"""<?xml version="1.0" encoding="utf-8"?>
<!DOCTYPE eagle SYSTEM "eagle.dtd">
<!-- SPDX-License-Identifier: Apache-2.0 -->
<eagle version="9.6.2">
<drawing>
{LAYERS}
<board>
<plain>
<wire x1="0" y1="0" x2="30" y2="0" width="0" layer="20"/>
<wire x1="30" y1="0" x2="30" y2="20" width="0" layer="20"/>
<wire x1="30" y1="20" x2="0" y2="20" width="0" layer="20"/>
<wire x1="0" y1="20" x2="0" y2="0" width="0" layer="20"/>
</plain>
<libraries><library name="okm">{PACKAGES}</library></libraries>
<classes><class number="0" name="default" width="0" drill="0"/></classes>
<elements>
<element name="R1" library="okm" package="R0805" value="10k" x="8" y="10"/>
<element name="R2" library="okm" package="R0805" value="4k7" x="8" y="5" rot="R90"/>
<element name="U1" library="okm" package="SO8" value="LM358" x="20" y="10"/>
</elements>
<signals>
<signal name="VIN">
<contactref element="R1" pad="1"/><contactref element="R2" pad="1"/>
<contactref element="U1" pad="8"/><contactref element="U1" pad="5"/>
</signal>
<signal name="GND">
<contactref element="R2" pad="2"/><contactref element="U1" pad="4"/>
</signal>
</signals>
</board>
</drawing>
</eagle>
"""


def write_eagle(folder: Path, stem: str = "demo", *, schematic: bool = True) -> Path:
    """Write ``<stem>.brd`` (and ``<stem>.sch``) and return the board's path."""
    folder.mkdir(parents=True, exist_ok=True)
    board = folder / f"{stem}.brd"
    board.write_text(BOARD)
    if schematic:
        (folder / f"{stem}.sch").write_text(SCHEMATIC)
    return board
