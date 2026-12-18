# SPDX-License-Identifier: Apache-2.0
from __future__ import annotations

import re
import sys
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from kipy.proto.common import ApiStatusCode
from kipy.proto.common.commands import editor_commands_pb2 as commands
from kipy.proto.common.types import DocumentType

from open_kicad_mcp.errors import ErrorKind, OkmError
from open_kicad_mcp.kicad import ipc
from open_kicad_mcp.kicad.board import (
    BoardDoc,
    BoardEdit,
    access,
    edit_board,
    facts_of,
    item_box,
    items,
    read_board,
)
from open_kicad_mcp.kicad.board.items import new_item
from open_kicad_mcp.kicad.board.outline import circle, classify_outline, polygon, rectangle
from open_kicad_mcp.kicad.sexpr import Node, build
from tests.fixtures.generator import write_divider_project
from tests.helpers import Tools
from tests.kicad.board_fakes import context, live_board, serve_board
from tests.kicad.test_ipc import LOST, FakeKiCad, fake

__all__ = ["fake", "live_board"]
unix = pytest.mark.skipif(sys.platform == "win32", reason="uses Unix sockets")
LINE: dict[str, Any] = {"start": (1.0, 2.0), "end": (3.5, 2.0), "width": 0.12, "layer": "F.SilkS"}


