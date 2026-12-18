# SPDX-License-Identifier: Apache-2.0
"""The review checks of the later phase (review.md R7): each on a good and a faulty circuit."""

from __future__ import annotations

import sqlite3
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from open_kicad_mcp.handles import file_revision
from open_kicad_mcp.kicad.board import BoardDoc
from open_kicad_mcp.kicad.documents import blank_board
from open_kicad_mcp.kicad.sexpr import build, sym
from open_kicad_mcp.providers.catalogue import (
    SCHEMA,
    SCHEMA_VERSION,
    TIERS,
    Part,
    create_tables,
    insert_parts,
)
from tests.tools.schematic.builder import Design

from .circuits import place
from .conftest import Reviewer, codes

Json = dict[str, Any]


def design(review: Reviewer, name: str = "p") -> Design:
    return Design(review.folder / name, major=review.major, name="later")


def checks(body: Json) -> set[str]:
    return {entry["check"] for entry in body["not_checked"]}


async def test_floating_input(review: Reviewer) -> None:
    good, bad = design(review, "good"), design(review, "bad")
    place(good.root, "BUF", "U1", (50.8, 50.8), {"1": "A", "2": "B"})
    place(good.root, "BUF", "U2", (101.6, 50.8), {"1": "B", "2": "nc"})
    place(good.root, "R", "R1", (25.4, 50.8), {"1": "A", "2": "GND"})
    place(bad.root, "BUF", "U1", (50.8, 50.8), {"1": "A", "2": "nc"})
    place(bad.root, "BUF", "U2", (101.6, 50.8), {"1": "A", "2": "nc"})
    body = await review.ok("audit_connections", good.write())
    assert body["findings"] == []
    body = await review.ok("audit_connections", bad.write())
    (finding,) = codes(body, "floating_input")
    assert (finding["net"], finding["pin"]["pin_name"]) == ("/A", "IN")


async def test_unconnected_input_without_flag_floats(review: Reviewer) -> None:
    bad = design(review)
    place(bad.root, "BUF", "U1", (50.8, 50.8), {"2": "nc"})
    body = await review.ok("audit_connections", bad.write())
    assert [f["pin"]["reference"] for f in codes(body, "floating_input")] == ["U1"]


async def test_conflicting_outputs(review: Reviewer) -> None:
    good, bad = design(review, "good"), design(review, "bad")
    for sheet, second in ((good.root, "nc"), (bad.root, "Y")):
        place(sheet, "BUF", "U1", (50.8, 50.8), {"1": "GND", "2": "Y"})
        place(sheet, "BUF", "U2", (101.6, 50.8), {"1": "GND", "2": second})
        place(sheet, "BUF", "U3", (152.4, 50.8), {"1": "Y", "2": "nc"})
    assert (await review.ok("audit_connections", good.write()))["findings"] == []
    body = await review.ok("audit_connections", bad.write())
    (finding,) = codes(body, "conflicting_outputs")
    assert (finding["references"], finding["severity"]) == (["U1", "U2"], "error")


async def test_led_resistor(review: Reviewer) -> None:
    good, bad, driven = design(review, "good"), design(review, "bad"), design(review, "drv")
    # +5V, D1, D2 in series, R1 to ground.
    place(good.root, "LED", "D1", (50.8, 50.8), {"2": "+5V", "1": "M"})
    place(good.root, "LED", "D2", (76.2, 50.8), {"2": "M", "1": "K"})
    place(good.root, "R", "R1", (101.6, 50.8), {"1": "K", "2": "GND"})
    place(bad.root, "LED", "D1", (50.8, 50.8), {"2": "+5V", "1": "GND"}, value="LED red")
    place(driven.root, "LED", "D1", (50.8, 50.8), {"2": "+5V", "1": "K"})
    place(driven.root, "BUF", "U1", (101.6, 50.8), {"1": "GND", "2": "K"})
    assert (await review.ok("audit_connections", good.write()))["findings"] == []
    body = await review.ok("audit_connections", bad.write())
    (finding,) = codes(body, "missing_led_resistor")
    assert (finding["references"], finding["severity"]) == (["D1"], "warning")
    body = await review.ok("audit_connections", driven.write())
    (finding,) = codes(body, "led_current_unverified")
    assert (finding["references"], finding["severity"]) == (["D1", "U1"], "info")


