# SPDX-License-Identifier: Apache-2.0
"""Checks and exports of the board that KiCad has open, unsaved changes included (Phase 4).

kicad-cli reads files. When KiCad's PCB editor holds the board, :func:`board_for_check` asks it
for the board as text (``SaveDocumentToString``), writes that into a private temporary folder
outside the project with the project's saved ``.kicad_pro`` and ``.kicad_dru`` beside it, links
the project's other inputs, and yields the copy's path. Nothing in the user's folder is written.

``SaveCopyOfDocument`` is not used: whenever KiCad holds unsaved project changes (net classes,
Board Setup), it also writes them into the user's own ``.kicad_pro``, with or without
``include_project`` (measured on 10.0.9, decision log 2026-12-21). So the copy carries the board's
unsaved changes but the project's saved settings.

When there is no copy (no IPC, the board is not open, the command is missing, fails or times out)
it yields the saved file and says in ``unsaved`` why the result may miss work that is only in the
editor. Nothing here ever restarts KiCad or retries a request.

Rules measured by ``scripts/probe_live_copy.py`` and the 10.0.9 project probe:

* The board text differs from KiCad's saved file only in layout (short lists on one line, a
  version line in each footprint); kicad-cli reads it and DRC gives the same result.
* Sheets, library tables and project libraries are linked beside the copy.
* kicad-cli writes ``.kicad_prl`` beside the board, through a link too: project state files are
  never linked, and tool outputs go into ``outputs``, a separate folder.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import shutil
import tempfile
from collections.abc import AsyncIterator
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

from kipy.errors import ApiError
from kipy.errors import ConnectionError as KipyConnectionError
from kipy.proto.common import ApiStatusCode
from kipy.proto.common.commands import editor_commands_pb2

from ..errors import OkmError
from ..handles import file_revision
from .board.access import LiveBoard
from .board.model import BoardDoc
from .ipc import BoardIdentity, KiCadIpc, OpenDocument
from .safety import kicad_lock_path
from .sexpr import Node, read_bytes

if TYPE_CHECKING:
    from ..server import ToolContext

#: The warning a check gives when it may have missed work that is only in KiCad.
UNSAVED = "unsaved_editor_changes_not_checked"
#: How long KiCad may take to write a copy. A copy of a 600-footprint board took 38 ms.
COPY_TIMEOUT_S = 5.0
#: How long to wait for the file to appear after KiCad has answered.
#: What KiCad writes into the footprints of a board it hands over, but not into the file.
_FOOTPRINT_EXTRAS = ("version", "generator", "generator_version")
#: Never linked: KiCad writes the project's own files beside the copy, and kicad-cli writes
#: ``.kicad_prl`` through a link. Lock files, backups and autosaves are no inputs.
_NEVER_SUFFIXES = (".kicad_pro", ".kicad_dru", ".kicad_prl", ".lck", "-bak", "-backups")
_NEVER_PREFIXES = (".", "~", "_autosave")
_LIB_TABLES = ("fp-lib-table", "sym-lib-table")

Source = Literal["live_copy", "saved_file"]


@dataclass(frozen=True)
class CheckedBoard:
    """The file to hand to kicad-cli for ``original``, and where it came from."""

    board: Path
    original: Path
    source: Source
    #: Why the result may miss work that is only in KiCad's editor, or None.
    unsaved: str | None = None
    #: A private folder for tool outputs, never beside the linked inputs. None for the saved file.
    outputs: Path | None = None

    @property
    def live(self) -> bool:
        return self.source == "live_copy"

    def warn(self, ctx: ToolContext) -> None:
        """Add the unsaved-changes warning when there is a reason for it."""
        if self.unsaved and all(w.code != UNSAVED for w in ctx.warnings):
            ctx.warn(UNSAVED, self.unsaved)

    def shown(self, text: str) -> str:
        """``text`` with the copy's folder replaced by the user's, for paths in results."""
        if not self.live:
            return text
        return text.replace(str(self.board.parent), str(self.original.parent))

    def open_in_kicad(self, used: str = "exported") -> str | None:
        """The message of the ``open_in_kicad`` warning, when KiCad may hold this board but the
        saved file was ``used``; None when there is no reason for the warning."""
        if self.live or not (self.unsaved or kicad_lock_path(self.original).exists()):
            return None
        why = f" {self.unsaved}" if self.unsaved else ""
        return (
            f"KiCad has {self.original.name} open. The saved file was {used}, without any unsaved "
            f"changes.{why} Save with save_board first to include them."
        )

    def shown_bytes(self, data: bytes) -> bytes:
        """:meth:`shown` for the contents of a file a tool wrote from the copy."""
        if not self.live:
            return data
        return data.replace(os.fsencode(self.board.parent), os.fsencode(self.original.parent))

    def shown_error(self, exc: OkmError) -> OkmError:
        """``exc``, with the copy's folder replaced in its message and fields."""
        if self.live:
            exc.message = self.shown(exc.message)
            exc.args = (exc.message,)
            exc.hint = None if exc.hint is None else self.shown(exc.hint)
            exc.fields = {name: self._shown_value(value) for name, value in exc.fields.items()}
        return exc

    def _shown_value(self, value: Any) -> Any:
        if isinstance(value, str):
            return self.shown(value)
        if isinstance(value, list | tuple):
            return [self._shown_value(v) for v in value]  # pyright: ignore[reportUnknownVariableType]
        if isinstance(value, dict):
            return {k: self._shown_value(v) for k, v in value.items()}  # pyright: ignore[reportUnknownVariableType]
        return value


