# SPDX-License-Identifier: Apache-2.0
"""The editor toolset against a pretend KiCad. A real one is in test_editor_live.py.

The pretend KiCad also lists a schematic editor, which no KiCad up to 10.0.6 can do.
"""

from __future__ import annotations

import sys
from collections.abc import Iterator
from pathlib import Path
from typing import Any, cast

import pytest
from google.protobuf.empty_pb2 import Empty
from google.protobuf.message import Message
from kipy.proto.board import board_types_pb2 as board_types
from kipy.proto.common import ApiRequest, ApiStatusCode
from kipy.proto.common.commands import base_commands_pb2 as base
from kipy.proto.common.commands import editor_commands_pb2 as commands
from kipy.proto.common.types import DocumentType

from open_kicad_mcp.kicad.editor import read_saved
from open_kicad_mcp.kicad.sexpr import parse_file
from tests.helpers import Tools
from tests.kicad.test_ipc import FakeKiCad

from .demo import write_demo

pytestmark = [
    pytest.mark.usefixtures("guard_user_kicad"),
    pytest.mark.skipif(sys.platform == "win32", reason="uses Unix sockets"),
]

PROTO = {"footprint": board_types.FootprintInstance, "pad": board_types.Pad}
PROTO |= {"track": board_types.Track, "field": board_types.Field}


class Editors:
    """KiCad's editors, holding the demo project, with a selection of their own."""

    def __init__(self, folder: Path, socket: Path) -> None:
        self.fixture = write_demo(folder)
        self.board, self.schematic = self.fixture.board, self.fixture.schematic
        self.root = cast(str, parse_file(self.schematic).root.value_of("uuid"))
        self.kicad = FakeKiCad(socket, self.board)
        self.version: tuple[int, int, int] = (10, 0, 6)
        self.schematic_listed = True
        self.drop_add = False
        self.selected: list[str] = []
        saved = read_saved(self.board, "pcb", "demo", None)
        self.kinds = {k: o.kind for k, o in saved.objects.items()}
        self.refs = {o.reference: k for k, o in saved.objects.items() if o.kind == "footprint"}
        for name, handler in {
            "GetOpenDocuments": self.documents,
            "GetVersion": self.get_version,
            "GetSelection": self.selection,
            "AddToSelection": self.add,
            "RemoveFromSelection": self.remove,
            "ClearSelection": self.clear,
        }.items():
            self.kicad.handlers[name] = handler

    def unpack(self, request: Message, kind: type[Message]) -> Any:
        found = kind()
        cast(ApiRequest, request).message.Unpack(found)
        return found

    def documents(self, request: Message) -> Message | int:
        asked = self.unpack(request, commands.GetOpenDocuments)
        reply = commands.GetOpenDocumentsResponse()
        document = reply.documents.add()
        document.project.name = "demo"
        document.project.path = str(self.board.parent)
        if asked.type == DocumentType.DOCTYPE_SCHEMATIC:
            if not self.schematic_listed:
                return ApiStatusCode.AS_UNHANDLED
            document.type = DocumentType.DOCTYPE_SCHEMATIC
            document.sheet_path.path.add().value = self.root
        else:
            document.type = DocumentType.DOCTYPE_PCB
            document.board_filename = self.board.name
        return reply

    def get_version(self, _: Message) -> Message:
        reply = base.GetVersionResponse()
        major, minor, patch = self.version
        reply.version.major, reply.version.minor, reply.version.patch = major, minor, patch
        reply.version.full_version = f"{major}.{minor}.{patch}"
        return reply

    def selection(self, _: Message | None = None) -> Message:
        reply = commands.SelectionResponse()
        for kiid in self.selected:
            item = PROTO.get(self.kinds.get(kiid, ""), board_types.Track)()
            if isinstance(item, board_types.Field):
                item.id.id = 0  # a field is named by its number, not its KIID
            else:
                item.id.value = kiid
            reply.items.add().Pack(item)
        return reply

    def add(self, request: Message) -> Message:
        if not self.drop_add:
            for kiid in self.unpack(request, commands.AddToSelection).items:
                # KiCad ignores a KIID that it does not have.
                if kiid.value in self.kinds and kiid.value not in self.selected:
                    self.selected.append(kiid.value)
        return self.selection()

    def remove(self, request: Message) -> Message:
        gone = {k.value for k in self.unpack(request, commands.RemoveFromSelection).items}
        self.selected = [k for k in self.selected if k not in gone]
        return self.selection()

    def clear(self, _: Message) -> Message:
        self.selected = []
        return Empty()


