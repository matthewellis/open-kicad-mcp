# SPDX-License-Identifier: Apache-2.0
"""Byte-preserving edits of ``.kicad_mod`` files (A-LIB-06).

An edit opens a :class:`FootprintFile`, changes its tree and saves it. Everything that was not
edited keeps its exact bytes. New footprints are made in :mod:`.footprint_new`, and pads are
edited in :mod:`.footprint_pads`.
"""

from __future__ import annotations

import re
from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Annotated, Literal

from pydantic import Field

from ..errors import ErrorKind, OkmError
from ..handles import file_revision
from . import formats
from .footprint_items import (
    ATTRIBUTES,
    MOUNTING,
    OVERRIDE_TOKENS,
    Coord,
    Item,
    ModelSpec,
    Width,
    ZoneConnection,
    check_attributes,
    check_layer,
    invalid,
    model_node,
    property_node,
    set_zone_connect,
    string_list,
)
from .formats import FormatInfo
from .libraries import is_hidden
from .safety import BackupPolicy, write_document
from .sexpr import AtomValue, Document, Node, build, parse, read_bytes, sym

MANDATORY_FIELDS = frozenset({"Reference", "Value", "Datasheet", "Description"})


@dataclass
class FootprintFile:
    """A footprint file that is being edited."""

    path: Path
    document: Document
    info: FormatInfo
    data: bytes
    revision: str

    @classmethod
    def open(cls, path: Path, expected_revision: str | None = None) -> FootprintFile:
        data = read_bytes(path)
        revision = file_revision(data)
        if expected_revision is not None and revision != expected_revision:
            raise OkmError(
                ErrorKind.CONFLICT,
                f"{path} changed since it was read.",
                reason="revision_mismatch",
                hint="Read the file again and retry with its current revision.",
                paths=[str(path)],
                expected_revision=expected_revision,
                current_revision=revision,
            )
        document = parse(data, path=path)
        if document.root.head != "footprint":
            raise OkmError(
                ErrorKind.INVALID_ARGUMENT,
                f"{path.name} is not a footprint file that can be edited.",
                field="footprint",
                reason="wrong_file_type",
                path=str(path),
            )
        info = formats.inspect(document)
        info.require_writable()
        return cls(path, document, info, data, revision)

    @property
    def root(self) -> Node:
        return self.document.root

    @property
    def pads(self) -> list[Node]:
        return list(self.root.find_all("pad"))

    def save(self, lock_dir: Path, backup: BackupPolicy | None) -> bool:
        """Write the file unless nothing changed, read it back, and report whether it changed."""
        data = self.document.to_bytes()
        if data == self.data:
            return False
        parse(data, path=self.path)
        self.revision = write_document(
            self.path, data, lock_dir=lock_dir, expected_revision=self.revision, backup=backup
        )
        self.data = read_bytes(self.path)
        self.document = parse(self.data, path=self.path)
        return True

    def grouped(self) -> set[str]:
        """The uuids of every member of a footprint group."""
        return {
            atom.value
            for group in self.root.find_all("group")
            for members in group.find_all("members")
            for atom in members.atoms()
        }

    def remove(self, nodes: Collection[Node]) -> None:
        """Remove top-level items; members of a footprint group are protected."""
        members = self.grouped()
        for node in nodes:
            if (uuid := item_id(node)) in members:
                raise OkmError(
                    ErrorKind.CONFLICT,
                    f"The {node.head} {uuid} belongs to a footprint group.",
                    reason="grouped_item",
                    hint="Ungroup it in KiCad's footprint editor, or leave it out.",
                    item=uuid,
                    paths=[str(self.path)],
                )
        for node in nodes:
            self.root.remove(node)

    def add(self, nodes: Iterable[Node], *, before: Collection[str]) -> None:
        """Add top-level items before the first item with one of the heads, or at the end."""
        anchor = next((n for n in self.root.nodes() if n.head in before), None)
        for node in nodes:
            if anchor is None:
                self.root.append(node)
            else:
                self.root.insert_before(anchor, node)


