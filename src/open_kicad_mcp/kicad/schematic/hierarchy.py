# SPDX-License-Identifier: Apache-2.0
"""The sheet tree of a design (A-SCH-06, A-SCH-54)."""

from __future__ import annotations

import json
import re
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal, cast

from ...errors import ErrorKind, OkmError
from ...handles import file_revision
from ..sexpr import Document, Node, parse, read_bytes
from ..spelling import on_disk

PARENT_LEVELS = 3

ProblemKind = Literal[
    "sheet_missing",
    "sheet_unreadable",
    "sheet_without_file",
    "sheet_path_not_allowed",
    "sheet_cycle",
    "other_top_level_sheet",
]

# KiCad stores names such as sheet names and labels with these escapes.
_ESCAPES = {
    "slash": "/",
    "backslash": "\\",
    "dblquote": '"',
    "quote": "'",
    "lt": "<",
    "gt": ">",
    "colon": ":",
    "space": " ",
    "tab": "\t",
    "return": "\n",
    "bar": "|",
    "brace": "{",
}
_ESCAPE = re.compile("{(" + "|".join(_ESCAPES) + ")}")


def known_escapes(replacement: str, text: str) -> str:
    """Replace every KiCad escape by one fixed text."""
    return _ESCAPE.sub(replacement, text)


def unescape(text: str) -> str:
    """Turn KiCad's ``{slash}`` style escapes into the characters they stand for."""
    return _ESCAPE.sub(lambda m: _ESCAPES[m[1]], text) if "{" in text else text


@dataclass(frozen=True)
class SheetFile:
    path: Path
    document: Document
    revision: str

    @property
    def root(self) -> Node:
        return self.document.root

    @property
    def uuid(self) -> str:
        return self.root.value_of("uuid") or ""


@dataclass(frozen=True)
class SheetInstance:
    """One use of a sheet file in the design."""

    file: SheetFile
    #: ``/<root uuid>/<box uuid>/...``, as in the instance data of symbols.
    uuid_path: str
    #: ``/`` for the root, ``/Power/Filter/`` below it: KiCad's readable path.
    sheet_path: str
    page: str
    #: The sheet box in the parent's file; None for the root.
    box: Node | None = None
    #: The ``uuid_path`` of the instance that holds the box.
    parent: str | None = None

    @property
    def path(self) -> Path:
        return self.file.path

    @property
    def root(self) -> Node:
        return self.file.root


@dataclass(frozen=True)
class SheetProblem:
    """A part of the design that could not be read, so any answer about the design is partial."""

    kind: ProblemKind
    message: str
    #: The file that holds the sheet box, the name of the box, and the file it names.
    parent: Path
    sheet_name: str = ""
    file: str = ""


@dataclass(frozen=True)
class Hierarchy:
    """Every sheet of one design. ``instances`` is in page order, as KiCad lists sheets."""

    root: SheetFile
    project_file: Path | None
    instances: tuple[SheetInstance, ...]
    problems: tuple[SheetProblem, ...] = ()
    files: dict[Path, SheetFile] = field(default_factory=dict[Path, SheetFile])

    @property
    def project_name(self) -> str:
        """The name that instance data is stored under."""
        return (self.project_file or self.root.path).stem

    @property
    def revisions(self) -> dict[str, str]:
        return {str(path): file.revision for path, file in self.files.items()}

    def uses(self, path: Path) -> list[SheetInstance]:
        return [i for i in self.instances if i.path == path]


def walk_hierarchy(
    root: Path,
    *,
    project_file: Path | None = None,
    allowed_roots: Sequence[Path] | None = None,
    known: Sequence[SheetFile] = (),
) -> Hierarchy:
    """Read ``root`` and every sheet below it.

    Only a root that cannot be read raises. Anything wrong further down is listed in
    ``problems`` and left out of ``instances``. Sheets outside ``allowed_roots`` are not read;
    None allows every path. ``project_file`` defaults to the project beside the root.
    ``known`` are sheets already read, as saved, that are not read again.
    """
    beside = root.with_suffix(".kicad_pro")
    if project_file is None and beside.is_file():
        project_file = beside
    return _walk(root, project_file, allowed_roots, _seed(known))