@pytest.fixture
def editors(short_dir: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Editors]:
    found = Editors(short_dir / "demo", short_dir / "s")
    monkeypatch.setenv("OKM_SANDBOX_SOCKETS", str(found.kicad.path))
    monkeypatch.setenv("KICAD_API_SOCKET", f"ipc://{found.kicad.path}")
    yield found
    found.kicad.close()


@pytest.fixture
def tools(short_dir: Path) -> Tools:
    return Tools(short_dir)


def pcb(editors: Editors, **more: Any) -> dict[str, Any]:
    folder = str(editors.board.parent)
    return {"editor": "pcb", "project_name": "demo", "project_path": folder, **more}


def schematic(editors: Editors, **more: Any) -> dict[str, Any]:
    return {
        **pcb(editors, editor="schematic"),
        "sheet_instance_path": [editors.root],
        **more,
    }


async def test_scn_sc_prj_034_offline(tmp_path: Path) -> None:
    error = await Tools(tmp_path).fail("get_editor_state")
    assert error["kind"] == "kicad_unavailable"


async def test_scn_sc_prj_035_state(editors: Editors, tools: Tools) -> None:
    body = await tools.ok("get_editor_state")
    assert body["kicad_version"]["full"] == "10.0.6"
    board, sheet = body["editors"]
    assert (board["editor"], board["addressable"]) == ("pcb", True)
    assert board["documents"][0]["document_path"] == str(editors.board)
    assert sheet["documents"][0]["sheet_instances"] == [[editors.root]]
    assert all(body[k] is None for k in ("active_editor", "active_document"))
    assert body["active_sheet_instance"] is None
    assert body["active_context_note"]
    capabilities = body["capabilities"]
    assert capabilities["reveal_object"]["available"] is False
    assert capabilities["mutate_selection"]["available"] is True
    assert capabilities["cross_probe"]["available"] is True
    editors.schematic_listed = False
    body = await tools.ok("get_editor_state")
    assert body["editors"][1]["addressable"] is False
    assert body["capabilities"]["cross_probe"]["available"] is False


async def test_scn_sc_prj_036_identity_errors(editors: Editors, tools: Tools) -> None:
    board = str(editors.board)
    error = await tools.fail(
        "get_editor_selection", **pcb(editors, document_path=board, sheet_instance_path=["x"])
    )
    assert (error["kind"], error["reason"]) == ("invalid_argument", "identity")
    error = await tools.fail("get_editor_selection", **schematic(editors, sheet_instance_path=None))
    assert error["field"] == "sheet_instance_path"
    assert editors.kicad.log == []
    error = await tools.fail(
        "get_editor_selection", **pcb(editors, project_name="other", document_path=board)
    )
    assert (error["kind"], error["reason"]) == ("wrong_document", "project_not_open")
    assert error["open_projects"] == [{"name": "demo", "path": str(editors.board.parent)}]
    error = await tools.fail(
        "get_editor_selection", **pcb(editors, document_path=str(editors.schematic))
    )
    assert error["kind"] == "invalid_argument"
    body = await tools.ok("get_editor_selection", **pcb(editors, document_path=board))
    assert (body["items"], body["count"]) == ([], 0)
    assert body["freshness"]["consistent"]
    editors.selected = [editors.refs["R1"]]
    body = await tools.ok("get_editor_selection", **pcb(editors, document_path=board))
    item = {"kiid": editors.refs["R1"], "kind": "footprint", "reference": "R1"}
    assert body["items"] == [{**item, "sheet_instance_path": None}]
    body = await tools.ok("get_editor_selection", **schematic(editors))
    assert body["document"]["sheet_instances"] == [[editors.root]]


