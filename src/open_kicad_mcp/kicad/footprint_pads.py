# SPDX-License-Identifier: Apache-2.0
"""Edits of the pads of a library footprint: change, add, delete, renumber and copy properties."""

from __future__ import annotations

import math
import re
from collections.abc import Iterator, Sequence
from dataclasses import dataclass, field
from itertools import count, islice
from typing import Annotated, Any, Literal

from pydantic import BeforeValidator, Field, WithJsonSchema

from ..errors import ErrorKind, OkmError
from .board.geometry import Point
from .footprint_edit import AFTER_PADS, FootprintFile, list_values
from .footprint_items import (
    OVERRIDE_TOKENS,
    PROPERTY_TOKENS,
    WH,
    XY,
    Angle,
    Backdrill,
    Chamfer,
    Coord,
    CustomShape,
    DrillSize,
    FabricationProperty,
    Hole,
    Item,
    Length,
    PadLayer,
    PadOverrides,
    PadShapeName,
    Padstack,
    PadTypeName,
    PostMachining,
    Ratio,
    StackLayer,
    ZoneConnection,
    at_node,
    default_pad_layers,
    drill_node,
    invalid,
    layers_node,
    primitive_node,
    set_zone_connect,
    string_list,
    uuid_node,
)
from .formats import FormatInfo
from .libraries import natural_key
from .sexpr import Node, build, sym

PadAction = Literal["update", "add", "delete", "renumber", "push_properties"]
HOLES = frozenset({"thru_hole", "np_thru_hole"})
SHAPE_CHILDREN = frozenset(
    {"roundrect_rratio", "chamfer_ratio", "chamfer", "rect_delta", "options", "primitives"}
)
HOLE_CHILDREN = frozenset(
    {"remove_unused_layers", "keep_end_layers", "zone_layer_connections", "padstack", "backdrill"}
    | {"tertiary_drill", "front_post_machining", "back_post_machining"}
)
#: What makes a pad itself, and so is not copied to other pads.
OWN_CHILDREN = frozenset(
    {"at", "uuid", "tstamp", "net", "pinfunction", "pintype", "die_length", "die_delay"}
)


def _as_text(value: Any) -> Any:
    return str(value) if isinstance(value, int) and not isinstance(value, bool) else value


PadNumber = Annotated[
    str, BeforeValidator(_as_text), WithJsonSchema({"type": ["string", "integer"]})
]


class Renumber(Item):
    start: Annotated[int, Field(ge=0)] = 1
    step: Annotated[int, Field(ge=1)] = 1
    order: Annotated[
        Literal["position_rows", "position_columns", "current_number"],
        Field(description="position_rows: left to right, then top to bottom."),
    ] = "position_rows"
    prefix: str = ""
    skip: Annotated[list[PadNumber], Field(description="Numbers to leave out.")] = []


class PadArray(Item):
    count: Annotated[int, Field(ge=1, le=10_000)]
    pitch: XY
    rows: Annotated[int | None, Field(ge=1)] = None
    columns: Annotated[
        int | None, Field(ge=1, description="Without rows and columns: one line along the pitch.")
    ] = None
    numbering: Annotated[
        Literal["sequential", "bga", "rows_then_columns"],
        Field(
            description="sequential: along each row; rows_then_columns: down each column; "
            "bga: A1, A2, ... B1."
        ),
    ] = "sequential"
    start: Annotated[
        PadNumber | None, Field(description="Default: the pad's own number, or 1 (A1 for bga).")
    ] = None
    skip_letters: list[str] = ["I", "O", "Q", "S", "X", "Z"]


