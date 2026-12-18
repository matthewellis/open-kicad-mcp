# SPDX-License-Identifier: Apache-2.0
"""Design-block libraries and the files of one block (A-INV-SCH-15).

A library is a folder ``<nick>.kicad_blocks``. Each block is a folder ``<name>.kicad_block``
holding ``<name>.kicad_sch``, from KiCad 10 optionally ``<name>.kicad_pcb``, and ``<name>.json``
with the description, keywords and default fields.
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, cast

from ...errors import ErrorKind, OkmError
from ..documents import blank_schematic, new_uuid
from ..formats import BASELINE_MAJOR, FormatInfo
from ..sexpr import Document, Node, build, read_bytes
from .embedding import cache, embedded, find_property, relaid
from .hierarchy import node_property
from .instances import SheetUses, instance_data

LIBRARY_SUFFIX = ".kicad_blocks"
BLOCK_SUFFIX = ".kicad_block"
_BAD_NAME = re.compile(r'[\\/:*?"<>|\x00-\x1f]')


def check_name(name: str) -> None:
    """A block name must make a valid folder and file name on every system."""
    if not name.strip() or _BAD_NAME.search(name) or name.startswith(".") or name[-1] in " .":
        raise OkmError(
            ErrorKind.INVALID_ARGUMENT,
            f"{name!r} cannot be a block name: use letters, digits, '-', '_' and spaces.",
            field="name",
            reason="bad_name",
        )


@dataclass(frozen=True)
class Meta:
    description: str = ""
    keywords: str = ""
    fields: dict[str, str] = field(default_factory=dict[str, str])


def read_meta(path: Path) -> tuple[Meta, str | None]:
    """The metadata of a block, and what was wrong with the file if it could not be read."""
    if not path.is_file():
        return Meta(), None
    try:
        data: Any = json.loads(read_bytes(path).decode("utf-8"))
    except (OSError, ValueError) as exc:
        return Meta(), f"{path.name} is not readable JSON: {exc}"
    if not isinstance(data, dict):
        return Meta(), f"{path.name} does not hold a JSON object."
    found = cast("dict[str, Any]", data)
    keywords = found.get("keywords", "")
    if isinstance(keywords, list):
        keywords = " ".join(str(k) for k in cast("list[Any]", keywords))
    fields: dict[str, str] = {}
    raw = found.get("fields", {})
    if isinstance(raw, dict):
        fields = {str(k): str(v) for k, v in cast("dict[Any, Any]", raw).items()}
    elif isinstance(raw, list):
        for entry in cast("list[Any]", raw):
            if isinstance(entry, dict) and "name" in entry:
                item = cast("dict[str, Any]", entry)
                fields[str(item["name"])] = str(item.get("value", ""))
    return Meta(str(found.get("description", "") or ""), str(keywords or ""), fields), None


def meta_bytes(meta: Meta) -> bytes:
    body = {"description": meta.description, "keywords": meta.keywords, "fields": meta.fields}
    return (json.dumps(body, indent=2, ensure_ascii=False) + "\n").encode("utf-8")


@dataclass(frozen=True)
class Block:
    library: str
    name: str
    folder: Path

    @property
    def id(self) -> str:
        return f"{self.library}:{self.name}"

    def file(self, suffix: str) -> Path:
        return self.folder / f"{self.name}{suffix}"

    @property
    def schematic(self) -> Path:
        return self.file(".kicad_sch")

    @property
    def board(self) -> Path:
        return self.file(".kicad_pcb")

    @property
    def meta_file(self) -> Path:
        return self.file(".json")


def block_at(library_dir: Path, library: str, name: str) -> Block:
    return Block(library, name, library_dir / f"{name}{BLOCK_SUFFIX}")


def blocks_in(library_dir: Path, library: str) -> list[Block]:
    """The blocks of a library folder, by name."""
    found = [
        Block(library, entry.name[: -len(BLOCK_SUFFIX)], entry)
        for entry in library_dir.iterdir()
        if entry.is_dir() and entry.name.endswith(BLOCK_SUFFIX)
    ]
    return sorted(found, key=lambda b: b.name.lower())


def symbol_count(root: Node) -> int:
    """Parts on a block sheet: distinct designators, power symbols aside."""
    names: set[str] = set()
    for symbol in root.find_all("symbol"):
        reference = node_property(symbol, "Reference")
        if not reference.startswith("#"):
            names.add(reference if not reference.endswith("?") else symbol.value_of("uuid") or "")
    return len(names)


def footprint_count(root: Node) -> int:
    return sum(1 for n in root.nodes() if n.head in ("footprint", "module"))


# The schematic of a block -----------------------------------------------------------------------


def block_schematic(
    source: Node,
    info: FormatInfo,
    items: Sequence[Node],
    project: str,
    names: dict[str, str],
) -> Document:
    """A self-contained sheet with copies of ``items``: their own UUIDs, the used definitions,
    and each symbol's designator from ``names`` (by symbol UUID)."""
    major = min(info.major or BASELINE_MAJOR, BASELINE_MAJOR)
    document = blank_schematic(major=major)
    root = document.root
    if info.version is not None:
        root.set_child("version", info.version)
    paper, old = source.find("paper"), root.find("paper")
    if paper is not None and old is not None:
        root.replace(old, relaid(paper))
    uses = SheetUses(project, (f"/{root.value_of('uuid')}",))
    lib_ids = [i.value_of("lib_id") or "" for i in items if i.head == "symbol"]
    for lib_id in dict.fromkeys(lib_ids):
        definition = embedded(source, lib_id)
        if definition is not None:
            cache(root).append(relaid(definition))
    kept = {i.value_of("uuid") for i in items}
    before = root.find("sheet_instances")
    for item in items:
        copy = relaid(item)
        if copy.head == "symbol":
            for data in list(copy.find_all("instances")):
                copy.remove(data)
            reference = names.get(copy.value_of("uuid") or "", node_property(copy, "Reference"))
            prop = find_property(copy, "Reference")
            if prop is not None:
                prop.set(1, reference)
            copy.append(instance_data(uses, [reference], int(copy.value_of("unit") or "1")))
        elif copy.head == "group":
            members = copy.find("members")
            for atom in list(members.atoms()) if members is not None else ():
                assert members is not None
                if atom.value not in kept:
                    members.remove(atom)
        if before is not None:
            root.insert_before(before, copy)
        else:
            root.append(copy)
    return document


