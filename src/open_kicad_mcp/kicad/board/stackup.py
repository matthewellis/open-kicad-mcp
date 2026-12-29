# SPDX-License-Identifier: Apache-2.0
"""The physical stackup: reading, comparing and editing it (A-PCB-13), and enabling layers."""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from typing import Any

from kipy.proto.board import board_pb2

from ...errors import ErrorKind, OkmError
from ..sexpr import AtomValue, Node, build, sym
from .layers import LAYER_IDS, LAYER_ORDER, LayerTable, is_copper, layer_from_ipc

#: KiCad's own values for a new copper layer and a new dielectric.
_COPPER_MM = 0.035
_DIELECTRIC = {"thickness": 0.1, "material": "FR4", "epsilon_r": 4.5, "loss_tangent": 0.02}
_HINT = "Open Board Setup > Physical Stackup in KiCad once and save to create the stackup."


@dataclass
class Ply:
    """One sub-layer. Only dielectrics can have more than one."""

    thickness: float | None = None
    locked: bool = False
    material: str | None = None
    epsilon_r: float | None = None
    loss_tangent: float | None = None
    #: The last token of this sub-layer in the file, for insertions.
    last: Node | None = field(default=None, repr=False, compare=False)
    nodes: dict[str, Node] = field(default_factory=dict[str, Node], repr=False, compare=False)


@dataclass
class Row:
    index: int
    name: str
    type: str
    plies: list[Ply]
    user_name: str | None = None
    enabled: bool = True
    node: Node | None = field(default=None, repr=False, compare=False)
    #: core or prepreg, for a dielectric whose file says so.
    dielectric_type: str | None = None

    @property
    def thickness(self) -> float | None:
        known = [p.thickness for p in self.plies if p.thickness is not None]
        return round(sum(known), 6) if known else None

    def to_dict(self) -> dict[str, Any]:
        def ply(p: Ply) -> dict[str, Any]:
            return {
                "thickness": p.thickness,
                "thickness_locked": p.locked,
                "material": p.material,
                "epsilon_r": p.epsilon_r,
                "loss_tangent": p.loss_tangent,
            }

        return {
            "index": self.index,
            "name": self.name,
            "user_name": self.user_name,
            "type": self.type,
            "dielectric_type": self.dielectric_type,
            "enabled": self.enabled,
            **ply(self.plies[0]),
            "thickness": self.thickness,
            "sublayers": [ply(p) for p in self.plies] if len(self.plies) > 1 else None,
        }


@dataclass
class Stackup:
    rows: list[Row]
    finish: str | None
    impedance_controlled: bool | None
    edge_connector: str | None
    edge_plating: bool | None

    @property
    def copper_count(self) -> int:
        return sum(row.type == "copper" for row in self.rows)

    @property
    def thickness(self) -> float | None:
        """The sum of the rows, or None while a copper or dielectric row has no thickness."""
        board = [r for r in self.rows if r.type in ("copper", "dielectric")]
        if not board or any(p.thickness is None for r in board for p in r.plies):
            return None
        return round(sum(r.thickness or 0 for r in self.rows), 6)

    def find(self, index: int | None, name: str | None) -> Row | None:
        """The row at ``index`` and/or called ``name``; None when there is no such row."""
        if index is None and name is None:
            raise OkmError(
                ErrorKind.INVALID_ARGUMENT,
                "Give the stackup row's index or layer.",
                field="layer",
                reason="missing_row",
            )
        named = [r for r in self.rows if name in (r.name, r.user_name)] if name else []
        exact = [r for r in named if r.name == name]
        named = exact or named
        if len(named) > 1:
            raise OkmError(
                ErrorKind.AMBIGUOUS_TARGET,
                f"Several stackup rows are called {name!r}. Use their index.",
                candidates=[{"index": r.index, "name": r.name} for r in named],
            )
        by_name = named[0] if named else None
        if index is None:
            return by_name
        by_index = next((r for r in self.rows if r.index == index), None)
        if name and by_index is not by_name:
            raise OkmError(
                ErrorKind.INVALID_ARGUMENT,
                f"Index {index} and layer {name!r} are different stackup rows.",
                field="index",
                reason="row_mismatch",
            )
        return by_index