async def test_scn_sc_prj_037_mutate_and_verify(editors: Editors, tools: Tools) -> None:
    r1, r2 = editors.refs["R1"], editors.refs["R2"]
    args = pcb(editors, document_path=str(editors.board))
    steps = (("add", [r1], [r1]), ("replace", [r2], [r2]), ("add", [r1], [r2, r1]))
    steps += (("remove", [r2], [r1]), ("clear", [], []))
    for operation, kiids, after in steps:
        body = await tools.ok(
            "set_editor_selection", **args, operation=operation, object_kiids=kiids
        )
        assert body["mutation"]["verified"]
        assert body["mutation"]["after"] == after
        assert editors.selected == after
        read = await tools.ok("get_editor_selection", **args)
        assert [i["kiid"] for i in read["items"]] == after
        assert [t["kiid"] for t in body["resolved_targets"]] == kiids
    body = await tools.ok("set_editor_selection", **args, operation="clear", object_kiids=[])
    assert body["changed"] is False


async def test_scn_sc_prj_038_invalid_inputs(editors: Editors, tools: Tools) -> None:
    r1 = editors.refs["R1"]
    args = pcb(editors, document_path=str(editors.board))
    for operation, kiids in (("add", [r1, r1]), ("clear", [r1]), ("add", []), ("add", [" "])):
        error = await tools.fail(
            "set_editor_selection", **args, operation=operation, object_kiids=kiids
        )
        assert (error["kind"], error["reason"]) == ("invalid_argument", "object_kiids")
    assert editors.kicad.log == []
    error = await tools.fail(
        "set_editor_selection", **args, operation="add", object_kiids=["no-such-kiid"]
    )
    assert (error["kind"], error["reason"]) == ("stale_target", "not_in_saved_document")
    editors.drop_add = True
    error = await tools.fail("set_editor_selection", **args, operation="add", object_kiids=[r1])
    assert error["kind"] == "readback_mismatch"
    assert (error["requested_kiids"], error["after_kiids"]) == ([r1], [])


async def test_kicad_9_never_selects_what_leaves_it_busy(editors: Editors, tools: Tools) -> None:
    args = pcb(editors, document_path=str(editors.board))
    pad = next(k for k, kind in editors.kinds.items() if kind == "pad")
    field = next(k for k, kind in editors.kinds.items() if kind == "field")
    track = next(k for k, kind in editors.kinds.items() if kind == "track")
    editors.version = (9, 0, 6)
    error = await tools.fail("set_editor_selection", **args, operation="add", object_kiids=[pad])
    assert (error["kind"], error["capability"]) == ("unsupported_capability", "mutate_selection")
    assert (error["required_version"], error["kiids"]) == ("10", [pad])
    assert "AddToSelection" not in editors.kicad.log
    # A plain board shape too: KiCad 9.0.6 stayed busy for over a minute after one.
    saved = read_saved(editors.board, "pcb", "demo", None).objects
    line = next(
        k
        for k, o in saved.items()
        if o.kind == "shape" and o.node.parent is not None and o.node.parent.head == "kicad_pcb"
    )
    error = await tools.fail("set_editor_selection", **args, operation="add", object_kiids=[line])
    assert (error["kind"], error["kiids"]) == ("unsupported_capability", [line])
    assert "AddToSelection" not in editors.kicad.log
    await tools.ok("set_editor_selection", **args, operation="add", object_kiids=[track])
    # A field comes back without its KIID on any version, so the change cannot be checked.
    error = await tools.fail("set_editor_selection", **args, operation="add", object_kiids=[field])
    assert error["kind"] == "unsupported_capability"
    assert "required_version" not in error
    editors.selected.append(field)
    body = await tools.ok("get_editor_selection", **args)
    assert [i["kiid"] for i in body["items"]] == [track]
    assert "fields_not_reported" in {w["code"] for w in body["warnings"]}
    editors.version = (10, 0, 6)
    await tools.ok("set_editor_selection", **args, operation="replace", object_kiids=[pad])
    assert editors.selected == [pad]


async def test_undecodable_selection_reports_nothing(editors: Editors, tools: Tools) -> None:
    def odd(_: Message) -> Message:
        reply = commands.SelectionResponse()
        reply.items.add().Pack(board_types.Track())  # no KIID
        return reply

    editors.kicad.handlers["GetSelection"] = odd
    error = await tools.fail(
        "get_editor_selection", **pcb(editors, document_path=str(editors.board))
    )
    assert (error["kind"], error["capability"]) == ("unsupported_capability", "read_selection")


