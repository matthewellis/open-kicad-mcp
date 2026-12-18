# SPDX-License-Identifier: Apache-2.0
"""Drawing sheets (.kicad_wks): read, describe and edit their items (A-INV-SCH-17).

KiCad reads two spellings: the current ``(kicad_wks (version ...) ...)`` and the older
``(page_layout ...)``, whose text uses one-letter codes such as ``%T`` for ``${TITLE}``. Both are
read; what this module writes is always the current spelling with ``${...}`` keywords.
"""

from __future__ import annotations

import base64
import binascii
import io
import re
import struct
from collections.abc import Iterable, Iterator, Mapping
from pathlib import Path
from typing import Any

from open_kicad_mcp.errors import ErrorKind, OkmError

from .sexpr import Document, Node, build, parse, sym

#: Both KiCad 9 and 10 read this version, and plot every item kind with it.
VERSION = 20231118
GENERATOR = "open_kicad_mcp"

CORNERS = {
    "top_left": "ltcorner",
    "top_right": "rtcorner",
    "bottom_left": "lbcorner",
    "bottom_right": "rbcorner",
}
_CORNER_NAMES = {v: k for k, v in CORNERS.items()}
KINDS = {"line": "line", "rect": "rect", "tbtext": "text", "polygon": "polygon", "bitmap": "bitmap"}
_HEADS = {v: k for k, v in KINDS.items()}
PAGE_OPTIONS = {"page1only": "first", "notonpage1": "not_first"}
_OPTION_TOKENS = {v: k for k, v in PAGE_OPTIONS.items()}

#: What the one-letter codes of the older format stand for, as KiCad 9 and 10 plot them.
LEGACY_CODES = {
    "T": "TITLE",
    "R": "REVISION",
    "D": "ISSUE_DATE",
    "Y": "COMPANY",
    "S": "#",
    "N": "##",
    "F": "FILENAME",
    "P": "SHEETPATH",
    "Z": "PAPER",
    "K": "KICAD_VERSION",
    **{f"C{i}": f"COMMENT{i + 1}" for i in range(9)},
}
_LEGACY = re.compile(r"%(C[0-8]|[TRDYSNFPZK])")
_KEYWORD = re.compile(r"\$\{([^{}]*)\}")

#: Names that KiCad fills in on a schematic or board plot without any project variable.
KEYWORDS = frozenset(
    {
        "TITLE",
        "REVISION",
        "ISSUE_DATE",
        "CURRENT_DATE",
        "COMPANY",
        *(f"COMMENT{i}" for i in range(1, 10)),
        "SHEETNAME",
        "SHEETPATH",
        "SHEETFILE",
        "FILENAME",
        "FILEPATH",
        "PROJECTNAME",
        "PAPER",
        "KICAD_VERSION",
        "LAYER",
        "#",
        "##",
        "VCSHASH",
        "VCSSHORTHASH",
    }
)


def parse_error(path: Path | str | None, message: str) -> OkmError:
    return OkmError(
        ErrorKind.INVALID_ARGUMENT,
        f"{Path(path).name if path else 'The drawing sheet'} is not a drawing sheet: {message}",
        reason="parse_failed",
        path=str(path) if path else None,
    )


def read(data: bytes, path: Path | str | None = None) -> Document:
    try:
        document = parse(data, path=path)
    except OkmError as exc:
        raise parse_error(path, exc.message) from exc
    if document.root.head not in {"kicad_wks", "page_layout"}:
        raise parse_error(path, f"it starts with ({document.root.head} ...).")
    return document


def version(root: Node) -> int | None:
    text = root.value_of("version")
    return int(text) if text and text.isdigit() else None


def items(root: Node) -> list[Node]:
    return [n for n in root.nodes() if n.head in KINDS]


# Reading ----------------------------------------------------------------------------------------


def _point(node: Node | None) -> dict[str, Any] | None:
    if node is None:
        return None
    corner = node.get(2, "rbcorner") or "rbcorner"
    return {
        "x": node.get_float(0, 0.0),
        "y": node.get_float(1, 0.0),
        "corner": _CORNER_NAMES.get(corner, "bottom_right"),
    }


def _number(node: Node, head: str) -> float | None:
    child = node.find(head)
    return None if child is None else child.get_float(0)


def keywords(text: str) -> list[str]:
    """The keywords that a text uses, in order, legacy codes by their current names."""
    found = [*_KEYWORD.findall(text), *(LEGACY_CODES[c] for c in _LEGACY.findall(text))]
    return list(dict.fromkeys(found))


def modern_text(text: str) -> str:
    """The text with legacy codes written as ``${...}`` keywords."""
    return _LEGACY.sub(lambda m: "${" + LEGACY_CODES[m[1]] + "}", text)