# Reading ----------------------------------------------------------------------------------------


_DIELECTRIC_TYPES = ("core", "prepreg")


def _row_type(token: str, name: str) -> str:
    text = token.lower()
    if text == "copper":
        return "copper"
    if text in ("core", "prepreg") or "dielectric" in text or name.startswith("dielectric"):
        return "dielectric"
    for word, kind in (("mask", "soldermask"), ("paste", "solderpaste"), ("silk", "silkscreen")):
        if word in text:
            return kind
    return "undefined"


def _plies(row: Node) -> list[Ply]:
    plies = [Ply()]
    for child in row.nodes():
        if child.head == "thickness":
            if plies[-1].thickness is not None:
                plies.append(Ply())
            plies[-1].thickness = child.get_float(0)
            plies[-1].locked = any(a.raw == "locked" for a in child.atoms())
        elif child.head == "material":
            plies[-1].material = child.get(0)
        elif child.head in ("epsilon_r", "loss_tangent"):
            setattr(plies[-1], child.head, child.get_float(0))
        else:
            continue
        plies[-1].nodes[child.head] = child
        plies[-1].last = child
    return plies


def read_stackup(root: Node) -> Stackup | None:
    """The stackup section of a board file or snapshot, or None when it has none."""
    setup = root.find("setup")
    section = setup.find("stackup") if setup is not None else None
    if section is None:
        return None
    layers, rows = LayerTable(root), list[Row]()
    for node in section.find_all("layer"):
        name, token = node.get(0) or "", node.value_of("type") or ""
        kind = _row_type(token, name)
        known = layers.get(name)
        user_name = known.user_name if known else None
        enabled = known is not None or kind == "dielectric"
        sort = (
            token.lower() if kind == "dielectric" and token.lower() in _DIELECTRIC_TYPES else None
        )
        rows.append(Row(len(rows), name, kind, _plies(node), user_name, enabled, node, sort))
    constrained = section.value_of("dielectric_constraints")
    return Stackup(
        rows,
        section.value_of("copper_finish"),
        constrained == "yes" if constrained else None,
        section.value_of("edge_connector") or "no",
        section.value_of("edge_plating") == "yes",
    )


_IPC_TYPES = {
    "BSLT_COPPER": "copper",
    "BSLT_DIELECTRIC": "dielectric",
    "BSLT_SILKSCREEN": "silkscreen",
    "BSLT_SOLDERMASK": "soldermask",
    "BSLT_SOLDERPASTE": "solderpaste",
}


def stackup_from_ipc(stackup: board_pb2.BoardStackup) -> Stackup:
    """KiCad's answer for a board without a stackup section: its default stackup.

    KiCad 9 leaves most values empty. An empty value is None here, never a made-up zero.
    """

    def ply(p: Any) -> Ply:
        return Ply(
            p.thickness.value_nm / 1e6 if p.thickness.value_nm else None,
            bool(getattr(p, "thickness_locked", False)),
            p.material_name or None,
            p.epsilon_r or None,
            p.loss_tangent if p.epsilon_r else None,
        )

    rows: list[Row] = []
    for i, layer in enumerate(stackup.layers):
        kind = _IPC_TYPES.get(board_pb2.BoardStackupLayerType.Name(layer.type), "undefined")
        dielectrics = sum(r.type == "dielectric" for r in rows)
        name = (
            f"dielectric {dielectrics + 1}" if kind == "dielectric" else layer_from_ipc(layer.layer)
        )
        plies = [ply(p) for p in layer.dielectric.layer] if kind == "dielectric" else []
        if not plies:
            thickness = layer.thickness.value_nm / 1e6
            plies = [Ply(thickness or None, material=layer.material_name or None)]
        user_name = layer.user_name if layer.user_name not in ("", name) else None
        rows.append(Row(i, name, kind, plies, user_name, layer.enabled))
    details = bool(stackup.finish.type_name)  # only newer versions report these
    return Stackup(
        rows,
        stackup.finish.type_name or None,
        stackup.impedance.is_controlled if details else None,
        None,
        None,
    )


# Comparing --------------------------------------------------------------------------------------


@dataclass(frozen=True)
class Tolerances:
    thickness: float
    epsilon_r: float
    loss_tangent: float