def find_hierarchy(
    sheet: Path, *, allowed_roots: Sequence[Path] | None = None, known: Sequence[SheetFile] = ()
) -> Hierarchy:
    """The design that ``sheet`` belongs to.

    Looks for a project in the sheet's folder and up to three folders above it. A sheet that no
    project reaches is its own root, and the result then has no ``project_file``. ``known`` as
    for ``walk_hierarchy``.
    """
    sheet = on_disk(sheet.resolve())
    cache = _seed(known)
    _cached(sheet, cache)
    for folder in [sheet.parent, *sheet.parent.parents][: PARENT_LEVELS + 1]:
        if not _allowed(folder, allowed_roots):
            break
        projects = {
            on_disk(p.with_suffix(".kicad_sch").resolve()): p for p in folder.glob("*.kicad_pro")
        }
        if not projects:
            continue
        others = {on_disk(p.resolve()) for p in folder.glob("*.kicad_sch")} - projects.keys()
        # The sheet itself comes first, so that a project's root is never taken for a child.
        candidates = sorted(projects, key=lambda p: (p != sheet, p))
        for root in [*candidates, *sorted(others)]:
            try:
                # KiCad writes a page list to root sheets only.
                if root in others and _cached(root, cache).root.find("sheet_instances") is None:
                    continue
                found = _walk(root, projects.get(root), allowed_roots, cache)
            except OkmError:
                continue
            if sheet in found.files:
                return found
        break
    return _walk(sheet, None, allowed_roots, cache)


def check_inside(design: Hierarchy) -> None:
    """Refuse to hand a design to kicad-cli when it would read sheets that we may not."""
    outside = [p for p in design.problems if p.kind == "sheet_path_not_allowed"]
    if outside:
        raise OkmError(
            ErrorKind.PATH_NOT_ALLOWED,
            "The design uses sheets outside the allowed roots.",
            paths=[p.file for p in outside],
        )


def _walk(
    root: Path,
    project_file: Path | None,
    allowed_roots: Sequence[Path] | None,
    cache: dict[Path, SheetFile],
) -> Hierarchy:
    root = on_disk(root.resolve())
    top = _cached(root, cache)
    project = (project_file or root).stem
    first = SheetInstance(top, f"/{top.uuid}", "/", _root_page(top.root))
    found: list[SheetInstance] = []
    # A file that is used twice would report each of its problems twice.
    problems: dict[tuple[str, ...], SheetProblem] = {}
    stack: list[tuple[SheetInstance, tuple[Path, ...]]] = [(first, (root,))]
    while stack:
        instance, trail = stack.pop()
        found.append(instance)
        children: list[tuple[SheetInstance, tuple[Path, ...]]] = []
        for box in instance.root.find_all("sheet"):
            name = unescape(node_property(box, "Sheetname", "Sheet name"))
            file = node_property(box, "Sheetfile", "Sheet file")
            path = on_disk((instance.path.parent / file.replace("\\", "/")).resolve())
            kind: ProblemKind
            if not file:
                kind, text = "sheet_without_file", "names no file"
            elif not _allowed(path, allowed_roots):
                kind, text = "sheet_path_not_allowed", f"uses {file}, outside the allowed roots"
            elif path in trail:
                kind, text = "sheet_cycle", f"uses {file}, which contains it"
            else:
                try:
                    use = SheetInstance(
                        file=_cached(path, cache),
                        uuid_path=f"{instance.uuid_path}/{box.value_of('uuid') or ''}",
                        sheet_path=f"{instance.sheet_path}{name}/",
                        page=_box_page(box, project, instance.uuid_path),
                        box=box,
                        parent=instance.uuid_path,
                    )
                    children.append((use, (*trail, path)))
                    continue
                except OkmError as exc:
                    missing = exc.kind is ErrorKind.NOT_FOUND
                    kind = "sheet_missing" if missing else "sheet_unreadable"
                    text = f"cannot be read. {exc.message}"
            problems.setdefault(
                (str(instance.path), kind, name, file),
                SheetProblem(kind, f"Sheet {name!r} {text}", instance.path, name, file),
            )
        stack.extend(reversed(children))
    for other in _other_top_level(project_file, root):
        text = f"{other} is another top-level sheet of the project and was not read"
        problems[(other,)] = SheetProblem("other_top_level_sheet", text, root, file=other)
    return Hierarchy(
        root=top,
        project_file=project_file,
        instances=(first, *sorted(found[1:], key=lambda i: _page_key(i.page))),
        problems=tuple(problems.values()),
        files={i.path: i.file for i in found},
    )