async def test_scn_sc_prj_039_resolve_by_reference(editors: Editors, tools: Tools) -> None:
    args = pcb(editors, document_path=str(editors.board))
    body = await tools.ok("resolve_navigation_target", **args, reference="R2")
    assert (body["target"]["kiid"], body["matched_by"]) == (editors.refs["R2"], "reference")
    assert body["saved_evidence"]["revision"]
    error = await tools.fail("resolve_navigation_target", **args, reference="R99")
    assert error["kind"] == "not_found"
    error = await tools.fail(
        "resolve_navigation_target", **args, reference="R2", object_kiid=editors.refs["R1"]
    )
    assert (error["kind"], error["reason"]) == ("stale_target", "kiid_reference_mismatch")
    body = await tools.ok("resolve_navigation_target", **args, object_kiid=editors.refs["J1"])
    assert (body["target"]["reference"], body["matched_by"]) == ("J1", "kiid")
    text = editors.board.read_text("utf-8").replace('"R2"', '"R1"')
    editors.board.write_text(text, "utf-8")
    error = await tools.fail("resolve_navigation_target", **args, reference="R1")
    assert (error["kind"], len(error["candidates"])) == ("ambiguous_target", 2)
    body = await tools.ok(
        "resolve_navigation_target",
        **schematic(editors, reference="J1"),
        document_path=str(editors.schematic),
    )
    assert body["target"]["kind"] == "symbol"


def probe(editors: Editors, source: str, kiid: str) -> dict[str, Any]:
    return {
        "source_editor": source,
        "project_name": "demo",
        "project_path": str(editors.board.parent),
        "schematic_document_path": str(editors.schematic),
        "pcb_document_path": str(editors.board),
        "schematic_sheet_instance_path": [editors.root],
        "source_object_kiid": kiid,
    }


async def test_scn_sc_prj_040_cross_probe(editors: Editors, tools: Tools) -> None:
    symbols = read_saved(editors.schematic, "schematic", "demo", f"/{editors.root}").objects
    r1 = next(o.kiid for o in symbols.values() if o.kind == "symbol" and o.reference == "R1")
    body = await tools.ok("resolve_cross_probe_target", **probe(editors, "schematic", r1))
    destination = body["resolution"]["destination"]
    assert destination == {"kiid": editors.refs["R1"], "kind": "footprint", "reference": "R1"}
    assert body["resolution"]["symbol_path"] == [editors.root, r1]
    assert body["destination_navigation"]["attempted"] is False
    body = await tools.ok("resolve_cross_probe_target", **probe(editors, "pcb", editors.refs["R2"]))
    assert body["resolution"]["destination"]["reference"] == "R2"
    assert body["live_context_evidence"]["destination_document"]["sheet_instances"]
    editors.schematic_listed = False
    error = await tools.fail("resolve_cross_probe_target", **probe(editors, "pcb", r1))
    assert (error["kind"], error["capability"]) == ("unsupported_capability", "cross_probe")
    assert error["required_version"] == "11"


async def test_scn_sc_prj_041_cross_probe_unresolved(editors: Editors, tools: Tools) -> None:
    symbols = read_saved(editors.schematic, "schematic", "demo", f"/{editors.root}").objects
    r1 = next(o.kiid for o in symbols.values() if o.kind == "symbol" and o.reference == "R1")
    text = editors.board.read_text("utf-8")
    editors.board.write_text(text.replace(f'(path "/{r1}")', ""), "utf-8")
    error = await tools.fail("resolve_cross_probe_target", **probe(editors, "schematic", r1))
    assert (error["kind"], error["reason"]) == ("not_found", "missing_link")
    error = await tools.fail(
        "resolve_cross_probe_target", **probe(editors, "pcb", editors.refs["R1"])
    )
    assert error["reason"] == "missing_link"
    editors.board.write_text(text.replace('"R2"', '"R7"'), "utf-8")
    error = await tools.fail(
        "resolve_cross_probe_target", **probe(editors, "pcb", editors.refs["R2"])
    )
    assert (error["reason"], error["references"]) == ("reference_mismatch", ["R7", "R2"])
    editors.board.write_text(text.replace(f'"/{r1}"', '"/x/{r1}"'.replace("{r1}", r1)), "utf-8")
    error = await tools.fail(
        "resolve_cross_probe_target", **probe(editors, "pcb", editors.refs["R1"])
    )
    assert error["reason"] == "instance_mismatch"