class PadChanges(Item):
    """New values for a pad. What is not given stays."""

    shape: PadShapeName | None = None
    width: Length | None = None
    height: Length | None = None
    x: Coord | None = None
    y: Coord | None = None
    rotation: Angle | None = None
    drill: DrillSize | None = None
    roundrect_rratio: Ratio | None = None
    zone_connect: ZoneConnection | None = None
    pad_type: Annotated[
        PadTypeName | None, Field(description="aperture: a pad of paste or mask only.")
    ] = None
    layers: Annotated[list[PadLayer] | None, Field(min_length=1)] = None
    chamfer: Chamfer | None = None
    trapezoid_delta: XY | None = None
    custom_shape: CustomShape | None = None
    padstack: Padstack | None = None
    hole: Annotated[Hole | None, Field(description="Instead of drill.")] = None
    fabrication_property: FabricationProperty | None = None
    die_length: Annotated[float, Field(ge=0, le=2000)] | None = None
    die_delay: (
        Annotated[float, Field(ge=0, le=1e9, description="Picoseconds. KiCad 10.")] | None
    ) = None
    overrides: PadOverrides | None = None
    post_machining: Annotated[PostMachining | None, Field(description="KiCad 10.")] = None
    backdrill: Annotated[Backdrill | None, Field(description="KiCad 10.")] = None


@dataclass
class PadResult:
    matched: int = 0
    edited: list[Node] = field(default_factory=list[Node])
    added: list[str] = field(default_factory=list[str])
    deleted: list[str] = field(default_factory=list[str])
    renumbered: dict[str, str] = field(default_factory=dict[str, str])


def number_of(pad: Node) -> str:
    return pad.get(0) or ""


def find_pads(file: FootprintFile, number: str, match_all: bool) -> tuple[list[Node], int]:
    """The pads to edit, and how many that is."""
    found = [pad for pad in file.pads if number_of(pad) == number]
    if not found:
        known = list(dict.fromkeys(map(number_of, file.pads)))
        raise OkmError(
            ErrorKind.NOT_FOUND,
            f"{file.path.stem} has no pad {number!r}.",
            what="pad",
            name=number,
            field="pad",
            known_pads=known[:50],
        )
    chosen = found if match_all else found[:1]
    return chosen, len(chosen)


# Changing one pad


def _key(node: Node) -> tuple[Any, ...]:
    """The content of a list without its layout, with equal numbers made equal."""

    def value(text: str) -> str | float:
        try:
            return float(text)
        except ValueError:
            return text

    return tuple(_key(c) if isinstance(c, Node) else value(c.value) for c in node.children)


def _insert(pad: Node, child: Node) -> None:
    uuid = pad.find("uuid")
    if uuid is None:
        pad.append(child)
    else:
        pad.insert_before(uuid, child)


def _put(pad: Node, child: Node) -> None:
    """Set one property of a pad, leaving an equal one as it is."""
    old = pad.find(child.head)
    if old is None:
        _insert(pad, child)
    elif _key(old) != _key(child):
        pad.replace(old, child)


def _drop(pad: Node, *heads: str) -> None:
    for head in heads:
        for node in list(pad.find_all(head)):
            pad.remove(node)


def _shape_name(pad: Node) -> str:
    chamfer = pad.find("chamfer_ratio")
    if pad.get(2) == "roundrect" and chamfer is not None and chamfer.get_float(0, 0):
        return "chamfered_rect"
    return pad.get(2) or ""


def apply_changes(pad: Node, changes: PadChanges, info: FormatInfo) -> None:
    kind = _apply_type(pad, changes)
    _apply_shape(pad, changes)
    size, at = pad.find("size"), pad.find("at")
    if size is None or at is None:
        raise invalid("footprint", "The pad has no size or position.", "parse_failed")
    for i, value in enumerate((changes.width, changes.height)):
        if value is not None:
            size.set(i, value)
    for i, value in enumerate((changes.x, changes.y)):
        if value is not None:
            at.set(i, value)
    if changes.rotation is not None:
        turned = at_node(0, 0, changes.rotation).get_float(2, 0) or 0
        if turned or at.get(2) is not None:
            at.set(2, turned)
    _apply_hole(pad, changes, kind)

    if changes.zone_connect is not None:
        set_zone_connect(pad, changes.zone_connect, lambda child: _insert(pad, child))
    if (prop := changes.fabrication_property) is not None:
        if prop == "pressfit":
            info.require("fmt_pad_pressfit")
        if prop == "none":
            _drop(pad, "property")
        else:
            _put(pad, build("property", sym(f"pad_prop_{PROPERTY_TOKENS.get(prop, prop)}")))
    for name in ("die_length", "die_delay"):
        value = getattr(changes, name)
        if value is not None and name == "die_delay":
            info.require("fmt_pad_die_delay")
        if value:
            _put(pad, build(name, value))
        elif value == 0:
            _drop(pad, name)
    if changes.overrides is not None:
        for name in changes.overrides.model_fields_set:
            value = getattr(changes.overrides, name)
            if value is None:
                _drop(pad, OVERRIDE_TOKENS[name])
            else:
                _put(pad, build(OVERRIDE_TOKENS[name], value))
    _apply_drilling(pad, changes, kind, info)
    if changes.padstack is not None:
        _apply_padstack(pad, changes.padstack, kind)


