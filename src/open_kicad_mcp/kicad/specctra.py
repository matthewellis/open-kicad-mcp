# SPDX-License-Identifier: Apache-2.0
"""Specctra DSN and SES text: a reader that keeps places, and a writer that is byte-stable.

Specctra lists look like KiCad's, but strings have no escapes: a quoted name runs to the next
quote character, which the file may choose with ``(string_quote <char>)``. A file that never
chooses one has no quoted strings at all.
"""

from __future__ import annotations

import math
import re
from collections.abc import Iterable, Iterator
from dataclasses import dataclass, field
from decimal import ROUND_HALF_EVEN, Decimal

from ..errors import ErrorKind, OkmError

QUOTE = '"'
_BARE = re.compile(r"[^\s()]+")
#: Characters that make a name need quotes (A-RTE-15).
_NEEDS_QUOTES = re.compile(r"[\s()\"%{}]")


@dataclass
class SNode:
    """One list: its first word, then words and lists, with the place it starts."""

    head: str
    items: list[str | SNode] = field(default_factory=list["str | SNode"])
    line: int = 0
    column: int = 0

    def words(self) -> list[str]:
        return [i for i in self.items if isinstance(i, str)]

    def lists(self) -> list[SNode]:
        return [i for i in self.items if isinstance(i, SNode)]

    def find(self, head: str) -> SNode | None:
        return next((n for n in self.lists() if n.head == head), None)

    def find_all(self, head: str) -> Iterator[SNode]:
        return (n for n in self.lists() if n.head == head)

    def where(self) -> str:
        return f"line {self.line}, column {self.column}"


class SpecctraError(ValueError):
    def __init__(self, message: str, line: int, column: int) -> None:
        super().__init__(f"{message} at line {line}, column {column}")
        self.reason, self.line, self.column = message, line, column


def parse_specctra(text: str) -> SNode:
    """The one list that a DSN or SES file holds."""
    quote: str | None = None
    stack: list[SNode] = []
    root: SNode | None = None
    pos, line, start_of_line = 0, 1, 0
    expect_head = False

    def place(at: int) -> tuple[int, int]:
        return line, at - start_of_line + 1

    while pos < len(text):
        char = text[pos]
        if char == "\n":
            line, start_of_line = line + 1, pos + 1
            pos += 1
            continue
        if char.isspace():
            pos += 1
            continue
        if char == "(":
            if root is not None and not stack:
                raise SpecctraError("text after the end", *place(pos))
            node = SNode("", line=line, column=pos - start_of_line + 1)
            if stack:
                stack[-1].items.append(node)
            stack.append(node)
            expect_head = True
            pos += 1
            continue
        if char == ")":
            if not stack:
                raise SpecctraError("unbalanced ')'", *place(pos))
            done = stack.pop()
            if expect_head or not done.head:
                raise SpecctraError("empty list", *place(pos))
            if not stack:
                root = done
            pos += 1
            continue
        if not stack:
            raise SpecctraError("text outside a list", *place(pos))
        current = stack[-1]
        if current.head == "string_quote" and not current.items and not expect_head:
            word, pos = char, pos + 1  # the quote character itself, written bare
            quote = word
        elif quote is not None and char == quote:
            end = text.find(quote, pos + 1)
            if end < 0:
                raise SpecctraError("unclosed string", *place(pos))
            word = text[pos + 1 : end]
            line += word.count("\n")
            pos = end + 1
        else:
            found = _BARE.match(text, pos)
            assert found is not None
            word, pos = found[0], found.end()
        if expect_head:
            current.head, expect_head = word, False
        else:
            current.items.append(word)
    if stack:
        raise SpecctraError("unclosed list", *place(len(text)))
    if root is None:
        raise SpecctraError("no list", 1, 1)
    return root


# Writing ----------------------------------------------------------------------------------------


def name(text: str) -> str:
    """A name as Specctra wants it: quoted when it has to be (A-RTE-15)."""
    if QUOTE in text:
        raise ValueError(f"{text!r} holds a quote character")
    needs = not text or text.startswith("#") or bool(_NEEDS_QUOTES.search(text))
    return f"{QUOTE}{text}{QUOTE}" if needs or "-" in text[1:] else text


def number(value: float, places: int = 1) -> str:
    """A number in one canonical form: at most ``places`` decimals, no trailing zeros, no -0."""
    if not math.isfinite(value):
        raise ValueError("not a finite number")
    exact = Decimal(repr(value)).quantize(Decimal(1).scaleb(-places), ROUND_HALF_EVEN)
    text = format(exact.normalize(), "f")
    return "0" if text in ("-0", "0") else text


class Out:
    """A list to write: a head and words that are already in their written form."""

    def __init__(self, head: str, items: Iterable[str | Out] = ()) -> None:
        self.head = head
        self.items: list[str | Out] = list(items)

    def add(self, *items: str | Out) -> Out:
        self.items.extend(items)
        return self


def write_specctra(root: Out) -> str:
    """Lists of words on one line; lists that hold lists over several lines."""
    lines: list[str] = []

    def emit(node: Out, depth: int) -> None:
        pad = "  " * depth
        if not any(isinstance(i, Out) for i in node.items):
            lines.append(f"{pad}({' '.join([node.head, *map(str, node.items)])})")
            return
        words = [i for i in node.items if isinstance(i, str)]
        lines.append(f"{pad}({' '.join([node.head, *words])}")
        for item in node.items:
            if isinstance(item, Out):
                emit(item, depth + 1)
        lines.append(f"{pad})")

    emit(root, 0)
    return "\n".join(lines) + "\n"


def bad_structure(message: str, node: SNode | None, what: str) -> OkmError:
    where = node.where() if node is not None else "the top"
    return OkmError(
        ErrorKind.INVALID_ARGUMENT,
        f"The {what} is not as expected: {message} ({where}).",
        reason="structure",
        field=what,
        rule=message,
        line=node.line if node else None,
        column=node.column if node else None,
    )