def missing_values(stackup: Stackup) -> list[dict[str, Any]]:
    """Values that a fabricator needs and the board does not state."""
    found: list[dict[str, Any]] = []
    for row in stackup.rows:
        if row.type in ("copper", "soldermask") and not row.thickness:
            found.append(_finding("missing", "thickness", row))
        for i, ply in enumerate(row.plies if row.type == "dielectric" else []):
            if not ply.thickness:
                found.append(_finding("missing", "thickness", row, sublayer=i))
            if (ply.material or "").strip().lower() in ("", "not specified"):
                found.append(_finding("missing", "material", row, sublayer=i))
    if not stackup.finish:
        found.append(_finding("missing", "finish"))
    return found


def _finding(
    kind: str,
    name: str,
    row: Row | None = None,
    expected: Any = None,
    actual: Any = None,
    sublayer: int | None = None,
) -> dict[str, Any]:
    numbers = isinstance(expected, float | int) and isinstance(actual, float | int)
    numbers = numbers and not isinstance(expected, bool)
    return {
        "index": row.index if row else None,
        "name": row.name if row else None,
        "field": name,
        "kind": kind,
        "expected": expected,
        "actual": actual,
        "delta": round(actual - expected, 6) if numbers else None,
        "sublayer": sublayer if row and len(row.plies) > 1 else None,
    }


def compare_stackup(
    stackup: Stackup,
    board: Mapping[str, Any],
    rows: Iterable[Mapping[str, Any]],
    tolerance: Tolerances,
) -> list[dict[str, Any]]:
    """Differences from what a fabricator expects. Only the given values are compared."""
    found: list[dict[str, Any]] = []

    def check(name: str, want: Any, have: Any, row: Row | None = None, ply: int | None = None):
        if want is None:
            return
        if have is None:
            found.append(_finding("not_reported", name, row, want, None, ply))
            return
        if isinstance(want, str):
            same = want.strip().lower() == str(have).strip().lower()
        elif isinstance(want, bool) or name == "copper_layer_count":
            same = want == have
        else:
            limit = getattr(tolerance, "thickness" if "thickness" in name else name)
            same = abs(want - have) <= limit + 1e-9
        if not same:
            found.append(_finding("mismatch", name, row, want, have, ply))

    have = {
        "board_thickness": stackup.thickness,
        "copper_layer_count": stackup.copper_count,
        "finish": stackup.finish,
        "impedance_controlled": stackup.impedance_controlled,
    }
    for name, value in have.items():
        check(name, board.get(name), value)
    for wanted in rows:
        row = stackup.find(wanted.get("index"), wanted.get("layer"))
        if row is None:
            missing = _finding("not_found", "layer")
            found.append({**missing, "index": wanted.get("index"), "name": wanted.get("layer")})
            continue
        check("type", wanted.get("type"), row.type, row)
        check("thickness", wanted.get("thickness"), row.thickness, row)
        for i, ply in enumerate(row.plies):
            for name in ("material", "epsilon_r", "loss_tangent"):
                check(name, wanted.get(name), getattr(ply, name), row, i)
    return found


# Editing ----------------------------------------------------------------------------------------


def require_stackup(root: Node) -> Stackup:
    stackup = read_stackup(root)
    if stackup is None:
        raise OkmError(
            ErrorKind.NOT_FOUND,
            "The board file has no stackup section.",
            what="stackup",
            hint=_HINT,
        )
    return stackup


def set_row(root: Node, row: Row, sublayer: int, values: Mapping[str, Any]) -> None:
    """Change the given values of one sub-layer, and nothing else in the section."""
    set_row_values(row, sublayer, values)
    if "thickness" in values:
        update_general_thickness(root)


def general_thickness(root: Node) -> float | None:
    general = root.find("general")
    node = general.find("thickness") if general is not None else None
    return node.get_float(0) if node is not None else None


#: KiCad 10.0.6's stackup for a board that has none, as kicad-cli exports it (IPC-2581).
_MASK_MM = 0.01
_SIDES = (
    ("SilkS", "Silk Screen", None),
    ("Paste", "Solder Paste", None),
    ("Mask", "Solder Mask", _MASK_MM),
)


