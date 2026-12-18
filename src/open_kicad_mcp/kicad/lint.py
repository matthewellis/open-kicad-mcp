# SPDX-License-Identifier: Apache-2.0
"""Structural checks of KiCad files, with the line and column of every fault (A-VER-15).

Unlike ``sexpr``, the scan goes on after a fault, so one run can report several.
"""

from __future__ import annotations

import re
from bisect import bisect_right
from collections import Counter
from collections.abc import Iterator, Mapping
from dataclasses import dataclass, field
from typing import Literal

from .sexpr import unquote

Severity = Literal["error", "warning"]

_TOKEN = re.compile(r'"(?:[^"\\]|\\.)*"|[()"]|[^\s()"]+', re.DOTALL)
_TABS = re.compile(r"^\t", re.MULTILINE)
_UNIT = re.compile(r"(.+)_\d+_\d+")
_FRAGMENTS = frozenset({"property", "effects", "hide", "at", "font", "justify"})


@dataclass(frozen=True)
class Issue:
    severity: Severity
    code: str
    message: str
    line: int
    column: int


@dataclass
class Form:
    """A list in the file. ``atoms`` holds its plain values after the name."""

    offset: int
    depth: int
    parent: Form | None
    name: str = ""
    atoms: list[str] = field(default_factory=list[str])
    children: list[Form] = field(default_factory=list["Form"])

    def all(self, *names: str) -> Iterator[Form]:
        return (c for c in self.children if c.name in names)

    def value(self, name: str) -> str | None:
        return next((c.atoms[0] for c in self.all(name) if c.atoms), None)


class Lint:
    """Issues and forms of one file."""

    def __init__(self, text: str, root_name: str) -> None:
        self.text = text
        self.issues: list[Issue] = []
        self.root: Form | None = None
        self._lines = [0, *(m.end() for m in re.finditer("\n", text))]
        self._scan()
        self._check_root(root_name)
        #: When False, the structure is broken and the content cannot be judged.
        self.structure_ok = not self.issues
        self._check_indentation()

    def add(self, severity: Severity, code: str, message: str, offset: int = 0) -> None:
        line, column = self.place(offset)
        self.issues.append(Issue(severity, code, message, line, column))

    def place(self, offset: int) -> tuple[int, int]:
        """Line and column of a character, both counted from 1."""
        line = bisect_right(self._lines, offset)
        return line, offset - self._lines[line - 1] + 1

    def _scan(self) -> None:
        current: Form | None = None
        for match in _TOKEN.finditer(self.text, 1 if self.text.startswith("﻿") else 0):
            token, offset = match[0], match.start()
            if token == ")" and current is None:
                self.add("error", "unbalanced_close", "A ')' closes nothing.", offset)
            elif current is None and self.root is not None:
                message = "There is text after the end of the file's only form."
                self.add("error", "trailing_content", message, offset)
                return
            elif token == '"':
                self.add("error", "unterminated_string", "This string never ends.", offset)
                break
            elif token == "(":
                form = Form(offset, 0 if current is None else current.depth + 1, current)
                if current is None:
                    self.root = form
                else:
                    current.children.append(form)
                current = form
            elif token == ")":
                assert current is not None
                current = current.parent
            elif current is None:
                self.add("error", "trailing_content", "There is text outside any form.", offset)
            elif not current.name and not current.atoms and not current.children:
                current.name = unquote(token)
            else:
                current.atoms.append(unquote(token))
        while current is not None:
            message = f"({current.name} ...) is never closed."
            self.add("error", "unclosed_form", message, current.offset)
            current = current.parent

    def _check_root(self, expected: str) -> None:
        if self.root is None:
            self.add("error", "empty_file", "The file holds no data.")
        elif self.root.name != expected:
            message = f"The file starts with ({self.root.name} ...), not ({expected} ...)."
            self.add("error", "wrong_root", message, self.root.offset)

    def _check_indentation(self) -> None:
        """KiCad indents by depth, so this finds parenthesis errors that cancel each other out."""
        if self.root is None or not _TABS.search(self.text):
            return
        for form in _walk(self.root):
            start = self._lines[bisect_right(self._lines, form.offset) - 1]
            indent = self.text[start : form.offset]
            if indent and not indent.strip("\t") and len(indent) != form.depth:
                message = (
                    f"({form.name} ...) is indented for depth {len(indent)} but its depth is "
                    f"{form.depth}. A parenthesis is probably missing or extra before it."
                )
                self.add("error", "indent_depth_mismatch", message, form.offset)
                return

    def orphans(self, parent: Form, names: frozenset[str] = _FRAGMENTS) -> None:
        for form in parent.all(*names):
            message = f"({form.name} ...) does not belong directly in ({parent.name} ...)."
            self.add("error", "orphan_fragment", message, form.offset)