def relabel(root: Node, project: str) -> None:
    """Give the symbols of a block sheet instance data for the sheet itself, as KiCad does."""
    uses = SheetUses(project, (f"/{root.value_of('uuid')}",))
    for symbol in root.find_all("symbol"):
        for data in list(symbol.find_all("instances")):
            symbol.remove(data)
        reference = node_property(symbol, "Reference")
        symbol.append(instance_data(uses, [reference], int(symbol.value_of("unit") or "1")))


def fresh_root(document: Document) -> None:
    root = document.root
    uuid = root.find("uuid")
    if uuid is not None:
        uuid.set(0, new_uuid())


# The board of a block ---------------------------------------------------------------------------

COPPER_ITEMS = {"tracks": ("segment", "arc"), "vias": ("via",), "zones": ("zone",)}
#: Top-level board items that a block board keeps only when they were chosen.
_BOARD_ITEMS = frozenset(
    {"footprint", "module", "segment", "arc", "via", "zone", "group", "generated", "target"}
    | {"gr_line", "gr_rect", "gr_circle", "gr_arc", "gr_poly", "gr_curve", "gr_text"}
    | {"gr_text_box", "gr_vector", "dimension", "image", "table", "barcode", "point"}
)


def symbol_of(footprint: Node) -> str:
    """The UUID of the symbol a footprint belongs to: the last part of its path."""
    path = footprint.value_of("path") or ""
    return path.rstrip("/").rpartition("/")[2]


