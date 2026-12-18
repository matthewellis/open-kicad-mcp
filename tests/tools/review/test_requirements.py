# SPDX-License-Identifier: Apache-2.0
"""The design requirements record: reading, writing and checking it against the design."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

import pytest

from tests.helpers import Tools
from tests.tools.schematic.builder import Design

from .circuits import audited, clean, tree
from .conftest import Reviewer

Json = dict[str, Any]
HEAD: Json = {"format": "okm.requirements", "version": 1}
NO_HASH = "0" * 64


@pytest.fixture
def tools(tmp_path: Path) -> Tools:
    return Tools(tmp_path, kicad_cli=str(tmp_path / "no-kicad-cli"))


@pytest.fixture
def project(tmp_path: Path) -> str:
    clean(tmp_path / "p").write()
    return str(tmp_path / "p" / "clean.kicad_pro")


def stored(tmp_path: Path) -> Path:
    return tmp_path / "p" / ".okm" / "requirements.json"


def requirement(name: str, kind: str, *targets: Json, **more: Any) -> Json:
    return {"id": name, "text": name, "kind": kind, "targets": list(targets), **more}


def part(reference: str) -> Json:
    return {"kind": "component", "reference": reference}


def net(name: str) -> Json:
    return {"kind": "net", "name": name}


async def test_scn_sc_rev_018(tools: Tools, project: str, tmp_path: Path) -> None:
    body = await tools.ok("get_design_requirements", project=project)
    assert (body["record"], body["record_sha256"]) == (None, None)
    path = stored(tmp_path)
    path.parent.mkdir(exist_ok=True)
    data = json.dumps(HEAD).encode()
    path.write_bytes(data)
    body = await tools.ok("get_design_requirements", project=project)
    assert (body["record"], body["path"]) == (HEAD, str(path))
    assert body["record_sha256"] == hashlib.sha256(data).hexdigest()
    assert body["validation"] == {"valid": True, "problems": []}
    path.write_text('{"format": 1,\n  oops}')
    error = await tools.fail("get_design_requirements", project=project)
    assert (error["kind"], error["reason"]) == ("invalid_argument", "malformed_json")
    assert (error["line"], error["column"]) == (2, 3)
    assert path.read_text() == '{"format": 1,\n  oops}'


async def test_invalid_file_is_returned_as_it_is(
    tools: Tools, project: str, tmp_path: Path
) -> None:
    path = stored(tmp_path)
    path.parent.mkdir(exist_ok=True)
    path.write_text('{"format": "okm.requirements", "version": 2, "blocks": [], "blocks": []}')
    body = await tools.ok("get_design_requirements", project=project)
    assert body["record"]["version"] == 2
    assert [p["path"] for p in body["validation"]["problems"]] == ["/blocks", "/version"]
    path.write_text('{"format": NaN}')
    error = await tools.fail("get_design_requirements", project=project)
    assert (error["reason"], error["line"], error["column"]) == ("malformed_json", 1, 12)


async def test_scn_sc_rev_019(tools: Tools, project: str, tmp_path: Path) -> None:
    async def put(record: Json, expected: str | None) -> Json:
        return await tools.ok(
            "set_design_requirements", project=project, record=record, expected_sha256=expected
        )

    async def refused(expected: str | None) -> Json:
        return await tools.fail(
            "set_design_requirements", project=project, record=HEAD, expected_sha256=expected
        )

    assert (await refused(NO_HASH))["kind"] == "conflict"
    record = {**HEAD, "project": "é"}
    first = await put(record, None)
    path = stored(tmp_path)
    assert first["changed"]
    assert first["previous_sha256"] is None
    assert path.read_bytes() == (json.dumps(record, indent=2, ensure_ascii=False) + "\n").encode()
    for wrong in (None, NO_HASH):
        error = await refused(wrong)
        assert (error["kind"], error["reason"]) == ("conflict", "hash_mismatch")
        assert error["current_sha256"] == first["record_sha256"]
    second = await put(HEAD, first["record_sha256"])
    assert second["changed"]
    assert second["previous_sha256"] == first["record_sha256"]
    assert second["record_sha256"] == hashlib.sha256(path.read_bytes()).hexdigest()
    third = await put(HEAD, second["record_sha256"])
    assert (third["changed"], third["record_sha256"]) == (False, second["record_sha256"])
    assert (await tools.ok("get_design_requirements", project=project))["record"] == HEAD


async def test_scn_sc_rev_020(tools: Tools, project: str, tmp_path: Path) -> None:
    block = {"id": "b", "title": "B", "references": []}
    record = {
        **HEAD,
        "blocks": [block, block],
        "ports": [{"id": "p", "block": "zz", "net": "SDA", "direction": "input"}],
        "extra": 1,
    }
    error = await tools.fail(
        "set_design_requirements", project=project, record=record, expected_sha256=None
    )
    assert (error["kind"], error["reason"]) == ("invalid_argument", "invalid_record")
    assert [p["path"] for p in error["problems"]] == ["/blocks/1/id", "/extra", "/ports/0/block"]
    body = await tools.ok(
        "set_design_requirements", project=project, record=HEAD, expected_sha256=None, dry_run=True
    )
    assert (body["changed"], body["record_sha256"]) == (False, None)
    assert not stored(tmp_path).exists()


async def test_every_problem_has_a_pointer(tools: Tools, project: str) -> None:
    conclusion = {"status": "met", "by": "me", "at": "yesterday", "subject_sha256": NO_HASH}
    record = {
        **HEAD,
        "blocks": [
            {"id": "a", "title": "A", "references": ["R1"]},
            {"id": "b c", "title": "B", "references": ["R1"]},
        ],
        "ports": [
            {"id": "p", "block": "a", "net": "X", "direction": "in", "peer": "p"},
            {"id": "q", "block": "a", "net": "X", "direction": "input", "peer": "r"},
        ],
        "rails": [{"id": "v", "net": "X", "nominal_v": "5"}],
        "requirements": [
            requirement("v", "note", {"kind": "rail", "id": "w"}, {"kind": "net"}),
            requirement("n", "note", {"kind": "zone"}, conclusion=conclusion),
        ],
    }
    error = await tools.fail(
        "set_design_requirements", project=project, record=record, expected_sha256=None
    )
    assert [p["path"] for p in error["problems"]] == [
        "/blocks/1/id",
        "/blocks/1/references/0",
        "/ports/0/direction",
        "/ports/0/peer",
        "/ports/1/peer",
        "/rails/0/nominal_v",
        "/requirements/0/id",
        "/requirements/0/targets/0/id",
        "/requirements/0/targets/1/name",
        "/requirements/1/conclusion/at",
        "/requirements/1/targets/0",
    ]


# Against the design


class Checker:
    def __init__(self, review: Reviewer, design: Design) -> None:
        self.review, self.design = review, design
        self.project = str(design.folder / f"{design.name}.kicad_pro")
        design.write()

    async def put(self, record: Json) -> None:
        current = await self.review.tools.ok("get_design_requirements", project=self.project)
        await self.review.tools.ok(
            "set_design_requirements",
            project=self.project,
            record={**HEAD, **record},
            expected_sha256=current["record_sha256"],
        )

    async def check(self) -> Json:
        return await self.review.tools.ok("check_design_requirements", project=self.project)


def codes(body: Json) -> list[str]:
    return [f["code"] for f in body["findings"]]


async def test_scn_sc_rev_021(review: Reviewer) -> None:
    bench = Checker(review, tree(review.folder / "p", major=review.major))
    record = {"requirements": [requirement("a", "presence", part("R99"), net("SIG"))]}
    await bench.put(record)
    body = await bench.check()
    errors = {f["code"]: f for f in body["findings"] if f["severity"] == "error"}
    assert set(errors) == {"dangling_target", "ambiguous_target"}
    assert errors["dangling_target"]["path"] == "/requirements/0/targets/0/reference"
    assert "/A/SIG" in errors["ambiguous_target"]["message"]
    assert (body["gate"], body["requirements"][0]["verdict"]) == ("fail", "unverified")
    if review.kicad:
        assert len(body["netlist_sha256"]) == 64


async def test_scn_sc_rev_022(review: Reviewer) -> None:
    design = clean(review.folder / "p", major=review.major)
    bench = Checker(review, design)
    rails = [{"id": "v3", "net": "+3V3", "nominal_v": 3.3}]
    await bench.put({"rails": rails, "requirements": [requirement("a", "presence", part("C1"))]})
    body = await bench.check()
    (result,) = body["requirements"]
    assert (result["verdict"], result["evaluated"], body["gate"]) == ("met", True, "pass")
    assert body["findings"] == []
    conclusion = {
        "status": "met",
        "by": "me",
        "at": "2026-12-01T10:00:00Z",
        "evidence": [{"kind": "note", "ref": "x", "summary": "seen"}],
        "subject_sha256": result["subject_sha256"],
    }
    wanted = requirement("a", "presence", part("C1"), conclusion=conclusion)
    await bench.put({"rails": rails, "requirements": [wanted]})
    assert (await bench.check())["requirements"][0]["verdict"] == "met"

    def revalue(reference: str, value: str) -> None:
        symbol = next(s for s in design.root.symbols if s.references == (reference,))
        prop = next(p for p in symbol.node.find_all("property") if p.get(0) == "Value")
        prop.set(1, value)
        design.write()

    revalue("R1", "10k")
    body = await bench.check()
    assert (body["requirements"][0]["verdict"], codes(body)) == ("met", [])
    revalue("C1", "220nF")
    body = await bench.check()
    assert body["requirements"][0]["verdict"] == "stale"
    assert codes(body) == ["stale_conclusion"]


async def test_scn_sc_rev_023(review: Reviewer) -> None:
    design = audited(review.folder / "p", major=review.major)
    design.root.items = [i for i in design.root.items if i.head != "no_connect"]
    bench = Checker(review, design)
    record: Json = {
        "blocks": [{"id": "cpu", "title": "CPU", "references": ["U1", "J1"]}],
        "ports": [
            {"id": "a", "block": "cpu", "net": "SDA", "direction": "bidirectional", "peer": "b"},
            {"id": "b", "block": "cpu", "net": "SCL", "direction": "bidirectional"},
        ],
        "rails": [
            {
                "id": "v3",
                "net": "+3V3",
                "nominal_v": 3.3,
                "capacity_ma": 300,
                "loads": [
                    {"reference": "U1", "max_ma": 300},
                    {"reference": "R1", "typical_ma": 1, "max_ma": 50},
                ],
            },
            {"id": "va", "net": "VDDA", "nominal_v": 3.3},
        ],
        "components": [
            {"reference": "C1", "role": "decoupling", "ratings": {"voltage_v": 2.5}},
            {"reference": "C5", "role": "decoupling", "ratings": {"voltage_v": 2.5}},
        ],
    }
    await bench.put(record)
    body = await bench.check()
    found = {f["path"]: (f["code"], f["margin"]) for f in body["findings"]}
    assert found["/rails/0/capacity_ma"] == ("limit_violated", -50)
    assert found["/components/0/ratings/voltage_v"] == ("limit_violated", -0.8)
    assert found["/ports/0/peer"] == ("missing_peer", None)
    assert codes(body).count("limit_violated") == 2
    unbudgeted = [f["net"] for f in body["findings"] if f["code"] == "unbudgeted_rail"]
    assert unbudgeted == ["+5V", "/VBUS_IN"]
    pins = {
        (f["pin"]["reference"], f["pin"]["pin"]): f["location"]
        for f in body["findings"]
        if f["code"] == "unclassified_pin"
    }
    assert pins == {("U1", "8"): {"x": 93.98, "y": 86.36}, ("J1", "1"): {"x": 45.72, "y": 101.6}}
    assert body["gate"] == "fail"
    record["pin_dispositions"] = [
        {"reference": r, "pin": p, "disposition": "reserved", "reason": "later"} for r, p in pins
    ]
    await bench.put(record)
    assert "unclassified_pin" not in codes(await bench.check())


async def test_limits_and_connectivity(review: Reviewer) -> None:
    bench = Checker(review, clean(review.folder / "p", major=review.major))
    rail = {"kind": "rail", "id": "v3"}
    pin = {"kind": "pin", "reference": "U1", "pin": "4"}

    def limit(quantity: str, comparator: str, value: float, unit: str) -> Json:
        return {"quantity": quantity, "comparator": comparator, "value": value, "unit": unit}

    await bench.put(
        {
            "rails": [
                {
                    "id": "v3",
                    "net": "+3V3",
                    "nominal_v": 3.3,
                    "capacity_ma": 500,
                    "loads": [{"reference": "U1", "max_ma": 200}],
                }
            ],
            "components": [
                {"reference": "C1", "role": "decoupling", "ratings": {"voltage_v": 6.3}}
            ],
            "requirements": [
                requirement("load", "limit", rail, limit=limit("rail_load_ma", "le", 0.2, "A")),
                requirement(
                    "room", "limit", rail, limit=limit("rail_headroom_ma", "gt", 400, "mA")
                ),
                requirement(
                    "rated",
                    "limit",
                    part("C1"),
                    limit=limit("rated_voltage_margin_v", "ge", 3, "V"),
                ),
                requirement("noise", "limit", rail, limit=limit("ripple_mv", "lt", 5, "mV")),
                requirement("sda", "connectivity", pin, net("SDA")),
                requirement("wrong", "connectivity", pin, net("SCL")),
                requirement("alone", "connectivity", pin),
            ],
        }
    )
    body = await bench.check()
    verdicts = {r["id"]: (r["verdict"], r["evaluated"]) for r in body["requirements"]}
    assert verdicts == {
        "load": ("met", True),
        "room": ("not_met", True),
        "rated": ("met", True),
        "noise": ("unverified", False),
        "sda": ("met", True),
        "wrong": ("not_met", True),
        "alone": ("unverified", False),
    }
    found = [(f["code"], f["path"], f["margin"]) for f in body["findings"]]
    assert found == [
        ("limit_violated", "/requirements/1", -100),
        ("requirement_not_met", "/requirements/5", None),
        ("unresolved_requirement", "/requirements/3", None),
        ("unresolved_requirement", "/requirements/6", None),
    ]


async def test_a_judgement_cannot_hide_a_violation(review: Reviewer) -> None:
    design = clean(review.folder / "p", major=review.major)
    bench = Checker(review, design)
    rails = [{"id": "v3", "net": "+3V3", "nominal_v": 3.3}]
    targets = (net("SDA"), net("SCL"))
    await bench.put({"rails": rails, "requirements": [requirement("a", "connectivity", *targets)]})
    sha256 = (await bench.check())["requirements"][0]["subject_sha256"]
    for status, verdict, gate in (("met", "not_met", "fail"), ("waived", "waived", "pass")):
        conclusion = {
            "status": status,
            "by": "me",
            "at": "2026-12-01T10:00:00+01:00",
            "subject_sha256": sha256,
        }
        wanted = requirement("a", "connectivity", *targets, conclusion=conclusion)
        await bench.put({"rails": rails, "requirements": [wanted]})
        body = await bench.check()
        assert (body["requirements"][0]["verdict"], body["gate"]) == (verdict, gate)
        assert len(body["findings"]) == 1


async def test_missing_or_broken_record_blocks(tools: Tools, project: str, tmp_path: Path) -> None:
    body = await tools.ok("check_design_requirements", project=project)
    assert (body["gate"], codes(body)) == ("blocked", ["record_missing"])
    path = stored(tmp_path)
    path.parent.mkdir(exist_ok=True)
    for text in ("{", "[]", '{"format": "okm.requirements", "version": 1, "x": 1}'):
        path.write_text(text)
        body = await tools.ok("check_design_requirements", project=project)
        assert (body["gate"], codes(body)) == ("blocked", ["record_invalid"])


async def test_incomplete_design_blocks(review: Reviewer) -> None:
    design = tree(review.folder / "p", major=review.major)
    bench = Checker(review, design)
    await bench.put({"rails": [{"id": "v3", "net": "+3V3", "nominal_v": 3.3}]})
    assert (await bench.check())["gate"] == "pass"
    design.sheets["pw.kicad_sch"].path.unlink()
    body = await bench.check()
    assert (body["gate"], codes(body)) == ("blocked", ["design_incomplete"])
    error = await review.tools.fail(
        "check_design_requirements",
        project=bench.project,
        schematic=str(design.sheets["ch.kicad_sch"].path),
    )
    assert error["reason"] == "not_root_sheet"
