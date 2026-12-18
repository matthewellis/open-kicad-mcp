# SPDX-License-Identifier: Apache-2.0
"""What changes inside child sheets when a sheet box comes or goes (A-SCH-68, A-SCH-70).

A sheet file can be used many times, and its symbols and boxes hold one entry for each use: the
designator or the page number. Uses are known by their path of box UUIDs from the root sheet.
"""

from __future__ import annotations

import os
from collections import defaultdict
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import TYPE_CHECKING

from ...errors import ErrorKind, OkmError
from ..documents import new_uuid
from ..sexpr import Document, Node, build, sym
from ..spelling import on_disk as on_disk
from ..spelling import same_file as same_file
from .embedding import find_property, relaid
from .hierarchy import Hierarchy, SheetInstance, node_property, walk_hierarchy
from .instances import Numbers, is_annotated, references, split_reference

if TYPE_CHECKING:
    from .edit import DesignEdit, SheetEdit


# Files ------------------------------------------------------------------------------------------


def file_property(parent: Path, child: Path) -> str:
    """The text of ``Sheetfile``: relative to the parent's folder, with forward slashes."""
    return Path(os.path.relpath(child, parent.parent)).as_posix()


def child_tree(parent: Path, child: Path, allowed_roots: Sequence[Path]) -> Hierarchy:
    """Every sheet below ``child``, which ``parent`` is about to use.

    Refused when that would put a sheet inside itself. If any file of the tree holds the parent,
    directly or through others, the parent is among the files found here. A file that cannot be
    read could hold it too, so that is refused as well.
    """
    if same_file(parent, child):
        raise cycle_error(parent, child)
    tree = walk_hierarchy(child, allowed_roots=allowed_roots)
    looped = any(p.kind == "sheet_cycle" for p in tree.problems)
    if looped or any(same_file(parent, file) for file in tree.files):
        raise cycle_error(parent, child)
    hidden = [p for p in tree.problems if p.kind in ("sheet_unreadable", "sheet_path_not_allowed")]
    if hidden:
        raise OkmError(
            ErrorKind.PLAN_BLOCKED,
            f"Not all sheets below {child.name} can be read, so it may contain {parent.name}. "
            f"{hidden[0].message}.",
            reason="child_tree_unreadable",
            reasons=[{"code": p.kind, "message": p.message} for p in hidden],
        )
    return tree


def cycle_error(parent: Path, child: Path) -> OkmError:
    return OkmError(
        ErrorKind.PLAN_BLOCKED,
        f"{child.name} is or contains {parent.name}, so a sheet would contain itself. "
        "Nothing was written.",
        reason="hierarchy_cycle",
        path=str(child),
        reasons=[{"code": "hierarchy_cycle", "parent": str(parent), "child": str(child)}],
    )


def depth_first(design: Hierarchy) -> Iterator[SheetInstance]:
    """Every use of every sheet, children in the order of their boxes in the file."""
    children: dict[str, list[SheetInstance]] = defaultdict(list)
    for use in design.instances:
        if use.parent is not None:
            children[use.parent].append(use)
    stack = [use for use in design.instances if use.parent is None]
    while stack:
        use = stack.pop()
        yield use
        order = {id(box): i for i, box in enumerate(use.root.find_all("sheet"))}
        below = sorted(children[use.uuid_path], key=lambda u: order[id(u.box)])
        stack.extend(reversed(below))


# Entries ----------------------------------------------------------------------------------------


def entries_of(item: Node) -> Iterator[tuple[str, Node, Node]]:
    """Path, entry and project list of all instance data of a symbol or box."""
    for data in item.find_all("instances"):
        for project in data.find_all("project"):
            for entry in project.find_all("path"):
                yield entry.get(0) or "", entry, project


def entry_at(item: Node, path: str, project: str = "") -> Node | None:
    """The entry for one use. Projects get renamed, so any project counts after this one."""
    found = [(p.get(0) != project, entry) for at, entry, p in entries_of(item) if at == path]
    return min(found, key=lambda f: f[0])[1] if found else None


