# SPDX-License-Identifier: Apache-2.0
"""The board side of the variant tools, without KiCad: the board's own list, and a fake live board.

What the fake answers follows KiCad 10.0.9 as measured by ``scripts/probe_variants.py``.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from open_kicad_mcp.errors import ErrorKind, OkmError
from open_kicad_mcp.handles import live_revision
from open_kicad_mcp.kicad.board import variant_list
from open_kicad_mcp.kicad.board.footprints import (
    _write_variants,  # pyright: ignore[reportPrivateUsage]
)
from open_kicad_mcp.kicad.board.model import BoardDoc
from open_kicad_mcp.kicad.sexpr import Document, build, parse
from open_kicad_mcp.tools.schematic.hierarchy import variant_edit, variants
from tests.helpers import Tools

from .test_hierarchy import lock
from .test_hierarchy_m11 import lite_design

BOARD = """(kicad_pcb (version 20260206) (generator "pcbnew") (generator_version "10.0")
  (general (thickness 1.6))
  (paper "A4")
  (layers (0 "F.Cu" signal) (2 "B.Cu" signal))
  (setup (pad_to_mask_clearance 0))
  (footprint "R" (layer "F.Cu") (uuid "11111111-1111-1111-1111-111111111111")
    (property "Reference" "R2")
    (embedded_fonts no))
  (embedded_fonts no)
)
"""


def codes(body: dict[str, Any]) -> list[str]:
    return [w["code"] for w in body["warnings"]]


def text_of(node: Any) -> str:
    return " ".join(Document(node, prefix="", suffix="").to_bytes().decode().split())


# Bare yes/no ------------------------------------------------------------------------------------


async def test_variant_flags_are_written_as_bare_tokens(tools: Tools, tmp_path: Path) -> None:
    """KiCad 10.0.9 stops in an error dialog on a quoted (dnp "yes") when it loads a board."""
    root = await lite_design(tools, tmp_path)
    args = {"project": str(root.parent), "schematic": str(root), "variant": "LITE"}
    await tools.ok("set_component_variant", **args, reference="R1", in_bom=False)
    text = root.read_text()
    assert "(dnp yes)" in text
    assert "(in_bom no)" in text
    assert '"yes"' not in text
    assert '"no"' not in text
    footprint = parse(BOARD).root.find("footprint")
    assert footprint is not None
    _write_variants(footprint, {"LITE": {"dnp": True, "exclude_from_bom": False}})
    assert (
        text_of(footprint.find("variant"))
        == '(variant (name "LITE") (dnp yes) (exclude_from_bom no) )'
    )


# The board's own list, on the file route ---------------------------------------------------------


def with_board(root: Path, extra: str = "") -> Path:
    board = root.with_suffix(".kicad_pcb")
    text = BOARD.replace("    (embedded_fonts no))", f"{extra}    (embedded_fonts no))", 1)
    board.write_text(text)
    return board


def board_list(board: Path) -> list[tuple[str, str]]:
    return [(v.name, v.description) for v in variant_list.listed(parse(board.read_bytes()).root)]


async def test_create_variant_adds_to_the_board_list(tools: Tools, tmp_path: Path) -> None:
    root = await lite_design(tools, tmp_path)
    board = with_board(root)
    await tools.ok("create_variant", project=str(root.parent), name="PRO", description="all")
    heads = [n.head for n in parse(board.read_bytes()).root.nodes()]
    assert heads.index("variants") == heads.index("setup") + 1
    assert board_list(board) == [("PRO", "all")]
    # A board that already lists the name, in any case, is left alone.
    before = board.read_bytes()
    await tools.ok("create_variant", project=str(root.parent), name="Max")
    data = board.read_bytes()
    assert board_list(board) == [("PRO", "all"), ("Max", "")]
    root.with_suffix(".kicad_pro").write_text(
        root.with_suffix(".kicad_pro").read_text().replace('"Max"', '"Other"')
    )
    board.write_bytes(data.replace(b'"Max"', b'"max"'))
    await tools.ok("create_variant", project=str(root.parent), name="MAX")
    assert board_list(board) == [("PRO", "all"), ("max", "")]
    assert before != data


async def test_edit_variant_keeps_the_board_list_in_step(tools: Tools, tmp_path: Path) -> None:
    root = await lite_design(tools, tmp_path)
    board = with_board(root, '    (variant (name "LITE") (dnp yes))\n')
    text = board.read_text().replace(
        "  (footprint", '  (variants (variant (name "LITE") (description "cheap")))\n  (footprint'
    )
    board.write_text(text)
    project = {"project": str(root.parent)}

    async def apply(**args: Any) -> dict[str, Any]:
        plan = await tools.ok("edit_variant", **project, **args)
        return await tools.ok(
            "edit_variant",
            **project,
            **args,
            dry_run=False,
            expected_plan_revision=plan["plan_revision"],
        )

    plan = await tools.ok("edit_variant", **project, action="rename", variant="LITE", new_name="B")
    # One footprint clause and one entry of the board's list.
    assert {"file": str(board), "clauses_changed": 2} in plan["plan"]
    await apply(action="rename", variant="LITE", new_name="B")
    assert board_list(board) == [("B", "cheap")]
    await apply(action="copy", variant="B", new_name="C")
    assert board_list(board) == [("B", "cheap"), ("C", "cheap")]
    assert board.read_text().count("(dnp yes)") == 2
    await tools.ok("edit_variant", **project, action="describe", variant="C", description="new")
    assert board_list(board) == [("B", "cheap"), ("C", "new")]
    await apply(action="delete", variant="B")
    await apply(action="delete", variant="C")
    assert board_list(board) == []
    assert "(variants" not in board.read_text()
    assert "(variant" not in board.read_text()


async def test_a_project_held_by_kicad_points_to_the_live_board(
    tools: Tools, tmp_path: Path
) -> None:
    root = await lite_design(tools, tmp_path)
    file = lock(root.with_suffix(".kicad_pro"))
    error = await tools.fail("create_variant", project=str(root.parent), name="PRO")
    assert error["reason"] == "file_open_in_kicad"
    assert "live_board" in error["hint"]
    args = {"project": str(root.parent), "action": "delete", "variant": "LITE"}
    token = (await tools.ok("edit_variant", **args))["plan_revision"]
    error = await tools.fail("edit_variant", **args, dry_run=False, expected_plan_revision=token)
    assert error["reason"] == "file_open_in_kicad"
    assert "live_board" in error["hint"]
    file.unlink()


# A fake KiCad 10.0.9 ----------------------------------------------------------------------------


class FakeBoard:
    """KiCad 10.0.9's variant commands on a board with one footprint, R2."""

    def __init__(self) -> None:
        self.listed: list[list[str]] = [["LITE", "cheap"], ["FULL", ""]]
        self.clauses: list[str] = ["LITE"]
        self.current: str | None = None
        self.ignore = False

    def _find(self, name: str) -> list[str]:
        row = next((r for r in self.listed if r[0].casefold() == name.casefold()), None)
        if row is None:
            raise RuntimeError(f"no variant named '{name}' exists")
        return row

    def _free(self, name: str) -> None:
        if any(r[0].casefold() == name.casefold() for r in self.listed):
            raise RuntimeError(f"a variant named '{name}' already exists")

    def get_variants(self) -> list[Any]:
        return [variant_list.BoardVariant(name, text) for name, text in self.listed]

    def get_current_variant(self) -> str | None:
        return self.current

    def set_current_variant(self, name: str | None = None) -> None:
        self.current = None if name is None else self._find(name)[0]

    def add_variant(self, name: str, description: str | None = None) -> None:
        self._free(name)
        self.listed.append([name, description or ""])

    def rename_variant(self, old: str, new: str) -> None:
        row = self._find(old)
        self._free(new)
        if self.ignore:
            return
        self.clauses = [new if c == row[0] else c for c in self.clauses]
        row[0] = new

    def copy_variant(self, old: str, new: str, description: str | None = None) -> None:
        row = self._find(old)
        self._free(new)
        self.listed.append([new, row[1] if description is None else description])
        self.clauses += [new for c in self.clauses if c == row[0]]

    def delete_variant(self, name: str) -> None:
        row = self._find(name)
        self.listed.remove(row)
        self.clauses = [c for c in self.clauses if c != row[0]]
        if self.current == row[0]:
            self.current = None

    def set_variant_description(self, name: str, description: str) -> None:
        self._find(name)[1] = description

    def get_as_string(self) -> str:
        rows = "".join(f'(variant (name "{n}") (description "{t}"))' for n, t in self.listed)
        clauses = "".join(f'(variant (name "{c}") (dnp yes))' for c in self.clauses)
        return BOARD.replace("  (footprint", f"  (variants {rows})\n  (footprint").replace(
            "    (embedded_fonts no))", f"    {clauses}\n    (embedded_fonts no))", 1
        )


