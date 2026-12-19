# SPDX-License-Identifier: Apache-2.0
"""Schematic reads warn while the schematic editor holds the file; writes name that editor (C.2)."""

from __future__ import annotations

import time
from pathlib import Path
from typing import Any

import pytest
from kipy.proto.common.commands import editor_commands_pb2 as commands
from kipy.proto.common.types import DocumentType

from open_kicad_mcp.kicad.schematic.edit import UNSAVED_NOT_INCLUDED
from open_kicad_mcp.tools.schematic import TOOLSETS
from tests.helpers import Tools
from tests.kicad.test_ipc import FakeKiCad, fake
from tests.tools.schematic.builder import Design

__all__ = ["fake"]

#: Every read tool that reads a schematic, and so can miss the editor's unsaved changes.
READS = {
    "get_schematic_component",
    "list_schematic_components",
    "get_schematic_pin_locations",
    "list_schematic_texts",
    "list_schematic_rectangles",
    "search_schematic",
    "check_schematic_overlaps",
    "find_wires_crossing_symbols",
    "check_schematic_legibility",
    "get_schematic_layout",
    "render_schematic",
    "compare_visual_baseline",
    "list_schematic_wires",
    "list_schematic_nets",
    "list_schematic_labels",
    "get_net_connections",
    "get_net_connectivity",
    "get_pin_connections",
    "get_component_nets",
    "get_net_components",
    "trace_from_point",
    "get_connected_items",
    "find_orphan_items",
    "find_shorted_nets",
    "find_single_pin_nets",
    "validate_wire_connections",
    "validate_component_connections",
    "get_netlist_summary",
    "get_sheet_hierarchy",
    "validate_sheet_pins",
    "list_variants",
    "get_component_variant",
}


def codes(body: dict[str, Any]) -> list[str]:
    return [w["code"] for w in body["warnings"]]


@pytest.fixture
def design(short_dir: Path) -> Path:
    design = Design(short_dir / "p")
    design.root.symbol("R", "R1", (50.8, 50.8))
    return design.write()


def serve_schematic(
    fake: FakeKiCad, monkeypatch: pytest.MonkeyPatch, folder: Path | None, file: str = ""
) -> None:
    """Make ``fake`` a schematic editor with the project in ``folder`` open.

    Without ``folder`` it names only ``file``, as KiCad 10.0.6's schematic editor does.
    """
    monkeypatch.setenv("KICAD_API_SOCKET", f"ipc://{fake.path}")

    def documents(_: object) -> commands.GetOpenDocumentsResponse:
        reply = commands.GetOpenDocumentsResponse()
        document = reply.documents.add()
        document.type = DocumentType.DOCTYPE_SCHEMATIC
        if folder is not None:
            document.project.path = str(folder)
            document.project.name = "p"
        document.board_filename = file
        return reply

    fake.handlers["GetOpenDocuments"] = documents


def test_every_schematic_read_warns() -> None:
    wrapped = {
        tool.name
        for toolset in TOOLSETS
        for tool in toolset.tools
        if tool.handler.__code__.co_name == "run"
    }
    assert wrapped == READS


async def test_read_warns_when_the_editor_holds_the_project(
    design: Path, fake: FakeKiCad, monkeypatch: pytest.MonkeyPatch
) -> None:
    tools = Tools(design.parent.parent)
    serve_schematic(fake, monkeypatch, design.parent)
    body = await tools.ok("list_schematic_components", schematic=str(design))
    assert codes(body) == [UNSAVED_NOT_INCLUDED]
    message = body["warnings"][0]["message"]
    assert "schematic editor" in message
    assert "not included" in message
    assert codes(await tools.ok("get_sheet_hierarchy", schematic=str(design))) == codes(body)
    listed = await tools.ok("list_variants", project=str(design.parent))
    assert codes(listed) == [UNSAVED_NOT_INCLUDED]


async def test_no_warning_for_another_project_or_a_board_only(
    design: Path, fake: FakeKiCad, monkeypatch: pytest.MonkeyPatch
) -> None:
    tools = Tools(design.parent.parent)
    serve_schematic(fake, monkeypatch, design.parent.parent / "other")
    assert codes(await tools.ok("list_schematic_components", schematic=str(design))) == []
    # The fake's own answer lists only a board, as a KiCad with just the PCB editor does.
    del fake.handlers["GetOpenDocuments"]
    assert codes(await tools.ok("list_schematic_components", schematic=str(design))) == []


async def test_lock_file_warns_without_kicad(design: Path) -> None:
    tools = Tools(design.parent.parent)
    assert codes(await tools.ok("list_schematic_nets", schematic=str(design))) == []
    design.with_name(f"~{design.name}.lck").write_text("{}", "utf-8")
    body = await tools.ok("list_schematic_nets", schematic=str(design))
    assert codes(body) == [UNSAVED_NOT_INCLUDED]
    assert "lock file" in body["warnings"][0]["message"]


async def test_no_kicad_costs_nothing(design: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("KICAD_API_SOCKET", raising=False)
    tools = Tools(design.parent.parent)
    await tools.ok("list_schematic_components", schematic=str(design))
    started = time.monotonic()
    for _ in range(5):
        await tools.ok("list_schematic_components", schematic=str(design))
    assert time.monotonic() - started < 2


async def test_write_refusal_names_the_schematic_editor(
    design: Path, fake: FakeKiCad, monkeypatch: pytest.MonkeyPatch
) -> None:
    tools = Tools(design.parent.parent)
    serve_schematic(fake, monkeypatch, design.parent)
    call = {"schematic": str(design), "text": "hello", "x": 10.16, "y": 10.16}
    error = await tools.fail("add_schematic_text", **call)
    assert (error["kind"], error["reason"]) == ("not_permitted", "file_open_in_kicad")
    assert "schematic editor" in error["message"]
    assert "schematic editor" in error["hint"]
    assert "PCB editor can stay open" in error["hint"]


@pytest.mark.parametrize(("file", "warns"), [("p.kicad_sch", True), ("other.kicad_sch", False)])
async def test_editor_that_names_only_the_file(
    short_dir: Path, fake: FakeKiCad, monkeypatch: pytest.MonkeyPatch, file: str, warns: bool
) -> None:
    design = Design(short_dir / "p")
    child = design.sheet("child.kicad_sch")
    design.root.box("Child", child, (100, 100))
    root = design.write()
    tools = Tools(short_dir)
    serve_schematic(fake, monkeypatch, None, file)
    for sheet in (root, child.path):
        body = await tools.ok("list_schematic_texts", schematic=str(sheet))
        assert codes(body) == ([UNSAVED_NOT_INCLUDED] if warns else [])
        if warns:
            assert "schematic editor has p.kicad_sch open" in body["warnings"][0]["message"]
    error = await tools.raw(
        "add_schematic_text", schematic=str(child.path), text="a", x=1.27, y=1.27
    )
    assert error[0] is warns
