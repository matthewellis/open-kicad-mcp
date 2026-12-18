# SPDX-License-Identifier: Apache-2.0
"""route_trace on a busy board: the same answers as before, without work for every board item."""

from __future__ import annotations

import statistics
import time
from pathlib import Path
from typing import Any

import pytest

from open_kicad_mcp.handles import file_revision
from open_kicad_mcp.kicad import sexpr
from open_kicad_mcp.kicad.board import BoardDoc, item_id
from open_kicad_mcp.kicad.board import access as access_module
from open_kicad_mcp.kicad.board.contact import CopperMap, contacts, copper_of, reach
from open_kicad_mcp.kicad.sexpr import build, read_bytes, sym
from tests.helpers import Tools

from .boards import f_r2, keepout

#: Rows of the busy board: each has 25 chips, 100 tracks and 25 vias.
ROWS = 40


def busy_board(folder: Path, rows: int = ROWS) -> Path:
    """About 5,000 items on four copper layers, nets N0 to N99."""
    made = f_r2(10, copper=4)
    for name in (f"N{n}" for n in range(100)):
        made.board.net_node(name)
    for row in range(rows):
        y = 45 + 5 * row
        for column in range(25):
            x = 5 + 10 * column
            one, two = f"N{(row + column) % 100}", f"N{(row + column + 1) % 100}"
            made.chip(f"B{row * 25 + column + 1}", x, y, one, two, turn=90 * (column % 2))
            made.track(one, (x - 0.775, y), (x - 0.775, y + 2))
            made.track(two, (x + 0.775, y), (x + 0.775, y + 2))
            made.track(one, (x - 3, y + 1), (x + 3, y + 1), layer="B.Cu")
            made.track(two, (x - 3, y + 2.5), (x + 3, y + 2.5), layer="In1.Cu")
            made.via(one, x - 0.775, y + 2, 0.5, 0.25)
    made.track("N1", (100, 30), (110, 30), mid=(105, 28))
    # Pads whose copper reaches past their size: skewed, chamfered, with an offset drill.
    trapezoid = made.pad("1", 0, 0, 1, 2, "N2", build("rect_delta", 0, 0.6), shape="trapezoid")
    chamfered = made.pad(
        "2",
        3,
        1,
        2,
        1,
        "N3",
        build("roundrect_rratio", 0.25),
        build("chamfer_ratio", 0.3),
        build("chamfer", sym("top_left")),
        shape="roundrect",
    )
    drilled = made.pad("3", -3, 2, 2.5, 1.5, "N4", shape="oval", kind="thru_hole")
    hole = drilled.find("drill")
    assert hole is not None
    hole.append(build("offset", 0.5, 0.2))
    made.footprint("X1", 120, 30, [trapezoid, chamfered, drilled], turn=30)
    made.board.add(keepout((60, 5), (70, 5), (70, 15), (60, 15), tracks=True))
    return made.write(folder)


@pytest.fixture(scope="module")
def _busy_text(tmp_path_factory: pytest.TempPathFactory) -> tuple[bytes, bytes]:
    path = busy_board(tmp_path_factory.mktemp("busy"))
    return path.read_bytes(), path.with_suffix(".kicad_pro").read_bytes()


@pytest.fixture
def busy(tmp_path: Path, _busy_text: tuple[bytes, bytes]) -> Path:
    path = tmp_path / "busy" / "board.kicad_pcb"
    path.parent.mkdir()
    path.write_bytes(_busy_text[0])
    path.with_suffix(".kicad_pro").write_bytes(_busy_text[1])
    return path


@pytest.fixture
def tools(tmp_path: Path) -> Tools:
    return Tools(tmp_path)


def parse(path: Path) -> BoardDoc:
    return BoardDoc.parse(read_bytes(path), file_revision)


async def route(tools: Tools, board: Path, net: str, start: Any, end: Any, **more: Any) -> Any:
    return await tools.raw(
        "route_trace",
        board=str(board),
        net=net,
        layer=more.pop("layer", "F.Cu"),
        start={"x": start[0], "y": start[1]},
        end={"x": end[0], "y": end[1]},
        width=0.2,
        **more,
    )


# The contact check looks only near the new copper ------------------------------------------------


def test_reach_holds_all_copper_of_an_item(busy: Path) -> None:
    board = parse(busy)
    copper = board.layers.copper
    measured = 0
    for node in board.items():
        box = reach(node)
        if box is None:
            continue
        for item in copper_of(board, node, copper):
            measured += 1
            assert box.x_min <= item.box.x_min, item_id(node)
            assert box.y_min <= item.box.y_min, item_id(node)
            assert box.x_max >= item.box.x_max, item_id(node)
            assert box.y_max >= item.box.y_max, item_id(node)
    assert measured > 5000


def test_a_local_map_finds_what_the_whole_map_finds(busy: Path) -> None:
    board = parse(busy)
    whole = CopperMap(board)
    for item in whole.items[::97]:
        local = CopperMap(board, [item.box.grown(1e-6)])
        assert len(local.items) < len(whole.items) / 50
        found = [(id(o.node), layer) for o, layer in local.touching(item)]
        assert found == [(id(o.node), layer) for o, layer in whole.touching(item)]


