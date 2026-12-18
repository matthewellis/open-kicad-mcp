# SPDX-License-Identifier: Apache-2.0
"""KiCad libraries: where they are, what the library tables say, and what is inside them.

Typical use::

    paths = find_paths(cli, major)                  # config and stock folders (A-LIB-01)
    libs = Libraries(paths, project_dir, warn)      # library tables (A-LIB-02)
    symbol = libs.symbol("Device:R")                # flattened symbol (A-LIB-03)
    symbol.pins(), symbol.properties                # (A-LIB-10)
    libs.footprint_file("Resistor_SMD:R_0402_1005Metric")

Tables are read on every call, so a change is always seen. Parsing all stock symbols with the
full reader takes half a minute, so a library is first indexed by a fast scanner, which finds
each symbol's text and fields; only the symbols a caller asks for are fully parsed. Indexes are
cached by the size, times and inode of every file they come from.
"""

from __future__ import annotations

import json
import math
import os
import re
import sys
import threading
from collections import OrderedDict
from collections.abc import Callable, Generator, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field, replace
from enum import Enum
from pathlib import Path
from typing import Any, Generic, Literal, TypeVar

from ..errors import ErrorKind, OkmError
from ..handles import file_revision
from .discovery import platform_locations
from .sexpr import Node, parse, read_bytes, unquote

Warn = Callable[[str, str], None]
T = TypeVar("T")

MAX_TABLE_DEPTH = 4
_KNOWN_MAJORS = (10, 9)


class Kind(Enum):
    """A kind of library: its table file, the table's root token and its stock folder's variable."""

    SYMBOL = ("symbol", "sym-lib-table", "sym_lib_table", "SYMBOL")
    FOOTPRINT = ("footprint", "fp-lib-table", "fp_lib_table", "FOOTPRINT")
    DESIGN_BLOCK = (
        "design_block",
        "design-block-lib-table",
        "design_block_lib_table",
        "DESIGN_BLOCK",
    )

    def __init__(self, label: str, table: str, root: str, variable: str) -> None:
        self.label = label
        self.table = table
        self.root = root
        self.variable = variable


# Configuration and stock folders (A-LIB-01)


@dataclass(frozen=True)
class KiCadPaths:
    """The folders KiCad uses. Missing ones are None."""

    config_dir: Path | None
    config_searched: tuple[str, ...]
    #: Stock folders by variable name: SYMBOL, FOOTPRINT, 3DMODEL, TEMPLATE and DESIGN_BLOCK.
    stock: Mapping[str, Path]
    third_party: Path | None
    user_variables: Mapping[str, str]
    #: Shared-data folders of the installed KiCads, preferred first.
    shares: tuple[Path, ...]
    env: Mapping[str, str]

    def variable(self, name: str) -> str | None:
        """A path variable: the user's own, then the environment, then KiCad's built-in value."""
        if value := self.user_variables.get(name) or self.env.get(name):
            return value
        if match := re.fullmatch(r"KICAD\d*_(\w+?)_DIR", name):
            found = self.stock.get(match[1])
        elif re.fullmatch(r"KICAD\d*_3RD_PARTY", name):
            found = self.third_party
        else:
            found = self.stock.get({"KISYSSYM": "SYMBOL", "KISYSMOD": "FOOTPRINT"}.get(name, ""))
        return str(found) if found else None

    def expand(self, text: str, extra: Mapping[str, str]) -> tuple[str, list[str]]:
        """Replace every ``${NAME}``; return the text and the names that have no value."""
        unresolved: dict[str, None] = {}

        def value(match: re.Match[str]) -> str:
            found = extra.get(match[1]) or self.variable(match[1])
            if found is None:
                unresolved[match[1]] = None
            return match[0] if found is None else found

        for _ in range(8):  # a variable may use other variables
            unresolved.clear()
            expanded = re.sub(r"\$\{([^{}]*)\}", value, text)
            if expanded == text:
                break
            text = expanded
        return text, list(unresolved)


def config_base(env: Mapping[str, str], system: str, home: Path) -> Path:
    """The folder that holds KiCad's versioned config folders, for a program's environment."""
    if override := env.get("KICAD_CONFIG_HOME"):
        return Path(override)
    if system == "darwin":
        return home / "Library/Preferences/kicad"
    if system == "win32":
        return Path(env.get("APPDATA") or home / "AppData/Roaming") / "kicad"
    xdg = env.get("XDG_CONFIG_HOME", "")
    # os.path.isabs keeps its pre-3.13 meaning on Windows.
    return (Path(xdg) if os.path.isabs(xdg) else home / ".config") / "kicad"  # noqa: PTH117


def share_of(cli: str | Path) -> Path:
    """The shared-data folder of the install that a kicad-cli belongs to."""
    program = Path(os.path.realpath(cli))
    if program.parent.parent.name == "Contents":
        return program.parent.parent / "SharedSupport"
    return program.parent.parent / "share/kicad"


def _user_variables(config: Path | None) -> dict[str, str]:
    if config is None:
        return {}
    try:
        data: Any = json.loads((config / "kicad_common.json").read_bytes())
        variables: Any = data["environment"]["vars"]
        return {str(k): v for k, v in variables.items() if isinstance(v, str)}
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return {}  # KiCad writes null when there are none


