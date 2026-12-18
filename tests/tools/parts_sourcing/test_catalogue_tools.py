# SPDX-License-Identifier: Apache-2.0
"""The tools that only read the local catalogue."""

from __future__ import annotations

import json
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

import pytest

from open_kicad_mcp.providers import catalogue as catalogue_module
from open_kicad_mcp.providers import lcsc
from tests.helpers import Tools

from .feeds import FeedServer, Row, row

Stocked = Callable[[list[Row]], Awaitable[Tools]]


async def found(tools: Tools, **arguments: Any) -> list[str]:
    body = await tools.ok("search_jlcpcb_parts", **arguments)
    assert body["count"] == len(body["results"])
    return [p["lcsc"] for p in body["results"]]


async def test_scn_sc_prt_009(stocked: Stocked) -> None:
    tools = await stocked(
        [
            row(1, text="100nF 0402 X7R"),
            row(2, text="100nF 0603", package="0603"),
            row(3, text="10nF 0402"),
            row(4, "SHT41-AD1F-R2", package="DFN-4"),
            row(5, "XSHT41-AD1F-R2X", package="DFN-4", tier="Basic"),
            row(6, "BQ25895RTWR", package="QFN-24"),
            row(7, "HUM-1", text="measures at 50% humidity", package="DFN-6"),
            row(8, "HUM-2", text="measures at 50 degrees under_score", package="DFN-6"),
        ]
    )
    assert await found(tools, query="100nF 0402") == ["C1"]
    assert await found(tools, query="0402 100NF") == ["C1"]
    assert await found(tools, query="SHT41-AD1F-R2") == ["C4", "C5"]
    assert await found(tools, query="BQ25895") == ["C6"]
    assert await found(tools, query="50%") == ["C7"]
    assert await found(tools, query="%") == ["C7"]
    assert await found(tools, query="_") == ["C8"]
    assert await found(tools, query="' OR 1=1 --") == []
    assert len(await found(tools)) == len(await found(tools, query="  ")) == 8


async def test_an_exact_lcsc_number_comes_first(stocked: Stocked) -> None:
    tools = await stocked([row(258041, tier="Basic"), row(25804)])
    assert await found(tools, query="c25804") == ["C25804", "C258041"]


async def test_scn_sc_prt_010(stocked: Stocked) -> None:
    tools = await stocked(
        [
            row(1, text="100nF", tier="Extended", package="C0603", stock=5, maker="Müller"),
            row(2, text="100nF", tier="Basic", package="C0603", stock=10, price="0.5"),
            row(3, text="100nF", tier="Basic", stock=0),
        ]
    )
    assert await found(tools, query="100nF") == ["C2", "C1"]
    assert await found(tools, query="100nF", library_tier=["basic"]) == ["C2"]
    assert await found(tools, query="100nF", in_stock=False) == ["C2", "C3", "C1"]
    assert await found(tools, min_stock=6) == ["C2"]
    assert await found(tools, min_stock=0, library_tier=["basic", "preferred"]) == ["C2", "C3"]
    assert await found(tools, package="0603") == ["C2", "C1"]
    assert await found(tools, manufacturer="MÜLL") == ["C1"]
    assert await found(tools, category="ceramic") == ["C2", "C1"]
    assert await found(tools, category="resistor") == []
    assert await found(tools, max_unit_price=0.1) == ["C1"]
    body = await tools.ok("search_jlcpcb_parts", in_stock=False, limit=2)
    assert body["count"] == 2
    assert body["total_matches"] == 3
    assert not body["total_capped"]
    assert body["results"][0]["datasheet_url"] is None
    assert (await tools.fail("search_jlcpcb_parts", limit=0))["kind"] == "invalid_argument"


async def test_the_total_is_capped(stocked: Stocked, monkeypatch: pytest.MonkeyPatch) -> None:
    tools = await stocked([row(n) for n in range(1, 6)])
    monkeypatch.setattr(catalogue_module, "TOTAL_CAP", 3)
    monkeypatch.setattr("open_kicad_mcp.tools.parts_sourcing.search.TOTAL_CAP", 3)
    body = await tools.ok("search_jlcpcb_parts", limit=1)
    assert body["total_matches"] == 3
    assert body["total_capped"] is True


