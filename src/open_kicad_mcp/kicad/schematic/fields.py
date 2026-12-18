# SPDX-License-Identifier: Apache-2.0
"""Fields, attributes and designators of placed symbols. Changes apply to the nodes given."""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Literal

from ...errors import ErrorKind, OkmError
from ..formats import FormatInfo
from ..libraries import is_hidden, nearest
from ..sexpr import Node, build, sym
from .embedding import embedded, find_property, new_property, set_hidden
from .hierarchy import node_property
from .instances import instance_entries, is_annotated, owning_uses
from .symbols import mm, node_point, read_definitions

if TYPE_CHECKING:
    from .edit import SheetEdit

BUILT_IN = ("Reference", "Value", "Footprint", "Datasheet", "Description")
#: In the order KiCad writes them.
ATTRIBUTES = ("exclude_from_sim", "in_bom", "on_board", "in_pos_files", "dnp")
_BEFORE_ATTRIBUTES = ("lib_name", "lib_id", "at", "mirror", "unit", "body_style", "convert")
Action = Literal["set", "created", "removed", "moved"]


# Finding ----------------------------------------------------------------------------------------


def units_of(sheet: Node, reference: str) -> list[Node]:
    """Every placed unit with this Reference field, in file order."""
    return [s for s in sheet.find_all("symbol") if node_property(s, "Reference") == reference]


def require_units(sheet: Node, reference: str, unit: int | None = None) -> list[Node]:
    found = units_of(sheet, reference)
    if not found:
        known = {node_property(s, "Reference") for s in sheet.find_all("symbol")}
        raise OkmError(
            ErrorKind.NOT_FOUND,
            f"There is no {reference} on this sheet.",
            what="reference",
            name=reference,
            suggestions=nearest(reference, sorted(known)),
        )
    if unit is None:
        return found
    chosen = [s for s in found if unit_number(s) == unit]
    if not chosen:
        placed = sorted({unit_number(s) for s in found})
        raise OkmError(
            ErrorKind.NOT_FOUND,
            f"Unit {unit} of {reference} is not placed on this sheet; placed units: "
            f"{', '.join(map(str, placed))}.",
            what="unit",
            name=f"{reference} unit {unit}",
            placed_units=placed,
        )
    return chosen


def unit_number(symbol: Node) -> int:
    text = symbol.value_of("unit") or ""
    return int(text) if text.isdigit() else 1


def definition_of(sheet: Node, symbol: Node) -> Node | None:
    return embedded(sheet, symbol.value_of("lib_name") or symbol.value_of("lib_id") or "")


# Fields -----------------------------------------------------------------------------------------


@dataclass(frozen=True)
class FieldPlacement:
    """What to change about the text of a field. None keeps the current state."""

    x: float | None = None
    y: float | None = None
    rotation: int | None = None
    hide: bool | None = None
    justify: str | None = None
    font_size: float | None = None


def set_field(
    symbol: Node, name: str, value: str, info: FormatInfo, *, create: bool = True
) -> Action | None:
    """Set the text of a field; None when it already is. A new one is hidden, at the origin."""
    found = find_property(symbol, name)
    if found is not None:
        if found.get(1) == value:
            return None
        found.set(1, value)
        return "set"
    if not create:
        raise OkmError(
            ErrorKind.NOT_FOUND,
            f"{node_property(symbol, 'Reference')} has no field {name}.",
            what="field",
            name=name,
        )
    x, y = _origin(symbol)
    node = new_property(name, value, (x, y, 0), info, hidden=name not in ("Reference", "Value"))
    last = list(symbol.find_all("property"))
    symbol.insert_after(last[-1], node) if last else symbol.append(node)
    return "created"


def _origin(symbol: Node) -> tuple[float, float]:
    x, y = node_point(symbol.find("at"))
    return mm(x), mm(y)


