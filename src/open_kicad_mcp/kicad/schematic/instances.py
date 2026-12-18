# SPDX-License-Identifier: Apache-2.0
"""Designators and the ``instances`` data of symbols (A-SCH-06, A-SCH-17)."""

from __future__ import annotations

import re
from collections import Counter, defaultdict
from collections.abc import Iterator, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from ...errors import ErrorKind, OkmError
from ..sexpr import Node, build
from .hierarchy import PARENT_LEVELS, Hierarchy, node_property

if TYPE_CHECKING:
    from .edit import SheetEdit

_NUMBER = re.compile(r"(\d*)\Z")


def split_reference(reference: str) -> tuple[str, str]:
    """``R12`` as ``R`` and ``12``; ``R?`` and ``R`` have no digits."""
    reference = reference.rstrip("?")
    match = _NUMBER.search(reference)
    digits = match[1] if match else ""
    return reference[: len(reference) - len(digits)], digits


def is_annotated(reference: str) -> bool:
    return not reference.endswith("?") and bool(split_reference(reference)[1])


@dataclass(frozen=True)
class SheetUses:
    """Where the design uses one sheet file, as instance data names it."""

    project: str
    paths: tuple[str, ...]


def owning_uses(edit: SheetEdit) -> SheetUses:
    """The uses of the sheet in its project. A sheet that its project does not reach is refused."""
    hierarchy = edit.hierarchy
    if hierarchy.project_file is None and (roots := _nearby_roots(edit)):
        raise OkmError(
            ErrorKind.CONFLICT,
            f"{edit.path.name} lies in a project whose root does not use it, so its symbols "
            "cannot be numbered.",
            reason="no_unique_project_owner",
            hint="Add it to the design with add_hierarchical_sheet, or move it out of the project.",
            path=str(edit.path),
            candidates=[str(r) for r in roots],
        )
    return SheetUses(
        hierarchy.project_name, tuple(use.uuid_path for use in hierarchy.uses(edit.path))
    )


def _nearby_roots(edit: SheetEdit) -> list[Path]:
    allowed = edit.ctx.settings.allowed_roots
    for folder in list(edit.path.parents)[: PARENT_LEVELS + 1]:
        if not any(folder.is_relative_to(root.resolve()) for root in allowed):
            break
        if projects := sorted(folder.glob("*.kicad_pro")):
            return [p.with_suffix(".kicad_sch") for p in projects]
    return []


def instance_entries(symbol: Node, project: str) -> list[tuple[str, Node]]:
    """The paths of a symbol in ``project``.

    KiCad renames projects without renaming these entries and goes by the path alone, so entries
    of other names count when the project has none.
    """
    instances = symbol.find("instances")
    projects = list(instances.find_all("project")) if instances is not None else []
    own = [p for p in projects if p.get(0) == project] or projects
    return [(path.get(0) or "", path) for p in own for path in p.find_all("path")]


def stale_symbols(sheet: Node, uses: SheetUses) -> list[dict[str, object]]:
    """Symbols whose instance data does not say exactly once what each use of the sheet needs."""
    wanted = Counter(uses.paths)
    stale: list[dict[str, object]] = []
    for symbol in sheet.find_all("symbol"):
        reference = node_property(symbol, "Reference")
        unit = symbol.value_of("unit") or "1"
        entries = instance_entries(symbol, uses.project)
        # Paths under another root belong to another design that shares the file.
        root = uses.paths[0].split("/")[1]
        if any(path.split("/")[1:2] == [root] for path, _ in entries):
            entries = [(p, n) for p, n in entries if p.split("/")[1:2] == [root]]
        good = Counter(path for path, _ in entries) == wanted and all(
            (node.value_of("unit") or "1") == unit
            and split_reference(node.value_of("reference") or "")[0]
            == split_reference(reference)[0]
            for _, node in entries
        )
        if not good:
            stale.append(
                {
                    "reference": reference,
                    "uuid": symbol.value_of("uuid"),
                    "observed_paths": [path for path, _ in entries],
                }
            )
    return stale


def check_instances(edit: SheetEdit) -> SheetUses:
    """What every tool that adds symbols runs first (C.6)."""
    uses = owning_uses(edit)
    stale = stale_symbols(edit.root, uses)
    if stale:
        names = ", ".join(str(s["reference"]) for s in stale[:5])
        raise OkmError(
            ErrorKind.STALE_TARGET,
            f"The instance data of {len(stale)} symbols does not match the design: {names}.",
            reason="stale_instance_metadata",
            hint="Run annotate_schematic, which adds missing entries, or save the design in KiCad.",
            path=str(edit.path),
            symbols=stale[:50],
            expected_paths=list(uses.paths),
        )
    return uses


def references(hierarchy: Hierarchy) -> Iterator[str]:
    """Every designator that the project uses, as fields and for each use of a sheet."""
    paths = {use.uuid_path for use in hierarchy.instances}
    for file in hierarchy.files.values():
        for symbol in file.root.find_all("symbol"):
            yield node_property(symbol, "Reference")
            instances = symbol.find("instances")
            for project in instances.find_all("project") if instances is not None else ():
                for path in project.find_all("path"):
                    if path.get(0) in paths:
                        yield path.value_of("reference") or ""


class Numbers:
    """The numbers in use, by prefix. Each number it gives out is in use from then on."""

    def __init__(self, used: Iterator[str] | Sequence[str] = ()) -> None:
        self._used: dict[str, set[int]] = defaultdict(set)
        for reference in used:
            self.reserve(reference)

    def reserve(self, reference: str) -> None:
        prefix, digits = split_reference(reference)
        if digits:
            self._used[prefix].add(int(digits))

    def release(self, reference: str) -> None:
        prefix, digits = split_reference(reference)
        if digits:
            self._used[prefix].discard(int(digits))

    def next(self, prefix: str, *, start: int = 1, end: int | None = None, width: int = 0) -> str:
        """The lowest free designator; ``#PWR01`` and the like get a leading zero."""
        number = start
        while number in self._used[prefix]:
            number += 1
        if end is not None and number > end:
            raise ValueError("no free number")
        self._used[prefix].add(number)
        return f"{prefix}0{number}" if prefix.startswith("#") else f"{prefix}{number:0{width}}"


def instance_data(uses: SheetUses, references: Sequence[str], unit: int) -> Node:
    """The ``instances`` list of a symbol, with one designator for each use."""
    entries = (
        build("path", path, build("reference", reference), build("unit", unit))
        for path, reference in zip(uses.paths, references, strict=True)
    )
    return build("instances", build("project", uses.project, *entries))


def references_for(
    edit: SheetEdit, uses: SheetUses, numbers: Numbers, reference: str, lib_id: str
) -> list[str]:
    """One designator per use: the given one, then those of its other units, then free numbers."""
    found = [reference]
    numbers.reserve(reference)
    if not is_annotated(reference):
        return found * len(uses.paths)
    partner = next(
        (
            s
            for s in edit.root.find_all("symbol")
            if node_property(s, "Reference") == reference and s.value_of("lib_id") == lib_id
        ),
        None,
    )
    known = {
        path: node.value_of("reference")
        for path, node in (instance_entries(partner, uses.project) if partner is not None else ())
    }
    prefix, digits = split_reference(reference)
    width = len(digits) if digits.startswith("0") else 0
    found.extend(known.get(path) or numbers.next(prefix, width=width) for path in uses.paths[1:])
    return found
