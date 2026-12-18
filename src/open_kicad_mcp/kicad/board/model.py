# SPDX-License-Identifier: Apache-2.0
"""One board's content, read from a file or from KiCad's live snapshot by the same parser."""

from __future__ import annotations

from collections.abc import Callable, Iterator

from ...errors import ErrorKind, OkmError
from ..formats import OLDEST_READABLE_MAJOR, FileType, FormatInfo, inspect
from ..sexpr import (
    Document,
    Node,
    build,
    head_changes,
    key_changes,
    key_stamp,
    mark_indexed,
    parse,
)
from .geometry import Box, Point
from .items import GRAPHIC_HEADS, item_id, point_of
from .layers import LayerTable
from .measure import item_box
from .outline import Outline, classify_outline

# Where KiCad writes each kind of top-level item. Unlisted heads do not affect the order.
_RANK = {
    "footprint": 1,
    "module": 1,
    **dict.fromkeys(GRAPHIC_HEADS | {"image", "table", "barcode", "target"}, 2),
    "segment": 3,
    "arc": 3,
    "via": 3,
    "zone": 4,
    "group": 5,
    "generated": 5,
    "embedded_fonts": 6,
    "embedded_files": 7,
}
ITEM_HEADS = frozenset(head for head, rank in _RANK.items() if rank < 5) | {"point"}
ORIGINS = {"drill": "aux_axis_origin", "grid": "grid_origin"}


