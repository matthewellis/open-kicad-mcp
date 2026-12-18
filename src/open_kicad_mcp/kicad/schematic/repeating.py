# SPDX-License-Identifier: Apache-2.0
"""Copies of items at a fixed pitch, with numbers that count on (A-INV-SCH-09)."""

from __future__ import annotations

import re
from collections.abc import Sequence
from typing import TYPE_CHECKING

from ..sexpr import Node
from .embedding import find_property
from .instances import Numbers, check_instances, instance_data, references, references_for
from .items import renew_uuids, shift_item
from .placement import place_symbol_node
from .symbols import Point

if TYPE_CHECKING:
    from .edit import SheetEdit

#: A minus after a letter or digit is a hyphen, as in DATA-1, not a sign.
_NUMBER = re.compile(r"^(.*?)((?<![^\W_])-\d+|\d+)(\D*)$", re.DOTALL)


def count_on(text: str, step: int) -> str | None:
    """The text with ``step`` added to its last number, or None when it has no number."""
    found = _NUMBER.match(text)
    if found is None:
        return None
    before, digits, after = found.groups()
    number = int(digits) + step
    width = len(digits) if digits.lstrip("-").startswith("0") and len(digits) > 1 else 0
    return f"{before}{number:0{width}}{after}"


def copy_item(edit: SheetEdit, source: Node, by: Point) -> Node:
    node = twin(source, by)
    return edit.place(node)


class SymbolCopier:
    """Copies symbols without a number. Power symbols get the next one, as KiCad gives them."""

    def __init__(self, edit: SheetEdit) -> None:
        self.edit = edit
        self.uses = check_instances(edit)
        self.numbers = Numbers(references(edit.hierarchy))

    def copy(self, sources: Sequence[Node], by: Point) -> list[Node]:
        """The units of one part, which stay one part."""
        made: list[Node] = []
        for source in sources:
            node = twin(source, by)
            field = find_property(node, "Reference")
            old = (field.get(1) if field is not None else None) or "U?"
            prefix = old.rstrip("0123456789?")
            reference = self.numbers.next(prefix) if prefix.startswith("#") else f"{prefix}?"
            if field is not None:
                field.set(1, reference)
            unit = int(source.value_of("unit") or 1)
            names = references_for(
                self.edit, self.uses, self.numbers, reference, source.value_of("lib_id") or ""
            )
            if (instances := node.find("instances")) is not None:
                node.remove(instances)
            node.append(instance_data(self.uses, names, unit))
            made.append(place_symbol_node(self.edit.root, node))
        return made


def twin(source: Node, by: Point) -> Node:
    node = source.copy()
    renew_uuids(node)
    shift_item(node, by)
    return node