def add_default_stackup(root: Node) -> None:
    """Write the stackup KiCad uses for a board without one: its thickness shared out over
    0.035 mm copper, 0.01 mm masks and FR4 dielectrics that alternate core and prepreg."""
    setup = root.find("setup")
    assert setup is not None
    assert read_stackup(root) is None
    layers = LayerTable(root)
    copper = layers.copper
    total = general_thickness(root) or 1.6
    masks = sum(f"{side}.Mask" in layers for side in ("F", "B"))
    gap = (total - masks * _MASK_MM - len(copper) * _COPPER_MM) / max(1, len(copper) - 1)

    def outer(side: str, word: str, rows: tuple[tuple[str, str, float | None], ...]) -> list[Node]:
        return [
            build(
                "layer",
                f"{side}.{name}",
                build("type", f"{word} {kind}"),
                build("thickness", thickness) if thickness else None,
            )
            for name, kind, thickness in rows
            if f"{side}.{name}" in layers
        ]

    section = build("stackup", *outer("F", "Top", _SIDES))
    for number, name in enumerate(copper, 1):
        section.append(
            build("layer", name, build("type", "copper"), build("thickness", _COPPER_MM))
        )
        if number < len(copper):
            section.append(
                build(
                    "layer",
                    f"dielectric {number}",
                    build("type", "core" if number % 2 else "prepreg"),
                    build("thickness", round(gap, 6)),
                    *(build(k, v) for k, v in _DIELECTRIC.items() if k != "thickness"),
                )
            )
    for row in outer("B", "Bottom", tuple(reversed(_SIDES))):
        section.append(row)
    section.append(build("copper_finish", "None"))
    section.append(build("dielectric_constraints", False))
    setup.insert(1, section)  # after the head


def update_general_thickness(root: Node) -> None:
    """Make the board thickness the sum of the stackup, when every row that counts has one."""
    stackup, general = read_stackup(root), root.find("general")
    if stackup is None or general is None:
        return
    total = stackup.thickness
    if total is not None and total != general_thickness(root):
        general.set_child("thickness", total)


def layer_number(name: str) -> int:
    """The inner copper layer's number, or a refusal for a name that KiCad does not have."""
    match = re.fullmatch(r"In([1-9]\d?)\.Cu", name)
    assert match
    return int(match[1])


def enable_layer(
    root: Node, name: str, kind: str | None, user_name: str | None
) -> tuple[list[str], list[str]]:
    """Enable ``name`` (A-PCB-06). Returns the layers enabled and the names of new stackup rows.

    Copper layers come in pairs, so an inner layer also enables those it needs.
    """
    table, layers = root.find("layers"), LayerTable(root)
    assert table is not None
    missing = [name] if name not in layers else []
    if is_copper(name) and missing:
        count = max(layer_number(name), sum(is_copper(n) for n in layers.copper) - 2)
        count += count % 2
        inner = (f"In{n}.Cu" for n in range(1, count + 1))
        missing = [n for n in inner if n not in layers]
    for new in missing:
        row = build(str(LAYER_IDS[new]), new, sym("signal" if is_copper(new) else "user"))
        after = [n for n in table.nodes() if LAYER_ORDER.get(n.get(0) or "", 99) < LAYER_ORDER[new]]
        if after:
            table.insert_after(after[-1], row)
        else:
            table.append(row)
    set_layer(root, name, kind, user_name)
    added = _add_stackup_rows(root, [n for n in missing if is_copper(n)])
    return missing, added


def set_layer(root: Node, name: str, kind: str | None, user_name: str | None) -> None:
    """Change the type or the user name of an enabled layer. Its own name clears a user name."""
    table = root.find("layers")
    assert table is not None
    row = next(n for n in table.nodes() if n.get(0) == name)
    if kind is not None and row.get(1) != kind:
        row.set(1, sym(kind))
    if user_name is not None:
        _set_user_name(row, None if user_name == name else user_name)


