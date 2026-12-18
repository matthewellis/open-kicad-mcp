# SPDX-License-Identifier: Apache-2.0
"""Edits of symbol libraries and library tables that leave every other byte alone.

Typical use::

    edit = SymbolLibraryEdit.open(path)             # a .kicad_sym file or .kicad_symdir folder
    edit.remove("Old")
    save(edit.changes(), ...)                       # checked again, then written atomically

    table = TableEdit.open(path, Kind.SYMBOL)
    table.insert("MyLib", "KiCad", "${KIPRJMOD}/my.kicad_sym", "")
    save(table.changes(), ...)

Nothing is written before :func:`save`. See A-LIB-05, A-LIB-06, A-LIB-13 and A-LIB-15.
"""

from __future__ import annotations

import os
import re
from collections.abc import Iterable, Iterator, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import TypeVar

from ..errors import ErrorKind, OkmError
from ..handles import file_revision
from .documents import blank_symbol_library
from .formats import (
    BASELINE_MAJOR,
    LIB_TABLE_VERSION,
    FileType,
    FormatInfo,
    inspect,
    inspect_file,
    major_for,
    stamp,
)
from .libraries import Kind, Pin, nearest
from .safety import BackupPolicy, FileChange, run_transaction, write_document
from .sexpr import Atom, Document, Node, build, parse, quote, read_bytes, sym

MANDATORY_PROPERTIES = ("Reference", "Value", "Footprint", "Datasheet", "Description")
DRAWABLES = frozenset(
    {"pin", "rectangle", "polyline", "circle", "arc", "text", "bezier", "text_box"}
)
UNIT_SUFFIX = re.compile(r"_\d+_\d+\Z")
T = TypeVar("T")


# Names and format versions


def check_name(name: str, field: str) -> None:
    """Refuse a symbol, footprint or nickname that cannot also be a file name."""
    if not name.strip(". ") or re.search(r'[\x00-\x1f\x7f<>:"/\\|?*]', name):
        raise OkmError(
            ErrorKind.INVALID_ARGUMENT,
            f"{name!r} is not a valid name. Names are not empty and have no control characters "
            'and none of < > : " / \\ | ? *',
            field=field,
            reason="invalid_name",
        )


def check_table_text(text: str, field: str) -> None:
    """Refuse a double quote in a library table.

    KiCad 10 reads tables without escape sequences (checked with 10.0.6): ``\\"`` ends the
    string, and KiCad then skips the whole table.
    """
    if '"' in text:
        raise OkmError(
            ErrorKind.INVALID_ARGUMENT,
            "KiCad 10 cannot read a library table with a double quote inside a value.",
            field=field,
            reason="unsupported_character",
        )


def project_format(folder: Path) -> int | None:
    """The KiCad release of the root schematic of the project that holds ``folder``."""
    for parent in (folder, *folder.parents):
        if project := min(parent.glob("*.kicad_pro"), default=None):
            try:
                return inspect_file(project.with_suffix(".kicad_sch")).major
            except OkmError:
                return None
    return None


def new_library_major(path: Path) -> int:
    """The format for a new library: KiCad 10, or 9 inside a KiCad 9 project (A-LIB-15)."""
    major = project_format(path.parent)
    return 9 if major is not None and major < BASELINE_MAJOR else BASELINE_MAJOR


# Files


class EditedFile:
    """One file: its parsed text, and the content it had when it was read."""

    def __init__(self, path: Path, document: Document, original: bytes | None) -> None:
        self.path = path
        self.document = document
        self.original = original

    @classmethod
    def read(cls, path: Path) -> EditedFile:
        data = read_bytes(path)
        return cls(path, parse(data, path=path), data)

    @property
    def root(self) -> Node:
        return self.document.root

    @property
    def revision(self) -> str | None:
        return None if self.original is None else file_revision(self.original)

    @property
    def info(self) -> FormatInfo:
        return inspect(self.document)

    def change(self) -> tuple[FileChange, Document] | None:
        """The write that is needed, with its content parsed again, or None."""
        data = self.document.to_bytes()
        if data == self.original:
            return None
        return FileChange(self.path, self.revision, data), parse(data, path=self.path)