class FakeLive:
    def __init__(self, board: FakeBoard, path: Path, *, handled: bool = True) -> None:
        self.board, self.path, self.handled = board, path, handled
        self.sent: list[str] = []

    async def query(self, ask: Any, *, capability: str = "ipc_board_edit") -> Any:
        if not self.handled:
            raise OkmError(
                ErrorKind.UNSUPPORTED_CAPABILITY,
                "The running KiCad's API has no command for this.",
                capability=capability,
            )
        return ask(self.board)

    async def command(self, send: Any, *, operation: str, capability: str) -> None:
        await self.query(lambda b: None, capability=capability)
        try:
            send(self.board)
        except RuntimeError as exc:
            raise OkmError(ErrorKind.INVALID_ARGUMENT, str(exc)) from exc
        self.sent.append(operation)

    async def snapshot(self) -> BoardDoc:
        text = await self.query(lambda b: b.get_as_string(), capability="ipc_board_snapshot")
        return BoardDoc.parse(text.encode(), live_revision, path="in KiCad")


@pytest.fixture
def fake(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> FakeLive:
    live = FakeLive(FakeBoard(), tmp_path / "p" / "p.kicad_pcb")

    async def opened(ctx: Any, raw: str) -> FakeLive:
        assert Path(raw) == live.path
        return live

    monkeypatch.setattr(variant_edit, "open_live_board", opened)
    monkeypatch.setattr(variants, "open_live_board", opened)
    return live


async def live_project(tools: Tools, tmp_path: Path) -> dict[str, str]:
    root = await lite_design(tools, tmp_path)
    return {"project": str(root.parent), "target": "live_board"}


def files_of(folder: Path) -> dict[str, bytes]:
    return {p.name: p.read_bytes() for p in folder.iterdir() if p.is_file()}


async def test_live_rename_plans_then_applies(tools: Tools, tmp_path: Path, fake: FakeLive) -> None:
    args = await live_project(tools, tmp_path)
    before = files_of(tmp_path / "p")
    rename = {**args, "action": "rename", "variant": "LITE", "new_name": "BASIC"}
    plan = await tools.ok("edit_variant", **rename)
    assert plan["dry_run"]
    assert plan["plan"] == [{"file": str(fake.path), "clauses_changed": 1}]
    assert not fake.sent
    error = await tools.fail("edit_variant", **rename, dry_run=False)
    assert error["field"] == "expected_plan_revision"
    token = plan["plan_revision"]
    body = await tools.ok("edit_variant", **rename, dry_run=False, expected_plan_revision=token)
    assert body["changed"]
    assert body["revisions"] is None
    assert [v["name"] for v in body["variants"]] == ["BASIC", "FULL"]
    assert fake.board.clauses == ["BASIC"]
    assert codes(body) == [variants.LIVE_ONLY_BOARD]
    assert files_of(tmp_path / "p") == before
    # A plan made before the board changed is stale.
    stale = await tools.fail("edit_variant", **rename, dry_run=False, expected_plan_revision=token)
    assert stale["kind"] == "not_found"


async def test_live_copy_delete_and_describe(tools: Tools, tmp_path: Path, fake: FakeLive) -> None:
    args = await live_project(tools, tmp_path)

    async def apply(**more: Any) -> dict[str, Any]:
        plan = await tools.ok("edit_variant", **args, **more)
        token = plan["plan_revision"]
        return await tools.ok(
            "edit_variant", **args, **more, dry_run=False, expected_plan_revision=token
        )

    await apply(action="copy", variant="LITE", new_name="COPY")
    assert fake.board.listed[-1] == ["COPY", "cheap"]
    assert fake.board.clauses == ["LITE", "COPY"]
    fake.board.current = "COPY"
    body = await apply(action="delete", variant="copy")
    assert [v["name"] for v in body["variants"]] == ["LITE", "FULL"]
    assert body["current_variant"] == "< Default >"
    body = await tools.ok(
        "edit_variant", **args, action="describe", variant="FULL", description="all"
    )
    assert body["changed"]
    assert body["plan"] is None
    assert fake.board.listed[1] == ["FULL", "all"]
    sent = len(fake.sent)
    body = await tools.ok(
        "edit_variant", **args, action="describe", variant="FULL", description="all"
    )
    assert not body["changed"]
    assert len(fake.sent) == sent


async def test_live_refusals(tools: Tools, tmp_path: Path, fake: FakeLive) -> None:
    args = await live_project(tools, tmp_path)
    error = await tools.fail("edit_variant", **args, action="delete", variant="PRO")
    assert (error["kind"], error["registered"]) == ("not_found", ["LITE", "FULL"])
    copy = {**args, "action": "copy", "variant": "LITE"}
    for name, reason in (("full", "name_in_use"), ("-x", "bad_name"), ("< Default >", "bad_name")):
        error = await tools.fail("edit_variant", **copy, new_name=name)
        assert (error["kind"], error["reason"]) == ("invalid_argument", reason)
    # Renaming to its own name in another case is allowed, as KiCad allows it.
    rename = {**args, "action": "rename", "variant": "LITE"}
    assert (await tools.ok("edit_variant", **rename, new_name="Lite"))["dry_run"]
    fake.board.ignore = True
    plan = await tools.ok("edit_variant", **rename, new_name="BASIC")
    token = plan["plan_revision"]
    error = await tools.fail(
        "edit_variant", **rename, new_name="BASIC", dry_run=False, expected_plan_revision=token
    )
    assert error["kind"] == "readback_mismatch"
    fake.handled = False
    error = await tools.fail("edit_variant", **args, action="delete", variant="LITE")
    assert (error["kind"], error["capability"]) == ("unsupported_capability", "ipc_board_variants")
    error = await tools.fail("create_variant", **args, name="PRO")
    assert error["capability"] == "ipc_board_variants"


async def test_live_create_variant(tools: Tools, tmp_path: Path, fake: FakeLive) -> None:
    args = await live_project(tools, tmp_path)
    before = files_of(tmp_path / "p")
    body = await tools.ok("create_variant", **args, name="PRO", description="all")
    assert body["variant"] == {"name": "PRO", "description": "all"}
    assert body["variant_count"] == 3
    assert body["revision"].startswith("l1:")
    assert codes(body) == [variants.LIVE_ONLY_BOARD]
    assert files_of(tmp_path / "p") == before
    error = await tools.fail("create_variant", **args, name="pro")
    assert (error["kind"], error["reason"]) == ("invalid_argument", "name_in_use")
    error = await tools.fail("create_variant", **args, name="NEW", expected_revision="l1:old")
    assert (error["kind"], error["reason"]) == ("conflict", "revision_mismatch")
    body = await tools.ok("create_variant", **args, name="NEW", expected_revision=body["revision"])
    assert body["variant"] == {"name": "NEW", "description": ""}


async def test_live_set_current_takes_kicads_spelling(
    tools: Tools, tmp_path: Path, fake: FakeLive
) -> None:
    args = await live_project(tools, tmp_path)
    body = await tools.ok("edit_variant", **args, action="set_current", variant="lite")
    assert body["current_variant"] == "LITE"
    assert fake.board.current == "LITE"
    assert body["variants"][0] == {"name": "LITE", "description": "cheap", "current": True}


def test_change_list_on_a_board_without_one() -> None:
    root = parse(BOARD).root
    assert variant_list.change_list(root, "rename", "X", new_name="Y") == 0
    assert variant_list.change_list(root, "describe", "X", description="d") == 0
    assert root.find("variants") is None
    assert variant_list.change_list(root, "create", "X") == 1
    assert variant_list.change_list(root, "describe", "X", description="") == 0
    block = root.find("variants")
    assert block is not None
    assert text_of(block) == '(variants (variant (name "X") (description "") ) )'
    bare = build("kicad_pcb", build("version", 20260206))
    assert variant_list.change_list(bare, "create", "X") == 1
    assert [n.head for n in bare.nodes()] == ["version", "variants"]
