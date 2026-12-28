# SPDX-License-Identifier: Apache-2.0
"""The only way tools change a schematic file (A-SCH-01, A-SCH-02).

A tool describes its change as a ``plan`` that edits the parsed tree::

    def plan(edit: SheetEdit) -> str:
        return edit.add(build("wire", ...)).value_of("uuid") or ""

    result = await edit_schematic(ctx, args.schematic, plan, expected_revision=...)
    Output(uuid=result.value, **result.fields())      # result.root is the file read back

``plan`` runs in a worker thread. It and every check run before anything is written, so raising
an error leaves the files alone. An edit that joins differently named nets is always refused,
unless the caller sets ``allow_net_merge`` (A-SCH-09); ``edit.checks`` holds any further checks.
``edit_design`` does the same for several sheets as one edit, which can also create sheets and
change the project file.
"""

from __future__ import annotations

import os
import threading
from collections.abc import Callable, Set
from dataclasses import dataclass, field
from functools import cached_property
from pathlib import Path
from typing import TYPE_CHECKING, Any, Generic, TypeVar

import anyio.from_thread
import anyio.to_thread
from kipy.errors import ApiError
from kipy.errors import ConnectionError as KipyConnectionError
from kipy.proto.common.types import DocumentType

from ...errors import ErrorKind, OkmError
from ...handles import file_revision
from ...projects import resolve_project
from ...settings import resolve_path
from ..documents import new_uuid
from ..formats import FormatInfo, inspect
from ..ipc import OpenDocument, canonical_path
from ..libraries import Libraries, find_paths
from ..safety import (
    FileChange,
    check_not_open_in_kicad,
    kicad_lock_path,
    run_transaction,
    write_document,
)
from ..sexpr import Document, Node, build, change_stamp, parse, read_bytes, unchanged_since
from .checks import NetMerge, conflicting_names, merge_reasons, net_merges, refuse
from .connectivity import SheetGraph, points_of
from .design import project_variables
from .groups import forget_removed
from .hierarchy import PARENT_LEVELS, Hierarchy, SheetFile, find_hierarchy, walk_hierarchy
from .items import items_of
from .wiring import Settled, settle_wiring

if TYPE_CHECKING:
    from ...server import ToolContext

T = TypeVar("T")

#: Edits of this process take turns, so parallel calls on one sheet queue instead of failing.
_TURN = threading.Lock()


# Reading ----------------------------------------------------------------------------------------


def sheet_path(ctx: ToolContext, raw: str, *, project: str | None = None) -> Path:
    """The canonical path of an existing ``.kicad_sch``, which may be relative to ``project``."""
    base = None
    if project is not None:
        base = resolve_path(project, ctx.settings)
        base = base if base.is_dir() else base.parent
    path = resolve_path(raw, ctx.settings, base=base)
    if path.suffix != ".kicad_sch":
        raise OkmError(
            ErrorKind.INVALID_ARGUMENT,
            "Expected a .kicad_sch file.",
            field="schematic",
            reason="unsupported_extension",
        )
    if not path.is_file():
        raise OkmError(
            ErrorKind.NOT_FOUND,
            f"There is no schematic {path.name}.",
            what="file",
            name=path.name,
            path=str(path),
        )
    return path


def load_sheet(ctx: ToolContext, path: Path) -> SheetFile:
    """Parse one sheet. Blocking."""
    data = read_bytes(path)
    document = _parse(data, path)
    for code in inspect(document).warnings:
        ctx.warn(code, "This schematic is in a newer format than this server knows.")
    return SheetFile(path, document, file_revision(data))


async def read_schematic(ctx: ToolContext, raw: str) -> SheetFile:
    """What read tools use. KiCad having the file open does not matter."""
    path = sheet_path(ctx, raw)
    return await anyio.to_thread.run_sync(load_sheet, ctx, path)


def _parse(data: bytes, path: Path) -> Document:
    try:
        document = parse(data, path=path)
    except OkmError as exc:
        exc.reason = "unparseable_schematic"
        raise
    if document.root.head != "kicad_sch":
        raise OkmError(
            ErrorKind.INVALID_ARGUMENT,
            f"{path.name} is not a KiCad schematic.",
            reason="unparseable_schematic",
            path=str(path),
        )
    return document


# Editing ----------------------------------------------------------------------------------------


