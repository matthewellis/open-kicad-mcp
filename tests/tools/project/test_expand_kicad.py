# SPDX-License-Identifier: Apache-2.0
"""expand_text compared with what KiCad 10 writes into a plotted schematic."""

from __future__ import annotations

import html
import re
from pathlib import Path
from typing import Any

import pytest

from open_kicad_mcp.kicad.sexpr import build, parse_file

from .conftest import KiCadTools
from .demo import edit_json, write_demo

pytestmark = pytest.mark.kicad

VARIABLES = {
    "REV": "C",
    "N": "3",
    "E1": "@{1+1}",
    "D1": "${D2}",
    "D2": "${D3}",
    "D3": "deep",
    "TITLE": "mine",
    "EMPTY": "",
}
EXPRESSIONS = """4k7 | 2R2 | 47n5 | 1k*1 | 2.5k | 1.000000000001 | 1e-10 | "a"!="b" | "1"==1 | 1!=1
concat("a") | upper("abc") | max(5,"a") | max("7",5) | if(1,"a",2) | if(0,1/0,5)
beforefirst("abc","b") | avg(2,4,6) | pow(0,0) | pow(-1,0.5) | 2^10 | 2 ^ 3 ^ 2 | -(3) | (1
abs(1,2) | round(1.25,1) | round(1.005,2) | format(-0.001,2) | fixed("3") | 1e16 | 00012 | ""
'a' | ${N}*2 | 1<=1 | 1>=2 | 3/2*2 | 7%2.5 | 1in+1mm | 1mil | 1=1 | "a">"b" | "2"<"10"
enearest(4k8) | enearest(0.33) | sum() | sqrt("4") | "1k"*2 | shunt(1,-1) | ceil(3.2)
max(1) | edown(1000) | eup(4700) | "1"=="1.0" | 1.5k2 | abs(-1)k | -1k | "a"+"b"+1 | 1+2+"a"
"1"-1 | round(1.5,1.5) | fixed(1.23456,"3") | -7.5%2 | 9e-11 | 0.1*3 | 100/3 | 1e-5 | 0/0
pow(1e200,2) | 1 || 0 | !1 | 1?2:3 | 1/0"""
TEXTS = """${REV}|x$ {REV}|${D1}|${TITLE}|${PROJECTNAME}|${FILENAME}|${SHEETNAME}|${SHEETPATH}
${#}|${##}|${R1:Value}|${R1:VALUE}|${R1:Reference}|${R1:FOOTPRINT_NAME}|${R1:FOOTPRINT_LIBRARY}
${R1:SYMBOL_NAME}|${R1:SYMBOL_LIBRARY}|${R1:DNP}|${R1:UNIT}|${EMPTY}x|${KIPRJMOD}
${E1}|a@{1+1}b@{2*2}c|@{${N}+1} ${REV} @{1/0}|$(REV)|${R11:VALUE}"""


async def test_expansion_matches_kicad_10(kicad_tools: KiCadTools, tmp_path: Path) -> None:
    if kicad_tools.major < 10:
        pytest.skip("KiCad 9 has no expressions, and its plots expand only one level")
    demo = write_demo(tmp_path / "demo")
    edit_json(demo.project, lambda body: body.update(text_variables=VARIABLES))
    texts = [f"@{{{e.strip()}}}" for line in EXPRESSIONS.splitlines() for e in line.split(" | ")]
    texts += [t for line in TEXTS.splitlines() for t in line.split("|")]
    doc = parse_file(demo.schematic)
    for index, text in enumerate(texts):
        font = build("effects", build("font", build("size", 1.27, 1.27)))
        at = build("at", 10, 10 + index, 0)
        doc.root.append(
            build("text", f"Q{index}~{text}~", build("exclude_from_sim", False), at, font)
        )
    demo.schematic.write_bytes(doc.to_bytes())
    kicad_tools.cli("sch", "export", "svg", "-o", tmp_path / "svg", demo.schematic)
    svg = (tmp_path / "svg/demo.svg").read_text("utf-8")
    shown = dict(re.findall(r"<desc>Q(\d+)~(.*?)~</desc>", svg, re.S))
    assert [t for i, t in enumerate(texts) if str(i) not in shown] == []

    items: list[dict[str, Any]] = [{"text": text} for text in texts]
    result = await kicad_tools.ok("expand_text", project=str(demo.project), items=items)
    different = {
        text: (ours["expanded"], theirs)
        for index, (text, ours) in enumerate(zip(texts, result["results"], strict=True))
        if ours["expanded"] != (theirs := html.unescape(shown[str(index)]))
    }
    assert not different