def item_id(node: Node) -> str | None:
    if node.head == "table" and node.find("uuid") is None:
        # KiCad 9 writes no id for a table, only for its cells. The first one stands for it.
        cells = node.find("cells")
        cell = cells.find("table_cell") if cells is not None else None
        return cell.value_of("uuid") if cell is not None else None
    return node.value_of("uuid") or node.value_of("tstamp")


# Graphics

SHAPES = frozenset({"fp_line", "fp_arc", "fp_rect", "fp_circle", "fp_poly", "fp_curve"})
#: Only removed when a caller names them by uuid.
OTHER_GRAPHICS = frozenset(
    {"fp_text", "fp_text_box", "table", "dimension", "barcode", "zone", "image"}
)
AFTER_PADS = frozenset({"group", "embedded_fonts", "embedded_files", "model"})
AFTER_GRAPHICS = AFTER_PADS | {"pad"}


def graphics_on(root: Node, layer: str, uuids: Sequence[str] | None = None) -> list[Node]:
    """The shapes on a layer, or exactly the named items, which may also be texts and others."""

    def on_layer(node: Node) -> bool:
        holder = node.find("layer") or node.find("layers")
        return holder is not None and layer in (a.value for a in holder.atoms())

    heads = SHAPES if uuids is None else SHAPES | OTHER_GRAPHICS
    found = [n for n in root.nodes() if n.head in heads and on_layer(n)]
    if uuids is None:
        return found
    known = {item_id(node) for node in found}
    for i, uuid in enumerate(uuids):
        if uuid not in known:
            raise OkmError(
                ErrorKind.NOT_FOUND,
                f"No graphic on {layer} has the uuid {uuid}.",
                what="graphic",
                name=uuid,
                field=f"uuids[{i}]",
            )
    return [node for node in found if item_id(node) in uuids]


# Models


def set_models(
    root: Node, mode: Literal["append", "replace", "delete", "upsert"], models: Sequence[ModelSpec]
) -> tuple[int, int, int]:
    """Edit the model list; returns how many entries matched, were added and were replaced."""
    existing = list(root.find_all("model"))
    matched = added = replaced = 0
    if mode in {"replace", "delete"}:
        for node in existing:
            root.remove(node)
        matched = len(existing)
    for model in models:
        node = model_node(model)
        same = [n for n in root.find_all("model") if n.get(0) == model.path]
        if mode != "upsert" or not same:
            root.append(node)
            added += 1
            continue
        root.replace(same[0], node)
        for extra in same[1:]:
            root.remove(extra)
        matched += len(same)
        replaced += 1
    return matched, added, replaced


# Metadata

_ORDER = (
    *("version", "generator", "generator_version", "locked", "layer", "descr", "tags"),
    *("property", "solder_mask_margin", "solder_paste_margin", "solder_paste_margin_ratio"),
    *("clearance", "zone_connect", "attr", "stackup", "private_layers", "net_tie_pad_groups"),
    *("duplicate_pad_numbers_are_jumpers", "jumper_pad_groups"),
)


class FieldSpec(Item):
    value: str
    layer: Annotated[str | None, Field(description="Default for a new field: F.Fab.")] = None
    x: Coord | None = None
    y: Coord | None = None
    hidden: Annotated[bool | None, Field(description="Default for a new field: true.")] = None


class LayerSpec(Item):
    copper_mode: Annotated[
        Literal["board", "two", "four", "custom"] | None,
        Field(description="Copper layers: those of the board, or a fixed number. KiCad 10."),
    ] = None
    copper_layers: Annotated[
        int | None, Field(ge=2, le=32, multiple_of=2, description="For copper_mode custom.")
    ] = None
    user_layers: Annotated[
        list[str] | None, Field(description="User.N layers of a fixed layer setup.")
    ] = None
    private_layers: Annotated[
        list[str] | None, Field(description="Layers shown in the footprint editor only.")
    ] = None