def same_after_edit(path: Path, found: T, expected: T) -> None:
    """The last check before a write: the new text must say what was intended."""
    if found != expected:
        raise OkmError(
            ErrorKind.INTERNAL_ERROR,
            f"The edit of {path.name} would change something else, so nothing was written.",
            reason="postcondition_failed",
            path=str(path),
        )


def check_revision(path: Path, actual: str | None, expected: str | None) -> None:
    if expected is not None and expected != actual:
        raise OkmError(
            ErrorKind.CONFLICT,
            f"{path} changed since it was read.",
            reason="revision_mismatch",
            hint="Read the file again and retry with its current revision.",
            paths=[str(path)],
            expected_revision=expected,
            current_revision=actual,
        )


def library_revision(path: Path) -> str:
    """The revision of a file, or of a folder from the revisions of its items."""
    if not path.is_dir():
        return file_revision(read_bytes(path))
    pattern = "*.kicad_mod" if path.suffix == ".pretty" else "*.kicad_sym"
    return _folder_revision((p, file_revision(read_bytes(p))) for p in path.glob(pattern))


def _folder_revision(files: Iterable[tuple[Path, str | None]]) -> str:
    lines = sorted(f"{path.name}\0{revision}\n" for path, revision in files)
    return file_revision("".join(lines).encode("utf-8", "surrogateescape"))


def save(
    changes: Sequence[FileChange],
    *,
    lock_dir: Path,
    journal_dir: Path,
    backup: BackupPolicy,
    allowed_roots: Sequence[Path],
    label: str,
) -> bool:
    """Write all changes or none; return whether there were any."""
    if len(changes) == 1 and (data := changes[0].data) is not None:
        path, before = changes[0].path, changes[0].before
        write_document(
            path,
            data,
            lock_dir=lock_dir,
            expected_revision=before,
            must_not_exist=before is None,
            backup=backup,
        )
    elif changes:
        run_transaction(
            journal_dir,
            changes,
            lock_dir=lock_dir,
            backup=backup,
            label=label,
            allowed_roots=allowed_roots,
        )
    return bool(changes)


# Symbol nodes


def symbol_name(node: Node) -> str:
    return node.get(0) or ""


def rename_symbol_node(node: Node, new: str) -> int:
    """Rename a symbol and its units; return the number of units."""
    old = symbol_name(node)
    node.set(0, new)
    units = 0
    for unit in node.find_all("symbol"):
        name = symbol_name(unit)
        if UNIT_SUFFIX.fullmatch(name.removeprefix(old)) and name.startswith(old):
            unit.set(0, new + name[len(old) :])
            units += 1
    return units


def _key_index(node: Node) -> int:
    """Where a property's name is: after ``private``, if that comes first."""
    atoms = node.atoms()
    return 1 if len(atoms) > 2 and atoms[0].raw == "private" else 0


def find_property(symbol: Node, name: str) -> Node | None:
    return next((p for p in symbol.find_all("property") if p.get(_key_index(p)) == name), None)


def property_value(node: Node) -> str:
    return node.get(_key_index(node) + 1) or ""


def set_property_value(node: Node, value: str) -> None:
    node.set(_key_index(node) + 1, value)


def effects_node(*, size: float = 1.27, hidden: bool = False) -> Node:
    return build(
        "effects",
        build("font", build("size", size, size)),
        build("hide", True) if hidden else None,
    )


def property_node(
    info: FormatInfo, name: str, value: str, x: float, y: float, *, hidden: bool
) -> Node:
    """A property in the form that the file's version uses."""
    direct = info.supports("property_hide_direct")
    named = info.supports("property_show_name")
    return build(
        "property",
        name,
        value,
        build("at", x, y, 0),
        build("show_name", False) if named else None,
        build("do_not_autoplace", False) if named else None,
        build("hide", True) if hidden and direct else None,
        effects_node(hidden=hidden and not direct),
    )


def add_property(symbol: Node, node: Node) -> None:
    """Insert after the last property, else before the first unit."""
    last = None
    for last in symbol.find_all("property"):  # noqa: B007 - the last one is wanted
        pass
    if last is not None:
        symbol.insert_after(last, node)
    elif (unit := symbol.find("symbol")) is not None:
        symbol.insert_before(unit, node)
    else:
        symbol.append(node)