class SheetEdit:
    """One sheet while it is being changed. Change ``root``; the rest describes the sheet."""

    def __init__(
        self,
        ctx: ToolContext,
        sheet: SheetFile,
        original: bytes | None,
        project: Path | None = None,
        *,
        design: Hierarchy | None = None,
        source: SheetGraph | None = None,
    ) -> None:
        self.ctx = ctx
        self.project = project
        self._sheet, self._design, self._source = sheet, design, source
        self.path = sheet.path
        self.revision = sheet.revision
        self.document = sheet.document
        self.info: FormatInfo = inspect(sheet.document)
        #: Let this edit join nets with different names. Only for tools with that argument.
        self.allow_net_merge = False
        #: Run after the plan, when the sheet has changed. A check raises to refuse the change.
        self.checks: list[Callable[[SheetEdit], None]] = []
        #: The saved bytes; None for a new sheet.
        self.original = original
        #: The graph that settle left, and a stamp taken just after it was made.
        self._settled: tuple[int, SheetGraph] | None = None

    @property
    def root(self) -> Node:
        return self.document.root

    @cached_property
    def hierarchy(self) -> Hierarchy:
        """The design this sheet belongs to, as saved before this edit."""
        if self._design is not None:
            return self._design
        if self.original is None:
            return Hierarchy(self._sheet, None, ())
        allowed, known = self.ctx.settings.allowed_roots, [self.saved]
        if self.project is None:
            return find_hierarchy(self.path, allowed_roots=allowed, known=known)
        root = self.project.with_suffix(".kicad_sch")
        found = walk_hierarchy(root, project_file=self.project, allowed_roots=allowed, known=known)
        if self.path not in found.files:
            raise OkmError(
                ErrorKind.CONFLICT,
                f"The project {self.project.stem} does not use {self.path.name}.",
                reason="no_unique_project_owner",
                path=str(self.path),
                candidates=[str(root)],
            )
        return found

    @cached_property
    def libraries(self) -> Libraries:
        """The symbol and footprint libraries of the project and the user."""
        return open_libraries(self.ctx, self.hierarchy)

    @cached_property
    def variables(self) -> dict[str, str]:
        return project_variables(self.hierarchy)

    @cached_property
    def saved(self) -> SheetFile:
        """The sheet as saved, read once more and never edited. The hierarchy shares it."""
        assert self.original is not None
        return SheetFile(self.path, parse(self.original, path=self.path), self.revision)

    @cached_property
    def before(self) -> SheetGraph:
        """Connectivity as saved. Its nodes are not the ones being edited."""
        if self.original is None:
            return SheetGraph(build("kicad_sch"), self.variables)
        return SheetGraph(self.saved.root, self.variables)

    def graph(self) -> SheetGraph:
        """Connectivity as it is now, newly read on each call. Its nodes can be edited."""
        return SheetGraph(self.root, self.variables)

    def settle(self) -> Settled:
        """Break wires and add or remove junctions around what this edit changed.

        Call it last in a plan that changes wires, pins or junctions.
        """
        settled = settle_wiring(self.before, self.root, self.variables)
        self._settled = change_stamp(), settled.graph
        return settled

    def _latest_graph(self) -> SheetGraph:
        """The graph that settle left when nothing has changed since; else a new one."""
        if self._settled is not None and unchanged_since(self._settled[0]) is not None:
            return self._settled[1]
        return self.graph()

    def tidy_groups(self) -> None:
        """Take items that this edit deleted out of their groups."""
        if self.original is not None and self.root.find("group") is not None:
            forget_removed(self.root, items_of(self.saved.root))

    def check(self) -> None:
        """Refuse an unsafe change."""
        if not self.allow_net_merge:
            new = self.original is None
            merges = self._new_shorts() if new else net_merges(self.before, self._latest_graph())
            refuse(merge_reasons(merges), path=str(self.path))
        for check in self.checks:
            check(self)

    def _new_shorts(self) -> list[NetMerge]:
        """Nets of a new sheet whose names contradict each other, unless its source has the same."""
        shorts = [(g, names) for g in self.graph().groups if (names := conflicting_names(g))]
        known = [group.texts for group in self._source.groups] if self._source else []
        copied = [names for _, names in shorts if any(set(names) <= other for other in known)]
        if copied:
            nets = "; ".join(" and ".join(names) for names in copied)
            self.ctx.warn(
                "nets_with_several_names",
                f"{self.path.name} has nets with several names, like the sheet it was copied "
                f"from: {nets}.",
            )
        return [
            NetMerge(names, points_of(group.names[0].item)[0])
            for group, names in shorts
            if names not in copied
        ]

    def add(self, item: Node) -> Node:
        """Add a top-level item beside others of its kind, with a new UUID if it has none."""
        if item.find("uuid") is None:
            item.append(build("uuid", new_uuid()))
        return self.place(item)

    def place(self, item: Node) -> Node:
        """Put a top-level item after the last one of its kind, or where KiCad's items end."""
        last: Node | None = None
        for node in self.root.nodes():
            if node.head == item.head:
                last = node
        if last is not None:
            return self.root.insert_after(last, item)
        end = next((n for n in self.root.nodes() if n.head in _TRAILERS), None)
        return self.root.append(item) if end is None else self.root.insert_before(end, item)

    def remove(self, item: Node) -> None:
        self.root.remove(item)