async def test_scn_sc_prt_011(tmp_path: Path, stocked: Stocked) -> None:
    missing = await Tools(tmp_path).fail("get_jlcpcb_part", lcsc="C1")
    assert missing["kind"] == "not_found"
    assert missing["what"] == "jlcpcb_catalogue"
    assert "download_jlcpcb_database" in missing["hint"]
    tools = await stocked(
        [
            row(25804, category="Resistors", subcategory="Chip", package="0603", text="10kΩ"),
            row(5, package="SOT-23-5", price="100-:0.1", stock=10),
            row(6, price=""),
        ]
    )
    for spelling in ("c25804", "25804", "C25804", " C25804 "):
        body = await tools.ok("get_jlcpcb_part", lcsc=spelling, quantity=50)
        assert body["part"]["lcsc"] == "C25804"
    assert body["applicable_tier"] == {"min_qty": 10, "unit_price": 0.015}
    assert body["extended_price"] == 0.75
    assert body["stock_covers_quantity"] is True
    assert body["package_key"] == "chip-0603"
    assert body["footprint_hints"] == ["Resistor_SMD:R_0603_1608Metric"]
    plain = await tools.ok("get_jlcpcb_part", lcsc="5")
    assert plain["footprint_hints"] == ["Package_TO_SOT_SMD:SOT-23-5"]
    assert plain["applicable_tier"] is None
    assert plain["stock_covers_quantity"] is None
    few = await tools.ok("get_jlcpcb_part", lcsc="5", quantity=20)
    assert few["applicable_tier"] is None
    assert few["extended_price"] is None
    assert few["stock_covers_quantity"] is False
    assert [w["code"] for w in few["warnings"]] == ["below_minimum_order"]
    unpriced = await tools.ok("get_jlcpcb_part", lcsc="6", quantity=20)
    assert unpriced["part"]["unit_price"] is None
    assert unpriced["warnings"] == []
    error = await tools.fail("get_jlcpcb_part", lcsc="C99999999")
    assert error["kind"] == "not_found"
    assert error["what"] == "lcsc_part"
    for bad in ("", "CC1", "C0", "C12345678901", "C1x", "C٣"):
        error = await tools.fail("get_jlcpcb_part", lcsc=bad)
        assert error["kind"] == "invalid_argument", bad


async def test_scn_sc_prt_012(stocked: Stocked) -> None:
    text = "100nF 16V"
    tools = await stocked(
        [
            row(10, text=text, price="0.10"),
            row(11, text=text, price="0.40", tier="Basic"),
            row(12, text=text, price="0.05", stock=100),
            row(13, text=text, price="0.05", stock=900),
            row(14, text=text, price=""),
            row(15, text="0.1uF", price="0.20", tier="Preferred"),
            row(16, text="220nF", price="0.01", tier="Basic"),
            row(17, text=text, price="0.01", subcategory="Tantalum"),
            row(18, text=text, price="0.01", package="0603"),
        ]
    )
    body = await tools.ok("suggest_jlcpcb_alternatives", lcsc="C10")
    assert [a["part"]["lcsc"] for a in body["alternatives"]] == [
        "C11",
        "C15",
        "C13",
        "C12",
        "C14",
    ]
    assert [a["saving_percent"] for a in body["alternatives"]] == [-300, -100, 50, 50, None]
    assert body["alternatives"][0]["more_expensive"] is True
    assert [a["rank"] for a in body["alternatives"]] == [1, 2, 3, 4, 5]
    assert body["reference"]["lcsc"] == "C10"
    assert body["package_key"] == "chip-0402"
    two = await tools.ok("suggest_jlcpcb_alternatives", lcsc="C10", limit=2)
    assert [a["part"]["lcsc"] for a in two["alternatives"]] == ["C11", "C15"]


async def test_scn_sc_prt_013(stocked: Stocked) -> None:
    tools = await stocked(
        [
            row(1, text="100nF 16V"),
            row(2, text="0.1uF 50V", package="C0402", tier="Basic"),
            row(3, text="100nF", stock=2),
            row(4, text="100nF", package="0603"),
            row(5, text="10nF"),
            row(6, text="100nF", price="3"),
        ]
    )
    wanted = {"footprint": "Capacitor_SMD:C_0402_1005Metric", "min_stock": 10}
    body = await tools.ok("suggest_jlcpcb_alternatives", value="100nF", max_unit_price=1, **wanted)
    assert [a["part"]["lcsc"] for a in body["alternatives"]] == ["C2", "C1"]
    assert body["excluded"] == [
        {"lcsc": "C3", "reason": "low_stock"},
        {"lcsc": "C6", "reason": "over_price"},
    ]
    assert body["value_parsed"] == {"magnitude": 1e-7, "unit": "F"}
    assert body["matched_packages"] == ["0402", "C0402"]
    assert body["reference"] is None
    bare = await tools.ok("suggest_jlcpcb_alternatives", value="100n", **wanted)
    assert bare["value_parsed"] == {"magnitude": 1e-7, "unit": "F"}


