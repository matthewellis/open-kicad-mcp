# SPDX-License-Identifier: Apache-2.0
"""Labels of every kind as KiCad writes them, and what their anchor touches (A-SCH-11, A-SCH-26)."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Literal, TypeAlias

from ...errors import ErrorKind, OkmError
from ..documents import new_uuid
from ..formats import FormatInfo
from ..sexpr import Node, build, sym
from .connectivity import BusEntry, Item, Label, LabelType, Pin, SheetGraph, SheetPin, Wire
from .embedding import find_property, new_property, property_name
from .symbols import UNITS_PER_MM, Point, mm, node_point
from .wiring import step

LabelKind: TypeAlias = Literal["net_label", "global_label", "hierarchical_label", "directive"]
Attachment: TypeAlias = Literal["pin", "sheet_pin", "wire_end", "bus_entry", "wire", "bus", "none"]

HEADS: dict[LabelKind, str] = {
    "net_label": "label",
    "global_label": "global_label",
    "hierarchical_label": "hierarchical_label",
    "directive": "netclass_flag",
}
KINDS: dict[LabelType, LabelKind] = {
    "local": "net_label",
    "global": "global_label",
    "hierarchical": "hierarchical_label",
    "directive": "directive",
}
#: KiCad's own name for this field differs from the one it shows.
_STORED_FIELDS = {"Net Class": "Netclass"}
_SHOWN_FIELDS = {stored: shown for shown, stored in _STORED_FIELDS.items()}
_SHEET_REFERENCES = "Intersheetrefs"
_GAP = 1.27


def stored_name(net: str) -> str:
    """A net name as a label stores it."""
    if not net.strip() or any(c in net for c in "\n\r\t"):
        raise OkmError(
            ErrorKind.INVALID_ARGUMENT,
            "A net name must have text, on one line.",
            field="net",
            reason="bad_net_name",
        )
    return net.replace("/", "{slash}")


def effects(rotation: int, *vertical: str) -> Node:
    side = "left" if rotation in (0, 90) else "right"
    justify = build("justify", sym(side), *(sym(v) for v in vertical))
    return build("effects", build("font", build("size", 1.27, 1.27)), justify)


def label_node(
    kind: LabelKind,
    net: str,
    at: Point,
    rotation: int,
    info: FormatInfo,
    *,
    shape: str | None = None,
    length: float = 2.54,
    fields: Mapping[str, str] | None = None,
    uuid: str | None = None,
) -> Node:
    """A new label. ``net`` is the text as stored; a directive label has none."""
    directive = kind == "directive"
    default = "round" if directive else "input"
    node = build(
        HEADS[kind],
        "" if directive else net,
        build("length", length) if directive else None,
        None if kind == "net_label" else build("shape", sym(shape or default)),
        build("at", mm(at[0]), mm(at[1]), rotation),
        effects(rotation, *(("bottom",) if kind == "net_label" else ())),
        build("uuid", uuid or new_uuid()),
    )
    if kind == "global_label":
        # KiCad writes this field with every global label.
        place = (mm(at[0]), mm(at[1]), 0)
        value = "${INTERSHEET_REFS}"
        node.append(new_property(_SHEET_REFERENCES, value, place, info, hidden=True))
    for name, value in (fields or {}).items():
        set_field(node, name, value, info)
    return node


def fields_of(node: Node) -> dict[str, str]:
    """The user's fields of a label, by the names KiCad shows."""
    stored = {property_name(p): p.get(1) or "" for p in node.find_all("property")}
    stored.pop(_SHEET_REFERENCES, None)
    return {_SHOWN_FIELDS.get(name, name): value for name, value in stored.items()}


def set_field(node: Node, name: str, value: str | None, info: FormatInfo) -> None:
    """Set a field of a label, or remove it when the value is None."""
    if name == _SHEET_REFERENCES:
        raise OkmError(
            ErrorKind.INVALID_ARGUMENT,
            f"KiCad maintains the field {name}.",
            field="fields",
            reason="reserved_field",
        )
    stored = _STORED_FIELDS.get(name, name)
    found = find_property(node, stored) or find_property(node, name)
    if value is None:
        if found is not None:
            node.remove(found)
    elif found is not None:
        found.set(1, value)
    else:
        at = node.find("at")
        x, y = node_point(at)
        directive = node.head == HEADS["directive"]
        if directive:
            # Beside the end of the stem, one line for each field.
            rotation = round(at.get_float(2, 0) or 0) % 360 if at else 0
            stem = round(float(node.value_of("length") or 0) * UNITS_PER_MM)
            x, y = step((x, y), (rotation + 90) % 360, stem)
            x += round(_GAP * UNITS_PER_MM)
            y += round(1.5 * _GAP * UNITS_PER_MM) * len(list(node.find_all("property")))
        place = (mm(x), mm(y), 0)
        text = effects(0) if directive else None
        node.append(new_property(stored, value, place, info, hidden=not directive, effects=text))


def turn(node: Node, rotation: int) -> None:
    """Rotate a label in place. Its text then reads away from the anchor again."""
    at, text = node.find("at"), node.find("effects")
    assert at is not None
    at.set(2, rotation)
    if text is None:
        text = node.append(build("effects", build("font", build("size", 1.27, 1.27))))
    justify = text.find("justify")
    vertical = [a.value for a in justify.atoms() if a.value in ("top", "bottom")] if justify else []
    side = "left" if rotation in (0, 90) else "right"
    text.set_child("justify", sym(side), *(sym(v) for v in vertical))


def move(node: Node, to: Point) -> None:
    """Move a label with its fields."""
    x, y = node_point(node.find("at"))
    dx, dy = to[0] - x, to[1] - y
    for item in (node, *node.find_all("property")):
        if (at := item.find("at")) is not None:
            px, py = node_point(at)
            at.set(0, mm(px + dx))
            at.set(1, mm(py + dy))


def justification(node: Node) -> str:
    """The horizontal side: left, right or center."""
    text = node.find("effects")
    justify = text.find("justify") if text is not None else None
    sides = [a.value for a in justify.atoms()] if justify is not None else []
    return next((s for s in sides if s in ("left", "right")), "center")


def attachment(graph: SheetGraph, at: Point) -> tuple[Attachment, Item | None]:
    """What a label with this anchor is attached to."""
    here = graph.at(at)
    kinds: tuple[tuple[Attachment, type[Item]], ...] = (
        ("pin", Pin),
        ("sheet_pin", SheetPin),
        ("wire_end", Wire),
        ("bus_entry", BusEntry),
    )
    for name, kind in kinds:
        if found := next((i for i in here if isinstance(i, kind)), None):
            return name, found
    if through := graph.wires_through(at):
        return "wire", through[0]
    if bus := next((b for b in graph.buses if at in b.ends or b.passes(at)), None):
        return "bus", bus
    return "none", None


def find_labels(
    graph: SheetGraph, net: str, kind: LabelKind | None, at: Point | None, tolerance: int
) -> list[Label]:
    """Labels by name, and by type and position when those are given."""
    wanted = {net, net.replace("{slash}", "/")}
    return [
        label
        for label in graph.labels
        if label.text in wanted
        and (kind is None or KINDS[label.type] == kind)
        and (at is None or _near(label.at, at, tolerance))
    ]


def _near(a: Point, b: Point, tolerance: int) -> bool:
    return (a[0] - b[0]) ** 2 + (a[1] - b[1]) ** 2 <= tolerance**2
