# SPDX-License-Identifier: Apache-2.0
"""BoardDoc.add and BoardDoc.item keep indexes, and must answer as a plain search would."""

from __future__ import annotations

import random
from collections.abc import Callable
from typing import Any

from open_kicad_mcp.kicad.board.items import item_id
from open_kicad_mcp.kicad.board.model import _RANK, BoardDoc  # pyright: ignore[reportPrivateUsage]
from open_kicad_mcp.kicad.documents import blank_board
from open_kicad_mcp.kicad.formats import inspect
from open_kicad_mcp.kicad.sexpr import Atom, Node, build

HEADS = ["footprint", "gr_line", "segment", "via", "zone", "group", "embedded_fonts", "unknown"]


def plain_add(root: Node, node: Node) -> None:
    """The search that BoardDoc.add replaces."""
    rank = _RANK.get(node.head, 2)
    before = next((n for n in root.nodes() if _RANK.get(n.head, 0) > rank), None)
    if before is None:
        root.append(node)
    else:
        root.insert_before(before, node)


def plain_item(root: Node, uuid: str) -> Node | None:
    return next((n for n in root.nodes() if item_id(n) == uuid), None)


def board() -> BoardDoc:
    doc = blank_board(major=10)
    return BoardDoc(doc, inspect(doc), "")


def test_same_as_a_search() -> None:
    chance = random.Random(7)
    fast, slow = board(), board()
    for step in range(600):
        head = chance.choice(HEADS)
        uuid = f"u{chance.randrange(400)}"
        fast.add(build(head, build("uuid", uuid)))
        plain_add(slow.root, build(head, build("uuid", uuid)))
        if step % 7 == 0:  # an edit behind the index's back
            for doc in (fast, slow):
                victim = [n for n in doc.root.nodes() if n.head in HEADS][step % 5]
                doc.root.remove(victim)
                doc.root.insert(3, victim)
        if step % 11 == 0:  # a UUID changed in place
            for doc in (fast, slow):
                node = [n for n in doc.root.nodes() if n.head in HEADS][step % 3]
                node.set_child("uuid", f"u{step}")
        for probe in (uuid, f"u{chance.randrange(700)}"):
            found, wanted = fast.item(probe), plain_item(slow.root, probe)
            assert (found is None) == (wanted is None)
            if found is not None and wanted is not None:
                assert fast.root.children.index(found) == slow.root.children.index(wanted)
    assert fast.document.to_bytes() == slow.document.to_bytes()


def test_direct_changes_of_the_children_list() -> None:
    """Changes that go around Node.insert and Node.remove still make the indexes old."""

    def changes(children: list[Any], fresh: Node) -> list[Callable[[], object]]:
        return [
            lambda: children.append(fresh),
            lambda: children.insert(2, fresh),
            lambda: children.__setitem__(-1, fresh),
            lambda: children.__setitem__(slice(-1, None), [fresh]),
            lambda: children.__delitem__(-1),
            children.pop,
            lambda: children.remove(children[-1]),
            lambda: children.extend([fresh]),
            children.reverse,
            lambda: children.__iadd__([fresh]),
        ]

    for number in range(len(changes([], build("x")))):
        doc = board()
        for i in range(5):
            doc.add(build("segment", build("uuid", f"s{i}")))
        assert doc.item("s4") is not None
        fresh = build("via", build("uuid", "new"))
        children: list[Any] = doc.root._children  # pyright: ignore[reportPrivateUsage]
        changes(children, fresh)[number]()
        for uuid in ("s4", "new", "s0"):
            assert doc.item(uuid) is plain_item(doc.root, uuid), (number, uuid)
        doc.add(build("zone", build("uuid", "z")))
        nodes = list(doc.root.nodes())
        assert doc.item("z") is plain_item(doc.root, "z")
        zone = doc.item("z")
        assert zone is not None
        # the zone went where the plain search puts it in the list as it was then
        rest = [n for n in nodes if n is not zone]
        before = next((n for n in rest if _RANK.get(n.head, 0) > _RANK["zone"]), None)
        assert nodes.index(zone) == (nodes.index(before) - 1 if before else len(nodes) - 1)


def test_a_new_children_list() -> None:
    doc = board()
    segment = doc.add(build("segment", build("uuid", "a")))
    assert doc.item("a") is segment
    doc.root._children = list(doc.root._children)  # pyright: ignore[reportPrivateUsage]
    doc.root._children.remove(segment)  # pyright: ignore[reportPrivateUsage]
    assert doc.item("a") is None


def test_nested_changes_in_place() -> None:
    """A UUID or a head changed deep inside an item, without touching the board's own list."""

    def uuid_list(node: Node) -> list[Any]:
        found = node.find("uuid")
        assert found is not None
        return found._children  # pyright: ignore[reportPrivateUsage]

    def items(node: Node) -> list[Any]:
        return node._children  # pyright: ignore[reportPrivateUsage]

    def rename(node: Node) -> None:
        items(node)[0] = Atom("uuid")

    def changes(first: Node, last: Node) -> list[Callable[[], object]]:
        return [
            # the atom inside (uuid ...) replaced
            lambda: uuid_list(last).__setitem__(1, Atom('"moved"')),
            # a UUID made the same as an earlier item's: the first one in the file wins
            lambda: uuid_list(last).__setitem__(1, Atom('"s0"')),
            lambda: uuid_list(first).__setitem__(1, Atom('"s4"')),
            # the whole (uuid ...) swapped, dropped or added
            lambda: items(last).__setitem__(1, build("uuid", "moved")),
            lambda: items(last).remove(last.find("uuid")),
            lambda: items(first).insert(1, build("tstamp", "moved")),
            lambda: uuid_list(last).__setitem__(0, Atom("tstamp")),
            lambda: uuid_list(last).__setitem__(0, Atom("name")),
            # a new child put in, and only then made a key
            lambda: (items(first).insert(1, loose := build("name", "moved")), rename(loose)),
            lambda: (
                items(last).remove(last.find("uuid")),
                items(last).append(loose := build("uuid", "x")),
                items(loose).__setitem__(1, Atom('"moved"')),
            ),
            # a net changed in place: not a key, and the index stays as it is
            lambda: last.set_child("net", 7),
        ]

    for number in range(
        len(changes(build("x", build("uuid", "x")), build("x", build("uuid", "x"))))
    ):
        doc = board()
        for i in range(5):
            doc.add(build("segment", build("uuid", f"s{i}"), build("net", 1)))
        segments = [doc.item(f"s{i}") for i in range(5)]
        first, last = segments[0], segments[-1]
        assert first is not None
        assert last is not None
        changes(first, last)[number]()
        for uuid in ("moved", "x", "s4", "s0"):  # new keys first: a miss is not checked
            assert doc.item(uuid) is plain_item(doc.root, uuid), (number, uuid)
        doc.add(build("via", build("uuid", "v")))
        assert doc.item("v") is plain_item(doc.root, "v")


def test_a_head_changed_in_place() -> None:
    """add() places by kind, so an item that changes kind in place moves the places on."""
    fast, slow = board(), board()
    for doc, put in ((fast, fast.add), (slow, lambda n: plain_add(slow.root, n))):
        put(build("footprint", build("uuid", "f")))
        put(build("segment", build("uuid", "s")))
        node = next(n for n in doc.root.nodes() if n.head == "footprint")
        node._children[0] = Atom("embedded_fonts")  # pyright: ignore[reportPrivateUsage]
        put(build("footprint", build("uuid", "g")))
    assert fast.document.to_bytes() == slow.document.to_bytes()