def _font(node: Node) -> dict[str, Any] | None:
    font = node.find("font")
    if font is None:
        return None
    flags = {a.value for a in font.atoms()}
    size = font.find("size")
    face = font.find("face")
    return {
        "size_x": None if size is None else size.get_float(0),
        "size_y": None if size is None else size.get_float(1),
        "bold": "bold" in flags,
        "italic": "italic" in flags,
        "face": None if face is None else face.get(0),
        "line_width": _number(font, "linewidth"),
    }


def _page_option(node: Node) -> str:
    option = node.find("option")
    flags = {a.value for a in option.atoms()} if option is not None else set()
    return next((PAGE_OPTIONS[f] for f in flags if f in PAGE_OPTIONS), "all")


def png_size(data: bytes) -> tuple[int, int] | None:
    if data[:8] != b"\x89PNG\r\n\x1a\n" or len(data) < 24:
        return None
    width, height = struct.unpack(">II", data[16:24])
    return width, height


def bitmap_data(node: Node) -> bytes:
    """The PNG of a bitmap item. KiCad 9 and 10 read hex bytes in ``pngdata`` and base64."""
    holder = node.find("pngdata")
    if holder is not None:
        text = "".join(d.get(0, "") or "" for d in holder.find_all("data"))
        try:
            return bytes.fromhex(text)
        except ValueError:
            return b""
    text = "".join(d.get(0, "") or "" for d in node.find_all("data"))
    try:
        return base64.b64decode(text, validate=False)
    except (binascii.Error, ValueError):
        return b""


def describe_item(index: int, node: Node) -> dict[str, Any]:
    kind = KINDS[node.head]
    item: dict[str, Any] = {"index": index, "kind": kind, "name": node.value_of("name") or ""}
    if comment := node.value_of("comment"):
        item["comment"] = comment
    first: dict[str, Any] | None
    if kind in {"line", "rect"}:
        item["start"] = first = _point(node.find("start"))
        item["end"] = _point(node.find("end"))
    else:
        item["pos"] = first = _point(node.find("pos"))
    item["corner"] = (first or {}).get("corner", "bottom_right")
    item["repeat"] = {
        "count": int(_number(node, "repeat") or 1),
        "incr_x": _number(node, "incrx") or 0.0,
        "incr_y": _number(node, "incry") or 0.0,
        "incr_label": int(_number(node, "incrlabel") or 1),
    }
    item["page_option"] = _page_option(node)
    if (width := _number(node, "linewidth")) is not None:
        item["line_width"] = width
    if (rotation := _number(node, "rotate")) is not None:
        item["rotation"] = rotation
    if kind == "text":
        text = node.get(0, "") or ""
        item["text"] = text
        item["keywords"] = keywords(text)
        if (font := _font(node)) is not None:
            item["font"] = font
        justify = node.find("justify")
        if justify is not None:
            item["justify"] = [a.value for a in justify.atoms()]
        for head, key in (("maxlen", "max_len"), ("maxheight", "max_height")):
            if (value := _number(node, head)) is not None:
                item[key] = value
    elif kind == "polygon":
        item["polygon_points"] = [
            [{"x": xy.get_float(0, 0.0), "y": xy.get_float(1, 0.0)} for xy in pts.find_all("xy")]
            for pts in node.find_all("pts")
        ]
    elif kind == "bitmap":
        size = png_size(bitmap_data(node))
        item["bitmap"] = {
            "scale": _number(node, "scale") or 1.0,
            "pixels": None if size is None else {"width": size[0], "height": size[1]},
        }
    return item


def describe_setup(root: Node) -> dict[str, Any]:
    setup = root.find("setup") or build("setup")
    size = setup.find("textsize")
    return {
        "text_size": None if size is None else [size.get_float(0), size.get_float(1)],
        "line_width": _number(setup, "linewidth"),
        "text_line_width": _number(setup, "textlinewidth"),
        "margins": {
            side: _number(setup, f"{side}_margin") for side in ("left", "right", "top", "bottom")
        },
    }


def describe(root: Node) -> dict[str, Any]:
    return {
        "version": version(root),
        "setup": describe_setup(root),
        "items": [describe_item(i, node) for i, node in enumerate(items(root))],
    }


def unknown_keywords(texts: Iterable[str], variables: Iterable[str]) -> list[str]:
    known = KEYWORDS | set(variables)
    found = (k for text in texts for k in keywords(text))
    return [k for k in dict.fromkeys(found) if k not in known and not k.startswith("ki_")]


# Writing ----------------------------------------------------------------------------------------