#: What KiCad writes after the items of a sheet.
_TRAILERS = frozenset({"sheet_instances", "embedded_fonts", "embedded_files"})


def open_libraries(ctx: ToolContext, hierarchy: Hierarchy) -> Libraries:
    """The libraries a design sees. Call it in a worker thread, as plans are."""
    version = anyio.from_thread.run(ctx.kicad.cli_version) or ""
    major = version.partition(".")[0]
    paths = find_paths(ctx.kicad.cli().path, int(major) if major.isdigit() else None)
    folder = (hierarchy.project_file or hierarchy.root.path).parent
    return Libraries(paths, folder, ctx.warn)


#: Files beside the sheets that ``DesignEdit.file`` may write.
_OTHER_FILES = frozenset({".kicad_pro", ".kicad_pcb"})


class DesignEdit:
    """Several sheets, and the project file, that are saved as one edit."""

    def __init__(self, ctx: ToolContext, *, dry_run: bool = False) -> None:
        self.ctx = ctx
        self.dry_run = dry_run
        self.sheets: dict[Path, SheetEdit] = {}
        #: The project folder of the edit. By default that of the first sheet opened.
        self.anchor: Path | None = None
        self._files: dict[Path, FileChange] = {}

    def create(
        self, path: Path, document: Document, *, source: SheetGraph | None = None
    ) -> SheetEdit:
        """Add a new sheet. Its file must not exist, now or when the edit is saved.

        A net with names that contradict each other is refused, except where ``source``, the
        sheet that this one was copied from, has those names on one net too.
        """
        path = self._target(path, {".kicad_sch"})
        if path in self.sheets or os.path.lexists(path):
            raise OkmError(
                ErrorKind.CONFLICT,
                f"{path.name} already exists.",
                reason="target_exists",
                paths=[str(path)],
            )
        self._refuse_open(path)
        design = next((e.hierarchy for e in self.sheets.values() if e.original is not None), None)
        edit = SheetEdit(
            self.ctx, SheetFile(path, document, ""), None, design=design, source=source
        )
        edit.info.require_writable()
        self.sheets[path] = edit
        return edit

    def file(self, path: Path, before: str | None, data: bytes) -> None:
        """Save a project file with the sheets.

        ``before`` is the revision that was read, or None for a file that must not exist yet.
        """
        path = self._target(path, _OTHER_FILES)
        self._refuse_open(path)
        self._files[path] = FileChange(path, before, data)

    def remove(self, path: Path, before: str) -> None:
        """Delete a sheet file with the other changes. ``before`` is the revision that was read."""
        path = self._target(path, {".kicad_sch"})
        self._refuse_open(path)
        self._files[path] = FileChange(path, before, None)

    def _target(self, path: Path, suffixes: Set[str]) -> Path:
        path = resolve_path(str(path), self.ctx.settings)
        if path.suffix not in suffixes:
            raise OkmError(
                ErrorKind.INVALID_ARGUMENT,
                f"{path.name} must end in {' or '.join(sorted(suffixes))}.",
                reason="unsupported_extension",
                path=str(path),
            )
        return path

    def _refuse_open(self, path: Path) -> None:
        if not self.dry_run:
            check_schematic_not_locked(path)
            anyio.from_thread.run(_refuse_open_schematic, self.ctx, path)

    def sheet(
        self, path: Path, expected_revision: str | None = None, *, project: Path | None = None
    ) -> SheetEdit:
        """Open a sheet for editing. The same path gives the same object."""
        if path in self.sheets:
            return self.sheets[path]
        self._refuse_open(path)
        data = read_bytes(path)
        sheet = SheetFile(path, _parse(data, path), file_revision(data))
        if expected_revision is not None and expected_revision != sheet.revision:
            raise OkmError(
                ErrorKind.CONFLICT,
                f"{path.name} changed since it was read.",
                reason="revision_mismatch",
                hint="Read the schematic again and retry with its current revision.",
                paths=[str(path)],
                expected_revision=expected_revision,
                current_revision=sheet.revision,
            )
        edit = SheetEdit(self.ctx, sheet, data, project)
        for code in edit.info.warnings:
            self.ctx.warn(code, "This schematic is in a newer format than this server knows.")
        edit.info.require_writable()
        self.sheets[path] = edit
        return edit

    def save(self) -> dict[Path, SheetFile]:
        """Check and write every changed sheet. Returns the sheets that differ."""
        after: dict[Path, SheetFile] = {}
        changes: list[FileChange] = []
        for path, edit in self.sheets.items():
            if edit.original is not None and not edit.document.changed:
                continue
            edit.tidy_groups()
            edit.check()
            data = edit.document.to_bytes()
            if data == edit.original:
                continue
            written = _parse(data, path)
            if not _same(edit.root, written.root):
                raise OkmError(
                    ErrorKind.READBACK_MISMATCH,
                    f"The new content of {path.name} does not read back as planned. "
                    "Nothing was written.",
                    reason="content_differs",
                    path=str(path),
                )
            after[path] = SheetFile(path, written, file_revision(data))
            before = None if edit.original is None else edit.revision
            changes.append(FileChange(path, before, data))
        changes += [c for c in self._files.values() if c.after != c.before]
        if self.dry_run or not changes:
            return after
        settings = self.ctx.settings
        if len(changes) == 1 and changes[0].data is not None:
            change = changes[0]
            assert change.data is not None
            write_document(
                change.path,
                change.data,
                lock_dir=settings.lock_dir,
                expected_revision=change.before,
                must_not_exist=change.before is None,
                backup=settings.backup_policy,
            )
        else:
            run_transaction(
                self.anchor or self._folder(),
                changes,
                lock_dir=settings.lock_dir,
                backup=settings.backup_policy,
                allowed_roots=settings.allowed_roots,
            )
        return after

    def _folder(self) -> Path:
        design = next(iter(self.sheets.values())).hierarchy
        return (design.project_file or design.root.path).parent


