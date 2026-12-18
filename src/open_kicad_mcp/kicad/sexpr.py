# SPDX-License-Identifier: Apache-2.0
"""Lossless reader, editor and writer for KiCad S-expression files.

A tree keeps, for every child, the original whitespace in front of it and its original text.
Unchanged nodes are written back as slices of the source, so an unedited file is byte-identical
and an edit only alters the bytes around the edited nodes. Nodes built in code carry no
whitespace; the writer lays them out the way KiCad does, with the file's own indentation.

Reading, copying and writing are iterative, so nesting depth is limited by memory only.
"""

from __future__ import annotations

import gc
import itertools
import re
from collections.abc import Iterable, Iterator
from decimal import ROUND_HALF_EVEN, Decimal, InvalidOperation
from pathlib import Path
from typing import Any, TypeAlias

from ..errors import ErrorKind, OkmError

_WS = " \t\r\n"
_TOKEN = re.compile(
    r'([ \t\r\n]*)(?:(\()|(\))|("[^"\\]*(?:\\.[^"\\]*)*")|([^ \t\r\n()"]+))', re.DOTALL
)
_BARE = re.compile(r'[^\s()"#][^\s()"]*\Z')
_ESCAPE = re.compile(r"\\(?:x([0-9a-fA-F]{1,2})|([0-7]{1,3})|(.))", re.DOTALL)
_SIMPLE_ESCAPES = {"n": "\n", "r": "\r", "t": "\t", "a": "\a", "b": "\b", "f": "\f", "v": "\v"}
_OUT_ESCAPES = str.maketrans({"\\": "\\\\", '"': '\\"', "\n": "\\n", "\r": "\\r", "\t": "\\t"})

# Lists KiCad keeps on one line with the lists before them.
_INLINE_HEADS = frozenset({"xy"})


def quote(value: str) -> str:
    """Return ``value`` as a quoted KiCad string token."""
    return '"' + value.translate(_OUT_ESCAPES) + '"'


def unquote(raw: str) -> str:
    """Return the value of a raw token, quoted or bare."""
    if not raw.startswith('"'):
        return raw
    body = raw[1:-1]
    if "\\" not in body:
        return body

    def expand(match: re.Match[str]) -> str:
        hexa, octal, char = match.groups()
        if hexa is not None:
            return chr(int(hexa, 16))
        if octal is not None:
            return chr(int(octal, 8) & 0xFF)
        return _SIMPLE_ESCAPES.get(char, char)

    return _ESCAPE.sub(expand, body)