def find_paths(
    cli: str | None = None,
    major: int | None = None,
    *,
    env: Mapping[str, str] | None = None,
    platform: str | None = None,
) -> KiCadPaths:
    """Locate KiCad's folders. ``cli`` and ``major`` describe the detected KiCad, if any."""
    environ = os.environ if env is None else env
    system = platform or sys.platform
    home = Path(environ.get("HOME") or environ.get("USERPROFILE") or Path.home())

    base = config_base(environ, system, home)
    majors = [m for m in dict.fromkeys((major, *_KNOWN_MAJORS)) if m]
    searched = [base / f"{m}.0" for m in majors]
    config = next((d for d in searched if d.is_dir()), None)
    version = config.name if config else f"{majors[0]}.0"
    user_variables = _user_variables(config)

    programs = [cli] if cli else []
    programs += platform_locations("kicad-cli", env=environ, platform=system)
    candidates = [share_of(p) for p in programs]
    if system.startswith("linux"):
        flatpak = "flatpak/app/org.kicad.KiCad/current/active/files/share/kicad"
        candidates += [
            Path("/usr/share/kicad"),
            Path("/usr/local/share/kicad"),
            Path("/opt/kicad/share/kicad"),
            Path("/var/lib") / flatpak,
            home / ".local/share" / flatpak,
            Path("/snap/kicad/current/usr/share/kicad"),
        ]
    # KiCad documents this base folder, but 9.0.6 and 10.0.6 for macOS use only the app's own.
    if (stock_home := environ.get("KICAD_STOCK_DATA_HOME")) and system != "darwin":
        candidates.insert(0, Path(stock_home))
    shares: dict[str, Path] = {}
    for folder in candidates:
        if folder.is_dir():
            shares.setdefault(os.path.realpath(folder), folder)

    folders = {
        "SYMBOL": "symbols",
        "FOOTPRINT": "footprints",
        "3DMODEL": "3dmodels",
        "TEMPLATE": "template",
        "DESIGN_BLOCK": "blocks",
    }
    stock: dict[str, Path] = {}
    for name, folder in folders.items():
        overrides = [environ.get(f"KICAD{m}_{name}_DIR") for m in majors]
        options = [Path(o) for o in overrides if o] + [share / folder for share in shares.values()]
        if found := next((d for d in options if d.is_dir()), None):
            stock[name] = found

    names = [f"KICAD{m}_3RD_PARTY" for m in majors]
    if system in {"darwin", "win32"}:
        documents = Path(environ.get("KICAD_DOCUMENTS_HOME") or home / "Documents") / "KiCad"
    else:
        documents = Path(environ.get("KICAD_DOCUMENTS_HOME") or home / ".local/share") / "kicad"
    options = [Path(environ[n]) for n in names if environ.get(n)]
    options += [Path(user_variables[n]) for n in names if user_variables.get(n)]
    options.append(documents / version / "3rdparty")
    return KiCadPaths(
        config_dir=config,
        config_searched=tuple(str(d) for d in searched),
        stock=stock,
        third_party=next((d for d in options if d.is_dir()), options[-1]),
        user_variables=user_variables,
        shares=tuple(shares.values()),
        env=environ,
    )


# Library tables (A-LIB-02)


@dataclass(frozen=True)
class TableRow:
    """One row of a library table, as written, plus where its URI leads."""

    name: str
    type: str
    uri: str
    options: str
    description: str
    disabled: bool
    hidden: bool
    path: Path | None
    unresolved: tuple[str, ...]

    @property
    def exists(self) -> bool:
        return self.path is not None and self.path.exists()

    @property
    def is_table(self) -> bool:
        return self.type.lower() == "table"

    @property
    def is_kicad(self) -> bool:
        return self.type.lower() == "kicad"


@dataclass(frozen=True)
class Table:
    path: Path
    version: int | None
    revision: str
    rows: tuple[TableRow, ...]


Scope = Literal["project", "global", "scanned"]


@dataclass(frozen=True)
class Library:
    """A library that a table registers."""

    scope: Scope
    row: TableRow
    via_table: tuple[str, ...] = ()
    #: A global row hidden by a project row of the same nickname.
    shadowed: bool = False

    @property
    def nickname(self) -> str:
        return self.row.name


def _flag(row: Node, head: str) -> bool:
    node = row.find(head)
    return node is not None and node.get(0, "yes") != "no"


# Library contents


def split_lib_id(text: str) -> tuple[str, str] | None:
    """``Nickname:Item`` as its two parts, or None. ``C:\\x`` and paths are not lib ids."""
    nickname, _, item = text.partition(":")
    if not nickname or not item or re.search(r"[/\\]", text):
        return None
    return nickname, item


_STRING = r'"[^"\\]*+(?:\\.[^"\\]*+)*+"'


def _balanced(depth: int) -> str:
    """A pattern for one whole list. Possessive matching keeps it linear on broken input."""
    pattern = rf'\([^()"]*+(?:{_STRING}[^()"]*+)*+\)'
    for _ in range(depth):
        pattern = rf'\([^()"]*+(?:(?:{_STRING}|{pattern})[^()"]*+)*+\)'
    return pattern


_HEAD = re.compile(r'\ufeff?\s*+\(\s*+([^\s()"]++)')
# KiCad's own files are at most nine lists deep.
_ITEM = re.compile(rf'\s*+(?:([^()"\s]++|{_STRING})|({_balanced(16)})|(\)))', re.DOTALL)
_WORD = rf'({_STRING}|[^()"\s]++)'
_OPENING = re.compile(rf"\(\s*+{_WORD}(?:\s*+{_WORD})?(?:\s*+{_WORD})?(?:\s*+{_WORD})?", re.DOTALL)


_SYMBOL = re.compile(rf"\s*+(\(\s*+symbol\s*+{_WORD})", re.DOTALL)


def _scan(text: str, start: int) -> Generator[tuple[int, int], None, int]:
    """Spans of the child lists of the list whose opening token ends at ``start``.

    Returns where that list ends.
    """
    pos = start
    while match := _ITEM.match(text, pos):
        pos = match.end()
        if match.lastindex == 2:
            yield match.start(2), pos
        elif match.lastindex == 3:
            return pos
    raise _NotScannableError


class _NotScannableError(Exception):
    """The text is broken, or nested deeper than any KiCad file."""