class CopyError(Exception):
    """No copy was made. ``timed_out`` when KiCad did not answer in time."""

    def __init__(self, message: str, *, timed_out: bool = False) -> None:
        super().__init__(message)
        self.message = message
        self.timed_out = timed_out


# Is the file what KiCad shows? ----------------------------------------------------------------


def same_board(a: BoardDoc, b: BoardDoc) -> bool:
    """Whether two boards hold the same, whatever their formatting."""

    def facts(doc: BoardDoc) -> bytes:
        root = doc.root.copy()
        for footprint in root.find_all("footprint"):
            for extra in [n for n in footprint.nodes() if n.head in _FOOTPRINT_EXTRAS]:
                footprint.remove(extra)
        return json.dumps(_plain(root)).encode()

    return facts(a) == facts(b)


def _plain(node: Node) -> list[Any]:
    return [
        node.head,
        [a.value for a in node.atoms()],
        [_plain(child) for child in node.nodes()],
    ]


def saved_board(path: Path) -> BoardDoc:
    return BoardDoc.parse(read_bytes(path), file_revision, path=str(path))


def _not_held(identity: BoardIdentity | None, path: Path) -> str | None:
    """Why the file may miss work in KiCad when KiCad does not say it holds the board."""
    if identity is not None and identity.outcome == "ambiguous":
        return "KiCad may have this board open with unsaved changes."
    if kicad_lock_path(path).exists():
        return (
            "A lock file says that KiCad has this board open, but its API does not answer. "
            "Unsaved changes there would be missed."
        )
    return None


async def _differs(ipc: KiCadIpc, document: OpenDocument, path: Path) -> str | None:
    try:
        live = await LiveBoard(ipc, document, path).snapshot()
        if same_board(live, saved_board(path)):
            return None
    except OkmError as exc:
        return f"KiCad has this board open and did not say what it holds: {exc.message}"
    return (
        "KiCad has this board open, and the file does not hold exactly what KiCad shows. "
        "There are unsaved changes, or KiCad has never saved this file."
    )


async def unsaved_work(ctx: ToolContext, path: Path) -> str | None:
    """Why the file may not be what KiCad shows, or None when it is."""
    ipc = ctx.kicad.ipc()
    identity = await ipc.identify_board(path)
    if identity.document is not None:
        return await _differs(ipc, identity.document, path)
    return _not_held(identity, path)


# The copy -------------------------------------------------------------------------------------


def _linked(name: str) -> bool:
    return not (name.endswith(_NEVER_SUFFIXES) or name.startswith(_NEVER_PREFIXES))


def link_inputs(project: Path, folder: Path) -> list[str]:
    """Link the project's inputs (sheets, subfolders, library tables, libraries, 3D models) into
    ``folder``, beside the copy. Names already there, KiCad's own copies, are kept."""
    linked: list[str] = []
    for entry in sorted(project.iterdir()):
        target = folder / entry.name
        if not _linked(entry.name) or target.exists() or target.is_symlink():
            continue
        target.symlink_to(entry.resolve(), target_is_directory=entry.is_dir())
        linked.append(entry.name)
    return linked


