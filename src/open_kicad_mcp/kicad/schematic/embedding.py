# SPDX-License-Identifier: Apache-2.0
"""Library symbols as a sheet holds them in ``lib_symbols`` (A-SCH-03).

``definition`` takes a symbol from a library, merges what it inherits and puts it in the format
of the sheet's KiCad release; ``embed`` adds it to a sheet that lacks it.
"""

from __future__ import annotations

import re
from typing import TYPE_CHECKING

from ...errors import ErrorKind, OkmError
from ..formats import FormatInfo
from ..libraries import Libraries, Symbol, is_hidden, split_lib_id
from ..sexpr import Node, build, sym

if TYPE_CHECKING:
    from .edit import SheetEdit

_SUB_UNIT = re.compile(r"_(\d+)_(\d+)\Z")
#: The attributes of a symbol in KiCad 10's order, with the values KiCad assumes.
_FLAGS = {
    "exclude_from_sim": False,
    "in_bom": True,
    "on_board": True,
    "in_pos_files": True,
    "duplicate_pin_numbers_are_jumpers": False,
}
#: Flags and property tokens that came with KiCad 10.
_NEW_FLAGS = ("in_pos_files", "duplicate_pin_numbers_are_jumpers")
_NEW_PROPERTY = ("show_name", "do_not_autoplace")


def relaid(node: Node) -> Node:
    """A copy that will be laid out anew, for a list that moves to another depth or file."""
    twin = Node()
    for child in node.children:
        twin.insert(len(twin.children), relaid(child) if isinstance(child, Node) else child)
    return twin


# Properties -------------------------------------------------------------------------------------


def property_name(node: Node) -> str:
    """The name in ``(property "Name" "value")`` or ``(property private "Name" "value")``."""
    atoms = node.atoms()
    private = len(atoms) > 2 and not atoms[0].quoted
    return atoms[1 if private else 0].value if atoms else ""


def is_private(node: Node) -> bool:
    return len(node.atoms()) > 2 and not node.atoms()[0].quoted


def find_property(node: Node, name: str) -> Node | None:
    return next((p for p in node.find_all("property") if property_name(p) == name), None)


def new_property(
    name: str,
    value: str,
    at: tuple[float, float, int],
    info: FormatInfo,
    *,
    hidden: bool = False,
    effects: Node | None = None,
) -> Node:
    if effects is None:
        effects = build("effects", build("font", build("size", 1.27, 1.27)))
    node = build("property", name, value, build("at", *at))
    if info.supports("property_show_name"):
        node.append(build("show_name", False))
        node.append(build("do_not_autoplace", False))
    node.append(effects)
    set_hidden(node, hidden, info)
    return node


def set_hidden(node: Node, hidden: bool, info: FormatInfo) -> None:
    """Show or hide a property, in the form of the file's KiCad release."""
    direct = info.supports("property_hide_direct")
    effects = node.find("effects")
    for holder in (node, effects):
        if holder is None:
            continue
        for old in list(holder.find_all("hide")):
            if hidden and (holder is node) == direct and old.get(0) == "yes":
                return
            holder.remove(old)
        for atom in holder.atoms():
            if atom.raw == "hide":
                holder.remove(atom)
    if not hidden:
        return
    if not direct:
        (effects or node.append(build("effects"))).append(build("hide", True))
    elif (at := node.find("at")) is not None:
        node.insert_after(at, build("hide", True))
    else:
        node.append(build("hide", True))


# From the library -------------------------------------------------------------------------------


def flatten(symbol: Symbol, lib_id: str) -> Node:
    """One list with everything the symbol inherits, named ``lib_id``."""
    if symbol.chain.missing is not None:
        raise OkmError(
            ErrorKind.NOT_FOUND,
            f"{lib_id} is derived from {symbol.chain.missing}, which its library does not have.",
            what="parent_symbol",
            name=symbol.chain.missing,
            path=str(symbol.library.path),
        )
    merged = relaid(symbol.base)
    merged.set(0, lib_id)
    for body in merged.find_all("symbol"):
        if match := _SUB_UNIT.search(body.get(0) or ""):
            body.set(0, symbol.name + match[0])
    for derived in reversed(symbol.nodes[:-1]):
        for node in derived.nodes():
            if node.head == "property":
                old = find_property(merged, property_name(node))
            elif node.head in _FLAGS:
                old = merged.find(node.head)
            else:
                continue
            if old is not None:
                merged.replace(old, relaid(node))
            else:
                insert_head(merged, relaid(node))
    return merged


def insert_head(definition: Node, node: Node) -> None:
    """Add a property or attribute after the others, in front of the units."""
    before = next((n for n in definition.nodes() if n.head in ("symbol", "embedded_fonts")), None)
    same = [n for n in definition.nodes() if n.head == node.head]
    if same:
        definition.insert_after(same[-1], node)
    elif before is not None:
        definition.insert_before(before, node)
    else:
        definition.append(node)