def _words(text: str, start: int, end: int) -> list[str]:
    """Up to four leading tokens of a list."""
    match = _OPENING.match(text, start, end)
    return [unquote(word) for word in match.groups() if word is not None] if match else []


def _open(text: str, path: Path, root: str) -> int:
    """Where the content of the root list starts, after checking the root token."""
    head = _HEAD.match(text)
    if head is None:
        raise _explain(text, path)
    if head[1] != root:
        raise OkmError(
            ErrorKind.INVALID_ARGUMENT,
            f"{path.name} is not a KiCad {root.removeprefix('kicad_').replace('_', ' ')} file.",
            reason="wrong_file_type",
            path=str(path),
        )
    return head.end()


def _explain(text: str, path: Path) -> OkmError:
    """The full parser's error, which has a position, for text that cannot be scanned."""
    try:
        parse(text, path=path)
    except OkmError as exc:
        return exc
    return OkmError(
        ErrorKind.INVALID_ARGUMENT,
        f"{path.name} is nested too deeply to be a KiCad file.",
        reason="parse_failed",
        path=str(path),
    )


def read_text(path: Path) -> str:
    return read_bytes(path).decode("utf-8", "replace")


def _stamp(path: Path) -> tuple[int, int, int, int]:
    """The identity of a file's content, cheap enough to check on every call."""
    info = path.stat()
    return info.st_mtime_ns, info.st_ctime_ns, info.st_size, info.st_ino


class _Cache(Generic[T]):
    """Least recently used values, bounded by the total number of items they hold."""

    def __init__(self, capacity: int) -> None:
        self._capacity = capacity
        self._entries: OrderedDict[str, tuple[object, int, T]] = OrderedDict()
        self._size = 0
        self._lock = threading.Lock()

    def get(self, key: str, stamp: object, build: Callable[[], tuple[T, int]]) -> T:
        with self._lock:
            entry = self._entries.get(key)
            if entry is not None and entry[0] == stamp:
                self._entries.move_to_end(key)
                return entry[2]
        value, weight = build()
        with self._lock:
            if old := self._entries.pop(key, None):
                self._size -= old[1]
            self._entries[key] = (stamp, weight, value)
            self._size += weight
            while self._size > self._capacity and len(self._entries) > 1:
                self._size -= self._entries.popitem(last=False)[1][1]
        return value


def normal_key(name: str) -> str:
    """A property name without case, spaces and punctuation, so spellings compare equal."""
    return re.sub(r"[\s_\-.#]", "", name).upper()


PLACEHOLDERS = frozenset({"", "~", "-", "--", "N/A", "NA", "NONE", "TBD", "?", "X"})
MPN_KEYS = (
    "MPN",
    "MANUFACTURERPARTNUMBER",
    "MFRPARTNUMBER",
    "MFGPARTNUMBER",
    "MANUFACTURERPARTNO",
    "MFRPN",
    "PARTNUMBER",
)
SUPPLIER_KEYS = (
    "DIGIKEY",
    "DIGIKEYPARTNUMBER",
    "DIGIKEYPN",
    "SUPPLIERPARTNUMBER",
    "SUPPLIERPARTNUMBER1",
    "LCSC",
    "LCSCPARTNUMBER",
    "MOUSER",
    "MOUSERPARTNUMBER",
)


def first_property(properties: Mapping[str, str], keys: Iterable[str]) -> tuple[str, str] | None:
    """The first property, in ``keys`` order, that holds more than a placeholder."""
    normal = {normal_key(name): name for name in reversed(list(properties))}
    for key in keys:
        name = normal.get(key)
        if name is not None and properties[name].strip().upper() not in PLACEHOLDERS:
            return name, properties[name].strip()
    return None


class SymbolFields:
    """The searchable fields of a symbol."""

    __slots__ = (
        "category",
        "datasheet",
        "description",
        "footprint",
        "keywords",
        "lcsc",
        "manufacturer",
        "mpn",
        "value",
    )

    def __init__(self, properties: Mapping[str, str]) -> None:
        def first(*keys: str) -> str:
            found = first_property(properties, keys)
            return found[1] if found else ""

        self.value = properties.get("Value", "")
        self.description = properties.get("Description") or properties.get("ki_description", "")
        self.keywords = properties.get("ki_keywords", "")
        self.footprint = properties.get("Footprint", "")
        self.datasheet = properties.get("Datasheet", "")
        self.lcsc = first("LCSC", "LCSCPARTNUMBER", "LCSCPART")
        self.mpn = first(*MPN_KEYS, "PART")
        self.manufacturer = first("MANUFACTURER")
        self.category = first("CATEGORY")

    def as_dict(self) -> dict[str, str]:
        return {name: getattr(self, name) for name in self.__slots__}


@dataclass(frozen=True)
class _Entry:
    file: Path
    start: int
    end: int
    extends: str | None
    properties: Mapping[str, str]


@dataclass(frozen=True)
class Chain:
    """A symbol and its ancestors, nearest first. ``missing`` names a parent not found."""

    names: tuple[str, ...]
    missing: str | None = None


