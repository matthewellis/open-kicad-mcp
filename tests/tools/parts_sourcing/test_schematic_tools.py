# SPDX-License-Identifier: Apache-2.0
"""enrich_datasheets and set_part_selection on generated schematics."""

from __future__ import annotations

import difflib
import json
import re
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

import pytest

from open_kicad_mcp.kicad.netlist import export_netlist
from open_kicad_mcp.kicad.sandbox import SandboxInstall
from open_kicad_mcp.kicad.schematic import edit, read_symbols
from open_kicad_mcp.kicad.sexpr import Node, build, parse_file
from open_kicad_mcp.providers import lcsc
from tests.helpers import Tools
from tests.tools.routing.kicad import runner
from tests.tools.schematic.builder import Design

from .feeds import FeedServer, Row, row
from .stubs import Answer, Request, reply, stub_server

Stocked = Callable[[list[Row]], Awaitable[Tools]]
C0402 = "Capacitor_SMD:C_0402_1005Metric"
URL = "https://example.invalid/1.pdf"


def set_fields(path: Path, reference: str, *fields: tuple[str, str]) -> None:
    """Add fields to every unit of a symbol. The same name may be given twice."""
    document = parse_file(path)
    for symbol in read_symbols(document.root):
        if symbol.stored_reference == reference:
            last = list(symbol.node.find_all("property"))[-1]
            for name, value in fields:
                effects = build("effects", build("font", build("size", 1.27, 1.27)))
                node = build("property", name, value, build("at", 0, 0, 0), effects)
                last = symbol.node.insert_after(last, node)
    path.write_bytes(document.to_bytes())


def field(path: Path, reference: str, name: str) -> list[str | None]:
    """The value of a field on each unit of a symbol."""
    values: list[str | None] = []
    for symbol in read_symbols(parse_file(path).root):
        if symbol.stored_reference == reference:
            found = [p.get(1) for p in symbol.node.find_all("property") if p.get(0) == name]
            values.append(found[0] if found else None)
    return values


def changed_lines(before: bytes, after: bytes) -> list[str]:
    lines = difflib.unified_diff(
        before.decode().splitlines(), after.decode().splitlines(), lineterm="", n=0
    )
    return [line for line in lines if re.match(r"[-+](?![-+])", line)]


@pytest.fixture
def four(tmp_path: Path) -> Path:
    """Four resistors: to fill, already filled, without a number, without a Datasheet field."""
    design = Design(tmp_path / "d")
    for i in range(1, 5):
        design.root.symbol("R", f"R{i}", (50.8 * i, 50.8))
    design.root.power("GND", (25.4, 25.4))
    path = design.write()
    set_fields(path, "R1", ("Datasheet", "~"), ("LCSC", "C1"))
    set_fields(path, "R2", ("Datasheet", "https://example.invalid/own.pdf"), ("LCSC", "c2"))
    set_fields(path, "R3", ("Datasheet", "~"))
    set_fields(path, "R4", ("LCSC", "C1"))
    document = parse_file(path)
    library = document.root.find("lib_symbols")
    assert library is not None
    for definition in library.find_all("symbol"):
        definition.insert_after(
            list(definition.find_all("property"))[-1],
            build("property", "Datasheet", "~", build("at", 0, 0, 0)),
        )
    path.write_bytes(document.to_bytes())
    return path


async def apply(tools: Tools, **arguments: Any) -> dict[str, Any]:
    plan = await tools.ok("enrich_datasheets", **arguments)
    return await tools.ok(
        "enrich_datasheets",
        **arguments,
        dry_run=False,
        expected_plan_revision=plan["plan_revision"],
    )


