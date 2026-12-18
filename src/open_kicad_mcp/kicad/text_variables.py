# SPDX-License-Identifier: Apache-2.0
"""Text variables, ``${NAME}`` and ``${REF:FIELD}``, as KiCad displays them (A-INV-PRJ-02).

KiCad's own names win over project variables of the same name, as in the text that kicad-cli
plots. Path variables such as ``${KIPRJMOD}`` are not text variables: KiCad shows them as they are.
"""

from __future__ import annotations

import re
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

from .expressions import ExpressionError, evaluate
from .git import Git
from .libraries import split_lib_id
from .schematic import SheetInstance
from .schematic.hierarchy import node_property, unescape
from .sexpr import Node

MAX_DEPTH = 10
MAX_EXPANSIONS = 2000
MAX_LENGTH = 1 << 20
COMMENTS = tuple(f"COMMENT{n}" for n in range(1, 10))
TITLE_BLOCK = {"TITLE": "title", "ISSUE_DATE": "date", "REVISION": "rev", "COMPANY": "company"}
#: Names that KiCad fills in itself, so a project cannot define them.
SYSTEM_VARIABLES = frozenset(
    {
        *TITLE_BLOCK,
        *COMMENTS,
        "#",
        "##",
        "CURRENT_DATE",
        "CURRENT_TIME_HH_MM_SS",
        "CURRENT_TIME_LOCALE",
        "FILENAME",
        "FILEPATH",
        "KICAD_VERSION",
        "LAYER",
        "PAPER",
        "PROJECTNAME",
        "SHEETFILE",
        "SHEETNAME",
        "SHEETPATH",
        "VARIANT",
        "VARIANT_DESC",
        "VCSHASH",
        "VCSSHORTHASH",
    }
)

#: A value and where it came from: system, project, sheet, symbol, override or variant.
Found = tuple[str, str]
#: Looks a name up in one context, for example the fields of one symbol.
Lookup = Callable[[str], Found | None]


@dataclass
class Expansion:
    expanded: str = ""
    unresolved: dict[str, None] = field(default_factory=dict[str, None])
    errors: list[dict[str, str]] = field(default_factory=list[dict[str, str]])
    sources: dict[str, str] = field(default_factory=dict[str, str])
    count: int = 0

    def fail(self, expression: str, message: str) -> None:
        entry = {"expression": expression, "message": message}
        if entry not in self.errors:
            self.errors.append(entry)


@dataclass(frozen=True)
class Expander:
    """Expands texts in one context. Lookups are tried in order."""

    lookups: Sequence[Lookup]
    #: The fields of a symbol or footprint by reference, for ``${REF:FIELD}``.
    part: Callable[[str], Lookup | None]
    expressions: bool
    git: Git | None = None
    #: The KiCad release whose expression rules apply; None for the newest.
    release: tuple[int, ...] | None = None

    def expand(self, text: str) -> Expansion:
        result = Expansion()
        original = text
        try:
            text = self._variables(text, self.lookups, result, ())
            if self.expressions:
                text = self._expressions(text, result)
        except RecursionError:
            result.fail(original[:80], "not expanded: the text is nested too deeply")
            text = original
        # An escaped marker is shown without its backslash.
        result.expanded = re.sub(r"\\([$@]\{)", r"\1", text)
        return result

    def _variables(
        self, text: str, lookups: Sequence[Lookup], result: Expansion, trail: tuple[str, ...]
    ) -> str:
        out: list[str] = []
        position = 0
        for start, end in _spans(text, "$"):
            out.append(text[position:start])
            position = end
            # KiCad expands a name that is itself built from variables from the inside out.
            name = self._variables(text[start + 2 : end - 1], lookups, result, trail)
            out.append(self._value(name, lookups, result, trail))
        return "".join(out) + text[position:]

    def _value(
        self, name: str, lookups: Sequence[Lookup], result: Expansion, trail: tuple[str, ...]
    ) -> str:
        verbatim = f"${{{name}}}"
        reference, colon, key = name.partition(":")
        if colon:
            part = self.part(reference)
            lookups = () if part is None else (part, *self.lookups)
            found = part(key) if part else None
        else:
            found = next((f for lookup in lookups if (f := lookup(name)) is not None), None)
        if found is None:
            result.unresolved[name] = None
            return verbatim
        result.count += 1
        problem = None
        if name in trail:
            problem = "the variable refers to itself"
        elif len(trail) >= MAX_DEPTH or result.count > MAX_EXPANSIONS:
            problem = "there are too many levels of variables"
        if problem:
            result.fail(verbatim, f"not expanded: {problem}")
            return verbatim
        value, source = found
        result.sources[name] = source
        value = self._variables(value, lookups, result, (*trail, name))
        if len(value) > MAX_LENGTH:
            result.fail(verbatim, "not expanded: the value is too long")
            return verbatim
        return value

    def _expressions(self, text: str, result: Expansion) -> str:
        out: list[str] = []
        position = 0
        for start, end in _spans(text, "@"):
            out.append(text[position:start])
            position = end
            inner = re.sub(
                r'"(?:[^"\\]|\\.)*"|\'(?:[^\'\\]|\\.)*\'',
                lambda m: self._expressions(m[0], result),  # only texts can hold another one
                text[start + 2 : end - 1],
                flags=re.DOTALL,
            )
            try:
                out.append(evaluate(inner, git=self.git, release=self.release))
            except ExpressionError as exc:
                out.append(text[start:end])
                result.fail(text[start:end], str(exc))
        return "".join(out) + text[position:]


