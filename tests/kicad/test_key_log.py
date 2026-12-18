# SPDX-License-Identifier: Apache-2.0
"""Key-change logs live with their tree: no parsed board outlives the call that read it."""

from __future__ import annotations

import gc
import tracemalloc
from pathlib import Path

import open_kicad_mcp
from open_kicad_mcp.kicad.board.model import BoardDoc
from open_kicad_mcp.kicad.documents import blank_board
from open_kicad_mcp.kicad.formats import inspect
from open_kicad_mcp.kicad.sexpr import Atom, Node, build, key_changes, key_stamp
from tests.helpers import Tools
from tests.tools.routing.boards import f_r2


def trees() -> int:
    """Board trees alive in this process."""
    gc.collect()
    return sum(
        isinstance(o, Node) and o.parent is None and o.head == "kicad_pcb" for o in gc.get_objects()
    )


def board() -> BoardDoc:
    doc = blank_board(major=10)
    return BoardDoc(doc, inspect(doc), "")


def indexed_with_a_change() -> None:
    doc = board()
    for i in range(3):
        doc.add(build("segment", build("uuid", f"s{i}")))
    segment = doc.item("s2")
    assert segment is not None
    uuid = segment.find("uuid")
    assert uuid is not None
    uuid._children[1] = Atom('"moved"')  # pyright: ignore[reportPrivateUsage]
    assert doc.item("moved") is segment


def test_a_key_log_dies_with_its_tree() -> None:
    before = trees()
    for _ in range(20):
        indexed_with_a_change()
    assert trees() == before


def test_each_tree_has_its_own_log() -> None:
    a, b = board(), board()
    a.add(build("segment", build("uuid", "a")))
    b.add(build("segment", build("uuid", "b")))
    assert a.item("a") is not None
    assert b.item("b") is not None
    stamp = key_stamp(a.root)
    found = b.item("b")
    assert found is not None
    uuid = found.find("uuid")
    assert uuid is not None
    uuid._children[1] = Atom('"c"')  # pyright: ignore[reportPrivateUsage]
    assert key_changes(a.root, stamp) == []  # a change in b is not a's
    changes = key_changes(b.root, key_stamp(b.root))
    assert changes == []
    assert b.item("c") is found
    assert a.item("a") is not None


async def test_edits_do_not_keep_boards(tmp_path: Path) -> None:
    """Many board edits in one process keep no parsed board and no growing memory."""
    path = f_r2(10).write(tmp_path)
    tools = Tools(tmp_path)

    async def route(i: int) -> None:
        y = 2 + 0.6 * i
        await tools.ok(
            "route_trace",
            board=str(path),
            net="GND",
            layer="B.Cu",
            start={"x": 5, "y": y},
            end={"x": 8, "y": y},
            width=0.2,
        )

    await route(0)
    before = trees()
    # Only memory allocated by the server's own code counts: the test process also runs
    # threads and log capture left by other tests, whose allocations are not this edit's.
    ours = [tracemalloc.Filter(True, str(Path(open_kicad_mcp.__file__).parent / "*"))]
    tracemalloc.start()
    try:
        for i in range(1, 4):
            await route(i)
        gc.collect()
        warm = tracemalloc.take_snapshot().filter_traces(ours)
        for i in range(4, 24):
            await route(i)
        gc.collect()
        after = tracemalloc.take_snapshot().filter_traces(ours)
    finally:
        tracemalloc.stop()
    assert trees() == before
    grown = after.compare_to(warm, "lineno")
    # Each call parses the whole board; keeping them would add far more than this.
    assert sum(s.size_diff for s in grown) < 1_000_000, [str(s) for s in grown[:5]]