@dataclass
class SymbolLibrary:
    """The index of one symbol library: a ``.kicad_sym`` file or a ``.kicad_symdir`` folder."""

    path: Path
    layout: Literal["file", "directory"]
    format_version: int | None
    _entries: dict[str, _Entry]
    _stamps: dict[Path, object]
    _fields: dict[str, SymbolFields] = field(default_factory=dict[str, SymbolFields])

    def __len__(self) -> int:
        return len(self._entries)

    def __contains__(self, name: str) -> bool:
        return name in self._entries

    @property
    def names(self) -> list[str]:
        """Symbol names in file order. Unit sub-symbols are not symbols."""
        return list(self._entries)

    def extends(self, name: str) -> str | None:
        return self._entries[name].extends

    def file_of(self, name: str) -> Path:
        return self._entries[name].file

    def chain(self, name: str) -> Chain:
        names = [name]
        while (parent := self._entries[names[-1]].extends) is not None:
            if parent not in self._entries or parent in names:
                return Chain(tuple(names), parent)
            names.append(parent)
        return Chain(tuple(names))

    def properties(self, name: str) -> dict[str, str]:
        """All properties, a derived symbol's own values replacing inherited ones."""
        merged: dict[str, str] = {}
        for ancestor in reversed(self.chain(name).names):
            merged |= self._entries[ancestor].properties
        return merged

    def fields(self, name: str) -> SymbolFields:
        found = self._fields.get(name)
        if found is None:
            found = self._fields[name] = SymbolFields(self.properties(name))
        return found

    def symbols(self, names: Iterable[str]) -> dict[str, Symbol]:
        """Fully parse symbols and their ancestors."""
        wanted = list(names)
        chains = {name: self.chain(name) for name in wanted}
        by_file: dict[Path, list[str]] = {}
        for name in dict.fromkeys(n for chain in chains.values() for n in chain.names):
            by_file.setdefault(self._entries[name].file, []).append(name)
        nodes: dict[str, Node] = {}
        for file, members in by_file.items():
            text = read_text(file)
            if _stamp(file) != self._stamps[file]:
                raise OkmError(
                    ErrorKind.CONFLICT,
                    f"{file.name} changed while it was being read.",
                    reason="revision_mismatch",
                    paths=[str(file)],
                    hint="Retry the call.",
                )
            for name in members:
                entry = self._entries[name]
                nodes[name] = parse(text[entry.start : entry.end], path=file).root
        return {
            name: Symbol(
                name, self, chains[name], tuple(nodes[ancestor] for ancestor in chains[name].names)
            )
            for name in wanted
        }

    def symbol(self, name: str) -> Symbol:
        return self.symbols([name])[name]


def _index_symbols(text: str, path: Path) -> tuple[int | None, dict[str, _Entry]]:
    """The format version and the symbols of one file."""
    version: int | None = None
    entries: dict[str, _Entry] = {}
    pos = _open(text, path, "kicad_symbol_lib")
    try:
        while True:
            if opening := _SYMBOL.match(text, pos):
                extends, properties, pos = _index_symbol(text, opening.end())
                name = unquote(opening[2])
                entry = _Entry(path, opening.start(1), pos, extends, properties)
                entries.setdefault(name, entry)
                continue
            item = _ITEM.match(text, pos)
            if item is None:
                raise _NotScannableError
            pos = item.end()
            if item.lastindex == 3:
                break
            if item.lastindex == 2 and text.startswith("(version", item.start(2)):
                number = _words(text, item.start(2), pos)[-1]
                version = int(number) if number.isdigit() else None
        if text[pos:].strip():
            raise _NotScannableError
    except _NotScannableError:
        raise _explain(text, path) from None
    return version, entries


def _index_symbol(text: str, start: int) -> tuple[str | None, dict[str, str], int]:
    """The parent, the properties and the end of the symbol whose name ends at ``start``."""
    extends = None
    properties: dict[str, str] = {}
    children = _scan(text, start)
    while True:
        try:
            child, end = next(children)
        except StopIteration as stop:
            return extends, properties, stop.value
        if text.startswith("(property", child):
            parts = _words(text, child, end)[1:]
            if len(parts) == 3 and parts[0] == "private":
                del parts[0]
            if len(parts) >= 2:
                properties[sys.intern(parts[0])] = parts[1]
        elif text.startswith("(extends", child):
            extends = next(iter(_words(text, child, end)[1:]), None)


_symbol_cache: _Cache[SymbolLibrary] = _Cache(200_000)


def load_symbols(path: Path) -> SymbolLibrary:
    """Index a symbol library, or return the cached index when no file changed."""
    directory = path.is_dir()
    try:
        files = sorted(path.glob("*.kicad_sym")) if directory else [path]
        stamps: dict[Path, object] = {file: _stamp(file) for file in files}
    except FileNotFoundError as exc:
        raise OkmError(
            ErrorKind.NOT_FOUND,
            f"No such symbol library: {path}",
            what="library",
            name=path.name,
            path=str(path),
        ) from exc

    def build() -> tuple[SymbolLibrary, int]:
        version: int | None = None
        entries: dict[str, _Entry] = {}
        for file in files:
            found, symbols = _index_symbols(read_text(file), file)
            version = max(version or 0, found or 0) or None
            entries = {**symbols, **entries} if directory else symbols
        layout: Literal["file", "directory"] = "directory" if directory else "file"
        return SymbolLibrary(path, layout, version, entries, stamps), len(entries) + 1

    return _symbol_cache.get(str(path), stamps, build)


def footprint_names(path: Path) -> list[str]:
    """Footprints in a ``.pretty`` folder, sorted without regard to case."""
    try:
        with os.scandir(path) as entries:
            names = [e.name[:-10] for e in entries if e.name.endswith(".kicad_mod")]
    except OSError as exc:
        raise OkmError(
            ErrorKind.NOT_FOUND,
            f"Cannot read the footprint library {path}: {exc.strerror}",
            what="library",
            name=path.stem,
            path=str(path),
        ) from exc
    return sorted(names, key=lambda n: (n.lower(), n))


_footprint_cache: _Cache[tuple[str, str]] = _Cache(50_000)


def footprint_summary(file: Path) -> tuple[str, str]:
    """A footprint's description and tags."""

    def build() -> tuple[tuple[str, str], int]:
        found: dict[str, str] = {}
        text = read_text(file)
        try:
            for start, end in _scan(text, _open(text, file, "footprint")):
                words = _words(text, start, end)
                if len(words) > 1 and words[0] in {"descr", "tags"}:
                    found[words[0]] = words[1]
                if len(found) == 2 or words[:1] == ["pad"]:  # both come before the pads
                    break
        except _NotScannableError:
            raise _explain(text, file) from None
        return (found.get("descr", ""), found.get("tags", "")), 1

    return _footprint_cache.get(str(file), _stamp(file), build)