def net_name(node: Node, table: dict[int, str]) -> str | None:
    net = node.find("net")
    if net is None:
        return None
    if (name := net.get(1)) is not None:
        return name or None
    value = net.get(0) or ""
    if value.isdigit() and table:
        return table.get(int(value)) or None
    return value or None


def pads_by_net(root: Node, table: dict[int, str]) -> dict[str, list[Node]]:
    found: dict[str, list[Node]] = {}
    for footprint in (n for n in root.nodes() if n.head in ("footprint", "module")):
        for pad in footprint.find_all("pad"):
            if (name := net_name(pad, table)) is not None:
                found.setdefault(name, []).append(footprint)
    return found


def block_board(
    source: Node,
    table: dict[int, str],
    footprints: Sequence[Node],
    include: Iterable[str],
    graphics: Sequence[Node] = (),
) -> tuple[Document, dict[str, int]]:
    """A board with copies of ``footprints``, the copper whose nets stay among them, and
    ``graphics``. Footprint paths become ``/<symbol uuid>``, as on a block's one sheet."""
    chosen = {id(f) for f in footprints}
    nets = pads_by_net(source, table)
    inner = {name for name, owners in nets.items() if all(id(o) in chosen for o in owners)}
    wanted_heads = {h for key in include for h in COPPER_ITEMS.get(key, ())}
    keep: set[int] = set(chosen) | {id(g) for g in graphics}
    counts = {"footprints": len(footprints), "tracks": 0, "vias": 0, "zones": 0}
    for node in source.nodes():
        if node.head in wanted_heads and net_name(node, table) in inner:
            keep.add(id(node))
            key = next(k for k, heads in COPPER_ITEMS.items() if node.head in heads)
            counts[key] += 1
    copy = Node()
    for child in source.children:
        if isinstance(child, Node) and child.head in _BOARD_ITEMS and id(child) not in keep:
            continue
        copy.insert(len(copy.children), relaid(child) if isinstance(child, Node) else child)
    for footprint in (n for n in copy.nodes() if n.head in ("footprint", "module")):
        symbol = symbol_of(footprint)
        if symbol:
            footprint.set_child("path", f"/{symbol}")
        for head in ("sheetname", "sheetfile"):
            for node in list(footprint.find_all(head)):
                footprint.remove(node)
    counts["graphics"] = len(graphics)
    return Document(copy), counts


def translated(node: Node, dx: float, dy: float) -> None:
    """Move every point of a track, via, zone or graphic."""
    for child in node.walk():
        if child is node and node.head in ("footprint", "module"):
            continue
        if child.head in ("start", "end", "mid", "center", "at", "xy") and len(child.atoms()) >= 2:
            child.set(0, round((child.get_float(0, 0.0) or 0.0) + dx, 6))
            child.set(1, round((child.get_float(1, 0.0) or 0.0) + dy, 6))


def renew_uuids(node: Node) -> None:
    for child in node.walk():
        if child.head in ("uuid", "tstamp") and child.get(0):
            child.set(0, new_uuid())


def set_net(node: Node, name: str | None, board_net: Any) -> None:
    """Point an item, or a pad, at another net. ``board_net`` makes the ``(net ...)`` child."""
    old = node.find("net")
    if name is None:
        if old is not None:
            node.remove(old)
        return
    new: Node = board_net(name)
    if old is not None:
        node.replace(old, new)
    else:
        node.append(new)
    net_name_node = node.find("net_name")
    if net_name_node is not None:
        net_name_node.set(0, name)


def make_group(name: str, lib_id: str, members: Sequence[str]) -> Node:
    return build(
        "group",
        name,
        build("uuid", new_uuid()),
        build("lib_id", lib_id),
        build("members", *members),
    )