def _reference_in(symbol: Node, path: str, project: str) -> str:
    entry = entry_at(symbol, path, project)
    stored = entry.value_of("reference") if entry is not None else None
    return stored or node_property(symbol, "Reference")


def _add_entry(item: Node, project: str, entry: Node) -> None:
    """Add an entry beside those of the same design, even if the project had another name then."""
    root = (entry.get(0) or "").split("/")[1]
    for path, _, beside in entries_of(item):
        if path.split("/")[1:2] == [root]:
            beside.append(entry)
            return
    data = item.find("instances") or item.append(build("instances"))
    named = next((p for p in data.find_all("project") if p.get(0) == project), None)
    (named or data.append(build("project", project))).append(entry)


def _drop_entries(item: Node, unwanted: Sequence[str]) -> int:
    """Remove the entries at or below these paths, and lists that this leaves empty."""
    count = 0
    for path, entry, project in list(entries_of(item)):
        if below(path, unwanted):
            project.remove(entry)
            count += 1
            data = project.parent
            if project.find("path") is None and data is not None:
                data.remove(project)
                if data.find("project") is None:
                    item.remove(data)
    return count


def below(path: str, prefixes: Sequence[str]) -> bool:
    """Whether a use is one of these or lies inside one."""
    return any(path == p or path.startswith(f"{p}/") for p in prefixes)


def set_page(box: Node, project: str, parent: str, page: str) -> bool:
    """Set the page number of a box in one use of its sheet. False if it was that already."""
    entry = entry_at(box, parent, project)
    if entry is None:
        _add_entry(box, project, build("path", parent, build("page", page)))
        return True
    if entry.value_of("page") == page:
        return False
    entry.set_child("page", page)
    return True


def next_page(design: Hierarchy) -> int:
    numbers = [int(i.page) for i in design.instances if i.page.isascii() and i.page.isdigit()]
    return max([1, *numbers]) + 1


# New uses ---------------------------------------------------------------------------------------


@dataclass(frozen=True)
class ReferenceChange:
    sheet_file: Path
    symbol_uuid: str
    sheet_instance_path: str
    reference: str


@dataclass(frozen=True)
class NewPage:
    sheet_instance_path: str
    page: str


@dataclass(frozen=True)
class _Use:
    """One new use of a file below the new box."""

    file: Path
    path: str
    #: Which use of the parent it belongs to.
    round: int
    #: The path below the new box, as the files on disk have it.
    suffix: str
    #: The use and the file that hold its box; None for the child of the new box itself.
    parent: str | None = None
    parent_file: Path | None = None


@dataclass(frozen=True)
class _Wish:
    """An entry that a symbol needs, before numbers are given out."""

    use: _Use
    symbol: Node
    #: The designator to keep, or to find the next free number for.
    reference: str
    kept: bool
    #: An existing entry of this design, whose variant data the new use gets too.
    model: Node | None


