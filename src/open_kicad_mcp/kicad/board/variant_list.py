# SPDX-License-Identifier: Apache-2.0
"""The board side of KiCad 10's design variants.

A KiCad 10 board keeps its own list of variants, and the PCB editor uses that list, not the one
in the project file. KiCad 10.0.6 and 10.0.9 both write it after ``(setup ...)``, and leave it out
when it is empty::

    (variants (variant (name "LITE") (description "cheap")))

What a variant changes in a footprint is in the footprint's own clauses, with bare ``yes``/``no``
(a quoted ``"yes"`` stops KiCad 10.0.9 in an error dialog while it loads the board)::

    (variant (name "LITE") (dnp yes) (field (name "Value") (value "1M")))

KiCad 10.0.9's PCB editor changes both live with the variant commands of its API (``AddVariant``,
``CopyVariant``, ``RenameVariant``, ``DeleteVariant``, ``SetVariantDescription``); copy, rename and
delete also change the footprints' clauses. None of them makes an undo step, and none touches the
project file. KiCad 10.0.6 has no handler for them.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import dataclass
from typing import Literal

from kipy.board import Board

from ...errors import ErrorKind, OkmError
from ..ipc import canonical_path, outcome_uncertain
from ..sexpr import Node, build
from .access import LiveBoard
from .model import BoardDoc

Action = Literal["create", "rename", "copy", "delete", "describe"]
#: The capability of the variant-list commands (KiCad 10.0.9).
CAPABILITY = "ipc_board_variants"
HEAD = "variants"
#: What KiCad writes before the list of variants.
_BEFORE = frozenset(
    {"version", "generator", "generator_version", "general", "paper", "title_block", "layers"}
    | {"setup", "property", "net"}
)


@dataclass(frozen=True)
class BoardVariant:
    name: str
    description: str = ""


def listed(root: Node) -> list[BoardVariant]:
    """The board's own list of variants, from its content."""
    block = root.find(HEAD)
    if block is None:
        return []
    return [
        BoardVariant(row.value_of("name") or "", row.value_of("description") or "")
        for row in block.find_all("variant")
    ]


def footprint_clauses(root: Node, name: str) -> int:
    """How many footprint clauses the variant ``name`` has."""
    return sum(
        1
        for footprint in root.find_all("footprint")
        for clause in footprint.find_all("variant")
        if clause.value_of("name") == name
    )


def find(known: list[BoardVariant], name: str) -> BoardVariant | None:
    """The variant of that name; KiCad compares names without regard to case."""
    exact = next((v for v in known if v.name == name), None)
    return exact or next((v for v in known if v.name.casefold() == name.casefold()), None)


def change_list(
    root: Node,
    action: Action,
    name: str,
    *,
    new_name: str | None = None,
    description: str | None = None,
) -> int:
    """Make the change in the board's list of variants. Returns the number of entries changed.

    A board without the variant is left alone, except by ``create``. The footprints' clauses are
    not touched here.
    """
    block = root.find(HEAD)
    rows = [] if block is None else list(block.find_all("variant"))
    row = next((r for r in rows if r.value_of("name") == name), None)
    if action == "create":
        if any((r.value_of("name") or "").casefold() == name.casefold() for r in rows):
            return 0
        entry = build("variant", build("name", name), build("description", description or ""))
        if block is None:
            block = _insert_block(root)
        block.append(entry)
        return 1
    if row is None or block is None:
        return 0
    if action == "delete":
        block.remove(row)
        if not any(block.nodes()):
            root.remove(block)
    elif action == "rename":
        assert new_name is not None
        row.set_child("name", new_name)
    elif action == "copy":
        assert new_name is not None
        twin = row.copy()
        twin.set_child("name", new_name)
        block.insert_after(row, twin)
    else:
        assert description is not None
        if (row.value_of("description") or "") == description:
            return 0
        row.set_child("description", description)
    return 1