async def test_scn_sc_prt_015(stocked: Stocked, four: Path) -> None:
    tools = await stocked([row(1, datasheet=URL)])
    before = four.read_bytes()
    body = await tools.ok("enrich_datasheets", schematic=str(four))
    assert body["counts"] == {
        "updated": None,
        "would_update": 1,
        "already_set": 1,
        "no_lcsc": 1,
        "invalid_lcsc": 0,
        "no_datasheet_field": 1,
        "lookup_miss": 0,
    }
    item = body["items"][0]
    assert item["reference"] == "R1"
    assert item["action"] == "update"
    assert item["old_value"] == "~"
    assert item["new_value"] == URL
    assert item["source"] == "catalogue"
    assert body["lcsc_ids_found"] == 2
    assert body["datasheets_enriched"] == 0
    assert body["changed"] is False
    assert four.read_bytes() == before


async def test_enrichment_from_the_lcsc_api(
    tmp_path: Path, stocked: Stocked, four: Path, server: FeedServer
) -> None:
    await stocked([row(99)])
    path = f"{lcsc.DETAIL_PATH}?productCode=C1"
    server.files[path] = json.dumps({"code": 200, "result": {"pdfUrl": URL}}).encode()
    tools = Tools(tmp_path, providers=frozenset({"lcsc"}), lcsc_api_url=server.url)
    body = await tools.ok("enrich_datasheets", schematic=str(four), sources=["lcsc_api"])
    assert body["counts"]["would_update"] == 1
    assert body["items"][0]["source"] == "lcsc_api"
    assert body["items"][0]["new_value"] == URL
    body = await apply(tools, schematic=str(four), sources=["lcsc_api"])
    assert body["counts"]["updated"] == 1
    assert URL in four.read_text()
    off = await Tools(tmp_path).fail("enrich_datasheets", schematic=str(four), sources=["lcsc_api"])
    assert off["reason"] == "provider_disabled"


async def test_lookups_happen_outside_the_design_lock(tmp_path: Path, four: Path) -> None:
    """Another edit can run while LCSC answers; a sheet changed meanwhile is refused."""
    free: list[bool] = []
    touch: list[bool] = []

    def answer(_request: Request) -> Answer:
        locked = edit._TURN.acquire(blocking=False)  # pyright: ignore[reportPrivateUsage]
        if locked:
            edit._TURN.release()  # pyright: ignore[reportPrivateUsage]
        free.append(locked)
        if touch:
            four.write_text(four.read_text() + "\n")
        return reply(200, {"code": 200, "result": {"pdfUrl": URL}})

    with stub_server() as stub:
        stub.route("GET", lcsc.DETAIL_PATH, answer)
        tools = Tools(tmp_path, providers=frozenset({"lcsc"}), lcsc_api_url=stub.url)
        target = {"schematic": str(four), "sources": ["lcsc_api"]}
        plan = await tools.ok("enrich_datasheets", **target)
        assert free == [True]
        assert plan["counts"]["would_update"] == 1
        touch.append(True)
        before = four.read_text()
        error = await tools.fail(
            "enrich_datasheets",
            **target,
            dry_run=False,
            expected_plan_revision=plan["plan_revision"],
        )
        assert (error["kind"], error["reason"]) == ("conflict", "revision_mismatch")
        assert error["paths"] == [str(four)]
        assert four.read_text() == before + "\n"
        assert URL not in four.read_text()


async def test_scn_sc_prt_016(stocked: Stocked, four: Path) -> None:
    tools = await stocked([row(1, datasheet=URL)])
    before = four.read_bytes()
    body = await apply(tools, schematic=str(four))
    assert body["counts"]["updated"] == 1
    assert body["datasheets_enriched"] == 1
    assert body["changed"]
    after = four.read_bytes()
    changes = changed_lines(before, after)
    assert len(changes) == 2
    assert URL in changes[1]
    assert after.replace(f'"{URL}"'.encode(), b'"~"') == before
    library = parse_file(four).root.find("lib_symbols")
    assert library is not None
    assert URL not in str([a.value for n in library.walk() for a in n.atoms()])
    again = await apply(tools, schematic=str(four))
    assert again["changed"] is False
    assert again["counts"]["already_set"] == 2
    assert four.read_bytes() == after
    body = await apply(tools, schematic=str(four), overwrite_existing=True)
    assert body["datasheets_enriched"] == 1
    assert field(four, "R2", "Datasheet") == ["https://www.lcsc.com/datasheet/C2.pdf"]
    undone = await tools.ok("enrich_datasheets", schematic=str(four))
    assert body["revisions"] == undone["revisions"]