# Symbols and pins (A-LIB-03, A-LIB-10)


@dataclass(frozen=True)
class Pin:
    """A pin in symbol coordinates, +Y up. ``x``, ``y`` is where a wire attaches."""

    number: str
    name: str
    type: str
    style: str
    unit: int  # 0 is common to all units
    body_style: int  # 0 is common to all body styles
    x: float
    y: float
    angle: float
    length: float
    hidden: bool
    alternates: tuple[tuple[str, str, str], ...] = ()  # name, type, style


@dataclass(frozen=True)
class Property:
    name: str
    value: str
    x: float
    y: float
    angle: float
    hidden: bool


_UNIT = re.compile(r"_(\d+)_(\d+)\Z")


def is_hidden(node: Node) -> bool:
    """``(hide yes)`` or a bare ``hide``, on the item or in its effects."""
    for holder in (node, node.find("effects")):
        if holder is not None and (
            _flag(holder, "hide") or any(a.raw == "hide" for a in holder.atoms())
        ):
            return True
    return False


def natural_key(text: str) -> list[tuple[int, int, str]]:
    """Sort key that compares digit runs as numbers, so ``A2`` comes before ``A10``."""
    runs = re.findall(r"[0-9]+|[^0-9]+", text)
    return [(0, int(run), "") if run[0] in "0123456789" else (1, 0, run) for run in runs]


@dataclass(frozen=True)
class Symbol:
    """A library symbol with its ancestors applied. Units and pins come from the last one."""

    name: str
    library: SymbolLibrary
    chain: Chain
    #: Parsed lists of the symbol and its ancestors, nearest first. Copy before editing.
    nodes: tuple[Node, ...]

    @property
    def base(self) -> Node:
        """The list that holds the units, graphics and pins."""
        return self.nodes[-1]

    @property
    def properties(self) -> list[Property]:
        merged: dict[str, Property] = {}
        for node in reversed(self.nodes):
            for item in node.find_all("property"):
                atoms = [a.value for a in item.atoms()]
                if len(atoms) > 2 and atoms[0] == "private":
                    del atoms[0]
                if len(atoms) >= 2:
                    x, y, angle = _at(item)
                    merged[atoms[0]] = Property(atoms[0], atoms[1], x, y, angle, is_hidden(item))
        return list(merged.values())

    def flag(self, head: str) -> bool:
        """An attribute such as ``in_bom``, from the nearest symbol that sets it."""
        node = next((n for n in self.nodes if n.find(head) is not None), None)
        return node is not None and _flag(node, head)

    @property
    def is_power(self) -> bool:
        return self.base.find("power") is not None

    def units(self) -> Iterator[tuple[int, int, Node]]:
        """Each unit number, body style and list. Items outside a unit are in unit 1."""
        yield 1, 1, self.base
        for node in self.base.find_all("symbol"):
            if match := _UNIT.search(node.get(0) or ""):
                yield int(match[1]), int(match[2]), node

    @property
    def unit_count(self) -> int:
        return max(unit for unit, _, _ in self.units())

    @property
    def body_styles(self) -> int:
        named = self.base.find("body_styles")  # KiCad 10
        names = [a.value for a in named.atoms()] if named is not None else []
        declared = 2 if names == ["demorgan"] else len(names)
        return max(declared, *(style for _, style, _ in self.units()))

    def pins(self) -> list[Pin]:
        """Every pin, ordered by unit, then pin number, then name."""
        found = [
            read_pin(node, unit, style)
            for unit, style, holder in self.units()
            for node in holder.find_all("pin")
        ]
        return sorted(found, key=lambda p: (p.unit, natural_key(p.number), p.name, p.body_style))

    def body_box(self) -> Box | None:
        """Bounds of the drawn graphics of all units, without text."""
        shapes = (node for _, _, holder in self.units() for node in holder.nodes())
        return bounds(shapes)


def _at(node: Node) -> tuple[float, float, float]:
    at = node.find("at")
    if at is None:
        return 0, 0, 0
    return at.get_float(0, 0) or 0, at.get_float(1, 0) or 0, at.get_float(2, 0) or 0


def read_pin(node: Node, unit: int, body_style: int) -> Pin:
    x, y, angle = _at(node)
    length = node.find("length")
    return Pin(
        number=node.value_of("number", "") or "",
        name=node.value_of("name", "") or "",
        type=node.get(0, "") or "",
        style=node.get(1, "") or "",
        unit=unit,
        body_style=body_style,
        x=x,
        y=y,
        angle=angle,
        length=(length.get_float(0, 0) or 0) if length is not None else 0,
        hidden=is_hidden(node),
        alternates=tuple(
            (a.get(0, "") or "", a.get(1, "") or "", a.get(2, "") or "")
            for a in node.find_all("alternate")
        ),
    )


# Geometry


Point = tuple[float, float]


@dataclass(frozen=True)
class Box:
    x_min: float
    y_min: float
    x_max: float
    y_max: float

    @classmethod
    def around(cls, points: Sequence[Point], margin: float = 0) -> Box | None:
        if not points:
            return None
        xs, ys = [p[0] for p in points], [p[1] for p in points]
        low, high = (min(xs), min(ys)), (max(xs), max(ys))
        return cls(
            round(low[0] - margin, 4),
            round(low[1] - margin, 4),
            round(high[0] + margin, 4),
            round(high[1] + margin, 4),
        )

    @property
    def width(self) -> float:
        return round(self.x_max - self.x_min, 4)

    @property
    def height(self) -> float:
        return round(self.y_max - self.y_min, 4)