class BoardDoc:
    """A parsed ``.kicad_pcb``. Change it only inside :func:`~.access.edit_board`."""

    def __init__(self, document: Document, info: FormatInfo, revision: str) -> None:
        self.document = document
        self.root = document.root
        self.info = info
        #: ``r1:...`` for a file, ``l1:...`` for a live board.
        self.revision = revision
        self._nets: dict[int, str] | None = None
        # Where the next item of each rank goes, valid while the root's list and every head
        # stay as they were.
        self._slots: tuple[tuple[int, int], dict[int, int]] | None = None
        # The items by UUID, for the root's list as it was and the log of key changes up to here.
        self._ids: tuple[int, tuple[int, int, int], dict[str, Node]] | None = None

    @classmethod
    def parse(
        cls, data: bytes, revision: Callable[[bytes], str], *, path: str | None = None
    ) -> BoardDoc:
        document = parse(data, path=path)
        info = inspect(document, path=path)
        if info.file_type is not FileType.BOARD:
            raise OkmError(
                ErrorKind.INVALID_ARGUMENT,
                f"{path or 'The file'} is not a KiCad board.",
                reason="not_a_board",
                field="board",
            )
        if info.major is not None and info.major < OLDEST_READABLE_MAJOR:
            # KiCad 5 boards name footprints `module` and items `tstamp`; reads assume KiCad 6.
            raise OkmError(
                ErrorKind.UNSUPPORTED_CAPABILITY,
                f"{path or 'The board'} is in the KiCad {info.major} format,"
                " which OKM cannot read.",
                hint="Open the board in KiCad 9 or later and save it, then retry.",
                capability="read",
                required_version=f"{OLDEST_READABLE_MAJOR}.0",
                field="board",
            )
        return cls(document, info, revision(data))

    # Content

    @property
    def layers(self) -> LayerTable:
        return LayerTable(self.root)

    def items(self) -> Iterator[Node]:
        """Every top-level design item, without groups."""
        return (n for n in self.root.nodes() if n.head in ITEM_HEADS)

    def item(self, uuid: str) -> Node | None:
        """The top-level item, group included, with this UUID; the first one if there are two."""
        found = self._index().get(uuid)
        if found is None or (found.parent is self.root and item_id(found) == uuid):
            return found
        # Its UUID changed: another item may have had the same one all along.
        self._ids = None
        return self._index().get(uuid)

    def _index(self) -> dict[str, Node]:
        ids = self._synced()
        return self._reindex() if ids is None else ids

    def _reindex(self) -> dict[str, Node]:
        mark_indexed()
        ids: dict[str, Node] = {}
        for node in self.root.nodes():
            if uuid := item_id(node):
                ids.setdefault(uuid, node)
        self._ids = (self.root.edits, key_stamp(self.root), ids)
        return ids

    def _synced(self) -> dict[str, Node] | None:
        """The index brought up to date with the key changes since, or None if it is too old."""
        root = self.root
        if self._ids is None or self._ids[0] != root.edits:
            return None
        changes = key_changes(root, self._ids[1])
        if changes is None:
            return None
        ids = self._ids[2]
        for changed in changes:
            node = changed
            while node.parent is not root and node.parent is not None:
                node = node.parent
            if node is root:
                continue
            # A node with no way up may still be on the board, put there around Node.insert.
            if node.parent is None or (
                (uuid := item_id(node)) and not self._claim(ids, uuid, node)
            ):
                return None
        self._ids = (root.edits, key_stamp(root), ids)
        return ids

    def _claim(self, ids: dict[str, Node], uuid: str, node: Node) -> bool:
        """Index ``node`` under ``uuid``; False if another item still has it, so order decides."""
        held = ids.get(uuid, node)
        if held is not node and held.parent is self.root and item_id(held) == uuid:
            return False
        ids[uuid] = node
        return True

    def graphics(self) -> list[Node]:
        return [n for n in self.root.nodes() if n.head in GRAPHIC_HEADS]

    def footprints(self) -> list[Node]:
        return [n for n in self.root.nodes() if n.head in ("footprint", "module")]

    @property
    def outline(self) -> Outline:
        return classify_outline(n for n in self.graphics() if _on_edge(n))

    def outline_box(self) -> Box | None:
        """The extent of the top-level Edge.Cuts items, text and dimensions aside."""
        return Box.union(map(item_box, self.outline.geometry))

    def origin(self, kind: str) -> Point:
        """The ``drill`` or ``grid`` origin."""
        setup = self.root.find("setup")
        return (0.0, 0.0) if setup is None else point_of(setup, ORIGINS[kind])

    # Nets: a numbered table up to the KiCad 9 format, plain names after it

    @property
    def net_table(self) -> dict[int, str]:
        if self._nets is None:
            rows = self.root.find_all("net")
            self._nets = {int(n.get(0) or 0): n.get(1) or "" for n in rows}
        return self._nets

    def net_of(self, node: Node) -> str | None:
        """The net name of a pad, track, via, zone or copper graphic; None when it has none."""
        net = node.find("net")
        if net is None:
            return None
        if (name := net.get(1)) is not None:
            return name or None
        value = net.get(0) or ""
        if self.info.supports("net_table"):
            return self.net_table.get(int(value)) or None if value.isdigit() else value
        return value or None

    def net_node(self, name: str, *, pad: bool = False) -> Node:
        """A ``(net ...)`` child naming ``name``. On KiCad 9 files a new net joins the table."""
        if not self.info.supports("net_table"):
            return build("net", name)
        table = self.net_table
        number = next((n for n, known in table.items() if known == name), None)
        if number is None:
            number = max(table, default=0) + 1
            rows = [n for n in self.root.nodes() if n.head in ("net", "setup", "layers")]
            self.root.insert_after(rows[-1], build("net", number, name))
            table[number] = name
        return build("net", number, name) if pad else build("net", number)

    def net_names(self) -> set[str]:
        """Distinct named nets: the table, or every name in use when there is no table."""
        if self.info.supports("net_table"):
            return {name for name in self.net_table.values() if name}
        carriers = (
            part
            for item in self.items()
            for part in (item.find_all("pad") if item.head == "footprint" else (item,))
        )
        return {name for part in carriers if (name := self.net_of(part))}

    # Editing

    def add(self, node: Node) -> Node:
        """Insert a new top-level item where KiCad would write it."""
        rank = _RANK.get(node.head, 2)
        root = self.root
        stamp = (root.edits, head_changes())  # the slots depend on the heads of the items
        if self._slots is None or self._slots[0] != stamp:
            mark_indexed()
            self._slots = (stamp, {})
        slots = self._slots[1]
        if rank not in slots:
            # before the first child of a later rank, or at the end
            children = root.children
            slots[rank] = next(
                (
                    i
                    for i, child in enumerate(children)
                    if isinstance(child, Node) and _RANK.get(child.head, 0) > rank
                ),
                len(children),
            )
        at = slots[rank]
        ids = self._synced()
        root.insert(at, node)
        mark_indexed()  # the new item is now in the indexes
        # Places after the new item move on by one, and so do those of its own and later ranks
        # that were where it went.
        self._slots = (
            (root.edits, head_changes()),
            {r: i + (i > at or (i == at and r >= rank)) for r, i in slots.items()},
        )
        uuid = item_id(node)
        if ids is not None and (not uuid or self._claim(ids, uuid, node)):
            self._ids = (root.edits, key_stamp(root), ids)
        return node


def _on_edge(node: Node) -> bool:
    return node.value_of("layer") == "Edge.Cuts"