def _leaves_project(project: Path) -> str | None:
    """A library table that reaches above the project folder would point elsewhere from a copy."""
    for name in _LIB_TABLES:
        table = project / name
        if table.is_file() and "${KIPRJMOD}/.." in table.read_text("utf-8", "replace"):
            return f"{name} names libraries above the project folder"
    return None


async def make_copy(
    ipc: KiCadIpc, document: OpenDocument, target: Path, timeout_s: float = COPY_TIMEOUT_S
) -> None:
    """Write the board KiCad holds to ``target``, with the project's saved settings beside it."""
    if not target.is_absolute() or target.parent != Path(os.path.realpath(target.parent)):
        raise CopyError("The copy's path must be absolute and resolved.")
    if not target.parent.is_dir() or target.exists():
        raise CopyError("The copy's folder is missing, or the copy is there already.")
    command = editor_commands_pb2.SaveDocumentToString()
    command.document.CopyFrom(document.specifier)
    reply_type = editor_commands_pb2.SavedDocumentResponse
    try:
        reply = await asyncio.wait_for(
            ipc.call(lambda c: c.send(command, reply_type), timeout_s), timeout_s + 1
        )
    except TimeoutError as exc:
        raise CopyError("KiCad did not answer in time.", timed_out=True) from exc
    except ApiError as exc:
        if exc.code in (ApiStatusCode.AS_UNHANDLED, ApiStatusCode.AS_UNIMPLEMENTED):
            raise CopyError("This KiCad cannot give its board (ipc_board_snapshot).") from exc
        timed_out = exc.code in (ApiStatusCode.AS_TIMEOUT, ApiStatusCode.AS_UNKNOWN)
        raise CopyError(f"KiCad refused to give its board: {exc}", timed_out=timed_out) from exc
    except KipyConnectionError as exc:
        raise CopyError(f"KiCad did not answer: {exc}", timed_out=True) from exc
    text = getattr(reply, "contents", "")
    if not text.strip():
        raise CopyError("KiCad gave an empty board.")
    target.write_text(text, "utf-8")


def copy_project(board: Path, target: Path) -> None:
    """Put the project's saved ``.kicad_pro`` and ``.kicad_dru`` beside the copy ``target``."""
    for suffix in (".kicad_pro", ".kicad_dru"):
        if (saved := board.with_suffix(suffix)).is_file():
            shutil.copyfile(saved, target.with_suffix(suffix))


@contextlib.asynccontextmanager
async def board_for_check(
    ctx: ToolContext, path: Path, *, live: bool = True, timeout_s: float = COPY_TIMEOUT_S
) -> AsyncIterator[CheckedBoard]:
    """The board file that a check of ``path`` should read, for the length of the block.

    With ``live`` and the board open in KiCad, a copy with its unsaved changes; otherwise the
    saved file, with the reason the result may miss work in KiCad. The copy's folder is removed
    when the block ends, whatever happens.
    """
    path = Path(os.path.realpath(path))
    try:
        ipc: KiCadIpc | None = ctx.kicad.ipc()
    except OkmError:
        ipc = None
    identity = None if ipc is None else await ipc.identify_board(path)
    if ipc is None or identity is None or identity.document is None:
        yield CheckedBoard(path, path, "saved_file", _not_held(identity, path))
        return
    document = identity.document
    if not live:
        yield CheckedBoard(path, path, "saved_file", await _differs(ipc, document, path))
        return
    root = Path(os.path.realpath(tempfile.mkdtemp(prefix="okm-live-")))
    try:
        folder, outputs = root / "board", root / "out"
        folder.mkdir(mode=0o700)
        outputs.mkdir(mode=0o700)
        failure: CopyError | None = None
        try:
            if leaves := _leaves_project(path.parent):
                raise CopyError(leaves)
            await make_copy(ipc, document, folder / path.name, timeout_s)
        except CopyError as exc:
            failure = exc
        if failure is None:
            copy_project(path, folder / path.name)
            link_inputs(path.parent, folder)
            board = CheckedBoard(folder / path.name, path, "live_copy", None, outputs)
        elif failure.timed_out:
            why = f"KiCad has this board open, but made no copy of it: {failure.message}"
            board = CheckedBoard(path, path, "saved_file", why)
        else:
            differs = await _differs(ipc, document, path)
            why = None if differs is None else f"{differs} No copy was made: {failure.message}"
            board = CheckedBoard(path, path, "saved_file", why)
        yield board
    finally:
        shutil.rmtree(root, ignore_errors=True)