@dataclass(frozen=True)
class SheetResult(Generic[T]):
    """One edited sheet, read back from what was written."""

    value: T
    sheet: SheetFile
    changed: bool

    @property
    def root(self) -> Node:
        return self.sheet.root

    def fields(self) -> dict[str, Any]:
        """The output fields that every schematic writer has."""
        return {
            "schematic": str(self.sheet.path),
            "revision": self.sheet.revision,
            "changed": self.changed,
        }


@dataclass(frozen=True)
class DesignResult(Generic[T]):
    value: T
    #: The sheets that changed, read back.
    changed: dict[Path, SheetFile] = field(default_factory=dict[Path, SheetFile])


async def edit_design(
    ctx: ToolContext, plan: Callable[[DesignEdit], T], *, dry_run: bool = False
) -> DesignResult[T]:
    """Run ``plan`` and save every sheet it opened and changed, all or none."""

    def work() -> DesignResult[T]:
        with _TURN:
            edit = DesignEdit(ctx, dry_run=dry_run)
            value = plan(edit)
            return DesignResult(value, edit.save())

    return await anyio.to_thread.run_sync(work)


async def edit_schematic(
    ctx: ToolContext,
    schematic: str,
    plan: Callable[[SheetEdit], T],
    *,
    expected_revision: str | None = None,
    project: str | None = None,
    allow_net_merge: bool = False,
    dry_run: bool = False,
) -> SheetResult[T]:
    """Run ``plan`` on one sheet and save it. With ``dry_run`` the result is what would be saved.

    A plan that changes nothing writes nothing and gives ``changed: False``.
    """
    path = sheet_path(ctx, schematic, project=project)
    owner = None if project is None else resolve_project(project, ctx.settings).project_file
    opened: list[SheetEdit] = []

    def one(design: DesignEdit) -> T:
        opened.append(design.sheet(path, expected_revision, project=owner))
        opened[0].allow_net_merge = allow_net_merge
        return plan(opened[0])

    result = await edit_design(ctx, one, dry_run=dry_run)
    edit = opened[0]
    after = result.changed.get(path) or SheetFile(path, edit.document, edit.revision)
    return SheetResult(result.value, after, path in result.changed)