def format_number(value: int | float | Decimal, places: int = 6) -> str:
    """Format a number the way KiCad does: no exponent, no trailing zeros, no negative zero."""
    if isinstance(value, int):
        return str(int(value))
    try:
        number = Decimal(repr(value)) if isinstance(value, float) else value
        rounded = number.quantize(Decimal(1).scaleb(-places), rounding=ROUND_HALF_EVEN)
        if not rounded.is_finite():
            raise InvalidOperation
    except InvalidOperation as exc:
        raise OkmError(
            ErrorKind.INVALID_ARGUMENT,
            f"{value!r} cannot be written as a number in a KiCad file.",
            reason="bad_number",
        ) from exc
    text = format(rounded, "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return "0" if text == "-0" else text


class Atom:
    """A bare or quoted token. ``raw`` is its exact text. Atoms are never modified in place."""

    __slots__ = ("raw",)

    def __init__(self, raw: str) -> None:
        self.raw = raw

    @property
    def quoted(self) -> bool:
        return self.raw.startswith('"')

    @property
    def value(self) -> str:
        return unquote(self.raw)

    def __repr__(self) -> str:
        return f"Atom({self.raw!r})"


AtomValue: TypeAlias = "str | int | float | Decimal | bool | Atom"
Child: TypeAlias = "Atom | Node"


def sym(text: str) -> Atom:
    """A bare token such as ``yes`` or ``smd``."""
    if not _BARE.match(text):
        raise ValueError(f"not a bare token: {text!r}")
    return Atom(text)


def to_atom(value: AtomValue) -> Atom:
    """Strings become quoted, numbers minimal decimals, booleans ``yes``/``no``."""
    if isinstance(value, Atom):
        return value
    if isinstance(value, bool):
        return Atom("yes" if value else "no")
    if isinstance(value, str):
        return Atom(quote(value))
    return Atom(format_number(value))


#: Versions are never reused, so no list, old or new, can show the version of another.
_VERSIONS = itertools.count(1)


class _Children(list["Child"]):
    """A node's children. Every change counts, whoever makes it, so indexes know they are old."""

    __slots__ = ("born", "keys", "owner", "version")

    def __init__(self, items: Iterable[Child] = (), owner: Node | None = None) -> None:
        super().__init__(items)
        self.version = self.born = next(_VERSIONS)
        self.owner = owner
        #: On the top of a tree: its log of key changes. It dies with the tree.
        self.keys: _KeyLog | None = None


class _KeyLog:
    """The nodes of one tree whose key may have changed, and how often the log started again."""

    __slots__ = ("epoch", "nodes")

    def __init__(self) -> None:
        self.nodes: list[Node] = []
        self.epoch = 0


#: Heads whose value identifies an item.
KEY_HEADS = frozenset({"uuid", "tstamp"})
#: Lists born before this may be in a document that some index has seen.
_FLOOR = [0]
#: Most entries in a tree's key log; then it starts again, and its indexes are made again.
_KEY_LOG_SIZE = 4096
#: Key changes in counted lists of trees that keep no log (a node cut loose, or a tree that no
#: index has stamped). They cannot be placed, so every index is made again. A count, no nodes.
_UNPLACED = [0]
#: How many counted lists got a new head. Rare, so it is counted apart for indexes by kind.
_HEADS = [0]


def head_changes() -> int:
    return _HEADS[0]


def _log_of(root: Node, make: bool) -> _KeyLog | None:
    children = root._children  # pyright: ignore[reportPrivateUsage]
    if not isinstance(children, _Children):
        return None
    if children.keys is None and make:
        children.keys = _KeyLog()
    return children.keys


def key_stamp(root: Node) -> tuple[int, int, int]:
    """Where the log of key changes of the tree under ``root`` is now; see :func:`key_changes`.

    The first stamp starts the tree's log.
    """
    log = _log_of(root, True)
    return (-1, 0, 0) if log is None else (log.epoch, len(log.nodes), _UNPLACED[0])


def key_changes(root: Node, since: tuple[int, int, int]) -> list[Node] | None:
    """The nodes under ``root`` whose list changed in a way that may change a key since ``since``.

    A key change is a ``(uuid ...)`` or ``(tstamp ...)`` changed, added or removed, or a new
    head. ``None`` means the log was started again since, so an index must be made again.

    Each tree that an index stamped keeps its own log, on its top node, so the log dies with
    the tree: no global holds a node. A change is logged in the tree that the node is in at the
    time. A change in a tree without a log, such as a node cut loose and put back around
    :meth:`Node.insert`, cannot be placed, so it makes every index old.

    Only lists that may be indexed are counted: an index calls :func:`mark_indexed` when it is
    made, and lists made after that are not counted while they are loose, which keeps building
    new items cheap. A node put into a counted list is counted from then on, and any key it
    brings with it is logged as it goes in.
    """
    log = _log_of(root, False)
    if log is None or since[0] != log.epoch or since[2] != _UNPLACED[0]:
        return None
    return log.nodes[since[1] :]


def change_stamp() -> int:
    """A stamp for :func:`unchanged_since`. Lists made or changed after it count higher."""
    return next(_VERSIONS)


def unchanged_since(stamp: int) -> int | None:
    """A new stamp when no list anywhere was made or changed since ``stamp``, else None.

    Changes in other threads also count, which only makes the answer None more often.
    """
    now = next(_VERSIONS)
    return now if now == stamp + 1 else None


def mark_indexed() -> None:
    """Count, from now on, changes of every list that exists now."""
    _FLOOR[0] = next(_VERSIONS)


def _log_key(children: _Children) -> None:
    owner = children.owner
    if owner is None:
        return
    top = owner
    while top.parent is not None:
        top = top.parent
    log = _log_of(top, False)
    if log is None:
        _UNPLACED[0] += 1
        return
    if len(log.nodes) >= _KEY_LOG_SIZE:
        log.nodes.clear()
        log.epoch += 1
    log.nodes.append(owner)


def _is_key(child: object) -> bool:
    return isinstance(child, Node) and child.head in KEY_HEADS


def _keyed(children: list[Any]) -> bool:
    head = children[0] if children else None
    return isinstance(head, Atom) and head.value in KEY_HEADS


def _touched(children: _Children, name: str, args: tuple[Any, ...]) -> list[Any]:
    """What a change of ``children`` puts in or takes out."""
    if name in ("append", "remove"):
        return [args[0]]
    if name == "insert":
        return [args[1]]
    if name in ("extend", "__iadd__"):
        return list(args[0])
    if name == "pop":
        return [children[args[0] if args else -1]] if children else []
    if name == "__delitem__":
        old = children[args[0]]
        return old if isinstance(args[0], slice) else [old]
    if name == "__setitem__":
        old = children[args[0]]
        new = list(args[1]) if isinstance(args[0], slice) else [args[1]]
        return [*(old if isinstance(args[0], slice) else [old]), *new]
    if name in ("clear", "__imul__"):
        return list(children)
    return []  # sort and reverse keep the same children


def _counted(name: str) -> Any:
    method = getattr(list, name)

    def change(self: _Children, *args: Any, **kwargs: Any) -> Any:
        self.version = next(_VERSIONS)
        if self.born >= _FLOOR[0]:  # loose since the last index was made
            return method(self, *args, **kwargs)
        touched = _touched(self, name, args)
        if _keyed(self) or any(map(_is_key, touched)):
            _log_key(self)
        for child in touched:  # what comes in is counted from now on
            if isinstance(child, Node) and isinstance(child._children, _Children):
                child._children.born = 0
        first = self[0] if self else None
        result = method(self, *args, **kwargs)
        if (self[0] if self else None) is not first:
            _HEADS[0] += 1
            _log_key(self)  # a new head: the node may have become a key or another kind
        return result

    change.__name__ = name
    return change


for _name in (
    "__setitem__",
    "__delitem__",
    "__iadd__",
    "__imul__",
    "append",
    "extend",
    "insert",
    "pop",
    "remove",
    "clear",
    "sort",
    "reverse",
):
    setattr(_Children, _name, _counted(_name))


#: The parser fills lists that nothing can have indexed yet, so it skips the count.
_grow = list.append


class Node:
    """A parenthesised list. ``head`` is its first token when that is an atom."""

    __slots__ = (
        "_children",
        "_dirty",
        "_end",
        "_gaps",
        "_src",
        "_start",
        "_tail",
        "parent",
    )

    def __init__(self) -> None:
        self._children: list[Child] = _Children(owner=self)
        # Whitespace before each child; None means "choose a layout when writing".
        self._gaps: list[str | None] = []
        self._tail = ""
        self.parent: Node | None = None
        self._src = ""
        self._start = 0
        self._end = 0
        self._dirty = True

    # Reading

    @property
    def head(self) -> str:
        first = self._children[0] if self._children else None
        return first.value if isinstance(first, Atom) else ""

    @property
    def children(self) -> tuple[Child, ...]:
        """All children, including the head atom."""
        return tuple(self._children)

    @property
    def changed(self) -> bool:
        return self._dirty

    @property
    def edits(self) -> int:
        """Changes whenever the children change, by any route, so that indexes know they are old."""
        children = self._children
        # A plain list put in place of the counted one is never trusted.
        return children.version if isinstance(children, _Children) else next(_VERSIONS)

    def nodes(self) -> Iterator[Node]:
        return (c for c in self._children if isinstance(c, Node))

    def atoms(self) -> list[Atom]:
        """The atoms after the head, skipping child lists."""
        return [c for c in self._children[1:] if isinstance(c, Atom)]

    def find(self, head: str) -> Node | None:
        return next(self.find_all(head), None)

    def find_all(self, head: str) -> Iterator[Node]:
        return (c for c in self._children if isinstance(c, Node) and c.head == head)

    def walk(self) -> Iterator[Node]:
        """This node and every list below it, in document order."""
        stack: list[Node] = [self]
        while stack:
            node = stack.pop()
            yield node
            stack.extend(c for c in reversed(node._children) if isinstance(c, Node))

    def get(self, index: int = 0, default: str | None = None) -> str | None:
        """The value of the ``index``-th atom after the head."""
        atoms = self.atoms()
        return atoms[index].value if -len(atoms) <= index < len(atoms) else default

    def get_float(self, index: int = 0, default: float | None = None) -> float | None:
        text = self.get(index)
        if text is None:
            return default
        if text == "unlocked" and self.head == "at":
            # KiCad 6 to 8 write (at x y [angle] unlocked) for text; no angle means 0.
            return default
        try:
            return float(text)
        except ValueError as exc:
            raise OkmError(
                ErrorKind.INVALID_ARGUMENT,
                f"Expected a number in ({self.head} ...), found {text!r}.",
                reason="parse_failed",
            ) from exc

    def value_of(self, head: str, default: str | None = None) -> str | None:
        """The first atom of the first ``(head ...)`` child."""
        node = self.find(head)
        return default if node is None else node.get(0, default)

    # Editing

    def _touch(self) -> None:
        node: Node | None = self
        while node is not None and not node._dirty:
            node._dirty = True
            node = node.parent

    def set(self, index: int, value: AtomValue) -> None:
        """Replace the ``index``-th atom after the head, or append when it is the next one.

        A string replaces a bare token as a bare token when it can, so ``yes`` stays unquoted.
        Setting an equal value changes nothing, so ``1.50`` keeps its text when set to 1.5.
        """
        positions = [i for i, c in enumerate(self._children) if i and isinstance(c, Atom)]
        if index == len(positions):
            self.insert(positions[-1] + 1 if positions else 1, to_atom(value))
            return
        if not 0 <= index < len(positions):
            raise IndexError(f"({self.head} ...) has {len(positions)} values, not {index + 1}")
        at = positions[index]
        old = self._children[at]
        assert isinstance(old, Atom)
        if isinstance(value, str):
            if old.value == value:
                return
            new = Atom(value) if not old.quoted and _BARE.match(value) else to_atom(value)
        else:
            new = to_atom(value)
            if new.raw == old.raw or _same_number(old.raw, new.raw):
                return
        self._children[at] = new
        self._touch()

    def set_child(self, head: str, *values: AtomValue) -> Node:
        """Set the atoms of the ``(head ...)`` child, adding the child when it is missing."""
        node = self.find(head)
        if node is None:
            return self.append(build(head, *values))
        for i, value in enumerate(values):
            node.set(i, value)
        for extra in node.atoms()[len(values) :]:
            node.remove(extra)
        return node

    def insert(self, position: int, child: Child) -> None:
        """Insert before ``children[position]``; the head is position 0."""
        if isinstance(child, Node):
            if child.parent is not None:
                raise ValueError("node already has a parent; remove or copy it first")
            ancestor: Node | None = self
            while ancestor is not None:
                if ancestor is child:
                    raise ValueError("a node cannot contain itself")
                ancestor = ancestor.parent
            child.parent = self
        self._children.insert(position, child)
        self._gaps.insert(position, None)
        self._touch()

    def append(self, child: Node) -> Node:
        self.insert(len(self._children), child)
        return child

    def insert_before(self, anchor: Node, child: Node) -> Node:
        self.insert(self._position(anchor), child)
        return child

    def insert_after(self, anchor: Node, child: Node) -> Node:
        self.insert(self._position(anchor) + 1, child)
        return child

    def remove(self, child: Child) -> None:
        at = self._position(child)
        del self._children[at]
        del self._gaps[at]
        if isinstance(child, Node):
            child.parent = None
        self._touch()

    def replace(self, old: Child, new: Child) -> None:
        """Put ``new`` where ``old`` was, with the same whitespace before it."""
        at = self._position(old)
        gap = self._gaps[at]
        self.insert(at, new)
        self.remove(old)
        self._gaps[at] = gap

    def copy(self) -> Node:
        """A detached deep copy with the same text."""
        root = _clone_shallow(self)
        stack = [root]
        while stack:
            node = stack.pop()
            for i, child in enumerate(node._children):
                if isinstance(child, Node):
                    twin = _clone_shallow(child)
                    twin.parent = node
                    node._children[i] = twin
                    stack.append(twin)
        return root

    def _position(self, child: Child) -> int:
        for i, candidate in enumerate(self._children):
            if candidate is child:
                return i
        raise ValueError(f"not a child of ({self.head} ...)")

    def __repr__(self) -> str:
        return f"<Node ({self.head} ...) {len(self._children)} children>"


def _same_number(a: str, b: str) -> bool:
    try:
        return Decimal(a) == Decimal(b)
    except InvalidOperation:
        return False


def _clone_shallow(node: Node) -> Node:
    twin = Node()
    twin._children = _Children(node._children, twin)
    twin._gaps = list(node._gaps)
    twin._tail = node._tail
    twin._src, twin._start, twin._end = node._src, node._start, node._end
    twin._dirty = node._dirty
    return twin


def build(head: str, *items: AtomValue | Node | None) -> Node:
    """Build a list: ``build("at", 1.27, 0, 90)``. ``None`` items are skipped."""
    node = Node()
    node.insert(0, sym(head))
    for item in items:
        if item is not None:
            node.insert(len(node._children), item if isinstance(item, Node) else to_atom(item))
    return node


class Document:
    """A parsed or new file: one root list plus the bytes around it."""

    def __init__(
        self,
        root: Node,
        *,
        prefix: str = "",
        suffix: str = "\n",
        newline: str = "\n",
        indent: str = "\t",
        path: str | None = None,
    ) -> None:
        self.root = root
        self.prefix = prefix
        self.suffix = suffix
        self.newline = newline
        self.indent = indent
        self.path = path

    @property
    def changed(self) -> bool:
        return self.root.changed

    @property
    def trailing_text(self) -> bool:
        """Whether text follows the root list. KiCad ignores it, and it is written back as is."""
        return bool(self.suffix.strip(_WS))

    def to_bytes(self) -> bytes:
        body = _write(self.root, self.newline, self.indent)
        return (self.prefix + body + self.suffix).encode("utf-8", "surrogateescape")


def parse(data: bytes | str, *, path: str | Path | None = None) -> Document:
    """Parse one S-expression file. Bytes that are not UTF-8 survive a round trip.

    Like KiCad, the parser reads the first list and keeps whatever follows it (a stray
    ``)``, a second list, other text) as the document's suffix, written back unchanged.
    ``#`` comment lines before the first list are kept in the prefix.
    """
    text = data.decode("utf-8", "surrogateescape") if isinstance(data, bytes) else data
    name = None if path is None else str(path)
    pos = _skip_comments(text, 1 if text.startswith("\ufeff") else 0)
    # A big tree is many small objects in cycles (parent links); the cyclic collector would
    # run over and over while it grows and find nothing to free. It runs once afterwards.
    collecting = gc.isenabled()
    gc.disable()
    try:
        return _parse(text, pos, name)
    finally:
        if collecting:
            gc.enable()


def _skip_comments(text: str, pos: int) -> int:
    """The position after any ``#`` comment lines that open the file."""
    while True:
        start = pos
        while start < len(text) and text[start] in _WS:
            start += 1
        if not text.startswith("#", start):
            return pos
        end = text.find("\n", start)
        pos = len(text) if end < 0 else end + 1


def _parse(text: str, pos: int, name: str | None) -> Document:
    match_token = _TOKEN.match
    root: Node | None = None
    current: Node | None = None
    while True:
        match = match_token(text, pos)
        if match is None:
            raise _syntax_error(text, pos, name, root is None)
        kind = match.lastindex
        gap = match[1]
        start = match.end(1)
        pos = match.end()
        if kind == 2:
            node = Node()
            node._src = text
            node._start = start
            node._dirty = False
            if current is None:
                root = node
            else:
                node.parent = current
                _grow(current._children, node)
                current._gaps.append(gap)
            current = node
        elif current is None:
            raise _parse_error(text, start, name, "expected '('")
        elif kind == 3:
            current._tail = gap
            current._end = pos
            current = current.parent
            if current is None:
                break
        else:
            raw = text[start:pos]
            if raw[0] == "#" and "\n" in gap:
                raise _parse_error(text, start, name, "comments are not supported")
            _grow(current._children, Atom(raw))
            current._gaps.append(gap)
    assert root is not None
    suffix = text[pos:]
    return Document(
        root,
        prefix=text[: root._start],
        suffix=suffix,
        newline="\r\n" if "\r\n" in text else "\n",
        indent=_detect_indent(root),
        path=name,
    )


def parse_file(path: str | Path) -> Document:
    return parse(read_bytes(path), path=path)


def read_bytes(path: str | Path) -> bytes:
    """Read a file, reporting the usual failures as structured errors."""
    try:
        return Path(path).read_bytes()
    except FileNotFoundError as exc:
        raise OkmError(ErrorKind.NOT_FOUND, f"No such file: {path}", path=str(path)) from exc
    except OSError as exc:
        raise OkmError(
            ErrorKind.INVALID_ARGUMENT,
            f"Cannot read {path}: {exc.strerror}",
            reason="read_failed",
            path=str(path),
        ) from exc


def _detect_indent(root: Node) -> str:
    for gap in root._gaps:
        if gap and "\n" in gap:
            indent = gap.rpartition("\n")[2]
            if indent:
                return indent
    return "\t"


def _syntax_error(text: str, pos: int, path: str | None, at_start: bool) -> OkmError:
    while pos < len(text) and text[pos] in _WS:
        pos += 1
    if pos < len(text):
        what = "unterminated string"
    elif at_start:
        what = "the file is empty"
    else:
        what = "unexpected end of file, ')' is missing"
    return _parse_error(text, pos, path, what)


def _parse_error(text: str, pos: int, path: str | None, what: str) -> OkmError:
    line = text.count("\n", 0, pos) + 1
    column = pos - text.rfind("\n", 0, pos)
    return OkmError(
        ErrorKind.INVALID_ARGUMENT,
        f"Cannot parse {path or 'the S-expression'} at line {line}, column {column}: {what}.",
        reason="parse_failed",
        path=path,
        line=line,
        column=column,
    )


def _write(root: Node, newline: str, indent: str) -> str:
    out: list[str] = []
    # Work items: text to emit, or a node with its depth.
    stack: list[str | tuple[Node, int]] = [(root, 0)]
    while stack:
        item = stack.pop()
        if isinstance(item, str):
            out.append(item)
        elif not item[0]._dirty:
            node = item[0]
            out.append(node._src[node._start : node._end])
        else:
            stack.extend(reversed(_layout(item[0], item[1], newline, indent)))
    return "".join(out)


def _layout(node: Node, depth: int, newline: str, indent: str) -> list[str | tuple[Node, int]]:
    """One edited or new node as text and child work items."""
    parts: list[str | tuple[Node, int]] = ["("]
    # New lists copy the gap of the nearest original sibling list, so a file keeps its layout.
    sibling = next(
        (
            g
            for c, g in zip(node._children, node._gaps, strict=True)
            if g is not None and isinstance(c, Node)
        ),
        None,
    )
    old_breaks = new_breaks = False
    previous: Child | None = None
    for child, stored in zip(node._children, node._gaps, strict=True):
        gap = stored
        if gap is None:
            if previous is None:
                gap = ""
            elif isinstance(child, Atom) or (
                child.head in _INLINE_HEADS and isinstance(previous, Node)
            ):
                gap = " "
            elif sibling is not None:
                gap = _single_break(sibling)
            else:
                gap = newline + indent * (depth + 1)
            new_breaks = new_breaks or "\n" in gap
        else:
            old_breaks = old_breaks or "\n" in gap
            if isinstance(child, Node):
                sibling = gap
            elif not gap and isinstance(previous, Atom) and not (previous.quoted or child.quoted):
                gap = " "
        if gap:
            parts.append(gap)
        parts.append(child.raw if isinstance(child, Atom) else (child, depth + 1))
        previous = child
    tail = node._tail
    if new_breaks and not old_breaks and "\n" not in tail:
        tail = newline + indent * depth
    elif not new_breaks and not old_breaks and "\n" in tail:
        tail = ""
    parts.append(tail + ")")
    return parts


def _single_break(gap: str) -> str:
    """The gap without blank lines."""
    head, newline, last = gap.rpartition("\n")
    if not newline:
        return gap or " "
    return ("\r\n" if head.endswith("\r") else "\n") + last
