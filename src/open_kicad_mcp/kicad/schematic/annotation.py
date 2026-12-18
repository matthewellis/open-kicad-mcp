# SPDX-License-Identifier: Apache-2.0
"""Numbering designators as KiCad's Annotate does (A-SCH-16, A-INV-SCH-18)."""

from __future__ import annotations

import re
from collections import defaultdict
from collections.abc import Collection, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Literal

from ...errors import ErrorKind, OkmError
from ..sexpr import Node, build
from .embedding import unit_count
from .fields import definition_of, set_reference_field, unit_number
from .hierarchy import Hierarchy, SheetFile, node_property
from .instances import Numbers, instance_entries, is_annotated, references, split_reference
from .symbols import Point, node_point

if TYPE_CHECKING:
    from .edit import DesignEdit

_PREFIX = re.compile(r"#?[A-Za-z]+\Z")


@dataclass(frozen=True)
class Options:
    clear: bool = False
    include_power: bool = False
    order: Literal["x", "y"] = "x"
    #: 0 takes the first free number; 100 and 1000 start at the page number times that.
    page_block: int = 0
    start: int = 1
    only_unannotated: bool = True
    allow_reuse: bool = False
    resolve_duplicates: bool = False
    reannotate: Mapping[str, str] = field(default_factory=dict[str, str])


@dataclass(eq=False)
class Placed:
    """One placed unit in one use of its sheet."""

    file: Path
    path: str
    page: int
    node: Node
    reference: str
    unit: int
    at: Point
    part: tuple[str, str]
    units: int
    default_prefix: str
    in_scope: bool

    @property
    def is_power(self) -> bool:
        return self.prefix.startswith("#")

    @property
    def open(self) -> bool:
        return self.reference.endswith("?") or not self.reference

    @property
    def prefix(self) -> str:
        return split_reference(self.reference)[0] or self.default_prefix


@dataclass(frozen=True)
class Assignment:
    old: str
    new: str
    placed: Placed


@dataclass(frozen=True)
class Shared:
    """A designator that several parts have, or one that could not be given."""

    reference: str
    placed: tuple[Placed, ...]
    reason: str = "duplicate_reference"


@dataclass
class Annotation:
    assigned: list[Assignment] = field(default_factory=list[Assignment])
    open_before: int = 0
    duplicates: list[Shared] = field(default_factory=list[Shared])
    unresolved: list[Shared] = field(default_factory=list[Shared])
    renumbered: int = 0


def annotate(
    design: DesignEdit, hierarchy: Hierarchy, files: list[Path], options: Options
) -> Annotation:
    """Number the symbols on ``files``. Numbers used anywhere in the design are avoided."""
    result = Annotation()
    numbers = Numbers(references(hierarchy))
    before = {
        (id(p.node), p.path): p.reference for p in _read(design, hierarchy, files) if p.in_scope
    }
    _add_missing_entries(design, hierarchy, files, numbers)
    placed = _read(design, hierarchy, files)
    scope = [p for p in placed if p.in_scope]
    result.open_before = sum(p.open for p in scope)
    if options.clear:
        for p in scope:
            if not p.open and (options.include_power or not p.is_power):
                p.reference = f"{p.prefix}?"
    else:
        _number(result, placed, scope, numbers, options)
    _write(scope, hierarchy)
    for p in scope:
        old = before.get((id(p.node), p.path), node_property(p.node, "Reference"))
        if p.reference != old:
            result.assigned.append(Assignment(old, p.reference, p))
    return result


def duplicates(placed: list[Placed]) -> list[Shared]:
    """Designators that distinct parts share. Units of one part share one by design."""
    by_reference: dict[str, list[Placed]] = defaultdict(list)
    for p in placed:
        if is_annotated(p.reference) and not p.is_power:
            by_reference[p.reference].append(p)
    return [Shared(r, tuple(ps)) for r, ps in by_reference.items() if not _one_part(ps)]


def _one_part(placed: list[Placed]) -> bool:
    return len({p.part for p in placed}) == 1 and len({p.unit for p in placed}) == len(placed)