def set_hidden(node: Node, hidden: bool, info: FormatInfo) -> None:
    """Leave exactly one hide marker, in the place the file's version uses, or none."""
    effects = node.find("effects")
    direct = info.supports("property_hide_direct")
    home = node if direct else effects
    markers: list[tuple[Node, Atom | Node]] = []
    for holder in (node, effects):
        if holder is not None:
            markers += [(holder, n) for n in holder.find_all("hide")]
            markers += [(holder, a) for a in holder.atoms() if a.raw == "hide"]
    if not hidden and not markers:
        return
    if hidden and len(markers) == 1:
        holder, marker = markers[0]
        if holder is home and isinstance(marker, Node) and marker.get(0) == "yes":
            return
    for holder, marker in markers:
        holder.remove(marker)
    if not hidden:
        return
    if effects is None:
        effects = node.append(effects_node())
    marker = build("hide", True)
    if direct:
        node.insert_before(effects, marker)
    else:
        effects.append(marker)


def pin_node(pin: Pin, *, text_size: float = 1.27) -> Node:
    return build(
        "pin",
        sym(pin.type),
        sym(pin.style),
        build("at", pin.x, pin.y, pin.angle),
        build("length", pin.length),
        build("hide", True) if pin.hidden else None,
        build("name", pin.name, effects_node(size=text_size)),
        build("number", pin.number, effects_node()),
        *(
            build("alternate", name, sym(type_), sym(style))
            for name, type_, style in pin.alternates
        ),
    )


def symbol_pins(symbol: Node) -> Iterator[tuple[int, Node]]:
    """Every pin with the unit it belongs to. Pins outside a unit are in unit 1."""
    for child in symbol.nodes():
        if child.head == "pin":
            yield 1, child
        elif child.head == "symbol":
            unit = int(symbol_name(child).rsplit("_", 2)[-2]) if _is_unit(child) else 1
            yield from ((unit, pin) for pin in child.find_all("pin"))


def _is_unit(node: Node) -> bool:
    return UNIT_SUFFIX.search(symbol_name(node)) is not None


def flatten(chain: Sequence[Node]) -> Node:
    """A standalone symbol from a derived one and its ancestors, nearest first."""
    result = chain[-1].copy()
    rename_symbol_node(result, symbol_name(chain[0]))
    for node in reversed(chain[:-1]):
        for child in node.nodes():
            if child.head in {"extends", "symbol", *DRAWABLES}:
                continue
            if child.head == "property":
                old = find_property(result, child.get(_key_index(child)) or "")
            else:
                old = result.find(child.head)
            if old is not None:
                result.replace(old, child.copy())
            elif child.head == "property":
                add_property(result, child.copy())
            elif (first := result.find("property")) is not None:
                result.insert_before(first, child.copy())
            else:
                result.append(child.copy())
    return result


def same_content(a: Node, b: Node) -> bool:
    """Whether two lists have the same tokens, whatever their layout."""

    def tokens(node: Node) -> list[tuple[str, int, list[str]]]:
        return [
            (n.head, len(n.children), [a.value for a in n.children if isinstance(a, Atom)])
            for n in node.walk()
        ]

    return tokens(a) == tokens(b)


def adopt(node: Node, source: int | None, target: Document) -> Node:
    """A copy of a symbol from a file of version ``source`` for use in ``target``.

    Until KiCad 9 an unnamed pin and an empty field were written as ``~``, which KiCad 10
    takes literally.
    """
    text = Document(node.copy(), suffix="").to_bytes()
    text = text.replace(b"\r\n", b"\n").replace(b"\n", target.newline.encode())
    result = parse(text).root
    old = source is None or (major_for(FileType.SYMBOL_LIBRARY, source)[0] or 0) < 10
    if old and (inspect(target).major or 0) >= 10:
        for child in list(result.walk()):
            if child.head == "property" and property_value(child) == "~":
                set_property_value(child, "")
            elif child.head in {"name", "number"} and child.get(0) == "~":
                child.set(0, "")
    return result