def test_contacts_on_the_busy_board(busy: Path) -> None:
    board = parse(busy)
    # A track of N50 across both pads of B1, which are N0 and N1, but clear of their tracks.
    track = build(
        "segment",
        build("start", 2, 44.6),
        build("end", 8, 44.6),
        build("width", 0.2),
        build("layer", "F.Cu"),
        board.net_node("N50"),
        build("uuid", "00000000-0000-4000-8000-000000000001"),
    )
    board.add(track)
    found = contacts(board, [track])
    assert {(r["kind"], r["net"], r["pad"]) for r in found} == {
        ("pad", "N0", "1"),
        ("pad", "N1", "2"),
    }
    assert all(r["reference"] == "B1" for r in found)


async def test_route_trace_refuses_a_short_on_the_busy_board(tools: Tools, busy: Path) -> None:
    before = busy.read_bytes()
    failed, body = await route(tools, busy, "N50", (2, 44.6), (8, 44.6))
    assert failed
    error = body["error"]
    assert (error["kind"], error["reason"]) == ("plan_blocked", "other_net_contact")
    assert {(r["net"], r["pad"]) for r in error["reasons"]} == {("N0", "1"), ("N1", "2")}
    assert busy.read_bytes() == before


# One parse per call, and the same revision and read-back as before -------------------------------


async def test_the_revision_is_the_written_file(tools: Tools, busy: Path) -> None:
    failed, body = await route(tools, busy, "N0", (4.225, 45), (4.225, 41))
    assert not failed, body
    assert body["revision"] == file_revision(busy.read_bytes())
    assert body["changed"] is True
    track = body["track"]
    assert (track["net"], track["width"], track["layer"]) == ("N0", 0.2, "F.Cu")
    assert parse(busy).item(track["uuid"]) is not None
    stale = {"expected_revision": "r1:" + "0" * 32}
    failed, body = await route(tools, busy, "N0", (4.225, 41), (3, 41), **stale)
    assert failed
    assert body["error"]["reason"] == "revision_mismatch"
    current = {"expected_revision": file_revision(busy.read_bytes())}
    failed, body = await route(tools, busy, "N0", (4.225, 41), (3, 41), **current)
    assert not failed, body


async def test_the_written_text_is_still_read_back(
    tools: Tools, busy: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A writer that got a new track wrong is caught before the file changes."""
    layout = sexpr._layout  # pyright: ignore[reportPrivateUsage]

    def wrong(node: sexpr.Node, *args: Any) -> list[Any]:
        parts = layout(node, *args)
        return ["(width 9)"] if node.head == "width" and node.changed else parts

    monkeypatch.setattr(sexpr, "_layout", wrong)
    before = busy.read_bytes()
    failed, body = await route(tools, busy, "N0", (4.225, 45), (4.225, 41))
    assert failed
    assert body["error"]["kind"] == "readback_mismatch"
    assert "width" in body["error"]["message"]
    assert busy.read_bytes() == before


def test_the_read_back_parses_only_what_changed(
    busy: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sizes: list[int] = []
    parse_board = BoardDoc.parse.__func__  # pyright: ignore[reportFunctionMemberAccess]

    def counted(cls: type[BoardDoc], data: bytes, *args: Any, **kwargs: Any) -> BoardDoc:
        sizes.append(len(data))
        return parse_board(cls, data, *args, **kwargs)

    monkeypatch.setattr(access_module.BoardDoc, "parse", classmethod(counted))
    board = parse(busy)
    edit = access_module.BoardEdit(board, live=False)
    node = build("segment", build("start", 1, 1), build("end", 2, 2), build("width", 0.2))
    node.append(build("layer", "F.Cu"))
    node.append(build("uuid", "00000000-0000-4000-8000-000000000002"))
    edit.add(node)
    data = board.document.to_bytes()
    written = access_module._written(edit, data, busy)  # pyright: ignore[reportPrivateUsage]
    assert written.revision == file_revision(data)
    assert sizes[-1] < len(data) / 20
    assert written.item(item_id(node) or "") is not None


# A benchmark, reported rather than asserted -----------------------------------------------------


async def test_route_trace_speed_on_a_busy_board(
    tools: Tools, busy: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    items = sum(1 for _ in parse(busy).items())
    assert items > 5000
    seconds: list[float] = []
    for n in range(6):
        y = 41 - 0.5 * n
        started = time.process_time()
        failed, body = await route(tools, busy, "N0", (2, y), (8, y))
        seconds.append(time.process_time() - started)
        assert not failed, body
    median, best = statistics.median(seconds), min(seconds)
    with capsys.disabled():  # the benchmark's report, shown even when output is captured
        print(f"\nroute_trace, {items} items, CPU s: median {median:.3f}, best {best:.3f}")  # noqa: T201
    assert statistics.median(seconds) < 10  # only a gross regression fails