def _apply_type(pad: Node, changes: PadChanges) -> str:
    """Set the pad type and layers; returns the type as it is in the file."""
    wanted: str | None = changes.pad_type
    if changes.hole is not None and changes.hole.plated is not None:
        plated = "thru_hole" if changes.hole.plated else "np_thru_hole"
        if wanted not in (None, plated):
            raise invalid("hole.plated", f"A {wanted} pad cannot be {plated}.", "conflict")
        wanted = plated
    holder = pad.find("layers")
    present = [a.value for a in holder.atoms()] if holder is not None else []
    layers: Sequence[str] | None = changes.layers
    kind = {"aperture": "smd"}.get(wanted or "", wanted or pad.get(1) or "")
    on_copper = any(layer.endswith(".Cu") for layer in present)
    if layers is None and wanted and (kind != pad.get(1) or (wanted == "aperture") == on_copper):
        layers = default_pad_layers(wanted)
    if wanted == "aperture" and any(layer.endswith(".Cu") for layer in layers or ()):
        raise invalid("layers", "An aperture pad has no copper layer.", "invalid_layer")
    pad.set(1, kind)
    if layers is not None and set(layers) != set(present):
        _put(pad, layers_node(layers))
    return kind


def _apply_shape(pad: Node, changes: PadChanges) -> None:
    details = {
        "chamfered_rect": ("chamfer", changes.chamfer),
        "trapezoid": ("trapezoid_delta", changes.trapezoid_delta),
        "custom": ("custom_shape", changes.custom_shape),
    }
    current = _shape_name(pad)
    given = [name for name, (_, value) in details.items() if value is not None]
    target = changes.shape or (given[0] if given else None)
    for name in given:
        if name != target:
            raise invalid(details[name][0], f"This needs the shape {name}.", "wrong_shape")
    if target in details and target != current and target not in given:
        argument = details[target][0]
        raise invalid(argument, f"The shape {target} needs {argument}.", "missing")
    if target is not None and target != current:
        ratio = pad.find("roundrect_rratio")
        rounded = ratio.get_float(0, 0) if ratio is not None else 0
        _drop(pad, *SHAPE_CHILDREN)
        pad.set(2, "roundrect" if target == "chamfered_rect" else target)
        if target == "chamfered_rect":
            _insert(pad, build("roundrect_rratio", rounded or 0))
        elif target == "roundrect":
            _insert(pad, build("roundrect_rratio", rounded or 0.25))
    if changes.chamfer is not None:
        _put(pad, build("chamfer_ratio", changes.chamfer.ratio))
        _put(pad, build("chamfer", *map(sym, dict.fromkeys(changes.chamfer.corners))))
    if changes.trapezoid_delta is not None:
        _put(pad, build("rect_delta", *changes.trapezoid_delta.point))
    if (custom := changes.custom_shape) is not None:
        anchor = build("anchor", sym(custom.anchor))
        _put(pad, build("options", build("clearance", sym("outline")), anchor))
        shapes = [
            primitive_node(shape, f"custom_shape.primitives[{i}]")
            for i, shape in enumerate(custom.primitives)
        ]
        _put(pad, build("primitives", *shapes))
    if changes.roundrect_rratio is not None:
        if pad.get(2) != "roundrect":
            message = "Only roundrect pads have a corner ratio."
            raise invalid("roundrect_rratio", message, "not_roundrect")
        _put(pad, build("roundrect_rratio", changes.roundrect_rratio))