def place_field(symbol: Node, name: str, spot: FieldPlacement, info: FormatInfo) -> bool:
    """Move, turn, hide or justify a field. Reports whether anything changed."""
    field = find_property(symbol, name)
    if field is None:
        raise OkmError(
            ErrorKind.NOT_FOUND,
            f"{node_property(symbol, 'Reference')} has no field {name}.",
            what="field",
            name=name,
        )
    before = tokens_of(field)
    at = field.find("at")
    if at is None:
        at = build("at", *_origin(symbol), 0)
        first = next(field.nodes(), None)
        field.append(at) if first is None else field.insert_before(first, at)
    for index, value in enumerate((spot.x, spot.y, spot.rotation)):
        if value is not None:
            at.set(index, value)
    if spot.hide is not None and spot.hide != is_hidden(field):
        set_hidden(field, spot.hide, info)
    if spot.justify is not None:
        set_justify(effects_of(field), spot.justify)
    if spot.font_size is not None:
        set_font_size(effects_of(field), spot.font_size)
    changed = tokens_of(field) != before
    if changed and (automatic := symbol.find("fields_autoplaced")) is not None:
        symbol.remove(automatic)
    return changed


def tokens_of(node: Node) -> tuple[object, ...]:
    """What a node says, without its layout, to tell whether an edit changed anything."""
    return tuple(tokens_of(c) if isinstance(c, Node) else c.value for c in node.children)


def effects_of(node: Node) -> Node:
    found = node.find("effects")
    if found is None:
        found = node.append(build("effects", build("font", build("size", 1.27, 1.27))))
    return found


def set_font_size(effects: Node, size: float) -> None:
    font = effects.find("font")
    if font is None:
        font = effects.append(build("font"))
    font.set_child("size", size, size)


def parse_justify(text: str) -> list[str]:
    """The tokens to write for ``left top`` and the like; none for ``center``."""
    words = text.split()
    sides = [w for w in words if w in ("left", "right")]
    levels = [w for w in words if w in ("top", "bottom")]
    alone = words == ["center"]
    single = len(sides) < 2 and len(levels) < 2 and len(sides + levels) == len(words)
    if not words or not (single or alone):
        raise OkmError(
            ErrorKind.INVALID_ARGUMENT,
            f"{text!r} is not a justification. Give one of left and right, one of top and "
            "bottom, or center alone.",
            field="justify",
            reason="bad_justify",
        )
    return sides + levels


def set_justify(effects: Node, text: str) -> None:
    words = parse_justify(text)
    old = effects.find("justify")
    # Mirrored text keeps its flag.
    keep = [a.value for a in old.atoms() if a.value == "mirror"] if old is not None else []
    if old is not None:
        effects.remove(old)
    if not words + keep:
        return
    node = build("justify", *(sym(w) for w in words + keep))
    font = effects.find("font")
    effects.insert_after(font, node) if font is not None else effects.append(node)


def justify_of(node: Node) -> str:
    """As ``set_justify`` takes it, so ``center`` when nothing is written."""
    effects = node.find("effects")
    found = effects.find("justify") if effects is not None else None
    words = [a.value for a in found.atoms() if a.value != "mirror"] if found is not None else []
    return " ".join(words) or "center"


def remove_field(symbol: Node, name: str) -> bool:
    found = find_property(symbol, name)
    if found is None:
        return False
    symbol.remove(found)
    return True


def refuse_built_in(names: Iterable[str], field: str) -> None:
    for name in names:
        if name in BUILT_IN:
            raise OkmError(
                ErrorKind.INVALID_ARGUMENT,
                f"{name} is a built-in field and cannot be removed.",
                field=field,
                reason="built_in_field",
            )


# Attributes -------------------------------------------------------------------------------------


def attributes_of(symbol: Node) -> dict[str, bool]:
    """The attributes the file holds, and KiCad's default for the ones it leaves out."""
    found = {h: symbol.value_of(h) for h in ATTRIBUTES}
    values = {
        head: head in ("in_bom", "on_board", "in_pos_files") if text is None else text != "no"
        for head, text in found.items()
    }
    if found["in_pos_files"] is None:
        del values["in_pos_files"]
    return values


def set_attribute(symbol: Node, head: str, value: bool, info: FormatInfo) -> bool:
    if head == "in_pos_files":
        info.require("fmt_in_pos_files")
    old = symbol.find(head)
    if old is not None:
        if (old.get(0, "yes") != "no") == value:
            return False
        symbol.replace(old, build(head, value))
        return True
    earlier = (*_BEFORE_ATTRIBUTES, *ATTRIBUTES[: ATTRIBUTES.index(head)])
    last = [n for n in symbol.nodes() if n.head in earlier]
    symbol.insert_after(last[-1], build(head, value))
    return True