@dataclass
class Linker:
    """Gives every symbol and box below a new sheet box its entries for the new uses.

    ``design`` is the saved design, without the new box.
    """

    edit: DesignEdit
    design: Hierarchy
    #: Uses that the same edit takes away. Their designators are free again.
    gone: Sequence[str] = ()
    changes: list[ReferenceChange] = field(default_factory=list[ReferenceChange])
    #: Designators that were kept although the design has them already.
    clashes: list[str] = field(default_factory=list[str])

    def __post_init__(self) -> None:
        uses = tuple(u for u in self.design.instances if not below(u.uuid_path, self.gone))
        left = replace(self.design, instances=uses, files={u.path: u.file for u in uses})
        self._numbers = Numbers(tuple(r for r in references(left) if is_annotated(r)))
        # Only what the parts are called: the field of a symbol can hold the name from a lost use.
        self._used = {
            reference
            for use in uses
            for symbol in use.root.find_all("symbol")
            if is_annotated(reference := _reference_in(symbol, use.uuid_path, self.project))
        }
        self._page = next_page(self.design)
        self._real = {use.uuid_path for use in uses}

    @property
    def project(self) -> str:
        return self.design.project_name

    def number_pages(self, box: Node, parents: Sequence[str]) -> list[NewPage]:
        """Number a new box in each use of its sheet."""
        found: list[NewPage] = []
        for parent in parents:
            page = self._next_page()
            set_page(box, self.project, parent, page)
            found.append(NewPage(f"{parent}/{box.value_of('uuid')}", page))
        return found

    def _next_page(self) -> str:
        self._page += 1
        return str(self._page - 1)

    def link(
        self,
        tree: Hierarchy,
        parents: Sequence[str],
        box: str,
        *,
        model: str | None = None,
        copy: Copy | None = None,
    ) -> None:
        """Add the entries below a box that shows ``tree``, for each use of the box's sheet.

        Symbols that no design used keep their designators in the first use. All others get the
        next free numbers, and the units of a part stay together. ``model`` is the path of an
        existing use of the tree's root, whose designators tell which units belong together.
        With ``copy`` the root of the tree is a new file, and nothing keeps its designator.
        """
        uses = list(self._uses(tree, parents, box, copy))
        files: dict[Path, list[_Use]] = defaultdict(list)
        for use in uses:
            files[use.file].append(use)
        models = [p for p in (model, f"/{tree.root.uuid}") if p is not None]
        wishes = [
            wish
            for file, here in files.items()
            for symbol in self._sheet(file).root.find_all("symbol")
            for wish in self._wishes(symbol, here, models, keep=copy is None)
        ]
        for wish in wishes:
            if wish.kept and is_annotated(wish.reference):
                self._numbers.reserve(wish.reference)
                if wish.reference in self._used and not wish.reference.startswith("#"):
                    self.clashes.append(wish.reference)
        if copy is not None:
            for symbol in copy.document.root.find_all("symbol"):
                for data in list(symbol.find_all("instances")):
                    symbol.remove(data)
        self._grant(wishes, copy)
        for use in uses:
            if use.parent_file is not None:
                self._add_page(use)

    def _uses(
        self, tree: Hierarchy, parents: Sequence[str], box: str, copy: Copy | None
    ) -> Iterator[_Use]:
        start = len(tree.instances[0].uuid_path)
        files = {i.uuid_path: i.path for i in tree.instances}

        def actual(file: Path) -> Path:
            return copy.path if copy is not None and file == tree.root.path else file

        for number, parent in enumerate(parents):
            for sheet in depth_first(tree):
                suffix = sheet.uuid_path[start:]
                segments = suffix.split("/")[1:]
                if copy is not None and segments:
                    segments[0] = copy.uuids.get(segments[0], segments[0])
                path, file = "/".join([parent, box, *segments]), actual(sheet.path)
                if sheet.parent is None:
                    yield _Use(file, path, number, suffix)
                else:
                    above = actual(files[sheet.parent])
                    yield _Use(file, path, number, suffix, path.rpartition("/")[0], above)

    def _sheet(self, file: Path) -> SheetEdit:
        return open_for_entries(self.edit, file)

    def _wishes(
        self, symbol: Node, uses: Sequence[_Use], models: Sequence[str], *, keep: bool
    ) -> Iterator[_Wish]:
        entries = {path: entry for path, entry, _ in entries_of(symbol)}
        stored = node_property(symbol, "Reference")
        if not is_annotated(stored):
            known = (e.value_of("reference") or "" for e in entries.values())
            stored = next((r for r in known if is_annotated(r)), stored)
        keep = keep and not any(path in self._real for path in entries)
        kept: set[str] = set()
        for use in uses:
            path = next((p + use.suffix for p in models if p + use.suffix in entries), None)
            model = None if path is None else entries[path]
            reference = (model.value_of("reference") if model is not None else None) or stored
            stays = keep and use.round == 0 and reference not in kept
            if stays:
                kept.add(reference)
            yield _Wish(use, symbol, reference, stays, model if path in self._real else None)

    def _grant(self, wishes: Sequence[_Wish], copy: Copy | None) -> None:
        parts: dict[tuple[str, str, int], list[tuple[str, set[str]]]] = defaultdict(list)
        for wish in wishes:
            use, symbol, reference = wish.use, wish.symbol, wish.reference
            unit = symbol.value_of("unit") or "1"
            if not wish.kept and is_annotated(reference):
                # Another unit of the part may have its number in this use already.
                same = parts[(reference, symbol.value_of("lib_id") or "", use.round)]
                part = next((p for p in same if unit not in p[1]), None)
                if part is None:
                    prefix, digits = split_reference(reference)
                    width = len(digits) if digits.startswith("0") else 0
                    part = (self._numbers.next(prefix, width=width), set[str]())
                    same.append(part)
                part[1].add(unit)
                reference = part[0]
            entry = build("path", use.path) if wish.model is None else relaid(wish.model)
            entry.set(0, use.path)
            entry.set_child("reference", reference)
            entry.set_child("unit", sym(unit))
            copied = copy is not None and use.file == copy.path
            if copied and symbol.find("instances") is None:
                text = find_property(symbol, "Reference")
                if text is not None:
                    text.set(1, reference)
            _add_entry(symbol, self.project, entry)
            uuid = symbol.value_of("uuid") or ""
            self.changes.append(ReferenceChange(use.file, uuid, use.path, reference))

    def _add_page(self, use: _Use) -> None:
        assert use.parent is not None
        assert use.parent_file is not None
        uuid = use.path.rpartition("/")[2]
        for box in self._sheet(use.parent_file).root.find_all("sheet"):
            if box.value_of("uuid") == uuid:
                set_page(box, self.project, use.parent, self._next_page())


