# SPDX-License-Identifier: Apache-2.0
"""Which files make up a project, and how its name is stored in them (A-INV-PRJ-01, A-PRJ-03)."""

from __future__ import annotations

import os
import re
from collections import Counter
from collections.abc import Collection, Iterator, Sequence
from dataclasses import dataclass, field
from pathlib import Path

from ..errors import OkmError
from ..projects import ProjectFiles
from .json_file import dump_json, get_at, parse_json
from .schematic import SheetFile, SheetProblem, walk_hierarchy
from .sexpr import parse, parse_file

CATEGORIES = ("design", "libraries", "fabrication", "models", "documents")
TABLES = ("sym-lib-table", "fp-lib-table", "design-block-lib-table")

# The first match decides. The kinds are those of open_project's file tree.
_KINDS = (
    ("project", r"\.kicad_(pro|prl)"),
    ("schematic", r"\.kicad_sch"),
    ("board", r"\.kicad_pcb"),
    ("symbol_lib", r"\.kicad_sym"),
    ("footprint_lib", r"\.kicad_mod"),
    ("jobset", r"\.kicad_jobset"),
    ("drawing_sheet", r"\.kicad_wks"),
    ("gerber", r"\.(gbr|gbrjob|g[tb][lospa]|gko|gm\d*|g\d+)"),
    ("drill", r"\.(drl|xln|nc)"),
    ("model", r"\.(step|stp|stpz|wrl|wrz)"),
    ("document", r"\.(pdf|md|txt|html?)"),
    ("assembly", r"\.(pos|csv|d356|ipc|rpt)|[-_.]odb(\+\+)?\.(zip|tgz|tar\.gz)"),
)
_KIND_PATTERNS = [(kind, re.compile(rf".*({p})", re.IGNORECASE)) for kind, p in _KINDS]
_FABRICATION = {"gerber", "drill", "assembly"}


def file_kind(path: Path) -> str:
    """What a file of a project is, from its name and folder."""
    if any(p.suffix == ".kicad_blocks" for p in path.parents):
        return "design_block_lib"
    return next((k for k, pattern in _KIND_PATTERNS if pattern.fullmatch(path.name)), "other")


def project_tree(folder: Path) -> Iterator[Path]:
    """The files of a project folder, without hidden folders, backups, locks and outside links."""
    for current, folders, names in os.walk(folder):
        folders[:] = sorted(f for f in folders if not f.startswith(".") and not _backup(f))
        for name in sorted(names):
            path = Path(current, name)
            if name.startswith((".", "~")) or name.endswith(".lck"):
                continue
            if not path.is_symlink() or path.resolve().is_relative_to(folder):
                yield path


def _backup(folder: str) -> bool:
    return folder.endswith("-backups")


def project_sheets(
    files: ProjectFiles, allowed_roots: Sequence[Path]
) -> tuple[dict[Path, SheetFile], list[SheetProblem]]:
    """Every sheet file of a project, also below further top-level sheets, and what is missing."""
    found: dict[Path, SheetFile] = {}
    problems: list[SheetProblem] = []
    queue = [files.roles["root_schematic"]]
    seen: set[Path] = set()
    while queue:
        root = queue.pop()
        if root in seen or not root.is_file():
            continue
        seen.add(root)
        tree = walk_hierarchy(root, project_file=files.project_file, allowed_roots=allowed_roots)
        found.update(tree.files)
        for problem in tree.problems:
            if problem.kind == "other_top_level_sheet":
                queue.append((files.directory / problem.file).resolve())
            else:
                problems.append(problem)
    return found, problems


@dataclass(frozen=True)
class MissingReference:
    path: str
    referenced_by: str
    outside_project: bool


@dataclass
class ProjectContent:
    """The files to copy, with their category, and the references that are not among them."""

    folder: Path
    files: dict[Path, str] = field(default_factory=dict[Path, str])
    missing: dict[str, MissingReference] = field(default_factory=dict[str, MissingReference])

    def name(self, path: Path) -> str:
        return path.relative_to(self.folder).as_posix()

    def add(self, path: Path, category: str) -> bool:
        if path.is_file() and path.resolve().is_relative_to(self.folder):
            self.files.setdefault(path, category)
            return True
        return False

    def refer(self, raw: str, by: Path, category: str) -> None:
        """Add a file or folder that a project file names, or note that it is not here."""
        path = Path(os.path.normpath(self.folder / raw.replace("${KIPRJMOD}", str(self.folder))))
        inside = path.resolve().is_relative_to(self.folder) and "${" not in raw
        inside = inside or (raw.startswith("${KIPRJMOD}") and path.is_relative_to(self.folder))
        if inside and path.is_dir():
            for file in project_tree(path):
                self.add(file, category)
        elif not inside or not self.add(path, category):
            self.missing.setdefault(raw, MissingReference(raw, by.name, not inside))