def read_design(
    hierarchy: Hierarchy,
    changed: Mapping[Path, SheetFile] | None = None,
    scope: Collection[Path] | None = None,
) -> list[Placed]:
    """Every placed unit of a design, with some sheets as they are after a change."""
    files = {**hierarchy.files, **(changed or {})}
    roots = {p: f.root for p, f in files.items()}
    return _rows(hierarchy, roots, set(files if scope is None else scope))


def _read(design: DesignEdit, hierarchy: Hierarchy, files: list[Path]) -> list[Placed]:
    roots = {p: f.root for p, f in hierarchy.files.items()}
    roots |= {p: design.sheet(p).root for p in files}
    return _rows(hierarchy, roots, set(files))


def _rows(hierarchy: Hierarchy, roots: Mapping[Path, Node], scope: set[Path]) -> list[Placed]:
    rows: list[Placed] = []
    for index, use in enumerate(hierarchy.instances):
        digits = re.match(r"\d+", use.page)
        page = int(digits[0]) if digits else index + 1
        root = roots[use.path]
        for node in root.find_all("symbol"):
            entries = dict(instance_entries(node, hierarchy.project_name))
            entry = entries.get(use.uuid_path)
            field_text = node_property(node, "Reference")
            found = definition_of(root, node)
            library = node_property(found, "Reference") if found is not None else ""
            rows.append(
                Placed(
                    file=use.path,
                    path=use.uuid_path,
                    page=page,
                    node=node,
                    reference=(entry.value_of("reference") if entry is not None else None)
                    or field_text,
                    unit=unit_number(node),
                    at=node_point(node.find("at")),
                    part=(node.value_of("lib_id") or "", node_property(node, "Value")),
                    units=unit_count(found) if found is not None else 1,
                    default_prefix=library.rstrip("?") or "U",
                    in_scope=use.path in scope,
                )
            )
    return rows


# Missing entries (A-SCH-06 step 5) --------------------------------------------------------------


def _add_missing_entries(
    design: DesignEdit, hierarchy: Hierarchy, files: list[Path], numbers: Numbers
) -> None:
    given: dict[tuple[str, str, str], str] = {}
    for file in files:
        paths = [u.uuid_path for u in hierarchy.uses(file)]
        symbols = list(design.sheet(file).root.find_all("symbol"))
        known = [dict(instance_entries(s, hierarchy.project_name)) for s in symbols]
        for symbol, entries in zip(symbols, known, strict=True):
            for path, entry in entries.items():
                key = (node_property(symbol, "Reference"), symbol.value_of("lib_id") or "", path)
                given.setdefault(key, entry.value_of("reference") or "")
        for symbol, entries in zip(symbols, known, strict=True):
            missing = [p for p in paths if p not in entries]
            if not missing:
                continue
            real = [p for p in paths if p in entries]
            stored = node_property(symbol, "Reference")
            source = (entries[real[0]].value_of("reference") if real else None) or stored
            project = _project_node(symbol, hierarchy.project_name, entries, paths)
            for i, path in enumerate(missing):
                key = (stored, symbol.value_of("lib_id") or "", path)
                reference = source
                if is_annotated(source) and (real or i):
                    prefix, digits = split_reference(source)
                    width = len(digits) if digits.startswith("0") else 0
                    reference = given.get(key) or numbers.next(prefix, width=width)
                given[key] = reference
                unit = build("unit", unit_number(symbol))
                project.append(build("path", path, build("reference", reference), unit))


def _project_node(symbol: Node, name: str, entries: Mapping[str, Node], paths: list[str]) -> Node:
    """The project's list in the instance data, with the entries KiCad finds under old names."""
    instances = symbol.find("instances") or symbol.append(build("instances"))
    for project in instances.find_all("project"):
        if project.get(0) == name:
            return project
    kept = (entries[p].copy() for p in paths if p in entries)
    return instances.append(build("project", name, *kept))


# Numbering --------------------------------------------------------------------------------------