def open_for_entries(edit: DesignEdit, file: Path) -> SheetEdit:
    """Open a sheet to change its entries only. These are no connectivity, so nets can stay."""
    known = file in edit.sheets
    sheet = edit.sheet(file)
    if not known:
        sheet.allow_net_merge = True
    return sheet


def prune(edit: DesignEdit, tree: Hierarchy, removed: Sequence[str]) -> int:
    """Remove all entries at or below these uses. Returns how many symbol entries that were."""
    count = 0
    for path, file in tree.files.items():
        items = (*file.root.find_all("symbol"), *file.root.find_all("sheet"))
        if not any(below(at, removed) for item in items for at, _, _ in entries_of(item)):
            continue
        sheet = open_for_entries(edit, path)
        for symbol in sheet.root.find_all("symbol"):
            count += _drop_entries(symbol, removed)
        for box in sheet.root.find_all("sheet"):
            _drop_entries(box, removed)
    return count


# Copies -----------------------------------------------------------------------------------------


@dataclass(frozen=True)
class Copy:
    """A new sheet file made from another one, with a new UUID for everything in it."""

    path: Path
    document: Document
    #: Old to new UUIDs.
    uuids: Mapping[str, str]


def copy_sheet(tree: Hierarchy, path: Path) -> Copy:
    """Copy the root sheet of ``tree`` to ``path``. Sheets below it are shared, not copied."""
    source = tree.root
    for problem in tree.problems:
        # A box for a file that does not exist yet would lead back into the copy.
        if problem.kind == "sheet_missing" and same_file(
            (problem.parent.parent / problem.file.replace("\\", "/")).resolve(), path
        ):
            raise cycle_error(path, path)
    root = source.root.copy()
    uuids = {
        node.get(0) or "": new_uuid() for node in root.walk() if node.head == "uuid" and node.get(0)
    }
    for node in list(root.walk()):
        if node.head in ("uuid", "members"):
            for i, atom in enumerate(node.atoms()):
                if atom.value in uuids:
                    node.set(i, uuids[atom.value])
    for box in root.find_all("sheet"):
        for data in list(box.find_all("instances")):
            box.remove(data)
        for name in ("Sheetfile", "Sheet file"):
            item = find_property(box, name)
            if item is not None and (file := item.get(1)) and path.parent != source.path.parent:
                target = (source.path.parent / file.replace("\\", "/")).resolve()
                item.set(1, file_property(path, target))
    old = source.document
    return Copy(path, Document(root, newline=old.newline, indent=old.indent), uuids)