class FootprintOverrides(Item):
    """Null removes an override."""

    clearance: Width | None = None
    solder_mask_margin: Coord | None = None
    paste_margin: Coord | None = None
    paste_ratio: Annotated[float, Field(ge=-1, le=1)] | None = None
    zone_connection: ZoneConnection | None = None


class Metadata:
    """Edits of a footprint's own properties. Each method leaves equal content as it is."""

    def __init__(self, file: FootprintFile) -> None:
        self.root = file.root
        self.info = file.info

    def _insert(self, node: Node) -> None:
        rank = _ORDER.index(node.head)
        before = [n for n in self.root.nodes() if n.head in _ORDER[: rank + 1]]
        self.root.insert_after(before[-1], node)

    def _block(self, head: str, argument: str) -> Node | None:
        found = list(self.root.find_all(head))
        if len(found) > 1:
            raise invalid(argument, f"The file has {len(found)} {head} blocks.", "duplicate_block")
        return found[0] if found else None

    def _put(self, head: str, argument: str, values: Sequence[AtomValue]) -> None:
        """Set the values of a block; no values removes it."""
        block = self._block(head, argument)
        if block is None and values:
            self._insert(build(head, *values))
        elif values:
            self.root.set_child(head, *values)
        elif block is not None:
            self.root.remove(block)

    def description(self, text: str) -> None:
        self._put("descr", "description", [text] if text else [])

    def tags(self, tags: Sequence[str]) -> None:
        for i, tag in enumerate(tags):
            if not tag.strip():
                raise invalid(f"tags[{i}]", "A tag is empty.", "empty_tag")
        self._put("tags", "tags", [" ".join(tags)] if tags else [])

    def attributes(self, wanted: Collection[str]) -> None:
        check_attributes(wanted)
        present = self._flags()
        if set(present) & set(ATTRIBUTES) == set(wanted):
            return
        # Flags this tool has no name for, such as allow_soldermask_bridges, stay.
        other = [flag for flag in present if flag not in ATTRIBUTES]
        flags = [*(flag for flag in ATTRIBUTES if flag in wanted), *other]
        self._put("attr", "attributes", [sym(flag) for flag in flags])

    def _flags(self) -> list[str]:
        block = self._block("attr", "attributes")
        return [a.value for a in block.atoms()] if block is not None else []

    def mounting(self, kind: Literal["smd", "through_hole", "unspecified"]) -> None:
        rest = set(self._flags()) & set(ATTRIBUTES) - MOUNTING
        self.attributes(rest | ({kind} - {"unspecified"}))

    def net_tie_groups(self, groups: Sequence[str]) -> None:
        for i, group in enumerate(groups):
            _check_group([p.strip() for p in group.split(",")], f"net_tie_pad_groups[{i}]")
        self._put("net_tie_pad_groups", "net_tie_pad_groups", list(groups))

    def jumper_groups(self, groups: Sequence[Sequence[str]]) -> None:
        self.info.require("fmt_jumper_pins")
        for i, group in enumerate(groups):
            _check_group(group, f"jumper_pad_groups[{i}]")
        block = self._block("jumper_pad_groups", "jumper_pad_groups")
        present = [list_values(n) for n in block.nodes()] if block is not None else []
        if present == [list(g) for g in groups]:
            return
        if block is not None:
            self.root.remove(block)
        if groups:
            self._insert(build("jumper_pad_groups", *map(string_list, groups)))

    def duplicate_numbers_are_jumpers(self, value: bool) -> None:
        self.info.require("fmt_jumper_pins")
        head = "duplicate_pad_numbers_are_jumpers"
        if value or self.root.find(head) is not None:
            self._put(head, head, [value])

    def overrides(self, overrides: FootprintOverrides) -> None:
        for name in OVERRIDE_TOKENS:
            if name in overrides.model_fields_set:
                value = getattr(overrides, name)
                values = [] if value is None else [value]
                self._put(OVERRIDE_TOKENS[name], f"overrides.{name}", values)
        if "zone_connection" in overrides.model_fields_set:
            set_zone_connect(self.root, overrides.zone_connection or "inherited", self._insert)

    def fields(self, fields: Mapping[str, FieldSpec | None]) -> None:
        present = {p.get(0): p for p in self.root.find_all("property")}
        for name, spec in fields.items():
            where = f"fields.{name}"
            node = present.get(name)
            if spec is None:
                if name in MANDATORY_FIELDS:
                    raise invalid(where, f"KiCad needs the field {name}.", "mandatory_field")
                if node is not None:
                    self.root.remove(node)
                continue
            if not name.strip():
                raise invalid("fields", "A field has no name.", "empty_name")
            if spec.layer is not None:
                check_layer(spec.layer, f"{where}.layer")
            if node is not None:
                _edit_field(node, spec)
                continue
            x, y, layer = spec.x or 0, spec.y or 0, spec.layer or "F.Fab"
            hidden = spec.hidden is not False
            self._insert(property_node(name, spec.value, x, y, layer, hidden=hidden))

    def layers(self, spec: LayerSpec) -> None:
        patterns = {"user_layers": r"User\.\d+", "private_layers": r".*(?<!\.Cu)"}
        for name, pattern in patterns.items():
            for i, layer in enumerate(getattr(spec, name) or ()):
                check_layer(layer, f"layers.{name}[{i}]")
                if not re.fullmatch(pattern, layer):
                    message = f"{layer} cannot be used here."
                    raise invalid(f"layers.{name}[{i}]", message, "invalid_layer")
        if (spec.copper_mode == "custom") != (spec.copper_layers is not None):
            message = "Give copper_layers with copper_mode custom, and only then."
            raise invalid("layers.copper_layers", message, "copper_layers")
        if spec.private_layers is not None:
            self._put("private_layers", "layers.private_layers", spec.private_layers)
        if spec.copper_mode is not None or spec.user_layers is not None:
            self._stackup(spec)

    def _stackup(self, spec: LayerSpec) -> None:
        block = self._block("stackup", "layers.copper_mode")
        present = [n.get(0) or "" for n in block.find_all("layer")] if block is not None else []
        copper = [name for name in present if name.endswith(".Cu")]
        user = [name for name in present if not name.endswith(".Cu")]
        if spec.copper_mode is not None:
            count = {"board": 0, "two": 2, "four": 4}.get(spec.copper_mode, spec.copper_layers or 0)
            copper = ["F.Cu", "B.Cu", *(f"In{i}.Cu" for i in range(1, count - 1))][:count]
        if spec.user_layers is not None:
            user = spec.user_layers
        if copper or spec.user_layers:
            self.info.require("fmt_fp_stackup")
        if not copper and spec.user_layers:
            message = "User layers need a fixed number of copper layers; set copper_mode."
            raise invalid("layers.user_layers", message, "copper_mode")
        wanted = [*copper, *user] if copper else []
        if wanted == present:
            return
        if block is not None:
            self.root.remove(block)
        if wanted:
            self._insert(build("stackup", *(build("layer", name) for name in wanted)))


def _check_group(pads: Sequence[str], where: str) -> None:
    if not all(pads) or len(set(pads)) < 2:
        raise invalid(where, "A group needs two or more pad numbers.", "bad_group")


def list_values(node: Node) -> list[str]:
    """The values of a list without a keyword."""
    return [node.head, *(a.value for a in node.atoms())]


def _edit_field(node: Node, spec: FieldSpec) -> None:
    node.set(1, spec.value)
    if spec.layer is not None:
        node.set_child("layer", spec.layer)
    if spec.x is not None or spec.y is not None:
        at = node.find("at") or node.append(build("at", 0, 0, 0))
        for i, value in enumerate((spec.x, spec.y)):
            if value is not None:
                at.set(i, value)
    if spec.hidden is None or spec.hidden == is_hidden(node):
        return
    for holder in filter(None, (node, node.find("effects"))):
        for child in holder.children:
            if (child.head if isinstance(child, Node) else child.raw) == "hide":
                holder.remove(child)
    if spec.hidden:
        node.insert_after(node.find("layer") or next(node.nodes()), build("hide", True))