def new_sheet() -> Document:
    root = build(
        "kicad_wks",
        build("version", VERSION),
        build("generator", GENERATOR),
        build(
            "setup",
            build("textsize", 1.5, 1.5),
            build("linewidth", 0.15),
            build("textlinewidth", 0.15),
            build("left_margin", 10),
            build("right_margin", 10),
            build("top_margin", 10),
            build("bottom_margin", 10),
        ),
    )
    return Document(root, indent="  ")


def modernise(item: Node) -> Node:
    """A detached copy of an item, written as the current format writes it."""
    copy = item.copy()
    if copy.head == "tbtext":
        text = copy.get(0, "") or ""
        if (new := modern_text(text)) != text:
            copy.set(0, new)
    return copy


def converted(document: Document) -> Document:
    """A sheet in the current format with the setup and items of ``document``."""
    if document.root.head == "kicad_wks":
        return document
    result = new_sheet()
    if (setup := document.root.find("setup")) is not None:
        old = result.root.find("setup")
        assert old is not None
        result.root.replace(old, setup.copy())
    for item in items(document.root):
        result.root.append(modernise(item))
    return result


def _xy(head: str, point: Mapping[str, Any], corner: str | None) -> Node:
    name = point.get("corner") or corner or "bottom_right"
    token = CORNERS[name]
    return build(head, point["x"], point["y"], None if token == "rbcorner" else sym(token))


def _set_number(node: Node, head: str, value: float | int | None, default: float | int) -> None:
    old = node.find(head)
    if value is None or value == default:
        if old is not None:
            node.remove(old)
        return
    node.set_child(head, value)


def _set_text(node: Node, head: str, value: str | None) -> None:
    old = node.find(head)
    if not value:
        if old is not None:
            node.remove(old)
        return
    node.set_child(head, value)


def png_of(image: Path) -> bytes:
    """An image file as PNG data; PNG, JPEG and BMP are read."""
    from PIL import Image, UnidentifiedImageError

    try:
        with Image.open(image) as picture:
            if picture.format == "PNG":
                return image.read_bytes()
            if picture.format not in {"JPEG", "BMP"}:
                raise OkmError(
                    ErrorKind.INVALID_ARGUMENT,
                    f"{image.name} is a {picture.format} image; use PNG, JPEG or BMP.",
                    field="image",
                    reason="unsupported_image",
                )
            out = io.BytesIO()
            picture.save(out, "PNG")
            return out.getvalue()
    except (UnidentifiedImageError, OSError) as exc:
        raise OkmError(
            ErrorKind.INVALID_ARGUMENT,
            f"{image.name} could not be read as an image.",
            field="image",
            reason="image_decode_failed",
        ) from exc


def _pngdata(data: bytes) -> Node:
    lines = (data[i : i + 32] for i in range(0, len(data), 32))
    return build("pngdata", *(build("data", chunk.hex(" ").upper()) for chunk in lines))


#: The order KiCad writes the sub-lists of an item in.
_ORDER = (
    "name",
    "start",
    "end",
    "pos",
    "rotate",
    "linewidth",
    "font",
    "justify",
    "maxlen",
    "maxheight",
    "repeat",
    "incrx",
    "incry",
    "incrlabel",
    "option",
    "comment",
    "scale",
    "pts",
    "pngdata",
    "data",
)


def _tidy(node: Node) -> None:
    rank = {head: i for i, head in enumerate(_ORDER)}
    children = sorted(node.nodes(), key=lambda n: rank.get(n.head, len(_ORDER)))
    if list(node.nodes()) == children:
        return
    for child in children:
        node.remove(child)
    for child in children:
        node.append(child)


def make_item(kind: str) -> Node:
    head = _HEADS[kind]
    return build(head, "") if head == "tbtext" else build(head, build("name", ""))