def _same(planned: Node, written: Node) -> bool:
    """Whether both lists hold the same tokens. Unchanged parts are copies of the source."""
    stack = [(planned, written)]
    while stack:
        a, b = stack.pop()
        if len(a.children) != len(b.children):
            return False
        for mine, theirs in zip(a.children, b.children, strict=True):
            if isinstance(mine, Node):
                if not isinstance(theirs, Node):
                    return False
                if mine.changed:
                    stack.append((mine, theirs))
            elif isinstance(theirs, Node) or mine.raw != theirs.raw:
                return False
    return True


#: What a schematic write refused because the editor holds the file asks the caller to do.
CLOSE_SCHEMATIC_EDITOR = (
    "Close the schematic editor in KiCad and retry. The PCB editor can stay open: "
    "KiCad does not let other programs change a schematic that its editor has open."
)


async def schematic_editor_document(ctx: ToolContext, path: Path) -> OpenDocument | None:
    """The schematic editor's document for this file's project, or None (C.2).

    Only a KiCad the server may use is asked. No KiCad, no schematic editor, or one without
    the command all give None, quickly: an endpoint that is not configured is never dialled.
    """
    try:
        ipc = ctx.kicad.ipc()
        if not ipc.endpoint.configured:
            return None
        documents = await ipc.open_documents("schematic")
    except (OkmError, ApiError, KipyConnectionError):
        return None
    parents = path.parents[: PARENT_LEVELS + 1]
    folders = {canonical_path(p) for p in parents}
    names: set[str] | None = None
    for document in documents:
        specifier = document.specifier
        if specifier.type != DocumentType.DOCTYPE_SCHEMATIC:
            continue
        folder = specifier.project.path
        if not folder and Path(specifier.board_filename).is_absolute():
            folder = str(Path(specifier.board_filename).parent)
        if folder:
            if canonical_path(folder) in folders:
                return document
        elif specifier.board_filename:
            # KiCad 10.0.6 names only the file, without its folder. Match it with this sheet and
            # with the root sheets of projects around it, erring towards "open".
            if names is None:
                names = {path.name} | {
                    f"{p.stem}.kicad_sch" for d in parents for p in d.glob("*.kicad_pro")
                }
            if specifier.board_filename in names:
                return document
    return None


def check_schematic_not_locked(path: Path) -> None:
    """``check_not_open_in_kicad``, worded for a schematic: its lock file is the editor's."""
    try:
        check_not_open_in_kicad(path)
    except OkmError as exc:
        if exc.reason == "file_open_in_kicad" and path.suffix == ".kicad_sch":
            exc.message = (
                f"KiCad's schematic editor has {path.name} open, so it cannot be changed on disk."
            )
            exc.args = (exc.message,)
            exc.hint = CLOSE_SCHEMATIC_EDITOR
        raise


def _shown(document: OpenDocument) -> str:
    """How a message names what the schematic editor has open."""
    return document.project_name or document.specifier.board_filename or "this project"


async def _refuse_open_schematic(ctx: ToolContext, path: Path) -> None:
    """Fail when a running KiCad reports a schematic of this file's project as open (C.2)."""
    document = await schematic_editor_document(ctx, path)
    if document is None:
        # The lock file still counts.
        return
    raise OkmError(
        ErrorKind.NOT_PERMITTED,
        f"KiCad's schematic editor has {_shown(document)} open, "
        f"so {path.name} cannot be changed on disk.",
        reason="file_open_in_kicad",
        hint=CLOSE_SCHEMATIC_EDITOR,
        path=str(path),
        paths=[str(path)],
    )


async def warn_if_open_in_editor(ctx: ToolContext, path: Path) -> None:
    """Warn that a read used the saved file while the schematic editor holds it (C.2).

    Reads never fail for this: the saved file is all the server can see on KiCad 10.
    """
    document = await schematic_editor_document(ctx, path)
    if document is not None:
        ctx.warn(
            UNSAVED_NOT_INCLUDED,
            f"KiCad's schematic editor has {_shown(document)} open. This read used the saved "
            f"{path.name}, so changes not yet saved in the editor are not included. "
            "Save in the schematic editor to include them.",
        )
    elif kicad_lock_path(path).exists():
        ctx.warn(
            UNSAVED_NOT_INCLUDED,
            f"A lock file says that KiCad's schematic editor has {path.name} open. This read "
            "used the saved file, so changes not yet saved in the editor are not included.",
        )


#: The warning of a schematic read made while the schematic editor holds the file.
UNSAVED_NOT_INCLUDED = "unsaved_editor_changes_not_included"
