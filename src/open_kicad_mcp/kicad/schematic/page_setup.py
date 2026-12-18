# SPDX-License-Identifier: Apache-2.0
"""Paper size and title block of a sheet, as in KiCad's Page Settings."""

from __future__ import annotations

from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from pathlib import Path

from ...errors import ErrorKind, OkmError
from ..formats import FileType, inspect_file
from ..sexpr import Node, build, sym
from .hierarchy import PARENT_LEVELS
from .symbols import mm, node_point

#: Width and height in mm, landscape.
PAPERS: dict[str, tuple[float, float]] = {
    "A5": (210, 148),
    "A4": (297, 210),
    "A3": (420, 297),
    "A2": (594, 420),
    "A1": (841, 594),
    "A0": (1189, 841),
    "A": (279.4, 215.9),
    "B": (431.8, 279.4),
    "C": (558.8, 431.8),
    "D": (863.6, 558.8),
    "E": (1117.6, 863.6),
    "USLetter": (279.4, 215.9),
    "USLegal": (355.6, 215.9),
    "USLedger": (431.8, 279.4),
}
USER = "User"
_SPELLING = {name.casefold(): name for name in (*PAPERS, USER)}
#: Title block members other than the comments, by what KiCad calls them.
TITLE_HEADS = {"title": "title", "date": "date", "revision": "rev", "company": "company"}
_ORDER = (*TITLE_HEADS.values(), "comment")


@dataclass(frozen=True)
class Page:
    paper: str
    portrait: bool
    #: As it lies, so a portrait page is higher than wide.
    width: float
    height: float

    @property
    def node(self) -> Node:
        if self.paper == USER:
            return build("paper", USER, self.width, self.height)
        return build("paper", self.paper, sym("portrait") if self.portrait else None)


def make_page(
    paper: str, portrait: bool = False, width: float | None = None, height: float | None = None
) -> Page:
    name = _SPELLING.get(paper.casefold())
    if name is None:
        raise OkmError(
            ErrorKind.INVALID_ARGUMENT,
            f"Unknown paper {paper!r}. Known sizes: {', '.join(_SPELLING.values())}.",
            field="paper",
            reason="unknown_paper",
        )
    if name != USER:
        if width is not None or height is not None:
            raise OkmError(
                ErrorKind.INVALID_ARGUMENT,
                "width_mm and height_mm only go with paper User.",
                field="width_mm" if width is not None else "height_mm",
                reason="size_without_user_paper",
            )
        width, height = PAPERS[name]
    elif width is None or height is None:
        raise OkmError(
            ErrorKind.INVALID_ARGUMENT,
            "Paper User needs width_mm and height_mm.",
            field="width_mm" if width is None else "height_mm",
            reason="missing_size",
        )
    elif not (10 <= width <= 10_000 and 10 <= height <= 10_000):
        raise OkmError(
            ErrorKind.INVALID_ARGUMENT,
            "A page side must be 10 to 10000 mm.",
            field="width_mm",
            reason="out_of_range",
            minimum=10,
            maximum=10_000,
        )
    if portrait:
        width, height = sorted((width, height))
    return Page(name, portrait, width, height)


def read_page(sheet: Node) -> Page:
    node = sheet.find("paper")
    if node is None:
        return make_page("A4")
    name = node.get(0) or ""
    if name == USER:
        return Page(USER, False, node.get_float(1, 0) or 0, node.get_float(2, 0) or 0)
    return make_page(name, node.get(1) == "portrait")


def set_page(sheet: Node, page: Page) -> None:
    old = sheet.find("paper")
    if old is None:
        before = [n for n in sheet.nodes() if n.head in _HEADER]
        sheet.insert_after(before[-1], page.node)
    elif read_page(sheet) != page:
        sheet.replace(old, page.node)


_HEADER = frozenset({"version", "generator", "generator_version", "uuid"})


def title_block(sheet: Node) -> dict[str, str]:
    """The members that are set: title, date, revision, company, and comments by number."""
    node = sheet.find("title_block")
    if node is None:
        return {}
    found = {
        key: text for key, head in TITLE_HEADS.items() if (text := node.value_of(head)) is not None
    }
    return found | {c.get(0) or "": c.get(1) or "" for c in node.find_all("comment")}


def set_title_block(sheet: Node, changes: Mapping[str, str | None]) -> None:
    """Set members by the names that ``title_block`` gives them. None removes one."""
    node = sheet.find("title_block") or build("title_block")
    for key, text in changes.items():
        head = TITLE_HEADS.get(key, "comment")
        rank = (_ORDER.index(head), key if head == "comment" else "")
        old = next((n for n in node.nodes() if _rank(n) == rank), None)
        if old is not None:
            if text is None:
                node.remove(old)
            else:
                old.set(1 if head == "comment" else 0, text)
        elif text is not None:
            new = build(head, int(key) if head == "comment" else None, text)
            later = next((n for n in node.nodes() if _rank(n) > rank), None)
            node.append(new) if later is None else node.insert_before(later, new)
    empty = next(node.nodes(), None) is None
    if node.parent is not None:
        if empty:
            sheet.remove(node)
    elif not empty:
        before = [n for n in sheet.nodes() if n.head in _HEADER or n.head == "paper"]
        sheet.insert_after(before[-1], node)


def _rank(node: Node) -> tuple[int, str]:
    if node.head not in _ORDER:
        return len(_ORDER), ""
    return _ORDER.index(node.head), (node.get(0) or "") if node.head == "comment" else ""


def content_box(sheet: Node) -> tuple[float, float, float, float] | None:
    """Left, top, right and bottom of everything drawn, by its points. Text widths do not count."""
    points = [p for item in sheet.nodes() if item.head not in _NOT_DRAWN for p in _points(item)]
    if not points:
        return None
    xs, ys = [p[0] for p in points], [p[1] for p in points]
    return mm(min(xs)), mm(min(ys)), mm(max(xs)), mm(max(ys))


_NOT_DRAWN = frozenset({"lib_symbols", "paper", "title_block", "embedded_files"})


def _points(item: Node) -> Iterator[tuple[int, int]]:
    for node in item.walk():
        if node.head in ("at", "xy", "start", "mid", "end", "center"):
            yield node_point(node)
        elif node.head == "size" and node.parent is item and item.head in ("sheet", "text_box"):
            (x, y), (width, height) = node_point(item.find("at")), node_point(node)
            yield x + width, y + height


def fits(page: Page, box: tuple[float, float, float, float]) -> bool:
    left, top, right, bottom = box
    return min(left, top) >= 0 and right <= page.width and bottom <= page.height


def design_version(folder: Path, allowed_roots: tuple[Path, ...]) -> tuple[int, int] | None:
    """KiCad release and format version of the root sheet of the project that a folder is in."""
    for place in [folder, *folder.parents][: PARENT_LEVELS + 1]:
        if not any(place.is_relative_to(root.resolve()) for root in allowed_roots):
            break
        roots = [p.with_suffix(".kicad_sch") for p in sorted(place.glob("*.kicad_pro"))]
        if roots:
            for root in (r for r in roots if r.is_file()):
                info = inspect_file(root)
                if info.file_type is FileType.SCHEMATIC and info.major and info.version:
                    return info.major, info.version
            break
    return None
