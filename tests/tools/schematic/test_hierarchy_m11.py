# SPDX-License-Identifier: Apache-2.0
"""set_top_level_sheets and edit_variant without KiCad."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from open_kicad_mcp.kicad.sexpr import parse
from open_kicad_mcp.tools.schematic.hierarchy import variant_edit
from tests.helpers import Tools

from .builder import Design
from .test_hierarchy import lock, with_variants

Json = dict[str, Any]


def project_of(root: Path) -> Json:
    return json.loads(root.with_suffix(".kicad_pro").read_text())


# set_top_level_sheets


async def test_scn_inv_sch_019_top_level_sheets(tools: Tools, tmp_path: Path) -> None:
    root = Design(tmp_path / "p").write()
    folder = root.parent
    args = {"project": str(folder)}
    body = await tools.ok("set_top_level_sheets", **args, action="list")
    uuid = parse(root.read_bytes()).root.value_of("uuid")
    assert body["top_level_sheets"] == [
        {"file": "p.kicad_sch", "name": "p", "uuid": uuid, "page": "1"}
    ]
    assert not body["changed"]
    assert "top_level_sheets" not in project_of(root).get("schematic", {})

    body = await tools.ok(
        "set_top_level_sheets", **args, action="add", file="power.kicad_sch", name="Power"
    )
    power = folder / "power.kicad_sch"
    assert body["changed"]
    assert body["created_files"] == [str(power)]
    new = parse(power.read_bytes()).root.value_of("uuid")
    assert [s["file"] for s in body["top_level_sheets"]] == ["p.kicad_sch", "power.kicad_sch"]
    assert body["top_level_sheets"][1] == {
        "file": "power.kicad_sch",
        "name": "Power",
        "uuid": new,
        "page": "2",
    }
    stored = project_of(root)["schematic"]["top_level_sheets"]
    assert stored[1] == {"uuid": new, "name": "Power", "filename": "power.kicad_sch"}

    error = await tools.fail("set_top_level_sheets", **args, action="add", file="power")
    assert (error["kind"], error["reason"]) == ("invalid_argument", "already_top_level")
    revision = body["revision"]
    error = await tools.fail("set_top_level_sheets", **args, action="reorder", order=["p"])
    assert (error["kind"], error["reason"]) == ("invalid_argument", "order_mismatch")
    body = await tools.ok(
        "set_top_level_sheets",
        **args,
        action="reorder",
        order=["power.kicad_sch", "p.kicad_sch"],
        expected_revision=revision,
    )
    assert [s["name"] for s in body["top_level_sheets"]] == ["Power", "p"]
    stale = {"file": "p", "name": "Main", "expected_revision": revision}
    error = await tools.fail("set_top_level_sheets", **args, action="rename", **stale)
    assert error["kind"] == "conflict"
    body = await tools.ok("set_top_level_sheets", **args, action="rename", file="p", name="Main")
    assert body["top_level_sheets"][1]["name"] == "Main"

    body = await tools.ok("set_top_level_sheets", **args, action="remove", file="p.kicad_sch")
    assert [s["file"] for s in body["top_level_sheets"]] == ["power.kicad_sch"]
    assert "project_root_removed" in {w["code"] for w in body["warnings"]}
    assert root.is_file()
    before = root.with_suffix(".kicad_pro").read_bytes()
    error = await tools.fail("set_top_level_sheets", **args, action="remove", file="power")
    assert (error["kind"], error["reason"]) == ("invalid_argument", "last_sheet")
    error = await tools.fail("set_top_level_sheets", **args, action="remove", file="nope")
    assert error["kind"] == "not_found"
    error = await tools.fail("set_top_level_sheets", **args, action="rename", file="power")
    assert error["reason"] == "missing_argument"
    error = await tools.fail("set_top_level_sheets", **args, action="add", file="../x")
    assert error["kind"] in ("invalid_argument", "not_permitted")
    file = lock(root.with_suffix(".kicad_pro"))
    error = await tools.fail("set_top_level_sheets", **args, action="add", file="q")
    assert error["reason"] == "file_open_in_kicad"
    assert not (folder / "q.kicad_sch").exists()
    file.unlink()
    assert root.with_suffix(".kicad_pro").read_bytes() == before


async def test_top_level_add_existing_and_delete(tools: Tools, tmp_path: Path) -> None:
    design = Design(tmp_path / "p")
    design.root.box("C", design.sheet("child.kicad_sch"), (50.8, 50.8))
    root = design.write()
    folder = root.parent
    args = {"project": str(folder)}
    extra = Design(tmp_path / "other").write()
    (folder / "extra.kicad_sch").write_bytes(extra.read_bytes())
    body = await tools.ok("set_top_level_sheets", **args, action="add", file="extra.kicad_sch")
    assert body["created_files"] == []
    assert body["top_level_sheets"][1]["name"] == "extra"
    await tools.ok("set_top_level_sheets", **args, action="add", file="child.kicad_sch")
    error = await tools.fail(
        "set_top_level_sheets", **args, action="remove", file="child", delete_file=True
    )
    assert error["reason"] == "file_in_use"
    assert (folder / "child.kicad_sch").is_file()
    body = await tools.ok(
        "set_top_level_sheets", **args, action="remove", file="extra", delete_file=True
    )
    assert not (folder / "extra.kicad_sch").exists()
    assert [s["file"] for s in body["top_level_sheets"]] == ["p.kicad_sch", "child.kicad_sch"]


async def test_scn_inv_sch_020_top_level_sheets_on_kicad_9(tools: Tools, tmp_path: Path) -> None:
    root = Design(tmp_path / "p", major=9).write()
    args = {"project": str(root.parent)}
    body = await tools.ok("set_top_level_sheets", **args, action="list")
    assert [s["file"] for s in body["top_level_sheets"]] == ["p.kicad_sch"]
    before = root.with_suffix(".kicad_pro").read_bytes()
    error = await tools.fail("set_top_level_sheets", **args, action="add", file="power")
    assert error["kind"] == "unsupported_capability"
    assert error["capability"] == "fmt_multi_top_sheets"
    assert root.with_suffix(".kicad_pro").read_bytes() == before
    assert not (root.parent / "power.kicad_sch").exists()


# edit_variant


async def lite_design(tools: Tools, tmp_path: Path, major: int = 10) -> Path:
    design = Design(tmp_path / "p", major=major)
    design.root.symbol("R", "R1", (50.8, 50.8), value="10k")
    design.root.symbol("R", "R2", (76.2, 50.8), value="1k")
    root = design.write()
    with_variants(root, "LITE")
    args = {"project": str(root.parent), "schematic": str(root), "variant": "LITE"}
    await tools.ok("set_component_variant", **args, reference="R2", dnp=True)
    return root


def clause_names(root: Path) -> list[str]:
    found = parse(root.read_bytes()).root
    return sorted(v.value_of("name") or "" for v in found.walk() if v.head == "variant")


async def test_scn_inv_sch_021_variant_rename_copy_delete(tools: Tools, tmp_path: Path) -> None:
    root = await lite_design(tools, tmp_path)
    args = {"project": str(root.parent)}
    before = root.read_bytes()
    body = await tools.ok("edit_variant", **args, action="copy", variant="LITE", new_name="FULL")
    assert body["dry_run"]
    assert not body["changed"]
    assert root.read_bytes() == before
    assert body["plan"][1] == {"file": str(root), "clauses_changed": 1}
    copy = {"action": "copy", "variant": "LITE", "new_name": "FULL", "dry_run": False}
    error = await tools.fail("edit_variant", **args, **copy)
    assert error["kind"] == "invalid_argument"
    stale = {**copy, "expected_plan_revision": "p1:old"}
    assert (await tools.fail("edit_variant", **args, **stale))["kind"] == "stale_target"
    body = await tools.ok(
        "edit_variant", **args, **copy, expected_plan_revision=body["plan_revision"]
    )
    assert body["changed"]
    assert [v["name"] for v in body["variants"]] == ["LITE", "FULL"]
    assert clause_names(root) == ["FULL", "LITE"]
    full = await tools.ok(
        "get_component_variant", **args, schematic=str(root), reference="R2", variant="FULL"
    )
    assert full["units"][0]["dnp"] is True

    rename = {"action": "rename", "variant": "LITE", "new_name": "BASIC"}
    plan = await tools.ok("edit_variant", **args, **rename)
    for name, reason in (("full", "name_in_use"), ("< Default >", "bad_name"), ("", "bad_name")):
        error = await tools.fail("edit_variant", **args, **{**rename, "new_name": name})
        assert (error["kind"], error["reason"]) == ("invalid_argument", reason), name
    body = await tools.ok(
        "edit_variant",
        **args,
        **rename,
        dry_run=False,
        expected_plan_revision=plan["plan_revision"],
    )
    assert [v["name"] for v in body["variants"]] == ["BASIC", "FULL"]
    assert clause_names(root) == ["BASIC", "FULL"]
    assert str(root) in body["revisions"]

    body = await tools.ok(
        "edit_variant", **args, action="describe", variant="BASIC", description="cheap"
    )
    assert body["changed"]
    assert body["variants"][0]["description"] == "cheap"
    again = await tools.ok(
        "edit_variant", **args, action="describe", variant="BASIC", description="cheap"
    )
    assert not again["changed"]

    plan = await tools.ok("edit_variant", **args, action="delete", variant="FULL")
    body = await tools.ok(
        "edit_variant",
        **args,
        action="delete",
        variant="FULL",
        dry_run=False,
        expected_plan_revision=plan["plan_revision"],
    )
    assert [v["name"] for v in body["variants"]] == ["BASIC"]
    assert clause_names(root) == ["BASIC"]
    error = await tools.fail("edit_variant", **args, action="delete", variant="FULL")
    assert error["kind"] == "not_found"
    error = await tools.fail("edit_variant", **args, action="set_current", variant="BASIC")
    assert error["capability"] == "fmt_current_variant"


async def test_edit_variant_reaches_the_board(tools: Tools, tmp_path: Path) -> None:
    root = await lite_design(tools, tmp_path)
    board = root.with_suffix(".kicad_pcb")
    board.write_text(
        '(kicad_pcb (version 20250926) (generator "pcbnew")\n'
        '  (footprint "R" (layer "F.Cu") (uuid "11111111-1111-1111-1111-111111111111")\n'
        '    (variant (name "LITE") (dnp yes))))\n'
    )
    args = {"project": str(root.parent), "action": "rename", "variant": "LITE", "new_name": "B"}
    plan = await tools.ok("edit_variant", **args)
    assert {"file": str(board), "clauses_changed": 1} in plan["plan"]
    revision = plan["plan_revision"]
    await tools.ok("edit_variant", **args, dry_run=False, expected_plan_revision=revision)
    assert '(variant (name "B") (dnp yes))' in board.read_text()
    file = lock(board)
    args["variant"], args["new_name"] = "B", "C"
    plan = await tools.ok("edit_variant", **args)
    revision = plan["plan_revision"]
    error = await tools.fail("edit_variant", **args, dry_run=False, expected_plan_revision=revision)
    assert error["reason"] == "file_open_in_kicad"
    file.unlink()


async def test_scn_inv_sch_022_edit_variant_on_kicad_9(tools: Tools, tmp_path: Path) -> None:
    root = Design(tmp_path / "p", major=9).write()
    with_variants(root, "LITE")
    args = {"project": str(root.parent), "action": "rename", "variant": "LITE", "new_name": "B"}
    error = await tools.fail("edit_variant", **args)
    assert (error["kind"], error["capability"]) == ("unsupported_capability", "fmt_variants")


class FakeBoard:
    """What a KiCad with the variant commands would answer."""

    def __init__(self) -> None:
        self.current: str | None = None

    def get_variants(self) -> list[Any]:
        return [SimpleNamespace(name="LITE", description="cheap")]

    def get_current_variant(self) -> str | None:
        return self.current

    def set_current_variant(self, name: str | None = None) -> None:
        self.current = name


async def test_live_current_variant_with_a_fake_kicad(
    tools: Tools, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    board = FakeBoard()

    class Live:
        path = tmp_path / "p" / "p.kicad_pcb"

        async def query(self, ask: Any, *, capability: str) -> Any:
            return ask(board)

        async def command(self, send: Any, *, operation: str, capability: str) -> None:
            send(board)

    async def opened(ctx: Any, raw: str) -> Live:
        assert raw.endswith("p.kicad_pcb")
        return Live()

    monkeypatch.setattr(variant_edit, "open_live_board", opened)
    root = Design(tmp_path / "p").write()
    args = {"project": str(root.parent), "action": "set_current", "target": "live_board"}
    body = await tools.ok("edit_variant", **args, variant="LITE")
    assert (body["current_variant"], body["changed"]) == ("LITE", True)
    assert body["variants"] == [{"name": "LITE", "description": "cheap", "current": True}]
    assert not (await tools.ok("edit_variant", **args, variant="LITE"))["changed"]
    body = await tools.ok("edit_variant", **args, variant="< Default >")
    assert body["current_variant"] == "< Default >"
    assert board.current is None
    error = await tools.fail("edit_variant", **args, variant="PRO")
    assert (error["kind"], error["registered"]) == ("not_found", ["LITE"])