def disable_layers(root: Node, names: Iterable[str]) -> list[str]:
    """Take layers out of the table, and a copper layer out of the stackup with the dielectric
    below it (A-INV-PCB-05). Returns the names of the stackup rows removed."""
    gone, table = set(names), root.find("layers")
    assert table is not None
    for row in [n for n in table.nodes() if n.get(0) in gone]:
        table.remove(row)
    setup, stackup = root.find("setup"), read_stackup(root)
    section = setup.find("stackup") if setup is not None else None
    if stackup is None or section is None:
        return []
    removed: list[str] = []
    for row, below in zip(stackup.rows, [*stackup.rows[1:], None], strict=True):
        if row.name not in gone:
            continue
        pair = [row]
        if row.type == "copper" and below is not None and below.type == "dielectric":
            pair.append(below)
        for part in pair:
            assert part.node is not None
            section.remove(part.node)
            removed.append(part.name)
    if removed:
        update_general_thickness(root)
    return removed


def _set_user_name(row: Node, user_name: str | None) -> None:
    current = row.get(2)
    if current == user_name:
        return
    if user_name is None:
        row.remove(row.atoms()[2])
    else:
        row.set(2, user_name)


def _add_stackup_rows(root: Node, copper: list[str]) -> list[str]:
    """One copper and one dielectric row for each new layer, above B.Cu. Core and prepreg
    alternate (A-INV-PCB-05)."""
    setup, stackup = root.find("setup"), read_stackup(root)
    if stackup is None or setup is None or not copper:
        return []
    section = setup.find("stackup")
    bottom = next((r for r in stackup.rows if r.name == "B.Cu"), None)
    assert section is not None
    if bottom is None or bottom.node is None:
        return []
    labels = (re.fullmatch(r"dielectric (\d+)", r.name) for r in stackup.rows)
    number = max((int(m[1]) for m in labels if m), default=0)
    above = [r.node for r in stackup.rows[: bottom.index] if r.type == "dielectric"]
    last = above[-1].value_of("type") if above and above[-1] is not None else "prepreg"
    added: list[str] = []
    for name in copper:
        number += 1
        last = "prepreg" if last == "core" else "core"
        for row in (
            build("layer", name, build("type", "copper"), build("thickness", _COPPER_MM)),
            build(
                "layer",
                f"dielectric {number}",
                build("type", last),
                *(build(key, value) for key, value in _DIELECTRIC.items()),
            ),
        ):
            section.insert_before(bottom.node, row)
            added.append(row.get(0) or "")
    update_general_thickness(root)
    return added


# Setting the whole stackup ----------------------------------------------------------------------

#: One ounce of copper per square foot, as KiCad and fabricators round it.
OZ_MM = 0.035
#: How far a stated board thickness may differ from the sum of the rows, mm.
THICKNESS_TOLERANCE = 0.001
_SECTION_ORDER = ("copper_finish", "dielectric_constraints", "edge_connector", "edge_plating")
_PLY_TOKENS = ("thickness", "material", "epsilon_r", "loss_tangent")


@dataclass
class DielectricChange:
    """What to change in one dielectric row; None keeps the value. ``plies`` replaces them all."""

    type: str | None = None
    thickness: float | str | None = None  # a number, or "remainder"
    material: str | None = None
    epsilon_r: float | None = None
    loss_tangent: float | None = None
    plies: list[Ply] | None = None


@dataclass
class StackupChange:
    copper: dict[str, float] = field(default_factory=dict[str, float])  # key → mm
    dielectrics: list[DielectricChange] | None = None
    soldermask: float | None = None
    finish: str | None = None
    impedance_controlled: bool | None = None
    edge_connector: str | None = None
    edge_plating: bool | None = None
    board_thickness: float | None = None


def _refuse(field_name: str, reason: str, message: str, **details: Any) -> OkmError:
    return OkmError(ErrorKind.INVALID_ARGUMENT, message, field=field_name, reason=reason, **details)


def _copper_targets(stackup: Stackup, copper: Mapping[str, float]) -> dict[int, float]:
    """Row index → mm. A layer named outright beats outer/inner, which beat all."""
    rows = [r for r in stackup.rows if r.type == "copper"]
    groups = {
        "all": rows,
        "outer": [rows[0], rows[-1]] if rows else [],
        "inner": rows[1:-1],
    }
    chosen: dict[int, tuple[int, float]] = {}
    for key, mm in copper.items():
        if key in groups:
            rank, targets = (0 if key == "all" else 1), groups[key]
            if not targets:
                raise _refuse(
                    "copper", "no_such_layers", f"The board has no {key} copper layers.", key=key
                )
        else:
            row = stackup.find(None, key)
            if row is None or row.type != "copper":
                raise _refuse(
                    "copper",
                    "not_a_copper_layer",
                    f"{key!r} is not a copper layer of the stackup.",
                    key=key,
                    hint="Use a copper layer's name, or outer, inner or all.",
                )
            rank, targets = 2, [row]
        for row in targets:
            if row.index not in chosen or chosen[row.index][0] <= rank:
                chosen[row.index] = (rank, mm)
    return {index: mm for index, (_, mm) in chosen.items()}