def _walk(root: Form) -> Iterator[Form]:
    stack = [root]
    while stack:
        form = stack.pop()
        yield form
        stack.extend(reversed(form.children))


def check_schematic(lint: Lint, reachable: Mapping[str, set[str]]) -> int:
    """Check the content and return the number of placed symbols.

    ``reachable`` maps a project name to the sheet paths on which its hierarchy uses this file.
    """
    root = lint.root
    assert root is not None
    lint.orphans(root)
    for instances in root.all("sheet_instances"):
        for path in instances.children:
            misplaced = [path] if path.name != "path" else path.children
            for form in misplaced:
                if form.name != "page":
                    message = f"({form.name} ...) does not belong in sheet_instances."
                    lint.add("error", "item_in_sheet_instances", message, form.offset)
    symbols = list(root.all("symbol"))
    for symbol in symbols:
        shown = next(
            (
                p.atoms[1]
                for p in symbol.all("property")
                if len(p.atoms) > 1 and p.atoms[0] == "Reference"
            ),
            None,
        )
        used = {
            path.value("reference")
            for block in symbol.all("instances")
            for project in block.all("project")
            for path in project.all("path")
            if path.atoms and path.atoms[0] in reachable.get(next(iter(project.atoms), ""), ())
        }
        if shown is not None and used and shown not in used:
            names = ", ".join(sorted(str(u) for u in used))
            message = f"The Reference field says {shown}, but the design uses {names}."
            lint.add("warning", "reference_mismatch", message, symbol.offset)
    if symbols and not any(root.all("lib_symbols")):
        message = "Symbols are placed, but the file has no lib_symbols section."
        lint.add("warning", "missing_lib_symbols", message, root.offset)
    return len(symbols)


def check_symbol_library(lint: Lint) -> int:
    """Check the content and return the number of top-level symbols."""
    root = lint.root
    assert root is not None
    lint.orphans(root)
    symbols = list(root.all("symbol"))
    names = Counter(s.atoms[0] for s in symbols if s.atoms)
    seen: set[str] = set()
    for symbol in symbols:
        lint.orphans(symbol, _FRAGMENTS - {"property"})
        name = symbol.atoms[0] if symbol.atoms else ""
        if not name:
            lint.add("error", "unnamed_symbol", "A symbol has no name.", symbol.offset)
            continue
        if name in seen:
            message = f"The library already has a symbol named {name}. KiCad keeps one of them."
            lint.add("warning", "duplicate_symbol", message, symbol.offset)
        seen.add(name)
        unit = _UNIT.fullmatch(name)
        if unit and unit[1] in names:
            message = f"{name} looks like a unit of {unit[1]} that is outside it."
            lint.add("warning", "escaped_unit", message, symbol.offset)
        for child in symbol.all("symbol"):
            child_name = child.atoms[0] if child.atoms else ""
            if not child_name.startswith(f"{name}_"):
                message = f"The unit {child_name!r} must have a name that starts with {name}_."
                lint.add("error", "unit_name_mismatch", message, child.offset)
    return len(symbols)