def _spans(text: str, marker: str) -> list[tuple[int, int]]:
    """The outermost ``$" + "{...}`` or ``@{...}`` parts that are closed and not escaped."""
    found: list[tuple[int, int]] = []
    position = 0
    while (start := text.find(marker + "{", position)) >= 0:
        position = start + 2
        if start and text[start - 1] == "\\":
            continue
        depth, quote, at = 1, "", position
        while at < len(text) and depth:
            char = text[at]
            if marker == "@" and char == "\\":
                at += 1
            elif quote:
                quote = "" if char == quote else quote
            elif marker == "@" and char in "\"'":
                quote = char
            else:
                depth += (char == "{") - (char == "}")
            at += 1
        if depth == 0:
            found.append((start, at))
            position = at
    return found


# Contexts ---------------------------------------------------------------------------------------


def mapping(values: Mapping[str, str], source: str) -> Lookup:
    return lambda name: (values[name], source) if name in values else None


def document(path: Path, project: str, git: Git | None) -> Lookup:
    """Names that depend on the project and the moment. ``git`` is None before KiCad 10."""

    def find(name: str) -> Found | None:
        value: str | None = None
        match name:
            case "PROJECTNAME":
                value = project
            case "FILENAME":
                value = path.name
            case "FILEPATH":
                value = str(path)
            case "CURRENT_DATE":
                # KiCad shows the local date.
                value = datetime.now().astimezone().date().isoformat()
            case "CURRENT_TIME_HH_MM_SS":
                value = time.strftime("%Hh%Mm%Ss")
            case "CURRENT_TIME_LOCALE":
                value = time.strftime("%X")
            case "VCSHASH" | "VCSSHORTHASH" if git and git.available:
                commit = git.run("rev-parse", "HEAD")
                value = (commit if name == "VCSHASH" else commit[:8]) if commit else "no hash"
            case _ if name.startswith(("ERC_ERROR ", "ERC_WARNING ", "DRC_ERROR ", "DRC_WARNING ")):
                value = ""  # KiCad shows only the text after the marker
            case _:
                pass
        return None if value is None else (value, "system")

    return find


def title_block(root: Node) -> Lookup:
    """The fields of the drawing sheet. Empty ones expand to nothing."""
    values = dict.fromkeys((*TITLE_BLOCK, *COMMENTS), "")
    if (block := root.find("title_block")) is not None:
        for name, head in TITLE_BLOCK.items():
            values[name] = block.value_of(head) or ""
        for comment in block.find_all("comment"):
            values[f"COMMENT{comment.get(0)}"] = comment.get(1) or ""
    return mapping(values, "sheet")


def sheet(instance: SheetInstance, count: int, root_name: str) -> Lookup:
    box = instance.box
    values = {
        "SHEETNAME": unescape(node_property(box, "Sheetname")) if box else root_name,
        "SHEETPATH": instance.sheet_path,
        "SHEETFILE": instance.path.name,
        "#": instance.page or "",
        "##": str(count),
    }
    fields = mapping(_fields(box), "sheet") if box else None
    built_in = mapping(values, "sheet")
    return lambda name: built_in(name) or (fields(name.upper()) if fields else None)


_FLAGS = {
    "DNP": ("dnp", "yes", "DNP"),
    "EXCLUDE_FROM_BOM": ("in_bom", "no", "Excluded from BOM"),
    "EXCLUDE_FROM_BOARD": ("on_board", "no", "Excluded from board"),
    "EXCLUDE_FROM_SIM": ("exclude_from_sim", "yes", "Excluded from simulation"),
}


def part(node: Node, *, reference: str, unit: int = 1, library: Node | None = None) -> Lookup:
    """Fields and attributes of a placed symbol or a footprint. Names ignore case."""
    values = _fields(node)
    values["REFERENCE"] = values["SHORT_REFERENCE"] = reference
    letters = ""
    while unit > 0:
        unit, rest = divmod(unit - 1, 26)
        letters = chr(ord("A") + rest) + letters
    values["UNIT"] = letters
    names = {"SYMBOL": node.value_of("lib_id"), "FOOTPRINT": values.get("FOOTPRINT")}
    if node.head == "footprint":
        names = {"FOOTPRINT": node.get(0)}
    for kind, lib_id in names.items():
        nickname, name = split_lib_id(lib_id or "") or ("", lib_id or "")
        values |= {f"{kind}_LIBRARY": nickname, f"{kind}_NAME": name}
    for name, (head, marked, text) in _FLAGS.items():
        values[name] = text if node.value_of(head) == marked else ""
    if library is not None:
        fields = _fields(library)
        values["SYMBOL_DESCRIPTION"] = fields.get("DESCRIPTION", "")
        values["SYMBOL_KEYWORDS"] = fields.get("KI_KEYWORDS", "")
    return lambda name: (values[name.upper()], "symbol") if name.upper() in values else None


def _fields(node: Node) -> dict[str, str]:
    return {(p.get(0) or "").upper(): p.get(1) or "" for p in node.find_all("property")}