def style_of(symbol: Node) -> int:
    text = symbol.value_of("body_style") or symbol.value_of("convert") or ""
    return int(text) if text.isdigit() else 1


def set_style(symbol: Node, style: int, info: FormatInfo) -> bool:
    if style == style_of(symbol):
        return False
    head = "body_style" if info.supports("fmt_body_styles") else "convert"
    for old in [n for n in symbol.nodes() if n.head in ("body_style", "convert")]:
        symbol.remove(old)
    if style > 1 or head == "body_style":
        anchor = symbol.find("unit") or symbol.find("at")
        node = build(head, style)
        symbol.insert_after(anchor, node) if anchor is not None else symbol.append(node)
    return True


def set_alternate(sheet: Node, symbol: Node, pin: str, name: str | None) -> bool | None:
    """Choose an alternate function of a pin, or its primary one with None.

    Reports whether anything changed, or None when the unit has no such pin.
    """
    definition = read_definitions(sheet).get(
        symbol.value_of("lib_name") or symbol.value_of("lib_id") or ""
    )
    unit, style = unit_number(symbol), style_of(symbol)
    pins = [
        p
        for p in (definition.pins if definition is not None else ())
        if p.number == pin and p.unit in (0, unit) and p.style in (0, style)
    ]
    if not pins:
        return None
    if name is not None and name not in pins[0].alternates:
        known = sorted(pins[0].alternates)
        raise OkmError(
            ErrorKind.INVALID_ARGUMENT,
            f"Pin {pin} has no alternate {name}; it has {', '.join(known) if known else 'none'}.",
            field="pin_alternates",
            reason="unknown_alternate",
            alternates=known,
        )
    entry = next((p for p in symbol.find_all("pin") if p.get(0) == pin), None)
    if entry is None:
        if name is None:
            return False
        others = list(symbol.find_all("pin"))
        entry = build("pin", pin)
        anchor = others[-1] if others else list(symbol.find_all("property"))[-1]
        symbol.insert_after(anchor, entry)
    old = entry.find("alternate")
    if (old.get(0) if old is not None else None) == name:
        return False
    if old is not None:
        entry.remove(old)
    if name is not None:
        entry.append(build("alternate", name))
    return True


def alternates_of(symbol: Node) -> dict[str, str]:
    return {
        pin.get(0) or "": name
        for pin in symbol.find_all("pin")
        if (name := pin.value_of("alternate")) is not None
    }


# Designators ------------------------------------------------------------------------------------


def rename(symbol: Node, reference: str) -> bool:
    """Write a designator to the field and to every use of the sheet."""
    changed = set_reference_field(symbol, reference)
    instances = symbol.find("instances")
    for project in instances.find_all("project") if instances is not None else ():
        for path in project.find_all("path"):
            if path.value_of("reference") != reference:
                path.set_child("reference", reference)
                changed = True
    return changed


def set_reference_field(symbol: Node, reference: str) -> bool:
    field = find_property(symbol, "Reference")
    if field is None or field.get(1) == reference:
        return False
    field.set(1, reference)
    return True


def check_renamed(edit: SheetEdit, renamed: Mapping[str, Sequence[Node]]) -> None:
    """Refuse new designators that a different part of the project already has.

    ``renamed`` is each new designator and the units that now carry it. Another unit of the same
    symbol may share it.
    """
    for reference, units in renamed.items():
        if not is_annotated(reference):
            continue
        lib_ids = {u.value_of("lib_id") for u in units}
        numbers = {unit_number(u) for u in units}
        mine = {id(u) for u in units}
        conflict = len(lib_ids) > 1 or len(numbers) < len(units)
        for path, file in edit.hierarchy.files.items():
            root = edit.root if path == edit.path else file.root
            for other in units_of(root, reference):
                if id(other) not in mine:
                    part = other.value_of("lib_id") in lib_ids
                    conflict = conflict or not part or unit_number(other) in numbers
        if conflict:
            raise OkmError(
                ErrorKind.CONFLICT,
                f"{reference} is already used by another part.",
                reason="reference_in_use",
                name=reference,
            )


# One use of a shared sheet ----------------------------------------------------------------------