# Symbol libraries


class SymbolLibraryEdit:
    """A ``.kicad_sym`` file, or a ``.kicad_symdir`` folder with one file per symbol."""

    def __init__(
        self, path: Path, files: list[EditedFile], *, directory: bool, major: int | None = None
    ) -> None:
        self.path = path
        self.directory = directory
        self._files = files
        #: Format of new files: that of the files already there.
        self.major = major or max((f.info.major or 0 for f in files), default=0) or BASELINE_MAJOR
        self._removed: list[EditedFile] = []
        self._symbols: dict[str, tuple[EditedFile, Node]] = {}
        for file in files:
            for node in file.root.find_all("symbol"):
                self._symbols.setdefault(symbol_name(node), (file, node))

    @classmethod
    def open(cls, path: Path, *, any_version: bool = False) -> SymbolLibraryEdit:
        """Read a library. Formats from before KiCad 9 need ``any_version``."""
        directory = path.is_dir()
        paths = sorted(path.glob("*.kicad_sym")) if directory else [path]
        files = [EditedFile.read(p) for p in paths]
        for file in files:
            if file.root.head != "kicad_symbol_lib":
                raise OkmError(
                    ErrorKind.INVALID_ARGUMENT,
                    f"{file.path.name} is not a KiCad symbol library.",
                    field="library",
                    reason="wrong_file_type",
                    path=str(file.path),
                )
            if not any_version:
                file.info.require_writable()
        return cls(path, files, directory=directory)

    @classmethod
    def create(cls, path: Path) -> SymbolLibraryEdit:
        """A library that does not exist yet. A ``.kicad_symdir`` needs a KiCad 10 project."""
        major = new_library_major(path)
        directory = path.suffix == ".kicad_symdir"
        blank = blank_symbol_library(major=major)
        if directory:
            inspect(blank).require("fmt_symdir")
        files = [] if directory else [EditedFile(path, blank, None)]
        return cls(path, files, directory=directory, major=major)

    @property
    def info(self) -> FormatInfo:
        """The format of the library, or the one a new file in it will have."""
        if self._files:
            return max((f.info for f in self._files), key=lambda i: i.version or 0)
        return inspect(blank_symbol_library(major=self.major))

    @property
    def revision(self) -> str | None:
        if self.directory:
            return _folder_revision((f.path, f.revision) for f in self._files)
        return self._files[0].revision

    def __contains__(self, name: str) -> bool:
        return name in self._symbols

    @property
    def names(self) -> list[str]:
        return list(self._symbols)

    def symbol(self, name: str) -> Node:
        """A top-level symbol. The name of a unit is refused."""
        if name in self._symbols:
            return self._symbols[name][1]
        owner = UNIT_SUFFIX.sub("", name)
        if owner != name and owner in self._symbols:
            raise OkmError(
                ErrorKind.INVALID_ARGUMENT,
                f"{name} is a unit of {owner}. Name the symbol itself.",
                field="symbol",
                reason="unit_name",
            )
        raise OkmError(
            ErrorKind.NOT_FOUND,
            f"{self.path.name} has no symbol called {name}.",
            what="symbol",
            name=name,
            suggestions=nearest(name, self.names),
            path=str(self.path),
        )

    def file_of(self, name: str) -> EditedFile:
        return self._symbols[name][0]

    def parent(self, name: str) -> str | None:
        return self.symbol(name).value_of("extends")

    def children(self, name: str) -> list[str]:
        return [n for n, (_, node) in self._symbols.items() if node.value_of("extends") == name]

    def chain(self, name: str) -> list[Node]:
        """The symbol and those it is derived from, nearest first."""
        self._check_chain(name)
        nodes = [self.symbol(name)]
        while (parent := nodes[-1].value_of("extends")) is not None:
            if parent not in self:
                raise OkmError(
                    ErrorKind.NOT_FOUND,
                    f"{symbol_name(nodes[-1])} is derived from {parent}, which is missing.",
                    what="symbol",
                    name=parent,
                    path=str(self.path),
                )
            nodes.append(self.symbol(parent))
        return nodes

    def document_for(self, name: str) -> Document:
        """Where a new symbol goes: the library file, or a new file in the folder."""
        if not self.directory:
            return self._files[0].document
        file = EditedFile(
            self.path / f"{name}.kicad_sym", blank_symbol_library(major=self.major), None
        )
        self._files.append(file)
        return file.document

    def put(self, node: Node, document: Document) -> None:
        """Add a symbol as the last one, or in place of the one with the same name."""
        name = symbol_name(node)
        old = self._symbols.get(name)
        if old is not None:
            file, previous = old
            file.root.replace(previous, node)
        else:
            file = next(f for f in self._files if f.document is document)
            file.root.append(node)
        self._symbols[name] = (file, node)
        self._check_chain(name)

    def document_of(self, name: str) -> Document:
        """The file that :meth:`put` will use for this name."""
        return self.file_of(name).document if name in self else self.document_for(name)

    def _check_chain(self, name: str) -> None:
        seen = [name]
        while (parent := self._symbols[seen[-1]][1].value_of("extends")) in self._symbols:
            assert parent is not None
            if parent in seen:
                raise OkmError(
                    ErrorKind.PLAN_BLOCKED,
                    f"{name} would be derived from itself.",
                    operation="add_symbol",
                    reasons=[{"code": "derived_cycle", "message": " > ".join(seen), "items": seen}],
                )
            seen.append(parent)

    def remove(self, name: str) -> None:
        file = self._symbols.pop(name)[0]
        # Broken tools can leave two definitions of one name; both go.
        for node in [n for n in file.root.find_all("symbol") if symbol_name(n) == name]:
            file.root.remove(node)
        if self.directory and file.root.find("symbol") is None:
            self._files.remove(file)
            self._removed.append(file)

    def rename(self, old: str, new: str) -> int:
        """Rename a symbol and its units; return the number of units."""
        file, node = self._symbols[old]
        units = rename_symbol_node(node, new)
        self._symbols = {new if n == old else n: entry for n, entry in self._symbols.items()}
        if self.directory and file.path.stem == old:
            self._files.remove(file)
            self._removed.append(file)
            moved = EditedFile(file.path.with_name(f"{new}.kicad_sym"), file.document, None)
            self._files.append(moved)
            self._symbols[new] = (moved, node)
        return units

    def changes(self) -> list[FileChange]:
        """The writes to make, after checking that each file holds what was intended."""
        found: list[FileChange] = []
        for file in self._files:
            if (change := file.change()) is None:
                continue
            same_after_edit(file.path, _outline(change[1].root), _outline(file.root))
            found.append(change[0])
        return found + [FileChange(f.path, f.revision, None) for f in self._removed]