async def test_scn_sc_prt_017(tmp_path: Path, stocked: Stocked) -> None:
    design = Design(tmp_path / "d")
    child = design.sheet("child.kicad_sch")
    design.root.symbol("R", "R1", (50.8, 50.8))
    design.root.box("A", child, (101.6, 50.8), page="2")
    design.root.box("B", child, (152.4, 50.8), page="3")
    child.symbol("R", ["R2", "R3"], (50.8, 50.8))
    root = design.write()
    set_fields(root, "R1", ("Datasheet", ""), ("LCSC", "C1"))
    set_fields(child.path, "R2", ("Datasheet", "${DATASHEET}"), ("LCSC", "C1"))
    text = root.read_text()
    start = text.index("\t(symbol\n\t\t(lib_id")
    end = text.index("\n\t)\n", start) + 3
    root.write_text(text[:start] + "\t" + " ".join(text[start:end].split()) + text[end:])
    assert root.read_text().count("\t(symbol (lib_id") == 1
    tools = await stocked([row(1, datasheet=URL)])
    body = await tools.ok("enrich_datasheets", schematic=str(root), include_subsheets=False)
    assert body["sheets"] == [str(root)]
    assert body["counts"]["would_update"] == 1
    body = await apply(tools, schematic=str(root))
    assert body["counts"]["updated"] == body["datasheets_enriched"] == 2
    assert body["sheets"] == [str(root), str(child.path)]
    assert field(root, "R1", "Datasheet") == field(child.path, "R2", "Datasheet") == [URL]


async def test_scn_sc_prt_018(stocked: Stocked, four: Path) -> None:
    tools = await stocked([row(1, datasheet=URL)])
    before = four.read_bytes()
    set_fields(four, "R3", ("LCSC", "C1"), ("LCSC", "C2"))
    doubled = four.read_bytes()
    error = await tools.fail("enrich_datasheets", schematic=str(four))
    assert error["kind"] == "stale_target"
    assert error["target"] == "R3"
    assert four.read_bytes() == doubled
    four.write_bytes(before)
    body = await apply(tools, schematic=str(four), lcsc_property="Nothing")
    assert body["items"] == []
    assert body["counts"]["no_lcsc"] == 4
    assert body["changed"] is False


async def test_scn_sc_prt_019(stocked: Stocked, four: Path) -> None:
    tools = await stocked([row(1, datasheet=URL)])
    before = four.read_bytes()
    four.with_name(f"~{four.name}.lck").write_text("{}")
    plan = await tools.ok("enrich_datasheets", schematic=str(four))
    error = await tools.fail(
        "enrich_datasheets",
        schematic=str(four),
        dry_run=False,
        expected_plan_revision=plan["plan_revision"],
    )
    assert (error["kind"], error["reason"]) == ("not_permitted", "file_open_in_kicad")
    assert four.read_bytes() == before


async def test_enrichment_plans_and_skips(stocked: Stocked, four: Path) -> None:
    tools = await stocked([row(1, datasheet=URL), row(2)])
    target = {"schematic": str(four)}
    error = await tools.fail("enrich_datasheets", **target, dry_run=False)
    assert error["kind"] == "invalid_argument"
    assert error["field"] == "expected_plan_revision"
    plan = await tools.ok("enrich_datasheets", **target)
    set_fields(four, "R3", ("LCSC", "not a number"))
    stale = {"dry_run": False, "expected_plan_revision": plan["plan_revision"]}
    assert (await tools.fail("enrich_datasheets", **target, **stale))["kind"] == "stale_target"
    body = await tools.ok(
        "enrich_datasheets", **target, overwrite_existing=True, sources=["catalogue"]
    )
    reasons = {i["reference"]: i["reason"] for i in body["items"]}
    assert reasons == {
        "R1": None,
        "R2": "lookup_miss",
        "R3": "invalid_lcsc",
        "R4": "no_datasheet_field",
    }
    gated = await tools.fail("enrich_datasheets", **target, sources=["lcsc_api"])
    assert gated["reason"] == "provider_disabled"