@pytest.fixture(autouse=True)
def _fresh_latch(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(access, "SEEN_LIVE", ipc.SeenLiveLatch())


@pytest.fixture(params=[9, 10])
def board(request: pytest.FixtureRequest, tmp_path: Path) -> Path:
    return write_divider_project(tmp_path, major=request.param).board


def add_line(edit: BoardEdit) -> Node:
    return edit.create("line", LINE)


async def refused(path: Path, plan: Any = add_line, **options: Any) -> OkmError:
    before = path.read_bytes()
    with pytest.raises(OkmError) as caught:
        await edit_board(context(path.parent), str(path), plan, operation="add_line", **options)
    assert path.read_bytes() == before
    return caught.value


# --- File edits ---------------------------------------------------------------------------------


async def test_file_edit_leaves_every_other_byte_alone(board: Path) -> None:
    before = board.read_text()
    ctx = context(board.parent)
    result = await edit_board(ctx, str(board), add_line, operation="add_line")
    after = board.read_text()
    added = result.item(result.value)
    # Taking the one new item out again gives the old file back.
    end = after.index(added.value_of("uuid") or "?")
    start = after.rindex("(gr_line", 0, end)
    tail = re.compile(r"[^()]*\)\s*\)").match(after, end)
    assert tail
    lead = len(after[:start].rstrip())
    assert after[:lead] + after[tail.end() :] == before
    facts = facts_of(added)
    assert {k: facts[k] for k in LINE} == LINE
    fields = result.fields()
    assert fields["source"] == "file"
    assert fields["fallback_reason"]["kind"] == "transport_unreachable"
    assert fields["revision"].startswith("r1:")
    assert ctx.warnings == ["file_edit_not_in_editor"]


async def test_file_update_and_delete_touch_only_their_item(board: Path) -> None:
    ctx = context(board.parent)
    original = board.read_text()
    first = await edit_board(ctx, str(board), add_line, operation="add_line")
    uuid = first.value.value_of("uuid") or ""
    before = board.read_text()

    def move(edit: BoardEdit) -> None:
        node = edit.board.item(uuid)
        assert node is not None
        edit.update(node, {"end": (9.0, 9.0)})

    await edit_board(ctx, str(board), move, operation="move")
    assert board.read_text() == before.replace("(end 3.5 2)", "(end 9 9)")

    def delete(edit: BoardEdit) -> None:
        edit.delete([n for n in edit.board.items() if n.value_of("uuid") == uuid])

    await edit_board(ctx, str(board), delete, operation="delete")
    assert board.read_text() == original


async def test_file_edit_that_changes_nothing_writes_nothing(board: Path) -> None:
    stamp = board.stat().st_mtime_ns
    ctx = context(board.parent)
    result = await edit_board(ctx, str(board), lambda _: None, operation="nothing")
    assert (result.changed, board.stat().st_mtime_ns, ctx.warnings) == (False, stamp, [])


async def test_revision_conflict_keeps_the_other_edit(board: Path) -> None:
    read = await read_board(context(board.parent), str(board))
    board.write_bytes(board.read_bytes() + b"\n")
    error = await refused(board, expected_revision=read.board.revision)
    assert (error.kind, error.reason) == (ErrorKind.CONFLICT, "revision_mismatch")


async def test_unrecorded_change_is_a_bug(board: Path) -> None:
    before = board.read_bytes()

    def plan(edit: BoardEdit) -> None:
        edit.board.footprints()[0].set_child("locked", True)

    with pytest.raises(AssertionError):
        await edit_board(context(board.parent), str(board), plan, operation="x")
    assert board.read_bytes() == before


async def test_a_new_item_is_filled_on_the_board(
    board: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Copper kinds look up the net table through ``node.parent``."""
    line = items.KINDS["gr_line"]
    parents: list[str] = []

    def write(node: Node, facts: dict[str, Any]) -> None:
        parents.append(node.parent.head if node.parent else "none")
        line.write(node, facts)
        if facts["width"] == 1:
            raise OkmError(ErrorKind.INVALID_ARGUMENT, "no")

    monkeypatch.setitem(items.KINDS, "gr_line", replace(line, write=write))

    def failing(edit: BoardEdit) -> None:
        edit.create("line", {**LINE, "width": 1})

    await refused(board, failing)

    def caught(edit: BoardEdit) -> None:
        before = edit.board.document.to_bytes()
        with pytest.raises(OkmError):
            failing(edit)
        assert edit.board.document.to_bytes() == before
        add_line(edit)

    assert (await edit_board(context(board.parent), str(board), caught, operation="x")).changed
    assert parents == ["kicad_pcb"] * 3


@unix
async def test_what_the_api_drops_is_refused(
    held: FakeKiCad, monkeypatch: pytest.MonkeyPatch
) -> None:
    def loss(node: Node, _: object) -> str | None:
        return "its wide stroke" if facts_of(node)["width"] > 1 else None

    for head in ("gr_line", "gr_rect"):
        kind = replace(items.KINDS[head], lost_by_api=loss)
        monkeypatch.setitem(items.KINDS, head, kind)

    def create(edit: BoardEdit) -> None:
        edit.create("line", {**LINE, "width": 2.0})

    def update(edit: BoardEdit) -> None:
        edit.update(edit.board.graphics()[0], {"width": 2.0})

    for plan in (create, update):
        error = await refused(held.board, plan)
        assert (error.kind, error.reason) == (ErrorKind.PLAN_BLOCKED, "api_unrepresentable_item")
    assert "BeginCommit" not in held.log


async def test_locked_items_refuse(board: Path) -> None:
    ctx = context(board.parent)

    def locked(edit: BoardEdit) -> Node:
        return edit.create("line", {**LINE, "locked": True})

    made = await edit_board(ctx, str(board), locked, operation="add")
    uuid = made.value.value_of("uuid") or ""

    def item(edit: BoardEdit) -> Node:
        node = edit.board.item(uuid)
        assert node is not None
        return node

    def move(edit: BoardEdit) -> None:
        edit.update(item(edit), {"end": (0.0, 0.0)})

    def delete(edit: BoardEdit) -> None:
        edit.delete([item(edit)])

    for plan in (move, delete):
        error = await refused(board, plan)
        assert (error.kind, error.reason) == (ErrorKind.PLAN_BLOCKED, "locked_item")
        assert error.fields["reasons"][0]["uuid"] == uuid

    def widen(edit: BoardEdit) -> None:  # a lock protects the shape only
        edit.update(item(edit), {"width": 0.3})

    assert (await edit_board(ctx, str(board), widen, operation="widen")).changed


# --- The gate -----------------------------------------------------------------------------------


async def test_scn_pcb_002_lock_file_refuses(board: Path) -> None:
    board.with_name(f"~{board.name}.lck").write_text("{}")
    error = await refused(board)
    assert (error.kind, error.reason) == (ErrorKind.NOT_PERMITTED, "file_open_in_kicad")


async def test_scn_pcb_003_lost_board_is_never_edited(board: Path) -> None:
    access.SEEN_LIVE.observe(board)
    error = await refused(board)
    assert (error.kind, error.reason) == (
        ErrorKind.UNSAFE_FILE_FALLBACK,
        "board_previously_observed_live",
    )
    ctx = context(board.parent)
    with pytest.raises(OkmError) as caught:
        await read_board(ctx, str(board))
    assert caught.value.reason == "board_previously_observed_live"
    saved = await read_board(ctx, str(board), "saved")
    evidence = saved.fields()["source_evidence"]
    assert evidence["reason"] == "explicitly_requested_after_live_observation"
    assert evidence["excludes_unsaved_editor_state"] is True


@pytest.fixture
def held(fake: FakeKiCad, monkeypatch: pytest.MonkeyPatch) -> FakeKiCad:
    """A pretend KiCad with the divider board open."""
    text = write_divider_project(fake.board.parent, major=10, name="B").board.read_text()
    serve_board(fake, monkeypatch, text)
    return fake


@unix
async def test_scn_pcb_004_other_board_open_edits_the_file(held: FakeKiCad) -> None:
    other = write_divider_project(held.board.parent / "other", major=10).board
    result = await edit_board(
        context(held.board.parent), str(other), add_line, operation="add_line"
    )
    fallback = result.fields()["fallback_reason"]
    assert fallback["kind"] == "board_not_open"
    assert held.board.name in fallback["message"]
    assert set(held.log) == {"GetOpenDocuments"}


@unix
@pytest.mark.parametrize("command", ["CreateItems", "BeginCommit", "SaveDocumentToString"])
async def test_scn_pcb_005_kicad_rejects(held: FakeKiCad, command: str) -> None:
    held.handlers[command] = lambda _: ApiStatusCode.AS_BAD_REQUEST
    error = await refused(held.board)
    assert "The board file was not changed." in error.message
    assert "Commit" not in held.log


@unix
async def test_a_refused_item_drops_the_whole_change(
    held: FakeKiCad, monkeypatch: pytest.MonkeyPatch
) -> None:
    code = commands.ItemStatusCode.ISC_INVALID_DATA
    serve_board(held, monkeypatch, held.board.read_text(), code)

    def two(edit: BoardEdit) -> None:
        add_line(edit)
        add_line(edit)

    error = await refused(held.board, two)
    assert (error.kind, error.reason) == (ErrorKind.PLAN_BLOCKED, "kicad_refused_item")
    assert [r["status"] for r in error.fields["reasons"]] == ["ISC_INVALID_DATA"]
    assert "no overlap" in error.message
    assert "Drop" in held.log
    assert "Commit" not in held.log


@unix
async def test_a_change_that_does_not_appear_is_reported(
    held: FakeKiCad, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(access, "SETTLE_S", 0.2)
    error = await refused(held.board)  # the pretend KiCad says OK and changes nothing
    assert error.kind is ErrorKind.READBACK_MISMATCH
    assert "Commit" in held.log


@unix
async def test_a_lost_reply_is_uncertain(held: FakeKiCad) -> None:
    held.handlers["CreateItems"] = lambda _: LOST
    error = await refused(held.board)
    assert error.kind is ErrorKind.OUTCOME_UNCERTAIN
    assert error.fields["retry_safe"] is False


@unix
async def test_file_only_change_is_refused_while_open(held: FakeKiCad) -> None:
    error = await refused(held.board, file_only=True)
    assert (error.kind, error.reason) == (ErrorKind.NOT_PERMITTED, "file_open_in_kicad")


@unix
async def test_a_rejected_probe_never_falls_back(held: FakeKiCad) -> None:
    held.handlers["GetOpenDocuments"] = lambda _: ApiStatusCode.AS_BAD_REQUEST
    error = await refused(held.board)
    assert "The board file was not changed." in error.message
    with pytest.raises(OkmError) as caught:
        await read_board(context(held.board.parent), str(held.board))
    assert "The saved file was not used instead." in caught.value.message


@unix
async def test_an_ambiguous_list_never_falls_back(held: FakeKiCad) -> None:
    reply = commands.GetOpenDocumentsResponse()
    for _ in range(2):
        document = reply.documents.add()
        document.type = DocumentType.DOCTYPE_PCB
        document.board_filename = held.board.name
        document.project.path = str(held.board.parent)
    held.handlers["GetOpenDocuments"] = lambda _: reply
    error = await refused(held.board)
    assert (error.kind, error.reason) == (
        ErrorKind.UNSAFE_FILE_FALLBACK,
        "open_documents_ambiguous",
    )


@unix
async def test_scn_pcb_007_saved_never_contacts_kicad(held: FakeKiCad) -> None:
    read = await read_board(context(held.board.parent), str(held.board), "saved")
    assert held.log == []
    assert read.fields()["source_evidence"]["reason"] == "explicitly_requested"


@unix
async def test_a_failed_live_read_is_not_answered_from_the_file(held: FakeKiCad) -> None:
    held.handlers["SaveDocumentToString"] = lambda _: ApiStatusCode.AS_BAD_REQUEST
    with pytest.raises(OkmError):
        await read_board(context(held.board.parent), str(held.board))


@unix
async def test_scn_pcb_022_kicad_without_an_active_layer(held: FakeKiCad) -> None:
    held.handlers["GetActiveLayer"] = lambda _: ApiStatusCode.AS_UNHANDLED
    before = held.board.read_bytes()
    error = await Tools(held.board.parent).fail(
        "set_active_layer", board=str(held.board), layer="B.Cu"
    )
    assert error["kind"] == "unsupported_capability"
    assert held.board.read_bytes() == before


@unix
async def test_scn_pcb_006_only_the_project_manager_is_open(held: FakeKiCad) -> None:
    held.handlers["GetOpenDocuments"] = lambda _: commands.GetOpenDocumentsResponse()
    tools = Tools(held.board.parent)
    for name, arguments in (
        ("get_layer_list", {"board_source": "live"}),
        ("set_active_layer", {"layer": "B.Cu"}),
    ):
        error = await tools.fail(name, board=str(held.board), **arguments)
        assert (error["kind"], error["reason"]) == ("kicad_unavailable", "no_pcb_editor")


# --- Content ------------------------------------------------------------------------------------


@pytest.mark.parametrize("major", [9, 10])
def test_nets_follow_the_file_format(tmp_path: Path, major: int) -> None:
    path = write_divider_project(tmp_path, major=major).board
    doc = BoardDoc.parse(path.read_bytes(), lambda _: "r")
    known = doc.net_names()
    assert known == {"/VIN", "/OUT", "/GND"}
    node, pad = doc.net_node("NEW"), doc.net_node("NEW", pad=True)
    if major == 9:
        assert (node.get(0), pad.get(0), pad.get(1)) == ("4", "4", "NEW")
        assert doc.net_names() == known | {"NEW"}
    else:
        assert (node.get(0), pad.get(0), pad.get(1)) == ("NEW", "NEW", None)


def test_outline_shapes() -> None:
    assert [s["type"] for s in rectangle(0, 0, 10, 5)] == ["line"] * 4
    rounded = rectangle(0, 0, 30, 20, 3)
    assert [s["type"] for s in rounded].count("arc") == 4
    for a, b in zip(rounded, [*rounded[1:], rounded[0]], strict=True):
        assert a["end"] == b["start"]
    assert len(rectangle(0, 0, 10, 10, 5)) == 4  # only arcs are left
    for bad in (
        lambda: rectangle(0, 0, 30, 20, 11),
        lambda: rectangle(0, 0, 1e-8, 20),
        lambda: circle(0, 0, 0),
        lambda: polygon([(0, 0), (1, 1)]),
        lambda: polygon([(0, 0), (1, 1), (1, 0), (0, 1)]),
        lambda: polygon([(0, 0), (1, 1), (2, 2)]),
        lambda: polygon([(0, 0), (1, 0), (1, 1), (0, 0)]),
    ):
        with pytest.raises(OkmError):
            bad()


def graphics(facts: list[dict[str, Any]]) -> list[Node]:
    edge = {"width": 0.05, "layer": "Edge.Cuts"}
    return [new_item(f["type"], {**edge, **f}) for f in facts]


def test_outline_classification() -> None:
    frame = graphics(rectangle(0, 0, 10, 5))
    assert classify_outline(frame).shape == "rectangular"
    assert classify_outline([]).shape == "missing"
    rounded = classify_outline(graphics(rectangle(0, 0, 10, 5, 1)))
    assert (rounded.single, rounded.shape) == (True, "unproven")
    cut = classify_outline(frame + graphics(rectangle(2, 2, 1, 1)))
    assert (len(cut.loops), cut.single) == (2, False)
    gap = classify_outline(frame[:3])
    assert (len(gap.open_pieces), gap.shape) == (3, "unproven")
    corners = ((0, 0), (10, 5), (10, 0), (0, 5))
    bow_tie = build("gr_poly", build("pts", *(build("xy", *p) for p in corners)))
    assert classify_outline([bow_tie]).shape == "unproven"


def test_true_extents_of_curves() -> None:
    arc, ring = graphics(
        [
            {"type": "arc", "start": (0.0, 5.0), "mid": (5.0, 0.0), "end": (10.0, 5.0)},
            {"type": "circle", "center": (0.0, 0.0), "radius": 5.0, "fill": False},
        ]
    )
    box = item_box(arc)
    assert box is not None
    assert (box.x_min, box.y_min, box.x_max, box.y_max) == pytest.approx((0, 0, 10, 5))
    box = item_box(ring)
    assert box is not None
    assert (box.x_min, box.y_max) == pytest.approx((-5, 5))


# --- Both KiCad versions ------------------------------------------------------------------------

_CURVE = [(0.0, 0.0), (1.0, 3.0), (2.0, 3.0), (3.0, 0.0)]
ITEMS: dict[str, dict[str, Any]] = {
    "line": {**LINE, "layer": "F.Cu"},
    "rect": {"start": (1.0, 2.0), "end": (4.0, 5.0), "fill": True, "width": 0.1, "layer": "B.Cu"},
    "arc": {
        "start": (0.0, 5.0),
        "mid": (5.0, 0.0),
        "end": (10.0, 5.0),
        "width": 0.1,
        "layer": "F.Cu",
    },
    "circle": {
        "center": (3.0, 3.0),
        "radius": 1.5,
        "fill": False,
        "width": 0.1,
        "layer": "Edge.Cuts",
    },
    "poly": {"points": _CURVE, "fill": True, "width": 0.0, "layer": "F.Cu"},
    "curve": {"points": _CURVE, "width": 0.1, "layer": "B.Cu"},
    "text": {
        "text": 'Say "hi"\nµ',
        "position": (5.0, 5.0),
        "rotation": 90.0,
        "layer": "B.Cu",
        "size": 1.5,
        "width": 0.2,
        "bold": True,
        "italic": False,
        "mirrored": True,
        "justify": "left",
        "knockout": True,
    },
}


@pytest.mark.kicad
async def test_live_items_round_trip(live_board: Path) -> None:
    path, saved = live_board, live_board.read_bytes()
    ctx = context(path.parent)

    def create(edit: BoardEdit) -> list[Node]:
        return [edit.create(kind, facts) for kind, facts in ITEMS.items()]

    made = await edit_board(ctx, str(path), create, operation="create_items")
    try:
        assert (made.fields()["source"], made.fields()["undo"]) == ("live", {"steps": 1})
        ids = [n.value_of("uuid") or "" for n in made.value]

        def change(edit: BoardEdit) -> None:
            for uuid in ids:
                node = edit.board.item(uuid)
                assert node is not None
                has = facts_of(node)
                new: dict[str, Any] = {"width": 0.25}
                if "end" in has:
                    new["end"] = (12.0, 7.0)
                if "radius" in has:
                    new["radius"] = 2.25
                if "text" in has:
                    new |= {"text": "B", "position": (1.0, 1.0)}
                edit.update(node, new)

        changed = await edit_board(ctx, str(path), change, operation="change_items")
        assert changed.board.revision != made.board.revision
        now = facts_of(changed.item(made.value[3]))
        assert (now["center"], now["radius"], now["width"]) == ((3.0, 3.0), 2.25, 0.25)
    finally:

        def delete(edit: BoardEdit) -> None:
            edit.delete(edit.board.graphics())

        cleared = await edit_board(ctx, str(path), delete, operation="delete_items")
    assert cleared.board.graphics() == []
    assert path.read_bytes() == saved  # the file is KiCad's while the board is open


@pytest.mark.kicad
async def test_live_refusals_come_from_kicad(live_board: Path) -> None:
    """A layer the board lacks, sent past our own check, is refused and leaves nothing."""
    path = live_board

    def plan(edit: BoardEdit) -> None:
        edit.create("line", {**LINE, "layer": "F.Cu"})
        edit.create("line", {**LINE, "layer": "In5.Cu"})

    error = await refused(path, plan)
    assert (error.kind, error.reason) == (ErrorKind.PLAN_BLOCKED, "kicad_refused_item")
    assert (await read_board(context(path.parent), str(path))).board.graphics() == []