def node_property(node: Node, *names: str) -> str:
    """The text of the first property with one of these names, as stored in the file."""
    for prop in node.find_all("property"):
        if prop.get(0) in names:
            return prop.get(1) or ""
    return ""


def load_project(project_file: Path | None) -> dict[str, Any]:
    """The content of a project file, or nothing when it is absent or malformed."""
    if project_file is None:
        return {}
    try:
        data: Any = json.loads(project_file.read_bytes().decode("utf-8-sig"))
    except (OSError, ValueError, RecursionError):
        return {}
    return cast("dict[str, Any]", data) if isinstance(data, dict) else {}


def _seed(known: Sequence[SheetFile]) -> dict[Path, SheetFile]:
    cache: dict[Path, SheetFile] = {}
    for file in known:
        path = on_disk(file.path.resolve())
        cache[path] = file if file.path == path else SheetFile(path, file.document, file.revision)
    return cache


def _cached(path: Path, cache: dict[Path, SheetFile]) -> SheetFile:
    if path not in cache:
        cache[path] = _read_sheet(path)
    return cache[path]


def _read_sheet(path: Path) -> SheetFile:
    data = read_bytes(path)
    document = parse(data, path=path)
    if document.root.head != "kicad_sch":
        raise OkmError(
            ErrorKind.INVALID_ARGUMENT,
            f"{path} is not a KiCad schematic.",
            reason="parse_failed",
            path=str(path),
        )
    return SheetFile(path, document, file_revision(data))


def _allowed(path: Path, allowed_roots: Sequence[Path] | None) -> bool:
    if allowed_roots is None:
        return True
    roots = [r.resolve() for r in allowed_roots]
    return any(path.is_relative_to(r) or path.is_relative_to(on_disk(r)) for r in roots)


def _root_page(root: Node) -> str:
    pages = root.find("sheet_instances")
    return (_page_at(pages, "/") if pages else None) or "1"


def _box_page(box: Node, project: str, parent_path: str) -> str:
    instances = box.find("instances")
    entries = [] if instances is None else list(instances.find_all("project"))
    entries.sort(key=lambda p: p.get(0) != project)
    return next((page for p in entries if (page := _page_at(p, parent_path)) is not None), "")


def _page_at(node: Node, path: str) -> str | None:
    for entry in node.find_all("path"):
        if entry.get(0) == path:
            return entry.value_of("page")
    return None


def _page_key(page: str) -> tuple[int, int, str]:
    number = page.isascii() and page.isdigit()
    return (0, int(page), "") if number else (1, 0, page)


def _other_top_level(project_file: Path | None, root: Path) -> list[str]:
    """KiCad 10 projects can list several root sheets, but kicad-cli 10.0.6 reads only one."""
    schematic: Any = load_project(project_file).get("schematic")
    listed: Any = schematic.get("top_level_sheets") if isinstance(schematic, dict) else None
    if project_file is None or not isinstance(listed, list):
        return []
    names = [str(e.get("filename") or "") for e in listed if isinstance(e, dict)]  # pyright: ignore
    return [n for n in names if n and on_disk((project_file.parent / n).resolve()) != root]