def _check_dielectrics(stackup: Stackup, change: StackupChange) -> list[Row]:
    rows = [r for r in stackup.rows if r.type == "dielectric"]
    wanted = change.dielectrics or []
    if change.dielectrics is not None and len(wanted) != len(rows):
        raise _refuse(
            "dielectrics",
            "wrong_count",
            f"The stackup has {len(rows)} dielectric(s); give one entry for each, top to bottom "
            "({} keeps one as it is).",
            expected=len(rows),
            given=len(wanted),
        )
    remainders = [i for i, d in enumerate(wanted) if d.thickness == "remainder"]
    if remainders and change.board_thickness is None:
        raise _refuse(
            "dielectrics",
            "remainder_needs_board_thickness",
            "A dielectric can take the remainder only of a given board_thickness.",
        )
    if len(remainders) > 1:
        raise _refuse(
            "dielectrics", "several_remainders", "Only one dielectric can take the remainder."
        )
    for i, (row, d) in enumerate(zip(rows, wanted, strict=False)):
        scalar = [n for n in _PLY_TOKENS if getattr(d, n) is not None]
        if d.plies is not None and scalar:
            raise _refuse(
                f"dielectrics[{i}].plies",
                "plies_and_values",
                f"Give {row.name} either plies or {', '.join(scalar)}, not both.",
            )
        if d.plies is None and len(row.plies) > 1 and d.thickness is not None:
            raise _refuse(
                f"dielectrics[{i}].thickness",
                "several_plies",
                f"{row.name} has {len(row.plies)} plies; give their thicknesses as plies.",
            )
    return rows


def _write_plies(row: Row, plies: list[Ply]) -> None:
    """Replace a dielectric's plies. A value a new ply leaves out comes from the first old one."""
    assert row.node is not None
    first = row.plies[0]
    if len(plies) == len(row.plies):
        for i, new in enumerate(plies):
            values = {n: getattr(new, n) for n in _PLY_TOKENS if getattr(new, n) is not None}
            set_row_values(row, i, values)
        return
    for child in list(row.node.nodes()):
        if child.head in _PLY_TOKENS:
            row.node.remove(child)
    for new in plies:
        for name in _PLY_TOKENS:
            value = getattr(new, name)
            value = getattr(first, name) if value is None and name != "thickness" else value
            if value is not None:
                row.node.append(build(name, value))


def set_row_values(row: Row, sublayer: int, values: Mapping[str, Any]) -> None:
    """:func:`set_row` without the board thickness update."""
    ply = row.plies[sublayer]
    assert row.node is not None
    for name in _PLY_TOKENS:
        if name not in values:
            continue
        if (old := ply.nodes.get(name)) is not None:
            old.set(0, values[name])
            continue
        new = build(name, values[name])
        if ply.last is None:
            row.node.append(new)
        elif name == "thickness":
            row.node.insert_before(next(iter(ply.nodes.values())), new)
        else:
            row.node.insert_after(ply.last, new)
        ply.nodes[name] = new
        if name != "thickness" or ply.last is None:
            ply.last = new


def _set_section(section: Node, head: str, value: AtomValue | None) -> None:
    """Set a token of the stackup section; None removes it. New tokens go in KiCad's order."""
    old = section.find(head)
    if value is None:
        if old is not None:
            section.remove(old)
        return
    if old is not None:
        old.set(0, value)
        return
    before = _SECTION_ORDER[: _SECTION_ORDER.index(head)]
    anchors = [n for n in section.nodes() if n.head in before]
    if anchors:
        section.insert_after(anchors[-1], build(head, value))
    else:
        section.append(build(head, value))