def _insert_block(root: Node) -> Node:
    block = build(HEAD)
    later = None
    seen_header = False
    for node in root.nodes():
        if node.head in _BEFORE:
            seen_header = True
        elif seen_header:
            later = node
            break
    return root.insert_before(later, block) if later is not None else root.append(block)


# The board in KiCad -----------------------------------------------------------------------------


_turns: dict[str, asyncio.Lock] = {}


def turn(live: LiveBoard) -> asyncio.Lock:
    """One variant change at a time per board, from this server."""
    return _turns.setdefault(canonical_path(live.path), asyncio.Lock())


async def live_list(live: LiveBoard) -> list[BoardVariant]:
    """The variants of the board in KiCad; ``unsupported_capability`` before KiCad 10.0.9."""
    found = await live.query(lambda b: b.get_variants(), capability=CAPABILITY)
    return [BoardVariant(v.name, v.description) for v in found]


async def live_current(live: LiveBoard) -> str | None:
    return await live.query(lambda b: b.get_current_variant(), capability="ipc_current_variant")


@dataclass(frozen=True)
class LiveChange:
    """A change of the board's variants in KiCad, checked against what KiCad shows after it."""

    action: Action
    name: str
    new_name: str | None = None
    description: str | None = None

    def send(self) -> Callable[[Board], object]:
        name, new_name, text = self.name, self.new_name, self.description
        if self.action == "create":
            return lambda b: b.add_variant(name, text)
        if self.action == "rename":
            assert new_name is not None
            return lambda b: b.rename_variant(name, new_name)
        if self.action == "copy":
            assert new_name is not None
            return lambda b: b.copy_variant(name, new_name, text)
        if self.action == "delete":
            return lambda b: b.delete_variant(name)
        assert text is not None
        return lambda b: b.set_variant_description(name, text)

    def wrong(self, before: BoardDoc, known: list[BoardVariant], after: BoardDoc) -> list[str]:
        """How KiCad's variants and clauses after the change differ from what was asked."""
        names = {v.name: v for v in known}
        old = footprint_clauses(before.root, self.name)
        problems: list[str] = []
        if self.action in ("create", "describe"):
            row = names.get(self.name)
            if row is None:
                problems.append(f"the board does not list {self.name}")
            elif self.description is not None and row.description != self.description:
                problems.append(f"the description of {self.name} is {row.description!r}")
            return problems
        if self.action in ("rename", "delete") and self.name in names:
            problems.append(f"the board still lists {self.name}")
        if self.action in ("rename", "delete") and footprint_clauses(after.root, self.name):
            problems.append(f"footprints still have clauses of {self.name}")
        if self.new_name is not None:
            if self.new_name not in names:
                problems.append(f"the board does not list {self.new_name}")
            if (got := footprint_clauses(after.root, self.new_name)) != old:
                problems.append(f"{got} footprint clauses of {self.new_name}, not {old}")
        return problems


async def apply_live(live: LiveBoard, change: LiveChange, operation: str) -> list[BoardVariant]:
    """Send the change to KiCad and check it there. The caller holds :func:`turn`."""
    before = await live.snapshot()
    await live.command(change.send(), operation=operation, capability=CAPABILITY)
    try:
        known = await live_list(live)
        after = await live.snapshot()
    except OkmError as exc:
        failure = exc.fields.get("ipc_failure")
        raise outcome_uncertain(operation, "readback_failed", ipc_failure=failure) from exc
    if problems := change.wrong(before, known, after):
        raise OkmError(
            ErrorKind.READBACK_MISMATCH,
            f"The result does not match the request: {problems[0]}. Check the variants in "
            "KiCad's PCB editor; this change has no undo step there.",
            operation=operation,
            details=problems,
        )
    return known


__all__ = [
    "CAPABILITY",
    "Action",
    "BoardVariant",
    "LiveChange",
    "apply_live",
    "change_list",
    "find",
    "footprint_clauses",
    "listed",
    "live_current",
    "live_list",
    "turn",
]