def _apply_hole(pad: Node, changes: PadChanges, kind: str) -> None:
    old = pad.find("drill")
    offset = old.find("offset") if old is not None else None
    size: float | WH | None = changes.drill
    argument = "drill"
    if (hole := changes.hole) is not None:
        argument = "hole"
        if changes.drill is not None:
            raise invalid("drill", "Give drill or hole, not both.", "conflict")
        height = hole.width if hole.height is None else hole.height
        if hole.shape == "circle" and height != hole.width:
            raise invalid("hole.height", "A round hole is as high as it is wide.", "not_round")
        size = WH(w=hole.width, h=height) if hole.shape == "oval" else hole.width
        if hole.offset is not None:
            offset = build("offset", *hole.offset.point) if any(hole.offset.point) else None
    if kind in HOLES:
        if size is not None:
            _put(pad, drill_node(size, offset.copy() if offset is not None else None))
        elif old is None or not old.atoms():
            raise invalid("drill", f"A {kind} pad needs a drill.", "missing_drill")
        return
    if size is not None:
        raise invalid(argument, f"A pad of type {kind} has no hole.", "unexpected_drill")
    _drop(pad, *HOLE_CHILDREN)
    if old is not None and old.atoms():
        if offset is None:
            pad.remove(old)
        else:
            pad.replace(old, build("drill", offset.copy()))


def _need_hole(kind: str, argument: str) -> None:
    if kind not in HOLES:
        raise invalid(argument, f"A pad of type {kind} has no hole.", "no_hole")


def _apply_drilling(pad: Node, changes: PadChanges, kind: str, info: FormatInfo) -> None:
    if (post := changes.post_machining) is not None:
        info.require("fmt_pad_post_machining")
        _need_hole(kind, "post_machining")
        for side in sorted(post.model_fields_set):
            machining = getattr(post, side)
            if machining is None:
                _drop(pad, f"{side}_post_machining")
                continue
            _put(
                pad,
                build(
                    f"{side}_post_machining",
                    sym(machining.mode),
                    build("size", machining.diameter),
                    None if machining.depth is None else build("depth", machining.depth),
                    None if machining.angle is None else build("angle", machining.angle),
                ),
            )
    if (back := changes.backdrill) is not None:
        info.require("fmt_backdrill")
        _need_hole(kind, "backdrill")
        # KiCad keeps a drill from the top as backdrill and one from the bottom as tertiary_drill.
        sides = {"top": ("backdrill", "F.Cu"), "bottom": ("tertiary_drill", "B.Cu")}
        for side, (head, outer) in sides.items():
            if back.side not in (side, "both"):
                _drop(pad, head)
                continue
            span = build("layers", outer, back.must_cut_layer)
            _put(pad, build(head, build("size", back.diameter), span))


def _apply_padstack(pad: Node, stack: Padstack, kind: str) -> None:
    if stack.mode == "normal":
        if stack.layers:
            raise invalid("padstack.layers", "The mode normal has no layers.", "unexpected_layers")
        _drop(pad, "padstack")
        return
    _need_hole(kind, "padstack")
    layers = {"Inner" if n.lower() == "inner" else n: v for n, v in stack.layers.items()}
    simple = stack.mode == "front_inner_back"
    allowed = r"Inner|B\.Cu" if simple else r"In([1-9]|[12]\d|30)\.Cu|B\.Cu"
    for name in layers:
        if not re.fullmatch(allowed, name):
            message = f"{name} is not a layer of the mode {stack.mode}."
            raise invalid("padstack.layers", message, "invalid_layer")
    nodes = [_stack_layer(name, layer) for name, layer in layers.items()]
    # KiCad 10 copies the inner shape to a back layer that is left out, so write both.
    missing = [name for name in ("Inner", "B.Cu") if simple and name not in layers]
    if missing and pad.get(2) == "custom":
        message = f"Give {', '.join(missing)}: a custom shape cannot be copied."
        raise invalid("padstack.layers", message, "missing")
    front = [n.copy() for n in pad.nodes() if n.head in SHAPE_CHILDREN | {"size"}]
    for name in missing:
        shape = build("shape", sym(pad.get(2) or "rect"))
        nodes.append(build("layer", name, shape, *(n.copy() for n in front)))
    _put(pad, build("padstack", build("mode", sym(stack.mode)), *nodes))