def collect(
    files: ProjectFiles, categories: Collection[str], *, allowed_roots: Sequence[Path]
) -> ProjectContent:
    """The files of a project by category. ``design`` is always included."""
    content = ProjectContent(files.directory)
    tables = [files.directory / name for name in TABLES]
    for path in (*files.roles.values(), *tables):
        content.add(path, "design")
    sheets, problems = project_sheets(files, allowed_roots)
    for path in sheets:
        if not content.add(path, "design"):
            content.missing[str(path)] = MissingReference(str(path), files.name, True)
    for problem in problems:
        if problem.file:
            outside = problem.kind == "sheet_path_not_allowed"
            reference = MissingReference(problem.file, problem.parent.name, outside)
            content.missing.setdefault(problem.file, reference)
    tree = list(project_tree(files.directory))
    for path in tree:
        if file_kind(path) in {"jobset", "drawing_sheet"}:
            content.add(path, "design")
    if "libraries" in categories:
        for table in tables:
            _add_libraries(content, table, set())
    if "models" in categories and files.roles["board"].is_file():
        board = files.roles["board"]
        for node in parse_file(board).root.walk():
            model = (node.get(0) or "") if node.head == "model" else ""
            if model and "://" not in model:
                content.refer(model, board, "models")
    for path in tree:
        kind = file_kind(path)
        if "fabrication" in categories and (kind in _FABRICATION or _is_ipc2581(path)):
            content.add(path, "fabrication")
        elif "documents" in categories and kind == "document":
            content.add(path, "documents")
    return content


def _add_libraries(content: ProjectContent, table: Path, seen: set[Path]) -> None:
    if table in seen or not table.is_file():
        return
    seen.add(table)
    try:
        rows = list(parse_file(table).root.find_all("lib"))
    except OkmError:
        return  # the table itself is still copied
    for row in rows:
        uri = row.value_of("uri") or ""
        content.refer(uri, table, "libraries")
        if row.value_of("type") == "Table":
            nested = Path(uri.replace("${KIPRJMOD}", str(content.folder)))
            if content.folder / nested in content.files:
                _add_libraries(content, content.folder / nested, seen)


def _is_ipc2581(path: Path) -> bool:
    if path.suffix.lower() != ".xml":
        return False
    with path.open("rb") as stream:
        return b"<IPC-2581" in stream.read(2048)


# The project name inside files ------------------------------------------------------------------


def rename_in_file(path: Path, data: bytes, old: str, new: str) -> tuple[bytes, dict[str, int]]:
    """Replace the project name where KiCad stores it; return the content and the counts by kind.

    Symbols and sheets keep their references per project name, so a renamed project loses its
    annotation without this. Entries of other projects that share a sheet stay as they are.
    """
    if path.suffix == ".kicad_sch":
        return _rename_instances(path, data, old, new)
    if path.suffix not in {".kicad_pro", ".kicad_prl"}:
        return data, {}
    body = parse_json(data, path)
    counts: Counter[str] = Counter()
    meta = get_at(body, ("meta",))
    if isinstance(meta, dict) and meta.get("filename") == old + path.suffix:  # pyright: ignore[reportUnknownMemberType]
        meta["filename"] = new + path.suffix
        counts["project_meta_filename" if path.suffix == ".kicad_pro" else _PRL] += 1
    sheets = get_at(body, ("schematic", "top_level_sheets"))  # KiCad 10
    for sheet in sheets if isinstance(sheets, list) else []:  # pyright: ignore[reportUnknownVariableType]
        if isinstance(sheet, dict) and sheet.get("filename") == f"{old}.kicad_sch":  # pyright: ignore[reportUnknownMemberType]
            sheet["filename"] = f"{new}.kicad_sch"
            if sheet.get("name") == old:  # pyright: ignore[reportUnknownMemberType]
                sheet["name"] = new
            counts["project_top_level_sheet"] += 1
    return (dump_json(body, data) if counts else data), dict(counts)


_PRL = "local_settings_meta_filename"


def _rename_instances(path: Path, data: bytes, old: str, new: str) -> tuple[bytes, dict[str, int]]:
    document = parse(data, path=path)
    counts: Counter[str] = Counter()
    for head in ("symbol", "sheet"):
        for item in document.root.find_all(head):
            instances = item.find("instances")
            for project in instances.find_all("project") if instances else ():
                if project.get(0) == old:
                    project.set(0, new)
                    counts[f"{head}_instance_project"] += 1
    return (document.to_bytes() if counts else data), dict(counts)