def point(node: Node, head: str) -> Point | None:
    child = node.find(head)
    if child is None or len(child.atoms()) < 2:
        return None
    return child.get_float(0, 0) or 0, child.get_float(1, 0) or 0


def _circle_extremes(center: Point, radius: float) -> list[Point]:
    """Points at angles 0, 90, 180 and 270 degrees."""
    (x, y), r = center, radius
    return [(x + r, y), (x, y + r), (x - r, y), (x, y - r)]


def _arc_extremes(start: Point, mid: Point, end: Point) -> list[Point]:
    """The ends of a three-point arc and every axis extreme that lies on it."""
    (ax, ay), (bx, by), (cx, cy) = start, mid, end
    d = 2 * (ax * (by - cy) + bx * (cy - ay) + cx * (ay - by))
    if abs(d) < 1e-12:
        return [start, mid, end]
    a, b, c = ax * ax + ay * ay, bx * bx + by * by, cx * cx + cy * cy
    ox = (a * (by - cy) + b * (cy - ay) + c * (ay - by)) / d
    oy = (a * (cx - bx) + b * (ax - cx) + c * (bx - ax)) / d

    def turn(p: Point) -> float:
        return (math.atan2(p[1] - oy, p[0] - ox) - math.atan2(ay - oy, ax - ox)) % math.tau

    sweep, forward = turn(end), turn(mid) < turn(end)
    extremes = _circle_extremes((ox, oy), math.hypot(ax - ox, ay - oy))
    return [start, mid, end, *(p for p in extremes if (turn(p) < sweep) == forward)]


def _curve_extremes(points: Sequence[Point]) -> list[Point]:
    """The ends of a cubic Bezier curve and its axis extremes."""
    if len(points) != 4:
        return list(points)
    times = {0.0, 1.0}
    for axis in (0, 1):
        p0, p1, p2, p3 = (p[axis] for p in points)
        a, b, c = p3 - 3 * p2 + 3 * p1 - p0, 2 * (p2 - 2 * p1 + p0), p1 - p0
        if abs(a) < 1e-12:
            times |= {-c / b} if b else set()
        elif (root := b * b - 4 * a * c) >= 0:
            times |= {(-b + s * math.sqrt(root)) / (2 * a) for s in (1, -1)}

    def at(t: float, axis: int) -> float:
        p0, p1, p2, p3 = (p[axis] for p in points)
        u = 1 - t
        return u**3 * p0 + 3 * u * u * t * p1 + 3 * u * t * t * p2 + t**3 * p3

    return [(at(t, 0), at(t, 1)) for t in times if 0 <= t <= 1]


def outline(shape: Node) -> list[Point]:
    """Points that bound a line, rectangle, circle, arc, polygon or curve; none for others."""
    kind = shape.head.removeprefix("fp_").removeprefix("gr_")
    if kind == "circle":
        center, rim = point(shape, "center"), point(shape, "end")
        size = shape.find("radius")  # symbols give the radius, footprints a point on the circle
        radius = size.get_float(0, 0) if size is not None else None
        if center is not None and rim is not None:
            radius = math.dist(center, rim)
        return [] if center is None or radius is None else _circle_extremes(center, radius)
    if kind in {"line", "rect", "rectangle", "arc"}:
        corners = [point(shape, head) for head in ("start", "mid", "end")]
        found = [c for c in corners if c is not None]
        return _arc_extremes(*found) if kind == "arc" and len(found) == 3 else found
    if kind in {"poly", "polyline", "curve", "bezier"} and (pts := shape.find("pts")) is not None:
        corners = [(n.get_float(0, 0) or 0, n.get_float(1, 0) or 0) for n in pts.find_all("xy")]
        if kind in {"curve", "bezier"}:
            return _curve_extremes(corners)
        return corners + [p for arc in pts.find_all("arc") for p in outline(arc)]
    return []


def bounds(shapes: Iterable[Node]) -> Box | None:
    return Box.around([p for shape in shapes for p in outline(shape)])


# Name matching (A-LIB-04)


class NamePattern:
    """A case-insensitive query where ``*`` matches any run and the rest is literal."""

    def __init__(self, query: str) -> None:
        self.query = query.strip().lower()
        self._pieces = self.query.split("*")
        self._regex = re.compile(".*".join(map(re.escape, self._pieces)), re.DOTALL)

    def found_in(self, text: str) -> bool:
        return self._regex.search(text.lower()) is not None

    def match(self, name: str) -> Literal["exact", "prefix", "substring"] | None:
        if not self.found_in(name):
            return None
        if name.lower() == self.query:
            return "exact"
        first = self._pieces[0]
        return "prefix" if first and name.lower().startswith(first) else "substring"


def _distance(a: str, b: str, limit: int) -> int:
    """Levenshtein distance, or ``limit + 1`` when it is larger than ``limit``."""
    if abs(len(a) - len(b)) > limit:
        return limit + 1
    row = list(range(len(b) + 1))
    for i, char in enumerate(a, 1):
        previous, row[0] = row[0], i
        for j, other in enumerate(b, 1):
            previous, row[j] = row[j], min(row[j] + 1, row[j - 1] + 1, previous + (char != other))
        if min(row) > limit:
            return limit + 1
    return min(row[-1], limit + 1)


def nearest(name: str, known: Iterable[str], count: int = 5) -> list[str]:
    """Known names close to ``name``: equal but for case, then by shared prefix, then typos."""
    wanted = name.lower()
    ranked: list[tuple[bool, int, int, str]] = []
    for candidate in known:
        other = candidate.lower()
        # A shared prefix of characters, not of path parts, on purpose.
        shared = len(os.path.commonprefix([wanted, other]))  # noqa: RUF071
        # Short names are all within a few edits of each other, so typos need some overlap.
        distance = _distance(wanted, other, min(3, len(wanted) - 1))
        if shared >= 2 or distance < min(4, len(wanted)):
            ranked.append((wanted != other, -shared, distance, candidate))
    return [entry[-1] for entry in sorted(ranked)[:count]]