def apply_item(node: Node, spec: Mapping[str, Any], *, image: bytes | None = None) -> None:
    """Set the fields of ``spec`` that are not None on an item; others keep their value."""
    kind = KINDS[node.head]
    corner = spec.get("corner")
    if kind == "text" and node.find("name") is None:
        node.append(build("name", ""))
    if spec.get("name") is not None:
        node.set_child("name", spec["name"])
    if "comment" in spec and spec["comment"] is not None:
        _set_text(node, "comment", spec["comment"])
    for head in ("start", "end", "pos"):
        point = spec.get(head)
        old = node.find(head)
        if point is not None:
            new = _xy(head, point, corner)
        elif corner is not None and old is not None:
            # A new corner keeps the offsets, measured from the new corner.
            new = _xy(head, {"x": old.get_float(0), "y": old.get_float(1)}, corner)
        else:
            continue
        node.replace(old, new) if old is not None else node.append(new)
    if (repeat := spec.get("repeat")) is not None:
        _set_number(node, "repeat", repeat.get("count"), 1)
        _set_number(node, "incrx", repeat.get("incr_x"), 0)
        _set_number(node, "incry", repeat.get("incr_y"), 0)
        _set_number(node, "incrlabel", repeat.get("incr_label"), 1)
    if (option := spec.get("page_option")) is not None:
        old = node.find("option")
        if old is not None:
            node.remove(old)
        if option != "all":
            node.append(build("option", sym(_OPTION_TOKENS[option])))
    if spec.get("line_width") is not None:
        node.set_child("linewidth", spec["line_width"])
    if spec.get("rotation") is not None:
        _set_number(node, "rotate", spec["rotation"], 0)
    if kind == "text":
        if spec.get("text") is not None:
            node.set(0, spec["text"])
        if (font := spec.get("font")) is not None:
            _apply_font(node, font)
        if (justify := spec.get("justify")) is not None:
            old = node.find("justify")
            if old is not None:
                node.remove(old)
            if justify:
                node.append(build("justify", *(sym(j) for j in justify)))
        for key, head in (("max_len", "maxlen"), ("max_height", "maxheight")):
            if spec.get(key) is not None:
                _set_number(node, head, spec[key], 0)
    if kind == "polygon" and spec.get("points") is not None:
        for old in list(node.find_all("pts")):
            node.remove(old)
        node.append(build("pts", *(build("xy", p["x"], p["y"]) for p in spec["points"])))
    if kind == "bitmap":
        if spec.get("scale") is not None:
            node.set_child("scale", spec["scale"])
        elif node.find("scale") is None:
            node.append(build("scale", 1))
        if image is not None:
            for old in [*node.find_all("pngdata"), *node.find_all("data")]:
                node.remove(old)
            node.append(_pngdata(image))
    _tidy(node)


def _apply_font(node: Node, font: Mapping[str, Any]) -> None:
    old = node.find("font")
    target = old if old is not None else build("font")
    if font.get("line_width") is not None:
        target.set_child("linewidth", font["line_width"])
    if font.get("size_x") is not None or font.get("size_y") is not None:
        size = target.find("size")
        x = font.get("size_x") or (size.get_float(0) if size else None) or font.get("size_y")
        y = font.get("size_y") or (size.get_float(1) if size else None) or x
        assert x is not None
        assert y is not None
        target.set_child("size", x, y)
    if font.get("face") is not None:
        _set_text(target, "face", font["face"])
    for flag in ("bold", "italic"):
        if font.get(flag) is None:
            continue
        # KiCad writes the flags as bare words: (font bold (size 2 2)).
        present = [a for a in target.atoms() if a.value == flag]
        if font[flag] and not present:
            target.insert(1, sym(flag))
        elif not font[flag]:
            for atom in present:
                target.remove(atom)
    if old is None and next(target.nodes(), None) is not None:
        node.append(target)


def set_setup(root: Node, setup: Mapping[str, Any]) -> None:
    node = root.find("setup")
    if node is None:
        anchor = root.find("generator") or root.find("version")
        node = build("setup")
        root.insert_after(anchor, node) if anchor is not None else root.insert(1, node)
    size = setup.get("text_size")
    if size is not None:
        values = [size, size] if isinstance(size, int | float) else list(size)
        node.set_child("textsize", values[0], values[-1])
    for key, head in (("line_width", "linewidth"), ("text_line_width", "textlinewidth")):
        if setup.get(key) is not None:
            node.set_child(head, setup[key])
    for side, value in (setup.get("margins") or {}).items():
        if value is not None:
            node.set_child(f"{side}_margin", value)


def find_item(root: Node, *, index: int | None, name: str | None) -> Node:
    found = items(root)
    if index is not None:
        if 0 <= index < len(found):
            return found[index]
        raise OkmError(
            ErrorKind.NOT_FOUND,
            f"The drawing sheet has {len(found)} items, so there is no item {index}.",
            what="item",
            name=str(index),
        )
    named = [n for n in found if name and n.value_of("name") == name]
    if len(named) == 1:
        return named[0]
    if not named:
        raise OkmError(
            ErrorKind.NOT_FOUND, f"No item is named {name!r}.", what="item", name=name or ""
        )
    raise OkmError(
        ErrorKind.AMBIGUOUS_TARGET,
        f"{len(named)} items are named {name!r}; give the index instead.",
        candidates=[found.index(n) for n in named],
    )


def texts(root: Node) -> Iterator[str]:
    for node in root.find_all("tbtext"):
        yield node.get(0, "") or ""