# set_part_selection


@pytest.fixture
def board(tmp_path: Path) -> Path:
    """C1 and a two-unit part U1, in a project."""
    design = Design(tmp_path / "d")
    design.root.symbol("R", "C1", (50.8, 50.8), value="100nF")
    for unit in (1, 2, 3):
        design.root.symbol("OPAMP2", "U1", (50.8 * unit, 101.6), unit=unit)
    path = design.write()
    set_fields(path, "C1", ("Footprint", C0402))
    set_fields(path, "U1", ("Footprint", "Package_SO:SOIC-8_3.9x4.9mm_P1.27mm"))
    return path


def evidence(path: Path) -> list[dict[str, Any]]:
    content = json.loads((path.parent / ".okm" / "part_evidence.json").read_text())
    assert content["format"] == "okm-part-evidence"
    assert content["version"] == 1
    return content["records"]


PARTS = [
    row(1, "CAP-1", text="100nF 16V"),
    row(2, "CAP-2", text="100nF 16V", package="0603"),
    row(3, "CAP-3", text="10nF 16V"),
    row(4, "AMP", package="SOIC-8_4.9x3.9x1.27P", maker='Say "Hi"', price=""),
    row(5, "AMP-2", package="SOIC-8"),
]


async def test_scn_sc_prt_021(stocked: Stocked, board: Path) -> None:
    tools = await stocked(PARTS)
    before = board.read_bytes()
    error = await tools.fail("set_part_selection", schematic=str(board), reference="C1", lcsc="C2")
    assert error["kind"] == "plan_blocked"
    assert error["reason"] == "package_mismatch"
    assert [r["code"] for r in error["reasons"]] == ["package_mismatch"]
    assert board.read_bytes() == before
    assert not (board.parent / ".okm").exists()


@pytest.mark.kicad
async def test_scn_sc_prt_022(
    tmp_path: Path, stocked: Stocked, kicad_install: SandboxInstall
) -> None:
    major = int(kicad_install.version.split(".")[0])
    design = Design(tmp_path / "k", major=major)
    for unit in (1, 2, 3):
        design.root.symbol("OPAMP2", "U1", (50.8 * unit, 101.6), unit=unit)
    path = design.write()
    set_fields(path, "U1", ("Footprint", "Package_SO:SOIC-8_3.9x4.9mm_P1.27mm"), ("Datasheet", ""))
    set_fields(path, "U1", ("LCSC", ""))
    tools = await stocked(PARTS)
    call = {"schematic": str(path), "reference": "U1", "lcsc": "C4"}
    body = await tools.ok("set_part_selection", **call)
    wanted = {"MPN": "AMP", "Manufacturer": 'Say "Hi"', "LCSC": "C4"}
    assert body["fields"] == wanted
    assert body["units_written"] == 3
    assert body["changed"]
    for name, text in wanted.items():
        assert field(path, "U1", name) == [text] * 3
    enriched = await apply(tools, schematic=str(path))
    assert enriched["datasheets_enriched"] == 3
    netlist = await export_netlist(runner(kicad_install, tmp_path / "home"), path)
    fields = netlist.by_reference["U1"].fields
    assert {name: fields[name] for name in wanted} == wanted


