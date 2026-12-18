# SPDX-License-Identifier: Apache-2.0
"""The texts of a sheet that Find and Replace look at (A-INV-SCH-10)."""

from __future__ import annotations

import re
from collections.abc import Iterator
from dataclasses import dataclass
from typing import Literal, TypeAlias

from ...errors import ErrorKind, OkmError
from ..libraries import is_hidden
from ..sexpr import Document, Node
from .embedding import is_private, property_name
from .hierarchy import node_property
from .items import LABEL_KINDS, item_uuid, kind_of
from .symbols import read_symbols

Source: TypeAlias = Literal[
    "references",
    "values",
    "fields",
    "hidden_fields",
    "labels",
    "text",
    "pins",
    "nets",
    "sheet_names",
]
_LAYOUT = re.compile(r"\r?\n[ \t]*")


@dataclass(frozen=True)
class Spot:
    """One text of one item. ``holder`` is the node whose first or second atom holds it."""

    source: Source
    node: Node
    uuid: str
    kind: str
    text: str
    holder: Node
    index: int
    reference: str | None = None
    field: str | None = None


def pattern(query: str, *, regex: bool, match_case: bool, whole_word: bool) -> re.Pattern[str]:
    text = query if regex else re.escape(query)
    if whole_word:
        text = rf"\b(?:{text})\b"
    try:
        return re.compile(text, 0 if match_case else re.IGNORECASE)
    except re.error as exc:
        raise OkmError(
            ErrorKind.INVALID_ARGUMENT,
            f"The pattern is not valid: {exc}.",
            field="query",
            reason="bad_regex",
        ) from exc


def spots(sheet: Node, project: str, uuid_path: str | None) -> Iterator[Spot]:
    """Every searchable text of a sheet, with designators as in one use of it."""
    for symbol in read_symbols(sheet):
        reference = symbol.reference(project, uuid_path) if uuid_path else symbol.stored_reference
        holder, index = _reference_holder(symbol.node, project, uuid_path)
        yield Spot(
            "references",
            symbol.node,
            symbol.uuid,
            "symbol",
            reference,
            holder,
            index,
            reference,
            "Reference",
        )
        for prop in symbol.node.find_all("property"):
            name = property_name(prop)
            if name == "Reference" or is_private(prop):
                continue
            source: Source = (
                "values" if name == "Value" else "hidden_fields" if is_hidden(prop) else "fields"
            )
            yield Spot(
                source,
                symbol.node,
                symbol.uuid,
                "field",
                prop.get(1) or "",
                prop,
                1,
                reference,
                name,
            )
        for pin in symbol.pins:
            for text, part in ((pin.number, "number"), (pin.name, "name")):
                yield Spot(
                    "pins", symbol.node, symbol.uuid, "pin", text, symbol.node, -1, reference, part
                )
    for node in sheet.nodes():
        kind = kind_of(node)
        if kind in LABEL_KINDS and kind != "directive_label":
            yield Spot("labels", node, item_uuid(node), kind, node.get(0) or "", node, 0)
        elif kind in ("text", "textbox"):
            yield Spot("text", node, item_uuid(node), kind, node.get(0) or "", node, 0)
        elif kind == "sheet":
            uuid = item_uuid(node)
            for prop in node.find_all("property"):
                if property_name(prop) in ("Sheetname", "Sheet name"):
                    yield Spot(
                        "sheet_names",
                        node,
                        uuid,
                        "sheet",
                        prop.get(1) or "",
                        prop,
                        1,
                        field="Sheetname",
                    )
            for pin in node.find_all("pin"):
                yield Spot(
                    "labels",
                    pin,
                    pin.value_of("uuid") or "",
                    "sheet_pin",
                    pin.get(0) or "",
                    pin,
                    0,
                    node_property(node, "Sheetname"),
                )


def _reference_holder(symbol: Node, project: str, uuid_path: str | None) -> tuple[Node, int]:
    """The instance entry of this use, or else the Reference field."""
    instances = symbol.find("instances")
    for entry in instances.find_all("project") if instances is not None else ():
        for path in entry.find_all("path"):
            if path.get(0) == uuid_path and (holder := path.find("reference")) is not None:
                return holder, 0
    for prop in symbol.find_all("property"):
        if property_name(prop) == "Reference":
            return prop, 1
    return symbol, -1


def node_text(node: Node) -> str:
    """The item as one line of file text, as KiCad copies it."""
    return _LAYOUT.sub(" ", Document(node, suffix="", indent="").to_bytes().decode()).strip()