def _stack_layer(name: str, layer: StackLayer) -> Node:
    ratio = layer.roundrect_rratio
    if ratio is not None and layer.shape != "roundrect":
        where = f"padstack.layers.{name}.roundrect_rratio"
        raise invalid(where, "Only roundrect pads have a corner ratio.", "not_roundrect")
    return build(
        "layer",
        name,
        build("shape", sym(layer.shape)),
        build("size", layer.width, layer.height),
        build("offset", *layer.offset.point) if layer.offset is not None else None,
        build("roundrect_rratio", 0.25 if ratio is None else ratio)
        if layer.shape == "roundrect"
        else None,
    )


# Actions on the pad list


def update_pads(
    file: FootprintFile, number: str, match_all: bool, changes: PadChanges, new_number: str | None
) -> PadResult:
    pads, matched = find_pads(file, number, match_all)
    for pad in pads:
        apply_changes(pad, changes, file.info)
        if new_number is not None:
            pad.set(0, new_number)
    return PadResult(matched, pads)


def delete_pads(file: FootprintFile, number: str, match_all: bool) -> PadResult:
    pads, matched = find_pads(file, number, match_all)
    file.remove(pads)
    return PadResult(matched, deleted=[number] * len(pads))


def add_pads(
    file: FootprintFile, number: str, changes: PadChanges, array: PadArray | None
) -> PadResult:
    implied = changes.chamfer or changes.trapezoid_delta or changes.custom_shape
    for name in ("x", "y", "shape", "width", "height", "pad_type"):
        if name == "shape" and implied:
            continue
        if getattr(changes, name) is None:
            raise invalid(name, f"A new pad needs {name}.", "missing")
    blank = build(
        "pad",
        number,
        sym("smd"),
        sym("rect"),
        build("at", 0, 0),
        build("size", 1, 1),
        build("layers"),
    )
    apply_changes(blank, changes, file.info)
    places: list[tuple[str, Point]] = [(number, (0, 0))]
    if array is not None:
        places = _array_places(number, array)
    added = list[Node]()
    for name, (dx, dy) in places:
        pad = blank.copy()
        pad.set(0, name)
        at = pad.find("at")
        assert at is not None
        at.set(0, (changes.x or 0) + dx)
        at.set(1, (changes.y or 0) + dy)
        pad.append(uuid_node())
        added.append(pad)
    file.add(added, before=AFTER_PADS)
    return PadResult(edited=added, added=[name for name, _ in places])


def _array_places(number: str, array: PadArray) -> list[tuple[str, Point]]:
    """The number and offset of every pad, row by row."""
    if array.rows is None and array.columns is None:
        offsets = [(i * array.pitch.x, i * array.pitch.y) for i in range(array.count)]
        cells = [(0, i) for i in range(array.count)]
        rows = 1
    else:
        columns = array.columns or math.ceil(array.count / (array.rows or 1))
        rows = array.rows or math.ceil(array.count / columns)
        if array.count > rows * columns:
            message = f"{array.count} pads do not fit in {rows} rows of {columns}."
            raise invalid("array.count", message, "array_too_small")
        cells = [divmod(i, columns) for i in range(array.count)]
        offsets = [(column * array.pitch.x, row * array.pitch.y) for row, column in cells]
    start = array.start or number
    if array.numbering == "bga":
        names = _bga_names(start if re.search(r"[A-Za-z]", start) else "A1", array, cells, rows)
    else:
        if not start.isdecimal() and array.start is not None:
            raise invalid("array.start", "This numbering starts with a whole number.", "bad_start")
        first = int(start) if start.isdecimal() else 1
        order = list(range(len(cells)))
        if array.numbering == "rows_then_columns":
            order.sort(key=lambda i: (cells[i][1], cells[i][0]))
        rank = {cell: n for n, cell in enumerate(order)}
        names = [str(first + rank[i]) for i in range(len(cells))]
    return list(zip(names, offsets, strict=True))