async def test_selection_evidence(stocked: Stocked, board: Path) -> None:
    tools = await stocked(PARTS)
    call = {"schematic": str(board), "reference": "C1", "lcsc": "1"}
    body = await tools.ok("set_part_selection", **call, note="first", mpn="cap-1")
    first = evidence(board)[0]
    assert first["id"] == body["evidence_id"]
    assert first["note"] == "first"
    assert first["part"]["lcsc"] == "C1"
    assert first["sheet"] == "p.kicad_sch"
    assert first["footprint"] == C0402
    assert first["fields_written"] is True
    assert first["catalogue"]["source"] == "community_feed"
    assert first["catalogue"]["snapshot_observed_at"]
    outcomes = {c["check"]: c["outcome"] for c in first["checks"]}
    assert outcomes == dict.fromkeys(
        ("exists", "stock", "package", "value", "mpn", "existing_part_numbers"), "pass"
    )
    added = [
        p
        for s in read_symbols(parse_file(board).root)
        if s.stored_reference == "C1"
        for p in s.node.find_all("property")
        if p.get(0) in ("MPN", "Manufacturer", "LCSC")
    ]
    assert len(added) == 3
    assert all(_hidden(p) for p in added)
    after = board.read_bytes()
    path = board.parent / ".okm" / "part_evidence.json"
    content = json.loads(path.read_text())
    content["extra"], content["records"][0]["extra"] = 1, {"kept": True}
    path.write_text(json.dumps(content))
    again = await tools.ok("set_part_selection", **call)
    assert again["changed"] is False
    assert board.read_bytes() == after
    assert again["revision"] == body["revision"]
    assert len(evidence(board)) == 2
    assert evidence(board)[0]["extra"] == {"kept": True}
    assert json.loads(path.read_text())["extra"] == 1


def _hidden(node: Node) -> bool:
    return any(n.head == "hide" and n.get(0) == "yes" for n in node.walk())


async def test_selection_refusals(stocked: Stocked, board: Path) -> None:
    tools = await stocked(PARTS)
    before = board.read_bytes()
    blocked: list[tuple[dict[str, Any], str]] = [
        ({"reference": "C1", "lcsc": "C3"}, "value_mismatch"),
        ({"reference": "C1", "lcsc": "C1", "quantity": 1001}, "insufficient_stock"),
        ({"reference": "C1", "lcsc": "C1", "mpn": "CAP-9"}, "mpn_mismatch"),
        ({"reference": "C1", "lcsc": "C1", "manufacturer": "Other"}, "mpn_mismatch"),
        # The catalogue does not say which SOIC-8 this is.
        ({"reference": "U1", "lcsc": "C5"}, "package_mismatch"),
    ]
    for call, code in blocked:
        error = await tools.fail("set_part_selection", schematic=str(board), **call)
        assert error["kind"] == "plan_blocked", call
        assert [r["code"] for r in error["reasons"]] == [code]
    for call, kind in (
        ({"reference": "C9", "lcsc": "C1"}, "not_found"),
        ({"reference": "C1", "lcsc": "C999"}, "not_found"),
        ({"reference": "C1", "lcsc": "C1", "expected_revision": "r1:0"}, "conflict"),
        ({"reference": "C1", "lcsc": "x"}, "invalid_argument"),
        (
            {"reference": "C1", "lcsc": "C1", "property_names": {"mpn": "Value"}},
            "invalid_argument",
        ),
    ):
        error = await tools.fail("set_part_selection", schematic=str(board), **call)
        assert error["kind"] == kind, call
    assert board.read_bytes() == before
    assert not (board.parent / ".okm").exists()
    body = await tools.ok(
        "set_part_selection", schematic=str(board), reference="C1", lcsc="C3", check_value=False
    )
    assert body["changed"]