def _outline(root: Node) -> list[tuple[str, str | None, int, list[int]]]:
    """Each symbol with its parent, its number of properties and the unit of every pin."""
    return [
        (
            symbol_name(node),
            node.value_of("extends"),
            sum(1 for _ in node.find_all("property")),
            [unit for unit, _ in symbol_pins(node)],
        )
        for node in root.find_all("symbol")
    ]


# Symbols without units (A-LIB-13)


@dataclass(frozen=True)
class FlatReport:
    flat: list[str]
    #: Name and reason: ``has_units``, ``derived`` or ``no_drawables``.
    skipped: list[tuple[str, str]]


def repair_flat(container: Node) -> FlatReport:
    """Move pins and graphics that are directly in a symbol into a new first unit."""
    report = FlatReport([], [])
    for node in container.find_all("symbol"):
        name = symbol_name(node)
        drawn = [c for c in node.nodes() if c.head in DRAWABLES]
        if node.find("symbol") is not None:
            report.skipped.append((name, "has_units"))
        elif node.find("extends") is not None:
            report.skipped.append((name, "derived"))
        elif not drawn:
            report.skipped.append((name, "no_drawables"))
        else:
            unit = build("symbol", f"{name.rpartition(':')[2]}_1_1")
            for child in drawn:
                node.remove(child)
                unit.append(child)
            node.append(unit)
            report.flat.append(name)
    return report


# Library tables (A-LIB-05)