async def test_regulator_output_capacitor(review: Reviewer) -> None:
    good, bad = design(review, "good"), design(review, "bad")
    for sheet in (good.root, bad.root):
        place(sheet, "LDO", "U1", (50.8, 50.8), {"1": "+5V", "2": "GND", "3": "SENSOR"})
        place(sheet, "C", "C1", (25.4, 50.8), {"1": "+5V", "2": "GND"}, value="10uF")
        place(sheet, "BUF", "U2", (101.6, 50.8), {"1": "SENSOR", "2": "nc"})
    place(good.root, "C", "C2", (76.2, 76.2), {"1": "SENSOR", "2": "GND"}, value="1uF")
    body = await review.ok("audit_power_rails", good.write())
    assert codes(body, "regulator_without_output_capacitor") == []
    assert "regulator_output_capacitor" not in checks(body)
    body = await review.ok("audit_power_rails", bad.write())
    (finding,) = codes(body, "regulator_without_output_capacitor")
    assert (finding["net"], finding["pin"]["pin_name"]) == ("/SENSOR", "OUT")


async def test_current_budget(review: Reviewer) -> None:
    sheet_design = design(review)
    place(sheet_design.root, "LDO", "U1", (50.8, 50.8), {"1": "+5V", "2": "GND", "3": "+3V3"})
    place(sheet_design.root, "C", "C1", (25.4, 50.8), {"1": "+3V3", "2": "GND"}, value="10uF")
    place(sheet_design.root, "BUF", "U2", (101.6, 50.8), {"1": "+3V3", "2": "nc"})
    path = sheet_design.write()
    body = await review.ok("audit_power_rails", path)
    assert "current_budget" in checks(body)
    project = str(path.with_suffix(".kicad_pro"))

    async def budget(load: float) -> Json:
        rail = {
            "id": "v3",
            "net": "+3V3",
            "nominal_v": 3.3,
            "capacity_ma": 300,
            "loads": [{"reference": "U2", "max_ma": load}],
        }
        record = {"format": "okm.requirements", "version": 1, "rails": [rail]}
        now = await review.tools.ok("get_design_requirements", project=project)
        await review.tools.ok(
            "set_design_requirements",
            project=project,
            record=record,
            expected_sha256=now["record_sha256"],
        )
        return await review.ok("audit_power_rails", path)

    body = await budget(200)
    assert codes(body, "rail_over_budget") == []
    reasons = {e["check"]: e["reason"] for e in body["not_checked"]}
    assert "+3V3" not in reasons.get("current_budget", "")
    assert "+5V" in reasons["current_budget"]
    body = await budget(350)
    (finding,) = codes(body, "rail_over_budget")
    assert (finding["net"], finding["severity"], finding["references"]) == ("+3V3", "error", ["U2"])


def board_with(
    path: Path, major: int, parts: dict[str, list[tuple[str, tuple[float, float], str]]]
) -> Path:
    """A board whose footprints have one square pad per (number, position, net)."""
    doc = BoardDoc.parse(blank_board(major=major).to_bytes(), file_revision)
    for i, (reference, pads) in enumerate(parts.items()):
        font = build("effects", build("font", build("size", 1, 1)))
        footprint = build(
            "footprint",
            "lib:X",
            build("layer", "F.Cu"),
            build("uuid", f"00000000-0000-4000-b000-{i:012d}"),
            build("at", *pads[0][1]),
            build("property", "Reference", reference, build("at", 0, 0, 0), font),
        )
        x0, y0 = pads[0][1]
        for number, (x, y), net in pads:
            footprint.append(
                build(
                    "pad",
                    number,
                    sym("smd"),
                    sym("rect"),
                    build("at", x - x0, y - y0),
                    build("size", 1, 1),
                    build("layers", "F.Cu"),
                    doc.net_node(net, pad=True),
                    build("uuid", f"00000000-0000-4000-c000-{i:06d}{number:0>6}"),
                )
            )
        doc.add(footprint)
    target = path.with_suffix(".kicad_pcb")
    target.write_bytes(doc.document.to_bytes())
    return target


async def test_capacitor_distance(review: Reviewer) -> None:
    sheet_design = design(review)
    nets = {"1": "+3V3", "2": "+3V3", "3": "GND", **dict.fromkeys("45678", "nc")}
    place(sheet_design.root, "MCU", "U1", (101.6, 50.8), nets)
    place(sheet_design.root, "C", "C1", (50.8, 50.8), {"1": "+3V3", "2": "GND"}, value="100n")
    path = sheet_design.write()
    chip = [("1", (100.0, 100.0), "+3V3"), ("2", (100.0, 102.0), "+3V3"), ("3", (100, 104), "GND")]

    async def audit(capacitor_x: float | None) -> Json:
        parts = {"U1": chip}
        if capacitor_x is not None:
            at = [(capacitor_x, 100.0), (capacitor_x, 101.0)]
            parts["C1"] = [("1", at[0], "+3V3"), ("2", at[1], "GND")]
        board = board_with(path, review.major, parts)
        return await review.ok("audit_decoupling", path, board=str(board))

    body = await review.ok("audit_decoupling", path)
    assert body["pcb_distance_checked"] is False
    body = await audit(102)
    assert (body["findings"], body["pcb_distance_checked"]) == ([], True)
    assert "capacitor_distance_on_board" not in checks(body)
    body = await audit(120)
    far = codes(body, "decoupling_capacitor_far")
    assert [(f["pin"]["pin"], f["references"]) for f in far] == [
        ("1", ["U1", "C1"]),
        ("2", ["U1", "C1"]),
    ]
    assert far[0]["location"] == {"x": 100.0, "y": 100.0}
    assert "20.0 mm" in far[0]["message"]
    body = await audit(None)
    assert (body["findings"], body["pcb_distance_checked"]) == ([], False)
    assert (
        "U1.1"
        in {e["check"]: e["reason"] for e in body["not_checked"]}["capacitor_distance_on_board"]
    )