async def test_replacing_part_numbers(stocked: Stocked, board: Path) -> None:
    tools = await stocked(PARTS)
    set_fields(board, "C1", ("MPN", "OLD"), ("LCSC", "~"), ("Digi-Key_PN", "399-1"))
    before = board.read_bytes()
    call = {"schematic": str(board), "reference": "C1", "lcsc": "C1"}
    error = await tools.fail("set_part_selection", **call)
    assert error["reasons"][0]["code"] == "existing_part_numbers_differ"
    assert "MPN=OLD" in error["reasons"][0]["message"]
    assert board.read_bytes() == before
    body = await tools.ok("set_part_selection", **call, replace_existing=True)
    assert body["fields"]["MPN"] == "CAP-1"
    assert field(board, "C1", "Digi-Key_PN") == ["399-1"]
    assert [w["code"] for w in body["warnings"]] == ["other_part_numbers_kept"]


async def test_scn_sc_prt_023(stocked: Stocked, board: Path) -> None:
    """The scenario says conflict; the owner's ruling on open files is not_permitted."""
    tools = await stocked(PARTS)
    before = board.read_bytes()
    board.with_name(f"~{board.name}.lck").write_text("{}")
    call = {"schematic": str(board), "reference": "C1", "lcsc": "C1"}
    error = await tools.fail("set_part_selection", **call)
    assert (error["kind"], error["reason"]) == ("not_permitted", "file_open_in_kicad")
    assert not (board.parent / ".okm").exists()
    body = await tools.ok("set_part_selection", **call, record_only=True)
    assert body["changed"] is False
    assert body["units_written"] == 0
    assert body["fields"] == {}
    assert evidence(board)[0]["fields_written"] is False
    assert board.read_bytes() == before


async def test_shared_sheets_and_repeated_references(tmp_path: Path, stocked: Stocked) -> None:
    design = Design(tmp_path / "d")
    child = design.sheet("child.kicad_sch")
    design.root.box("A", child, (101.6, 50.8), page="2")
    design.root.box("B", child, (152.4, 50.8), page="3")
    child.symbol("R", ["C1", "C2"], (50.8, 50.8), value="100nF")
    design.root.symbol("R", "C7", (50.8, 50.8))
    design.root.symbol("R", "C7", (76.2, 50.8))
    root = design.write()
    set_fields(child.path, "C1", ("Footprint", C0402))
    tools = await stocked(PARTS)
    call = {"schematic": str(root), "lcsc": "C1"}
    error = await tools.fail("set_part_selection", **call, reference="C2")
    assert (error["kind"], error["reason"]) == ("ambiguous_target", "shared_sheet")
    error = await tools.fail("set_part_selection", **call, reference="C7")
    assert (error["kind"], error["reason"]) == ("ambiguous_target", "duplicate_reference")
    body = await tools.ok("set_part_selection", **call, reference="C2", allow_shared_sheet=True)
    assert body["sheet"] == str(child.path)
    assert body["units_written"] == 1
    assert evidence(root)[0]["quantity"] == 2


async def test_an_unknown_evidence_file_stops_everything(stocked: Stocked, board: Path) -> None:
    tools = await stocked(PARTS)
    before = board.read_bytes()
    state = board.parent / ".okm"
    state.mkdir()
    for content in (
        '{"format": "other"}',
        "[]",
        "{",
        '{"format": "okm-part-evidence", "version": 2}',
    ):
        (state / "part_evidence.json").write_text(content)
        error = await tools.fail(
            "set_part_selection", schematic=str(board), reference="C1", lcsc="C1"
        )
        assert (error["kind"], error["reason"]) == ("conflict", "evidence_format")
        assert (state / "part_evidence.json").read_text() == content
    assert board.read_bytes() == before


async def test_credentials_stay_out_of_schematics(
    tmp_path: Path, stocked: Stocked, board: Path, server: FeedServer
) -> None:
    await stocked(PARTS)
    tools = Tools(tmp_path, credentials={"OKM_DIGIKEY_CLIENT_SECRET": "t0p-secret"})
    call = {"schematic": str(board), "reference": "t0p-secret", "lcsc": "C1"}
    error = await tools.fail("set_part_selection", **call)
    assert "t0p-secret" not in json.dumps(error)
    assert server.requests == []