@dataclass(frozen=True)
class InstanceRename:
    """A part renamed in one use of its sheet: the units changed and whether the field followed."""

    path: str
    units: list[Node]
    field_written: bool


def sheet_use(edit: SheetEdit, wanted: str) -> tuple[str, list[str]]:
    """The UUID path of the use of this sheet that ``wanted`` names, and every use in page order.

    ``wanted`` is the UUID path, as in the instance data, or KiCad's readable path such as
    ``/ch1/``. A trailing slash is optional for both.
    """
    uses = edit.hierarchy.uses(edit.path)
    key = wanted.rstrip("/")
    for use in uses:
        if key in (use.uuid_path.rstrip("/"), use.sheet_path.rstrip("/")):
            return use.uuid_path, [u.uuid_path for u in uses]
    raise OkmError(
        ErrorKind.NOT_FOUND,
        f"{edit.path.name} has no use {wanted} in this design.",
        what="sheet_instance_path",
        name=wanted,
        candidates=[f"{u.uuid_path} ({u.sheet_path})" for u in uses],
    )


def _entry(symbol: Node, project: str, path: str) -> Node | None:
    return next((n for p, n in instance_entries(symbol, project) if p == path), None)


def rename_in_use(edit: SheetEdit, reference: str, use: str, new: str) -> InstanceRename:
    """Give the part called ``reference`` in one use of this sheet the designator ``new``.

    Only that use's ``instances`` entry changes on each unit. The Reference field follows when the
    use is the sheet's first in page order, whose designator the field shows.
    """
    project = owning_uses(edit).project
    path, uses = sheet_use(edit, use)
    symbols = list(edit.root.find_all("symbol"))
    units = [
        s
        for s in symbols
        if (entry := _entry(s, project, path)) is not None
        and entry.value_of("reference") == reference
    ]
    if not units:
        by_field = units_of(edit.root, reference)
        if by_field and all(_entry(s, project, path) is None for s in by_field):
            raise OkmError(
                ErrorKind.STALE_TARGET,
                f"{reference} has no instance data for {use}.",
                reason="stale_instance_metadata",
                hint="Run annotate_schematic, which adds missing entries.",
                path=str(edit.path),
            )
        known = sorted(
            {
                n.value_of("reference") or ""
                for s in symbols
                if (n := _entry(s, project, path)) is not None
            }
        )
        raise OkmError(
            ErrorKind.NOT_FOUND,
            f"There is no {reference} in {use}.",
            what="reference",
            name=reference,
            suggestions=nearest(reference, known),
        )
    for unit in units:
        entry = _entry(unit, project, path)
        assert entry is not None
        entry.set_child("reference", new)
    first = path == uses[0]
    if first:
        for unit in units:
            set_reference_field(unit, new)
    _check_free(edit, project, units, path, new)
    return InstanceRename(path, units, first)


def _check_free(edit: SheetEdit, project: str, units: list[Node], path: str, new: str) -> None:
    """Refuse ``new`` when another part, or this part in another use, already has it."""
    if not is_annotated(new):
        return
    mine = {id(u) for u in units}
    lib_ids = {u.value_of("lib_id") for u in units}
    numbers = {unit_number(u) for u in units}
    design = {use.uuid_path for use in edit.hierarchy.instances}
    for file_path, file in edit.hierarchy.files.items():
        root = edit.root if file_path == edit.path else file.root
        for symbol in root.find_all("symbol"):
            entries = [(p, n) for p, n in instance_entries(symbol, project) if p in design]
            if id(symbol) in mine:
                # This part in the other uses of the sheet is another part on the board.
                entries = [(p, n) for p, n in entries if p != path]
            taken = [p for p, n in entries if n.value_of("reference") == new]
            if id(symbol) not in mine and not entries and node_property(symbol, "Reference") == new:
                taken = [path]
            for where in taken:
                # Another unit of the same package in the same use may share the designator.
                same_part = (
                    id(symbol) not in mine
                    and where == path
                    and file_path == edit.path
                    and symbol.value_of("lib_id") in lib_ids
                    and unit_number(symbol) not in numbers
                )
                if not same_part:
                    raise OkmError(
                        ErrorKind.CONFLICT,
                        f"{new} is already used by another part.",
                        reason="reference_in_use",
                        name=new,
                        sheet_instance_path=where,
                    )