def library_uri(library: Path, project_dir: Path | None) -> str:
    """How a table names a library: relative to the project when they travel together."""
    library = Path(os.path.realpath(library))
    if project_dir is not None:
        project = Path(os.path.realpath(project_dir))
        shared = _work_tree(project)
        if library.is_relative_to(project) or (
            shared is not None and _work_tree(library.parent) == shared
        ):
            return "${KIPRJMOD}/" + Path(os.path.relpath(library, project)).as_posix()
    return library.as_posix().removeprefix("//?/")


def _work_tree(folder: Path) -> Path | None:
    return next((f for f in (folder, *folder.parents) if (f / ".git").exists()), None)


class TableEdit:
    """One library table file."""

    def __init__(self, file: EditedFile, kind: Kind) -> None:
        self.file = file
        self.kind = kind

    @classmethod
    def open(cls, path: Path, kind: Kind, *, repair_root: bool = False) -> TableEdit:
        """Read a table. ``repair_root`` accepts and corrects the root of another table kind."""
        file = EditedFile.read(path)
        head = file.root.head
        if head != kind.root:
            if not (repair_root and head in {k.root for k in Kind}):
                raise OkmError(
                    ErrorKind.INVALID_ARGUMENT,
                    f"{path.name} is not a {kind.label.replace('_', ' ')} library table.",
                    field="table_path",
                    reason="wrong_file_type",
                    path=str(path),
                )
            file.root.replace(file.root.children[0], sym(kind.root))
        return cls(file, kind)

    @classmethod
    def create(cls, path: Path, kind: Kind) -> TableEdit:
        version = stamp(FileType.SYMBOL_LIB_TABLE)
        assert version == LIB_TABLE_VERSION
        document = Document(build(kind.root, build("version", version)))
        return cls(EditedFile(path, document, None), kind)

    @property
    def rows(self) -> list[Node]:
        return list(self.file.root.find_all("lib"))

    @property
    def nicknames(self) -> list[str]:
        return [row.value_of("name") or "" for row in self.rows]

    def find(self, nickname: str) -> Node | None:
        """The row of a nickname. A nickname that occurs twice is refused."""
        found = [row for row in self.rows if row.value_of("name") == nickname]
        if len(found) > 1:
            raise OkmError(
                ErrorKind.INVALID_ARGUMENT,
                f"{self.file.path.name} lists {nickname} {len(found)} times.",
                field="nickname",
                reason="duplicate_nickname",
                hint="Remove the rows with remove_library_table_entry, then register one.",
                path=str(self.file.path),
            )
        return found[0] if found else None

    def insert(self, nickname: str, type_: str, uri: str, description: str) -> None:
        """Add a last row, on one line as KiCad writes it."""
        fields = {"name": nickname, "type": type_, "uri": uri, "options": "", "descr": description}
        text = " ".join(f"({head} {quote(value)})" for head, value in fields.items())
        row = parse(f"(lib {text})").root
        if last := self.rows[-1:]:
            self.file.root.insert_after(last[0], row)
        else:
            self.file.root.append(row)

    def move(self, row: Node, position: int) -> None:
        """Make a row the ``position``-th one, counted from 0."""
        others = [r for r in self.rows if r is not row]
        if self.rows.index(row) == position:
            return
        self.file.root.remove(row)
        if position < len(others):
            self.file.root.insert_before(others[position], row)
        else:
            self.file.root.insert_after(others[-1], row)

    def changes(self) -> list[FileChange]:
        change = self.file.change()
        if change is None:
            return []
        root = change[1].root
        same_after_edit(self.file.path, root.head, self.kind.root)
        same_after_edit(self.file.path, _fields(root), _fields(self.file.root))
        return [change[0]]


def _fields(root: Node) -> list[dict[str, str | None]]:
    return [{n.head: n.get(0) for n in row.nodes()} for row in root.find_all("lib")]


def has_flag(row: Node, flag: str) -> bool:
    return any(node.get(0, "yes") != "no" for node in row.find_all(flag))


def set_flag(row: Node, flag: str, on: bool) -> None:
    """Add or remove ``(disabled)`` or ``(hidden)``."""
    if on == has_flag(row, flag):
        return
    for node in list(row.find_all(flag)):
        row.remove(node)
    if on:
        row.append(build(flag))