def _bga_names(
    start: str, array: PadArray, cells: Sequence[tuple[int, int]], rows: int
) -> list[str]:
    skip = {letter.upper() for letter in array.skip_letters}
    letters = [c for c in "ABCDEFGHIJKLMNOPQRSTUVWXYZ" if c not in skip]
    parts = re.fullmatch(r"([A-Z]+)(\d+)", start.upper())
    if parts is None or not letters or not set(parts[1]) <= set(letters):
        raise invalid("array.start", f"{start!r} is not a ball such as A1.", "bad_start")
    first = 0
    for letter in parts[1]:
        first = first * len(letters) + letters.index(letter) + 1

    def name(index: int) -> str:
        text = ""
        while index:
            index, digit = divmod(index - 1, len(letters))
            text = letters[digit] + text
        return text

    names = [name(first + row) for row in range(rows)]
    return [f"{names[row]}{int(parts[2]) + column}" for row, column in cells]


def renumber_pads(file: FootprintFile, options: Renumber) -> PadResult:
    """Number the pads anew. Pads that share a number keep sharing one; unnumbered pads stay."""
    groups: dict[str, list[Node]] = {}
    for pad in file.pads:
        if number_of(pad):
            groups.setdefault(number_of(pad), []).append(pad)

    def place(number: str) -> tuple[float, float]:
        at = groups[number][0].find("at")
        x, y = (round(at.get_float(i, 0) or 0, 3) if at is not None else 0 for i in (0, 1))
        return (x, y) if options.order == "position_columns" else (y, x)

    if options.order == "current_number":
        ordered = sorted(groups, key=natural_key)
    else:
        ordered = sorted(groups, key=place)
    skip = set(options.skip)

    def names() -> Iterator[str]:
        for value in count(options.start, options.step):
            name = f"{options.prefix}{value}"
            if name not in skip and str(value) not in skip:
                yield name

    new = dict(zip(ordered, islice(names(), len(ordered)), strict=True))
    for old, pads in groups.items():
        for pad in pads:
            pad.set(0, new[old])
    _rename_in_groups(file.root, new)
    edited = [pad for pad in file.pads if number_of(pad)]
    return PadResult(len(edited), edited, renumbered=new)


def _rename_in_groups(root: Node, new: dict[str, str]) -> None:
    """Keep net ties and jumpers on the same pads."""
    if (ties := root.find("net_tie_pad_groups")) is not None:
        for i, atom in enumerate(ties.atoms()):
            pads = [p.strip() for p in atom.value.split(",")]
            if any(new.get(p, p) != p for p in pads):
                ties.set(i, ", ".join(new.get(p, p) for p in pads))
    if (jumpers := root.find("jumper_pad_groups")) is not None:
        for group in list(jumpers.nodes()):
            pads = list_values(group)
            renamed = [new.get(p, p) for p in pads]
            if renamed != pads:
                jumpers.replace(group, string_list(renamed))


def push_properties(
    file: FootprintFile, number: str, push_to: Literal["all", "same_shape", "same_type"] | list[str]
) -> PadResult:
    """Copy everything but the number, place and identity of one pad to others."""
    source = find_pads(file, number, False)[0][0]
    if isinstance(push_to, list):
        for name in push_to:
            find_pads(file, name, True)
    targets = [
        pad
        for pad in file.pads
        if pad is not source
        and (
            push_to == "all"
            or (push_to == "same_shape" and _shape_name(pad) == _shape_name(source))
            or (push_to == "same_type" and pad.get(1) == source.get(1))
            or (isinstance(push_to, list) and number_of(pad) in push_to)
        )
    ]
    shared = [n for n in source.nodes() if n.head not in OWN_CHILDREN]
    for pad in targets:
        pad.set(1, source.get(1) or "")
        pad.set(2, source.get(2) or "")
        old = [n for n in pad.nodes() if n.head not in OWN_CHILDREN]
        if sorted(map(repr, map(_key, old))) == sorted(map(repr, map(_key, shared))):
            continue
        for node in old:
            pad.remove(node)
        for node in shared:
            _insert(pad, node.copy())
    return PadResult(1, targets)