# The resolver


class Libraries:
    """The libraries visible to one call, from the project's and the user's tables."""

    def __init__(self, paths: KiCadPaths, project_dir: Path | None, warn: Warn) -> None:
        self.paths = paths
        self.project_dir = project_dir
        self.warn = warn
        self._effective: dict[Kind, list[Library]] = {}

    # Tables

    def project_table(self, kind: Kind) -> Path | None:
        path = self.project_dir / kind.table if self.project_dir else None
        return path if path is not None and path.is_file() else None

    def global_table(
        self, kind: Kind
    ) -> tuple[Path | None, Literal["user", "kicad_template", "none"]]:
        """The user's global table, or KiCad's template for it before KiCad's first start."""
        config, template = self.paths.config_dir, self.paths.stock.get("TEMPLATE")
        if config is not None and (config / kind.table).is_file():
            return config / kind.table, "user"
        if template is not None and (template / kind.table).is_file():
            return template / kind.table, "kicad_template"
        return None, "none"

    def read_table(self, path: Path, kind: Kind, project_dir: Path | None) -> Table:
        """One table file. A row that makes no sense is skipped with a warning."""
        data = read_bytes(path)
        root = parse(data, path=path).root
        if root.head != kind.root:
            raise OkmError(
                ErrorKind.INVALID_ARGUMENT,
                f"{path.name} is not a {kind.label.replace('_', ' ')} library table.",
                field="table",
                reason="wrong_file_type",
                path=str(path),
            )
        rows: list[TableRow] = []
        for node in root.find_all("lib"):
            name, uri = node.value_of("name"), node.value_of("uri")
            if not name or uri is None:
                self.warn("table_row_skipped", f"A row of {path} has no name or no URI.")
                continue
            resolved, unresolved = self.resolve_uri(uri, path.parent, project_dir)
            rows.append(
                TableRow(
                    name=name,
                    type=node.value_of("type", "") or "",
                    uri=uri,
                    options=node.value_of("options", "") or "",
                    description=node.value_of("descr", "") or "",
                    disabled=_flag(node, "disabled"),
                    hidden=_flag(node, "hidden"),
                    path=resolved,
                    unresolved=tuple(unresolved),
                )
            )
        version = root.value_of("version", "") or ""
        number = int(version) if version.isdigit() else None
        return Table(path, number, file_revision(data), tuple(rows))

    def resolve_uri(
        self, uri: str, folder: Path, project_dir: Path | None
    ) -> tuple[Path | None, list[str]]:
        """Where a table row leads, and the variables in it that have no value.

        ``folder`` is the table's own folder, which relative paths start from.
        """
        extra = {"KIPRJMOD": str(project_dir)} if project_dir else {}
        text, unresolved = self.paths.expand(uri, extra)
        if unresolved or not text or "://" in text:
            return None, unresolved
        # abspath normalises ".." without resolving links, as KiCad does.
        path = Path(os.path.abspath(folder / os.path.expanduser(text)))  # noqa: PTH100, PTH111
        marker = "KiCad.app/Contents/"
        if not path.exists() and marker in str(path):  # the app was moved or renamed
            inside = str(path).rpartition(marker)[2]
            moved = (share.parent / inside for share in self.paths.shares)
            path = next((m for m in moved if m.exists()), path)
        return path, []

    def _follow(
        self,
        table: Path,
        kind: Kind,
        scope: Scope,
        project_dir: Path | None,
        via: tuple[str, ...],
        chain: tuple[str, ...],
    ) -> Iterator[Library]:
        """The enabled rows of a table, with nested tables replaced by their rows."""
        real = os.path.realpath(table)
        name = via[-1] if via else table.name
        if real in chain:
            self.warn("table_cycle", f"The nested table {name} contains itself.")
            return
        if len(chain) > MAX_TABLE_DEPTH:
            limit = f"more than {MAX_TABLE_DEPTH} levels deep"
            self.warn("table_depth_limit", f"The table {name} is nested {limit}.")
            return
        for row in self.read_table(table, kind, project_dir).rows:
            if row.disabled:
                continue
            if not row.is_table:
                yield Library(scope, row, via)
                continue
            inner = (*via, row.name)
            try:
                if row.path is None:
                    raise OkmError(ErrorKind.NOT_FOUND, f"{row.uri} cannot be resolved.")
                yield from self._follow(row.path, kind, scope, project_dir, inner, (*chain, real))
            except OkmError as exc:
                self.warn("table_unreadable", f"The nested table {row.name}: {exc.message}")

    def nested(
        self, table: Table, row: TableRow, kind: Kind, project_dir: Path | None
    ) -> list[Library]:
        """The libraries reached through one ``Table`` row."""
        if row.path is None or not row.exists:
            return []
        chain = (os.path.realpath(table.path),)
        try:
            return list(self._follow(row.path, kind, "global", project_dir, (row.name,), chain))
        except OkmError as exc:
            self.warn("table_unreadable", f"The nested table {row.name}: {exc.message}")
            return []

    def listing(
        self, kind: Kind, scope: Literal["project", "global", "all"] = "all", *, strict: bool = True
    ) -> list[Library]:
        """Registered libraries, project rows first. ``strict`` raises for a broken top table."""
        tables: list[tuple[Scope, Path | None]] = [
            ("project", self.project_table(kind)),
            ("global", self.global_table(kind)[0]),
        ]
        found: list[Library] = []
        for origin, table in tables:
            if table is None or (scope != "all" and scope != origin):
                continue
            try:
                found += self._follow(table, kind, origin, self.project_dir, (), ())
            except OkmError as exc:
                if strict:
                    exc.fields["field"] = "table"
                    raise
                self.warn("table_unreadable", exc.message)
        own = {entry.nickname for entry in found if entry.scope == "project"}
        return [
            replace(entry, shadowed=True)
            if entry.scope == "global" and entry.nickname in own
            else entry
            for entry in found
        ]

    def effective(self, kind: Kind) -> list[Library]:
        """What KiCad would use: the first enabled row of each nickname. Read once per call."""
        if kind not in self._effective:
            unique: dict[str, Library] = {}
            for entry in self.listing(kind, strict=False):
                unique.setdefault(entry.nickname, entry)
            self._effective[kind] = list(unique.values())
        return self._effective[kind]

    # Libraries

    def library_path(self, kind: Kind, nickname: str) -> Path:
        """Where a nickname leads: the tables first, then KiCad's stock folder."""
        known = [entry.nickname for entry in self.effective(kind)]
        row = next((e.row for e in self.effective(kind) if e.nickname == nickname), None)
        if row is not None:
            if row.path is None or not row.exists:
                raise OkmError(
                    ErrorKind.NOT_FOUND,
                    f"The library {nickname} is registered, but {row.uri} does not exist.",
                    what="library",
                    name=nickname,
                    unresolved_variables=list(row.unresolved) or None,
                )
            if not row.is_kicad:
                raise OkmError(
                    ErrorKind.UNSUPPORTED_CAPABILITY,
                    f"The library {nickname} has the type {row.type}, which cannot be read.",
                    capability="library_type",
                    detected=row.type,
                )
            return row.path
        stock = self.paths.stock.get(kind.variable)
        suffixes = (".pretty",) if kind is Kind.FOOTPRINT else (".kicad_sym", ".kicad_symdir")
        if stock is not None and not re.search(r"[/\\]", nickname):
            for suffix in suffixes:
                if (path := stock / f"{nickname}{suffix}").exists():
                    return path
        raise OkmError(
            ErrorKind.NOT_FOUND,
            f"No {kind.label} library is called {nickname}.",
            what="library",
            name=nickname,
            suggestions=nearest(nickname, known),
            known_libraries=known[:20],
            available_count=len(known),
            searched=[*self._tables(kind), *([str(stock)] if stock else [])],
            hint=f"Call list_{kind.label}_libraries to see what is registered.",
        )

    def _tables(self, kind: Kind) -> list[str]:
        tables = (self.project_table(kind), self.global_table(kind)[0])
        return [str(t) for t in tables if t] or list(self.paths.config_searched)

    def nickname_of(self, kind: Kind, path: Path) -> str | None:
        """The nickname under which a library is known, if any."""
        real = os.path.realpath(path)
        for entry in self.effective(kind):
            if entry.row.path is not None and os.path.realpath(entry.row.path) == real:
                return entry.nickname
        stock = self.paths.stock.get(kind.variable)
        # Compared as realpath strings.
        if stock is not None and os.path.realpath(stock) == os.path.dirname(real):  # noqa: PTH120
            taken = {entry.nickname for entry in self.effective(kind)}
            return None if path.stem in taken else path.stem
        return None

    def symbol_libraries(self) -> Iterator[tuple[str, SymbolLibrary]]:
        """Every readable registered symbol library. Unreadable ones become warnings."""
        for entry in self.effective(Kind.SYMBOL):
            if (library := self.open_symbols(entry)) is not None:
                yield entry.nickname, library

    def open_symbols(self, entry: Library) -> SymbolLibrary | None:
        row = entry.row
        if row.path is None or not row.exists:
            reason = f"{row.uri} does not exist"
        elif not row.is_kicad:
            reason = f"the type {row.type} cannot be read"
        else:
            try:
                return load_symbols(row.path)
            except OkmError as exc:
                reason = exc.message
        self.warn("library_skipped", f"{entry.nickname}: {reason}")
        return None

    # Items

    def symbol(self, lib_id: str) -> Symbol:
        """Resolve ``Nickname:Name``."""
        nickname, name = _require_lib_id(lib_id, "symbol")
        return self.symbol_in(load_symbols(self.library_path(Kind.SYMBOL, nickname)), name)

    def symbol_in(self, library: SymbolLibrary, name: str) -> Symbol:
        if name not in library:
            raise OkmError(
                ErrorKind.NOT_FOUND,
                f"{library.path.name} has no symbol called {name}.",
                what="symbol",
                name=name,
                suggestions=nearest(name, library.names),
                path=str(library.path),
            )
        symbol = library.symbol(name)
        if symbol.chain.missing is not None:
            self.warn(
                "extends_unresolved",
                f"{symbol.chain.names[-1]} extends {symbol.chain.missing}, "
                + ("a cycle." if symbol.chain.missing in library else "which is missing."),
            )
        return symbol

    def footprint_file(self, lib_id: str) -> Path:
        """Resolve ``Nickname:Name`` to its ``.kicad_mod`` file."""
        nickname, name = _require_lib_id(lib_id, "footprint")
        return self.footprint_in(self.library_path(Kind.FOOTPRINT, nickname), name)

    def footprint_in(self, library: Path, name: str) -> Path:
        path = library / f"{name}.kicad_mod"
        if re.search(r"[/\\]", name) or not path.is_file():
            raise OkmError(
                ErrorKind.NOT_FOUND,
                f"{library.name} has no footprint called {name}.",
                what="footprint",
                name=name,
                suggestions=nearest(name, footprint_names(library)),
                path=str(library),
            )
        return path


def _require_lib_id(text: str, field_name: str) -> tuple[str, str]:
    parts = split_lib_id(text)
    if parts is None:
        raise OkmError(
            ErrorKind.INVALID_ARGUMENT,
            f"{text!r} is not a library id of the form Library:Name.",
            field=field_name,
            reason="malformed_lib_id",
        )
    return parts