async def test_alternatives_ignore_details_that_one_side_leaves_out(stocked: Stocked) -> None:
    tools = await stocked(
        [
            row(1, package="SOIC-8"),
            row(2, package="SOIC-8_3.9x4.9x1.27P"),
            row(3, package="SOIC-8_5.3x5.3x1.27P"),
            row(4, package="SOIC-14"),
        ]
    )
    body = await tools.ok("suggest_jlcpcb_alternatives", lcsc="C2")
    assert [a["part"]["lcsc"] for a in body["alternatives"]] == ["C1"]


@pytest.mark.parametrize(
    ("arguments", "reason"),
    [
        ({}, "one_of"),
        ({"value": "10k"}, "one_of"),
        ({"lcsc": "C1", "value": "10k"}, "one_of"),
        ({"lcsc": "C1", "value": "10k", "footprint": "R_0402"}, "one_of"),
        ({"value": "blue", "footprint": "R_0402"}, "unparseable_value"),
        ({"value": "10k", "footprint": "Connector:USB"}, "unknown_package"),
        ({"lcsc": "C1"}, "unknown_package"),
    ],
)
async def test_bad_alternatives_calls(
    stocked: Stocked, arguments: dict[str, str], reason: str
) -> None:
    tools = await stocked([row(1, package="DIP-8")])
    error = await tools.fail("suggest_jlcpcb_alternatives", **arguments)
    assert (error["kind"], error["reason"]) == ("invalid_argument", reason)


async def test_scn_sc_prt_020(stocked: Stocked) -> None:
    tools = await stocked(
        [
            row(1, text="100nF 50V", package="0603"),
            row(2, text="100nF 25V"),
            row(3, text="100nF X7R"),
            row(4, text="100nF 50V X7R", stock=100),
        ]
    )
    wanted: dict[str, Any] = {
        "candidates": ["C1", "c2", "3", "C4", "C5"],
        "package": "Capacitor_SMD:C_0402_1005Metric",
        "value": "0.1uF",
        "limits": [{"parameter": "voltage", "min": 50}],
        "max_unit_price": 0.015,
    }
    body = await tools.ok("qualify_part", quantity=50, **wanted)
    status = {r["lcsc"]: r["status"] for r in body["results"]}
    assert status == {
        "C1": "rejected",
        "C2": "rejected",
        "C3": "uncheckable",
        "C4": "qualified",
        "C5": "not_found",
    }
    failed = {
        r["lcsc"]: [c["check"] for c in r["checks"] if c["outcome"] != "pass"]
        for r in body["results"]
    }
    assert failed["C1"] == ["package"]
    assert failed["C2"] == ["limit:voltage"]
    assert failed["C3"] == ["limit:voltage"]
    assert failed["C4"] == []
    assert body["qualified"]["lcsc"] == "C4"
    assert body["qualified"]["extended_price"] == 0.75
    many = await tools.ok("qualify_part", quantity=101, **wanted)
    assert many["qualified"] is None
    margin = await tools.ok("qualify_part", quantity=60, stock_margin=2, **wanted)
    assert margin["qualified"] is None
    small = await tools.ok("qualify_part", quantity=5, **wanted)
    assert "price" in small["results"][3]["reasons"][0]


async def test_missing_information_never_qualifies(stocked: Stocked) -> None:
    tools = await stocked(
        [
            row(1, package="SOIC-8"),
            row(2, package="SOIC-8_3.9x4.9x1.27P", text="10V 3.3V", price=""),
            row(3, package="something"),
        ]
    )

    async def status(lcsc: str, **arguments: Any) -> str:
        body = await tools.ok(
            "qualify_part",
            candidates=[lcsc],
            package="Package_SO:SOIC-8_3.9x4.9mm_P1.27mm",
            quantity=1,
            **arguments,
        )
        return body["results"][0]["status"]

    assert await status("C1") == "uncheckable"
    assert await status("C2") == "qualified"
    assert await status("C3") == "uncheckable"
    assert await status("C2", limits=[{"parameter": "voltage", "min": 5}]) == "uncheckable"
    assert await status("C2", limits=[{"parameter": "voltage", "min": 2}]) == "qualified"
    assert await status("C2", max_unit_price=1) == "uncheckable"
    assert await status("C2", allowed_tiers=["basic"]) == "rejected"


async def test_bad_qualify_calls(stocked: Stocked) -> None:
    tools = await stocked([row(1)])
    good: dict[str, Any] = {"candidates": ["C1"], "package": "0402", "quantity": 1}
    for change, field in (
        ({"candidates": ["C1", "x"]}, "candidates[1]"),
        ({"package": "round"}, "package"),
        ({"value": "3.3V"}, "value"),
        ({"limits": [{"parameter": "voltage"}]}, "limits[0]"),
        ({"limits": [{"parameter": "colour", "min": 1}]}, "limits[0].parameter"),
        ({"quantity": 0}, "quantity"),
    ):
        error = await tools.fail("qualify_part", **{**good, **change})
        assert error["kind"] == "invalid_argument"
        assert error["field"] == field


