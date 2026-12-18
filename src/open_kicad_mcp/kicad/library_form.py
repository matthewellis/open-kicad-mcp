# SPDX-License-Identifier: Apache-2.0
"""A placed footprint as its library would hold it: at the origin, on the front, without nets."""

from __future__ import annotations

from .board.footprint_model import cannot, field_node, flip, flip_problem, place
from .board.items import is_yes
from .board.model import BoardDoc
from .documents import blank_footprint
from .formats import BASELINE_MAJOR
from .schematic.embedding import relaid
from .sexpr import Document, Node, build

#: What belongs to the copy on the board and not to the footprint.
_INSTANCE = frozenset(
    {"at", "uuid", "tstamp", "locked", "placed", "path", "sheetname", "sheetfile", "units"}
    | {"component_classes", "variant", "version", "generator", "generator_version", "tedit"}
)
_NETS = frozenset({"net", "net_name", "pinfunction", "pintype", "filled_polygon", "fill_segments"})


def library_form(footprint: Node, board: BoardDoc, *, unflip: bool = True) -> Node:
    """A copy without placement, nets and links to the schematic. Its name and texts stay.

    Raises ``plan_blocked`` for the few footprints that cannot be mirrored exactly.
    """
    copy = relaid(footprint)
    if unflip and copy.value_of("layer") == "B.Cu":
        if (problem := flip_problem(copy, board.layers)) is not None:
            raise cannot(copy, "flip", *problem)
        modern = (board.info.major or BASELINE_MAJOR) >= BASELINE_MAJOR
        flip(copy, len(board.layers.copper) - 2, text_box_angles=modern)
    place(copy, (0, 0), 0)
    for child in copy.nodes():
        _normalise_angle(child)
    for node in list(copy.walk()):
        if node.parent is not None and (
            node.head in _NETS or (node.parent is copy and node.head in _INSTANCE)
        ):
            node.parent.remove(node)
    attributes = copy.find("attr")
    for word in attributes.atoms() if attributes is not None else ():
        if attributes is not None and word.raw == "dnp":
            attributes.remove(word)
    return copy


_OPPOSITE = {"left": "right", "right": "left", "top": "bottom", "bottom": "top"}


def _normalise_angle(item: Node) -> None:
    """From 0 to 360; and below 180 for texts that KiCad keeps readable."""
    at = item.find("at")
    if item.head not in ("pad", "property", "fp_text") or at is None or at.get(2) is None:
        return
    angle = round(at.get_float(2) or 0, 6) % 360
    if item.head != "pad" and angle >= 180 and not is_yes(item, "unlocked"):
        angle -= 180
        for justify in (n for n in item.walk() if n.head == "justify"):
            for i, word in enumerate(justify.atoms()):
                justify.set(i, _OPPOSITE.get(word.raw, word.raw))
    at.set(2, angle)


def library_document(form: Node, name: str, board: BoardDoc, *, reset_texts: bool) -> Document:
    """A ``.kicad_mod`` file in the board's format."""
    document = blank_footprint(name, major=board.info.major or BASELINE_MAJOR)
    root = document.root
    for part in [n for n in root.nodes() if n.head == "layer"]:
        root.remove(part)
    for child in form.nodes():
        root.append(relaid(child))
    for field, text in (("Reference", "REF**"), ("Value", name)) if reset_texts else ():
        node = field_node(root, field)
        if node is not None:
            node.set(1, text)
        else:
            root.append(
                build("property", field, text, build("at", 0, 0, 0), build("layer", "F.Fab"))
            )
    return document


# Moving the anchor

_POINTS = frozenset({"at", "start", "mid", "end", "center", "xy"})


def move_anchor(root: Node, dx: float, dy: float) -> None:
    """Shift a library footprint by (-dx, -dy), which puts the anchor at the old (dx, dy)."""

    def shift(point: Node, x: float, y: float) -> None:
        point.set(0, round((point.get_float(0) or 0) + x, 6))
        point.set(1, round((point.get_float(1) or 0) + y, 6))

    for child in root.nodes():
        if child.head == "model":
            offset = child.find("offset")
            xyz = offset.find("xyz") if offset is not None else None
            if xyz is not None:
                shift(xyz, -dx, dy)  # models have +Y up
            elif first := next(child.nodes(), None):
                child.insert_before(first, build("offset", build("xyz", -dx, dy, 0)))
        elif child.head == "pad":  # its own shapes are relative to it
            if (at := child.find("at")) is not None:
                shift(at, -dx, -dy)
        else:
            for point in child.walk():
                if point.head in _POINTS:
                    shift(point, -dx, -dy)