def to_format(definition: Node, info: FormatInfo) -> None:
    """Rewrite a definition the way the sheet's KiCad release stores it."""
    modern = info.supports("property_show_name")
    marker = definition.find("power")
    if marker is not None:
        if marker.get(0) == "local":
            info.require("fmt_local_power")
        kind = marker.get(0) or "global"
        definition.replace(marker, build("power", sym(kind)) if modern else build("power"))
    named = definition.find("body_styles")
    if named is not None and not modern:
        if [a.value for a in named.atoms()] != ["demorgan"]:
            info.require("fmt_body_styles")
        definition.remove(named)
    _set_flags(definition, modern)
    for node in list(definition.walk()):
        if node.head == "property":
            _property_to_format(node, info, modern)
        elif not modern and node.head in ("rectangle", "jumper_pin_groups"):
            if node.head == "jumper_pin_groups" and node.parent is not None:
                node.parent.remove(node)
            elif (radius := node.find("radius")) is not None:
                node.remove(radius)


def _set_flags(definition: Node, modern: bool) -> None:
    present = {head: definition.find(head) for head in _FLAGS}
    anchor = next((n for n in definition.nodes() if n.head in ("property", "symbol")), None)
    for head, default in _FLAGS.items():
        old = present[head]
        if old is not None:
            definition.remove(old)
        if modern or head not in _NEW_FLAGS:
            value = default if old is None else old.get(0, "yes") != "no"
            flag = build(head, value)
            definition.append(flag) if anchor is None else definition.insert_before(anchor, flag)


def _property_to_format(node: Node, info: FormatInfo, modern: bool) -> None:
    hidden = is_hidden(node)
    set_hidden(node, False, info)
    for head in _NEW_PROPERTY:
        token = node.find(head)
        if token is not None and not modern:
            node.remove(token)
        elif token is None and modern and (at := node.find("at")) is not None:
            after = node.find("show_name") or at
            node.insert_after(after, build(head, False))
    set_hidden(node, hidden, info)


def definition(libraries: Libraries, lib_id: str, info: FormatInfo) -> Node:
    """The self-contained definition of a library symbol, as a sheet of this format holds it."""
    if split_lib_id(lib_id) is None:
        raise OkmError(
            ErrorKind.INVALID_ARGUMENT,
            f"{lib_id!r} is not of the form Library:Symbol.",
            field="lib_id",
            reason="malformed_lib_id",
        )
    try:
        symbol = libraries.symbol(lib_id)
    except OkmError as exc:
        if exc.kind is ErrorKind.NOT_FOUND and exc.fields.get("what") == "library":
            exc.fields["what"] = "symbol_library"
            exc.hint = "Register it with register_symbol_library."
        raise
    node = flatten(symbol, lib_id)
    to_format(node, info)
    return node


# On the sheet -----------------------------------------------------------------------------------


def cache(sheet: Node) -> Node:
    """The ``lib_symbols`` list, added after the header when it is missing."""
    found = sheet.find("lib_symbols")
    if found is not None:
        return found
    header = ("version", "generator", "generator_version", "uuid", "paper", "title_block")
    last = [n for n in sheet.nodes() if n.head in header]
    node = build("lib_symbols")
    return sheet.insert_after(last[-1], node) if last else sheet.append(node)


def embedded(sheet: Node, name: str) -> Node | None:
    library = sheet.find("lib_symbols")
    nodes = library.find_all("symbol") if library is not None else ()
    return next((n for n in nodes if n.get(0) == name), None)


def embed(edit: SheetEdit, lib_id: str) -> Node:
    """The sheet's definition of ``lib_id``, taken from the library when the sheet has none."""
    found = embedded(edit.root, lib_id)
    if found is not None:
        return found
    return cache(edit.root).append(definition(edit.libraries, lib_id, edit.info))


def unit_count(definition: Node) -> int:
    return max([1, *(unit for unit, _, _ in parts_of(definition))])


def body_styles(definition: Node) -> list[str]:
    """The names of the body styles. Unnamed ones are called by their number."""
    named = definition.find("body_styles")
    names = [a.value for a in named.atoms()] if named is not None else []
    if names == ["demorgan"]:
        names = ["normal", "demorgan"]
    count = max([1, len(names), *(style for _, style, _ in parts_of(definition))])
    return names + [str(n) for n in range(len(names) + 1, count + 1)]


def parts_of(definition: Node) -> list[tuple[int, int, Node]]:
    """Each drawn part with its unit and body style; 0 stands for all of them."""
    matches = ((_SUB_UNIT.search(n.get(0) or ""), n) for n in definition.find_all("symbol"))
    return [(int(m[1]), int(m[2]), n) for m, n in matches if m is not None]