async def test_scn_sc_prt_014(tmp_path: Path, stocked: Stocked, server: FeedServer) -> None:
    sheet = "https://example.invalid/1.pdf"
    tools = await stocked(
        [
            row(1, "ABC-1", datasheet=sheet),
            row(3, "XYZ"),
            row(4, "xyz", datasheet="https://example.invalid/4.pdf"),
            row(5, "EMPTY"),
        ]
    )
    body = await tools.ok("get_datasheet_url", lcsc="C1")
    assert body["datasheet_url"] == sheet
    assert body["source"] == "catalogue"
    assert body["verified"]
    assert body["product_url"] == "https://www.lcsc.com/product-detail/C1.html"
    body = await tools.ok("get_datasheet_url", lcsc="c2")
    assert body["datasheet_url"] == "https://www.lcsc.com/datasheet/C2.pdf"
    assert body["source"] == "lcsc_pattern"
    assert body["verified"] is False
    assert [t["outcome"] for t in body["tried"]] == ["miss", "hit"]
    body = await tools.ok("get_datasheet_url", mpn="Xyz")
    assert body["lcsc"] == "C4"
    assert body["source"] == "catalogue"
    body = await tools.ok("get_datasheet_url", mpn="empty")
    assert body["lcsc"] == "C5"
    assert body["source"] == "lcsc_pattern"
    body = await tools.ok("get_datasheet_url", mpn="nothing")
    assert body["datasheet_url"] is None
    assert body["source"] is None
    assert [t["outcome"] for t in body["tried"]] == ["miss", "skipped"]
    assert (await tools.ok("get_datasheet_url", lcsc="C1", sources=["lcsc_pattern"]))[
        "source"
    ] == "lcsc_pattern"
    for bad in ({}, {"lcsc": "abc"}, {"lcsc": "C1", "mpn": "x"}, {"lcsc": "C1", "sources": ["x"]}):
        assert (await tools.fail("get_datasheet_url", **bad))["kind"] == "invalid_argument"
    online = {"lcsc": "C2", "sources": ["catalogue", "lcsc_api"]}
    error = await tools.fail("get_datasheet_url", **online)
    assert (error["kind"], error["reason"]) == ("not_permitted", "provider_disabled")
    assert error["config_key"] == "OKM_ENABLE_LCSC"
    assert server.requests == []
    enabled = Tools(tmp_path, providers=frozenset({"lcsc"}), lcsc_api_url=server.url)
    answer = {
        "code": 200,
        "result": {"productCode": "C2", "pdfUrl": "https://example.invalid/2.pdf"},
    }
    server.files[f"{lcsc.DETAIL_PATH}?productCode=C2"] = json.dumps(answer).encode()
    body = await enabled.ok("get_datasheet_url", **online)
    assert body["datasheet_url"] == "https://example.invalid/2.pdf"
    assert body["source"] == "lcsc_api"
    assert body["verified"] is True
    assert [t["outcome"] for t in body["tried"]] == ["miss", "hit"]
    body = await enabled.ok("get_datasheet_url", lcsc="C9", sources=["lcsc_api", "lcsc_pattern"])
    assert [t["outcome"] for t in body["tried"]] == ["miss", "hit"]
    assert body["source"] == "lcsc_pattern"
    failing = f"{lcsc.DETAIL_PATH}?productCode=C8"
    server.failures[failing] = [(500, {})] * 3
    body = await enabled.ok("get_datasheet_url", lcsc="C8", sources=["lcsc_api"])
    assert body["datasheet_url"] is None
    assert body["tried"][0]["outcome"] == "error"
    assert "HTTP 500" in body["tried"][0]["note"]
    offline = Tools(tmp_path, providers=frozenset({"lcsc"}), lcsc_api_url=server.url, offline=True)
    body = await offline.ok("get_datasheet_url", lcsc="C2", sources=["lcsc_api"])
    assert body["tried"][0]["outcome"] == "error"
    assert "offline" in body["tried"][0]["note"]


async def test_datasheets_without_a_catalogue(tmp_path: Path) -> None:
    body = await Tools(tmp_path).ok("get_datasheet_url", lcsc="C7")
    assert body["source"] == "lcsc_pattern"
    assert body["tried"][0]["outcome"] == "miss"


async def test_search_tools_says_which_provider_is_needed(tmp_path: Path) -> None:
    body = await Tools(tmp_path).ok("search_tools", query="download jlcpcb database")
    assert body["matches"][0]["tool"] == "download_jlcpcb_database"
    assert "OKM_ENABLE_JLCPCB" in body["matches"][0]["summary"]