def catalogue(review: Reviewer, observed: str, parts: list[tuple[int, int, str]]) -> None:
    """A local JLCPCB catalogue of (number, stock, tier) parts where the tools look for one."""
    path = review.tools.data_dir / "jlcpcb" / "catalogue.sqlite"
    path.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(path)) as db:
        create_tables(db)
        stocked = [
            Part(
                n,
                f"MPN{n}",
                "Maker",
                "0603",
                "Cat",
                "Sub",
                TIERS.index(tier),
                "part",
                None,
                s,
                0.01,
                2,
                (),
            )
            for n, s, tier in parts
        ]
        insert_parts(db, stocked)
        meta = {"schema": SCHEMA, "schema_version": str(SCHEMA_VERSION)}
        db.executemany(
            "INSERT INTO meta VALUES (?, ?)", {**meta, "snapshot_observed_at": observed}.items()
        )
        db.commit()


async def test_stock_from_the_local_catalogue(review: Reviewer) -> None:
    good, bad = design(review, "good"), design(review, "bad")
    fp = {"Footprint": "lib:X"}
    place(good.root, "MCU", "U1", (101.6, 50.8), {}, fields={**fp, "LCSC": "C1"})
    place(good.root, "R", "R1", (50.8, 50.8), {}, fields={**fp, "LCSC Part #": "c2"})
    place(good.root, "R", "R2", (63.5, 50.8), {}, fields={**fp, "LCSC Part #": "C2"})
    place(good.root, "C", "C1", (76.2, 50.8), {}, value="100n", fields=fp)
    place(bad.root, "MCU", "U1", (101.6, 50.8), {}, fields={**fp, "LCSC": "C3"})
    place(bad.root, "R", "R1", (50.8, 50.8), {}, fields={**fp, "LCSC": "C4"})
    place(bad.root, "R", "R2", (63.5, 50.8), {}, fields={**fp, "LCSC": "C4"})
    place(bad.root, "C", "C1", (76.2, 50.8), {}, value="100n", fields={**fp, "LCSC": "C9"})
    place(bad.root, "R", "R3", (88.9, 50.8), {}, fields={**fp, "LCSC": "0603 10k"})
    good_path, bad_path = good.write(), bad.write()

    body = await review.ok("check_bom_health", good_path, require_part_number="none")
    reasons = {e["check"]: e["reason"] for e in body["not_checked"]}
    assert "download_jlcpcb_database" in reasons["stock"]
    assert "lifecycle" in reasons
    assert "preferred_distributor" in reasons

    now = datetime.now(UTC).isoformat(timespec="seconds")
    catalogue(
        review, now, [(1, 100, "basic"), (2, 2, "preferred"), (3, 0, "extended"), (4, 1, "basic")]
    )
    body = await review.ok("check_bom_health", good_path, require_part_number="none")
    assert body["findings"] == []
    reasons = {e["check"]: e["reason"] for e in body["not_checked"]}
    assert "stock" not in reasons
    assert reasons["stock_of_parts_without_lcsc"] == "These parts have no LCSC number: C1."
    assert "stale_snapshot" not in {w["code"] for w in body["warnings"]}

    body = await review.ok("check_bom_health", bad_path, require_part_number="none")
    found = {(f["code"], *f["references"]): f["severity"] for f in body["findings"]}
    assert found == {
        ("out_of_stock", "U1"): "warning",
        ("extended_part", "U1"): "info",
        ("low_stock", "R1"): "warning",
        ("low_stock", "R2"): "warning",
        ("lcsc_part_unknown", "C1"): "warning",
        ("invalid_lcsc_number", "R3"): "warning",
    }
    assert "one board needs 2" in codes(body, "low_stock")[0]["message"]


async def test_a_stale_catalogue_is_mentioned(review: Reviewer) -> None:
    good = design(review)
    place(good.root, "MCU", "U1", (101.6, 50.8), {}, fields={"Footprint": "lib:X", "LCSC": "C1"})
    catalogue(review, "2020-01-01T00:00:00+00:00", [(1, 100, "basic")])
    body = await review.ok("check_bom_health", good.write())
    assert body["findings"] == []
    assert "stale_snapshot" in {w["code"] for w in body["warnings"]}