def _number(
    result: Annotation,
    placed: list[Placed],
    scope: list[Placed],
    numbers: Numbers,
    options: Options,
) -> None:
    result.duplicates = [d for d in duplicates(placed) if any(p.in_scope for p in d.placed)]
    groups: list[list[Placed]] = []
    for old, prefix in options.reannotate.items():
        if not _PREFIX.match(prefix):
            raise OkmError(
                ErrorKind.INVALID_ARGUMENT,
                f"{prefix!r} is not a designator prefix: letters, with # in front if needed.",
                field="reannotate",
                reason="bad_prefix",
            )
        members = [p for p in scope if p.reference == old]
        if not members:
            raise OkmError(
                ErrorKind.NOT_FOUND,
                f"There is no {old} in the scope.",
                what="reference",
                name=old,
            )
        result.renumbered += 1
        numbers.release(old)
        for p in members:
            p.reference = f"{prefix}?"
    if options.resolve_duplicates:
        for shared in result.duplicates:
            _split_shared(shared, groups)
    else:
        result.unresolved += result.duplicates
    if not options.only_unannotated:
        # Units that belong together stay together.
        by_part: dict[tuple[str, str, tuple[str, str]], list[Placed]] = defaultdict(list)
        for p in scope:
            if not p.open and not any(p in g for g in groups):
                by_part[(p.path, p.reference, p.part)].append(p)
        for (_, reference, _), members in by_part.items():
            if options.allow_reuse:
                numbers.release(reference)
            for p in members:
                p.reference = f"{p.prefix}?"
            groups.append(members)

    def key(p: Placed) -> tuple[int, int, int]:
        (x, y) = p.at
        return (x, y, p.unit) if options.order == "x" else (y, x, p.unit)

    taken = {id(p) for g in groups for p in g}
    by_path: dict[str, list[Placed]] = {}
    for p in scope:
        members = by_path.setdefault(p.path, [])
        if p.open and id(p) not in taken:
            members.append(p)
    for path, members in by_path.items():
        packages = [g for g in groups if g[0].path == path]
        packages += _packages(sorted(members, key=key))
        for package in sorted(packages, key=lambda g: min(key(p) for p in g)):
            first = package[0]
            start, end = options.start, None
            if options.page_block:
                start = first.page * options.page_block + 1
                end = start + options.page_block - 2
            try:
                reference = numbers.next(first.prefix, start=start, end=end)
            except ValueError:
                result.unresolved.append(
                    Shared(first.reference, tuple(package), "sheet_block_full")
                )
                continue
            for p in package:
                p.reference = reference


def _packages(members: list[Placed]) -> list[list[Placed]]:
    """Units of one kind of part fill packages in order."""
    packages: list[list[Placed]] = []
    for p in members:
        home = next(
            (
                g
                for g in packages
                if p.units > 1
                and (g[0].part, g[0].prefix) == (p.part, p.prefix)
                and all(q.unit != p.unit for q in g)
            ),
            None,
        )
        if home is None:
            packages.append([p])
        else:
            home.append(p)
    return packages


def _split_shared(shared: Shared, groups: list[list[Placed]]) -> None:
    """The leftmost part keeps the designator, after parts outside the scope. Others lose it."""
    order = sorted(shared.placed, key=lambda p: (p.in_scope, p.at))
    parts: list[list[Placed]] = []
    for p in order:
        home = next(
            (g for g in parts if g[0].part == p.part and all(q.unit != p.unit for q in g)), None
        )
        if home is None:
            parts.append([p])
        else:
            home.append(p)
    for part in parts[1:]:
        by_path: dict[str, list[Placed]] = defaultdict(list)
        for p in part:
            if p.in_scope:
                p.reference = f"{p.prefix}?"
                by_path[p.path].append(p)
        groups.extend(by_path.values())


def _write(scope: list[Placed], hierarchy: Hierarchy) -> None:
    done: set[int] = set()
    for p in scope:  # in page order, so the first use of a sheet comes first
        entry = dict(instance_entries(p.node, hierarchy.project_name)).get(p.path)
        if entry is not None and entry.value_of("reference") != p.reference:
            entry.set_child("reference", p.reference)
        if id(p.node) not in done:
            done.add(id(p.node))
            set_reference_field(p.node, p.reference)