def _planned_thickness(
    stackup: Stackup, copper: Mapping[int, float], change: StackupChange, dielectrics: list[Row]
) -> float:
    """The sum of every row except the remainder dielectric, after the change."""
    total = 0.0
    wanted = change.dielectrics or []
    by_row = {row.index: d for row, d in zip(dielectrics, wanted, strict=False)}
    for row in stackup.rows:
        if row.index in copper:
            total += copper[row.index]
        elif row.type == "soldermask" and change.soldermask is not None:
            total += change.soldermask
        elif (d := by_row.get(row.index)) is not None and d.thickness == "remainder":
            continue
        elif d is not None and d.plies is not None:
            total += sum(p.thickness or 0 for p in d.plies)
        elif d is not None and isinstance(d.thickness, float | int):
            total += d.thickness
        else:
            total += row.thickness or 0
    return total


def apply_stackup(root: Node, change: StackupChange) -> None:
    """Set the stackup as ``change`` says, in one go, and the board thickness to its sum.

    Raises before changing anything when ``change`` does not fit the board.
    """
    stackup = require_stackup(root)
    setup = root.find("setup")
    section = setup.find("stackup") if setup is not None else None
    assert section is not None
    copper = _copper_targets(stackup, change.copper)
    dielectrics = _check_dielectrics(stackup, change)
    masks = [r for r in stackup.rows if r.type == "soldermask"]
    if change.soldermask is not None and not masks:
        raise _refuse("soldermask_thickness", "no_soldermask", "The stackup has no solder mask.")
    remainder: float | None = None
    wanted = change.dielectrics or []
    if any(d.thickness == "remainder" for d in wanted):
        assert change.board_thickness is not None
        remainder = round(
            change.board_thickness - _planned_thickness(stackup, copper, change, dielectrics), 6
        )
        if remainder <= 0:
            raise OkmError(
                ErrorKind.PLAN_BLOCKED,
                f"The other rows already add up to {change.board_thickness - remainder:.4f} mm, "
                f"which leaves no room in {change.board_thickness} mm.",
                reason="no_room_for_remainder",
                operation="set_board_stackup",
            )
    for row in stackup.rows:
        if row.index in copper:
            set_row_values(row, 0, {"thickness": round(copper[row.index], 6)})
        elif row.type == "soldermask" and change.soldermask is not None:
            set_row_values(row, 0, {"thickness": change.soldermask})
    for row, d in zip(dielectrics, wanted, strict=False):
        assert row.node is not None
        if d.type is not None and (kind := row.node.find("type")) is not None:
            kind.set(0, d.type)
        if d.plies is not None:
            _write_plies(row, d.plies)
            continue
        values = {
            n: getattr(d, n)
            for n in ("material", "epsilon_r", "loss_tangent")
            if getattr(d, n) is not None
        }
        thickness = remainder if d.thickness == "remainder" else d.thickness
        if thickness is not None:
            values["thickness"] = thickness
        for i in range(len(row.plies)):
            # Material and constants go to every ply; thickness only reaches a single one.
            set_row_values(
                row, i, values if i == 0 else {k: v for k, v in values.items() if k != "thickness"}
            )
    if change.finish is not None:
        _set_section(section, "copper_finish", change.finish)
    if change.impedance_controlled is not None:
        _set_section(section, "dielectric_constraints", change.impedance_controlled)
    if change.edge_connector is not None:
        _set_section(
            section,
            "edge_connector",
            None if change.edge_connector == "no" else sym(change.edge_connector),
        )
    if change.edge_plating is not None:
        _set_section(section, "edge_plating", True if change.edge_plating else None)
    update_general_thickness(root)
    after = read_stackup(root)
    assert after is not None
    if change.board_thickness is not None and (
        after.thickness is None
        or abs(after.thickness - change.board_thickness) > THICKNESS_TOLERANCE
    ):
        raise OkmError(
            ErrorKind.PLAN_BLOCKED,
            f"The rows add up to {after.thickness} mm, not the board_thickness of "
            f"{change.board_thickness} mm.",
            reason="thickness_mismatch",
            hint='Change a dielectric, or give one dielectric thickness: "remainder".',
            operation="set_board_stackup",
            board_thickness=after.thickness,
        )
