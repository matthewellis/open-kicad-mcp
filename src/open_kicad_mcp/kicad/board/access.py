# SPDX-License-Identifier: Apache-2.0
"""The only way tools read and change a board (pcb.md sections P2 to P8).

KiCad's editor and the file can disagree, and a change made in the wrong place is lost. So a tool
never opens a board itself:

* :func:`read_board` returns the content from KiCad or from the file, and says which and why;
* :func:`edit_board` runs the tool's ``plan`` on that content, applies the same plan through
  KiCad or to the file, reads the result back and checks it;
* :func:`open_live_board` is for the few commands that only exist in a running KiCad.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, Generic, Literal, TypeVar

from google.protobuf.any_pb2 import Any as AnyMessage
from google.protobuf.message import Message
from kipy.board import Board
from kipy.errors import ApiError
from kipy.proto.common import ApiStatusCode
from kipy.proto.common.commands import editor_commands_pb2
from kipy.proto.common.types import DocumentSpecifier, ItemRequestStatus

from ...errors import ErrorKind, OkmError
from ...handles import file_revision, live_revision
from ...settings import resolve_path
from ..ipc import (
    SEEN_LIVE,
    BoardIdentity,
    IpcFailure,
    IpcFailureKind,
    IpcTransportError,
    KiCadIpc,
    LiveCommit,
    OpenDocument,
    canonical_path,
    classify,
    outcome_uncertain,
    unavailable,
)
from ..safety import FileChange, check_not_open_in_kicad, kicad_lock_path, write_document
from ..sexpr import Document, Node, read_bytes
from .items import Facts, ItemKind, Version, differences, facts_of, is_locked, item_id, kind_of
from .items import new_item as build_item
from .model import ITEM_HEADS, BoardDoc

if TYPE_CHECKING:
    from ...server import ToolContext

T = TypeVar("T")
BoardSource = Literal["auto", "live", "saved"]

#: KiCad applies some commands just after it answers them.
SETTLE_S = 3.0
CREATE_CHUNK = 32


def board_path(ctx: ToolContext, raw: str) -> Path:
    """The canonical path of an existing ``.kicad_pcb`` argument."""
    path = resolve_path(raw, ctx.settings)
    if path.suffix != ".kicad_pcb":
        raise OkmError(
            ErrorKind.INVALID_ARGUMENT,
            "Expected a .kicad_pcb file.",
            field="board",
            reason="unsupported_extension",
        )
    if not path.is_file():
        raise OkmError(
            ErrorKind.NOT_FOUND,
            f"There is no board {path.name}.",
            what="board",
            name=path.name,
            path=str(path),
        )
    return path


# The live board ---------------------------------------------------------------------------------


def _unhandled(error: Exception) -> bool:
    return isinstance(error, ApiError) and error.code in (
        ApiStatusCode.AS_UNHANDLED,
        ApiStatusCode.AS_UNIMPLEMENTED,
    )


class LiveBoard:
    """The requested board in a running KiCad. Every request names this exact document."""

    def __init__(self, ipc: KiCadIpc, document: OpenDocument, path: Path) -> None:
        self.ipc = ipc
        self.document = document
        self.path = path

    async def query(self, ask: Callable[[Board], T], *, capability: str = "ipc_board_edit") -> T:
        """Ask KiCad something. A failure is an error, never a reason to read the file."""
        try:
            return await self.ipc.read(lambda c: ask(Board(c, self.document.specifier)))
        except (ApiError, IpcTransportError) as exc:
            raise self.failure(exc, capability) from exc

    async def command(
        self, send: Callable[[Board], object], *, operation: str, capability: str
    ) -> None:
        """Send one command that changes KiCad but cannot be part of a commit."""
        try:
            await self.ipc.call(lambda c: send(Board(c, self.document.specifier)))
        except IpcTransportError as exc:
            if exc.delivered:
                raise outcome_uncertain(operation, "reply_lost") from exc
            raise unavailable(exc.failure) from exc
        except ApiError as exc:
            if exc.code in (ApiStatusCode.AS_UNKNOWN, ApiStatusCode.AS_TIMEOUT):
                raise outcome_uncertain(operation, "reply_lost") from exc
            raise self.failure(exc, capability) from exc

    @staticmethod
    def failure(exc: Exception, capability: str) -> OkmError:
        if _unhandled(exc):
            return OkmError(
                ErrorKind.UNSUPPORTED_CAPABILITY,
                "The running KiCad's API has no command for this.",
                capability=capability,
            )
        return unavailable(classify(exc))

    async def version(self) -> Version:
        """KiCad's version, or None when it does not say."""
        try:
            found = await self.ipc.version()
        except OkmError:
            return None
        return found.major, found.minor, found.patch

    async def snapshot(self) -> BoardDoc:
        """The editor's board with its unsaved changes. Never write this over the user's file."""
        text = await self.query(lambda b: b.get_as_string(), capability="ipc_board_snapshot")
        return self.parse(text)

    def parse(self, text: str) -> BoardDoc:
        return BoardDoc.parse(text.encode(), live_revision, path=f"{self.path.name} in KiCad")


# The gate ---------------------------------------------------------------------------------------


@dataclass(frozen=True)
class BoardRoute:
    """Where an edit of one board would go right now."""

    identity: BoardIdentity
    write: Literal["live", "file", "refused"]
    refusal: OkmError | None = None
    fallback: dict[str, str] | None = None


async def route_board(ipc: KiCadIpc, path: Path) -> BoardRoute:
    """Ask KiCad what it holds and decide where an edit may go (A-PCB-02)."""
    identity = await ipc.identify_board(path)
    if identity.outcome == "holds_board":
        return BoardRoute(identity, "live")

    def refuse(error: OkmError) -> BoardRoute:
        return BoardRoute(identity, "refused", error)

    if identity.outcome in ("other_or_none", "unreachable") and SEEN_LIVE.seen(path):
        return refuse(_lost(path, "Open the board in KiCad again, or restart this server."))
    try:
        check_not_open_in_kicad(path)
    except OkmError as exc:
        exc.hint = (
            f"{exc.hint} A lock file that a crashed KiCad left behind goes away when the board is "
            "opened and closed in KiCad."
        )
        return refuse(exc)
    if identity.outcome == "ambiguous":
        return refuse(_ambiguous(path, identity, ErrorKind.UNSAFE_FILE_FALLBACK))
    if identity.outcome == "rejected":
        return refuse(_rejected(identity, "The board file was not changed."))
    if identity.outcome == "unreachable":
        kind, message = "transport_unreachable", _failure(identity).message
    else:
        kind, message = "board_not_open", _held(identity)
    return BoardRoute(identity, "file", fallback={"kind": kind, "message": message})


def _failure(identity: BoardIdentity) -> IpcFailure:
    return identity.ipc_failure or IpcFailure(IpcFailureKind.REQUEST_FAILED, "KiCad refused")


def _held(identity: BoardIdentity) -> str:
    names = [d.path or "an unnamed board" for d in identity.open_documents]
    return "KiCad has other boards open: " + ", ".join(names) if names else "KiCad has no open PCB."


def _ambiguous(path: Path, identity: BoardIdentity, kind: ErrorKind) -> OkmError:
    documents = [d.path for d in identity.open_documents]
    return OkmError(
        kind,
        f"KiCad's list of open boards does not say clearly whether it holds {path.name}.",
        reason="open_documents_ambiguous",
        path=str(path),
        requested=str(path),
        open_documents=documents,
    )


def _rejected(identity: BoardIdentity, consequence: str) -> OkmError:
    error = unavailable(_failure(identity))
    error.message = f"{error.message} {consequence}"
    return error


def _lost(path: Path, hint: str) -> OkmError:
    return OkmError(
        ErrorKind.UNSAFE_FILE_FALLBACK,
        f"KiCad had {path.name} open earlier and no longer shows it, so the file may be older "
        "than the work in KiCad.",
        reason="board_previously_observed_live",
        hint=hint,
        path=str(path),
    )


def _not_live(path: Path, identity: BoardIdentity) -> OkmError:
    """Why a board that must be live is not."""
    if identity.outcome == "ambiguous":
        return _ambiguous(path, identity, ErrorKind.WRONG_DOCUMENT)
    if identity.outcome != "other_or_none":
        return unavailable(_failure(identity))
    if identity.open_documents:
        return OkmError(
            ErrorKind.WRONG_DOCUMENT,
            f"KiCad does not have {path.name} open.",
            hint="Open this board in KiCad's PCB editor.",
            requested=str(path),
            open_documents=[d.path for d in identity.open_documents],
        )
    return OkmError(
        ErrorKind.KICAD_UNAVAILABLE,
        "KiCad is running without a PCB editor.",
        reason="no_pcb_editor",
        hint="Open this board in KiCad's PCB editor.",
        ipc_failure=IpcFailure(IpcFailureKind.REQUEST_FAILED, "no PCB editor").to_dict(),
    )


async def open_live_board(ctx: ToolContext, raw: str) -> LiveBoard:
    """The board in KiCad, or the error for a tool that works only there (``live_only``)."""
    path = board_path(ctx, raw)
    ipc = ctx.kicad.ipc()
    identity = await ipc.identify_board(path)
    if identity.document is None:
        raise _not_live(path, identity)
    return LiveBoard(ipc, identity.document, path)


# Reading ----------------------------------------------------------------------------------------


@dataclass
class BoardRead:
    """The content of a board and where it came from."""

    path: Path
    board: BoardDoc
    source: Literal["live", "saved_file"]
    reason: str
    detail: str
    live: LiveBoard | None = None
    #: Output sections that did not come from ``source``.
    sources: dict[str, str] = field(default_factory=dict[str, str])

    def fields(self) -> dict[str, Any]:
        """The fields every read tool returns (P6)."""
        saved = self.source == "saved_file"
        return {
            "source": self.source,
            "source_evidence": {
                "board_state": self.source,
                "excludes_unsaved_editor_state": saved,
                "reason": self.reason,
                "detail": self.detail,
            },
            "sources": self.sources,
            "revision": self.board.revision,
        }


async def read_board(ctx: ToolContext, raw: str, source: BoardSource = "auto") -> BoardRead:
    """Read a board from KiCad when it is open there, otherwise from its file (A-PCB-03)."""
    path = board_path(ctx, raw)

    def saved(reason: str, detail: str) -> BoardRead:
        return BoardRead(path, _read_file(ctx, path), "saved_file", reason, detail)

    if source == "saved":
        seen = SEEN_LIVE.seen(path)
        return saved(
            "explicitly_requested" + ("_after_live_observation" if seen else ""),
            "KiCad had this board open earlier; unsaved work there is not included."
            if seen
            else "The saved file was requested; KiCad was not asked.",
        )
    ipc = ctx.kicad.ipc()
    identity = await ipc.identify_board(path)
    if identity.document is not None:
        live = LiveBoard(ipc, identity.document, path)
        board = await live.snapshot()
        return BoardRead(path, board, "live", "open_in_kicad", "Read from KiCad.", live)
    if source == "live":
        raise _not_live(path, identity)
    hint = 'Pass board_source: "saved" to read the file anyway.'
    if identity.outcome == "ambiguous":
        error = _ambiguous(path, identity, ErrorKind.UNSAFE_FILE_FALLBACK)
        error.hint = hint
        raise error
    if identity.outcome == "rejected":
        error = _rejected(identity, "The saved file was not used instead.")
        error.hint = hint
        raise error
    if SEEN_LIVE.seen(path):
        raise _lost(path, hint)
    if identity.outcome == "unreachable":
        detail = _failure(identity).message
        if kicad_lock_path(path).exists():
            detail += " A lock file shows that KiCad may have this board open."
        return saved("kicad_unreachable", detail)
    reason = "board_not_open_in_kicad" if identity.open_documents else "no_pcb_editor"
    return saved(reason, _held(identity))


def _read_file(ctx: ToolContext, path: Path) -> BoardDoc:
    board = BoardDoc.parse(read_bytes(path), file_revision, path=str(path))
    for code in board.info.warnings:
        ctx.warn(code, "This board is in a newer format than this server knows.")
    return board


# Editing ----------------------------------------------------------------------------------------


@dataclass
class _Setting:
    send: Callable[[Board], object] | None
    capability: str
    read: Callable[[BoardDoc], Any]


class BoardEdit:
    """Collects the changes of one call. ``board`` is the content the plan is made from.

    The methods change ``board`` in memory and record what KiCad must be told. Locked items are
    refused here, so a plan cannot forget the check. ``version`` is that of the running KiCad.
    """

    def __init__(self, board: BoardDoc, *, live: bool, version: Version = None) -> None:
        self.board = board
        self.live = live
        self.version = version
        self.created: list[Node] = []
        self.updated: list[tuple[Node, Facts]] = []
        self.deleted: list[Node] = []
        self.settings: list[_Setting] = []
        self.rebuilt: list[tuple[Node, Callable[[Node, Node], bool]]] = []
        self.commands: list[tuple[Node, Callable[[Board], object], Facts]] = []
        self._messages: dict[int, Message] = {}

    def create(self, name: str, facts: Facts) -> Node:
        """Add an item of a registered kind, such as ``"line"``."""
        attached = list[Node]()
        try:
            node = build_item(
                name,
                {"locked": False, **facts, "type": name},
                lambda n: attached.append(self.board.add(n)),
            )
        except BaseException:  # leave no half-made item behind
            for node in attached:
                self.board.root.remove(node)
            raise
        return self._record(node, None)

    def add(self, node: Node, message: Message | None = None) -> Node:
        """Add a ready-made item. ``message`` is needed live when its kind cannot build one."""
        return self._record(self.board.add(node), message)

    def _record(self, node: Node, message: Message | None) -> Node:
        self.created.append(node)
        if self.live:
            kind = kind_of(node)
            _check_api_keeps(kind, node, "create", self.version)
            if message is None:
                message = _message_for(kind, kind.read(node), item_id(node) or "")
            self._messages[id(node)] = message
        return node

    def update(self, node: Node, facts: Facts) -> None:
        """Change some facts of a top-level item."""
        kind = kind_of(node)
        if wrong := sorted(facts.keys() - kind.writable):
            raise OkmError(
                ErrorKind.INVALID_ARGUMENT,
                f"A {kind.name} has no {', '.join(wrong)}.",
                reason="property_not_applicable",
                field=wrong[0],
                properties=wrong,
            )
        changed = [n for n in differences(facts, kind.read(node)) if n != "type"]
        if not changed:
            return
        if is_locked(node) and kind.geometry & set(changed):
            refuse_locked([node], "changed")
        if self.live:
            _check_api_keeps(kind, node, "update", self.version)
        kind.write(node, {name: facts[name] for name in changed})
        if self.live:
            _check_api_keeps(kind, node, "update", self.version)
        self.updated.append((node, {name: facts[name] for name in changed}))

    def rebuild(
        self, node: Node, change: Callable[[], object], same: Callable[[Node, Node], bool]
    ) -> None:
        """Change the contents of an item that is more than its facts, such as a footprint's pads.

        ``change`` edits the node. Live, KiCad gets the whole item anew under the same id. ``same``
        compares the edited item with the one on the board afterwards. The caller refuses
        locked items, because only it knows whether the change moves anything.
        """
        kind = kind_of(node)
        if self.live:
            if kind.build is None:
                raise _api_cannot(kind)
            assert all(n is not node for n, *_ in self.commands), "a command cannot follow"
            _check_api_keeps(kind, node, "update", self.version)
        change()
        if self.live:
            _check_api_keeps(kind, node, "update", self.version)
        self.rebuilt.append((node, same))

    def delete(self, nodes: Sequence[Node]) -> None:
        """Remove top-level items. One locked item refuses them all."""
        refuse_locked([n for n in nodes if is_locked(n)], "deleted")
        for node in nodes:
            uuid = item_id(node)
            if self.live and not uuid:
                raise OkmError(
                    ErrorKind.READBACK_MISMATCH,
                    "KiCad listed an item without an id, so it cannot be deleted safely.",
                    operation="delete",
                    details=[node.head],
                )
            self.board.root.remove(node)
            self.deleted.append(node)

    def command(self, node: Node, send: Callable[[Board], object], check: Facts) -> None:
        """Let KiCad itself change an item, before the other changes of the same commit.

        Change ``node`` first as a file edit would, and update it only afterwards: inside a commit
        KiCad's commands do not see its updates and would undo them. Only the ``check`` facts are
        verified, because KiCad decides the rest, so name every fact that the command could
        damage. They are verified before the commit ends: a mismatch drops the whole commit.
        """
        assert all(n is not node for n, _ in self.updated), "update the item after the command"
        self.commands.append((node, send, check))

    def set(
        self,
        change: Callable[[BoardDoc], object],
        *,
        read: Callable[[BoardDoc], Any],
        send: Callable[[Board], object] | None = None,
        capability: str = "",
    ) -> None:
        """Change something that is not an item, such as an origin.

        ``change`` edits the board in memory, ``read`` returns the value for the check afterwards
        and ``send`` tells KiCad. A live edit without ``send`` is refused.
        """
        if self.live and send is None:
            raise OkmError(
                ErrorKind.UNSUPPORTED_CAPABILITY,
                "KiCad's API cannot change this while the board is open.",
                capability=capability,
                hint="Close the board in KiCad and retry.",
            )
        before = read(self.board)
        change(self.board)
        if read(self.board) != before:
            self.settings.append(_Setting(send, capability, read))

    @property
    def changed(self) -> bool:
        return self.board.document.changed

    def check_recorded(self) -> None:
        """Catch a plan that changed an item directly: KiCad would never hear of it."""
        changed = (*self.updated, *self.rebuilt, *self.commands)
        touched = (*self.created, *(n for n, *_ in changed))
        known = {id(n) for n in touched}
        stray = [n for n in self.board.items() if n.changed and id(n) not in known]
        if stray or not (known or self.deleted or self.settings):
            raise AssertionError(f"the plan changed the board without recording it: {stray}")


def refuse_locked(nodes: Sequence[Node], verb: str) -> None:
    """Raise ``plan_blocked`` when ``nodes`` is not empty (P9)."""
    if not nodes:
        return
    raise OkmError(
        ErrorKind.PLAN_BLOCKED,
        f"Locked items cannot be {verb}. Nothing was changed.",
        reason="locked_item",
        hint="Unlock them in KiCad first.",
        operation=verb,
        reasons=[
            {
                "code": "locked_item",
                "message": f"This {n.head} is locked.",
                "uuid": item_id(n),
                "kind": n.head,
            }
            for n in nodes
        ],
    )


def _message_for(kind: ItemKind, facts: Facts, uuid: str) -> Message:
    if kind.message is None or kind.fill is None:
        raise _api_cannot(kind)
    message: Any = kind.message()
    message.id.value = uuid
    kind.fill(message, facts)
    return message


def _api_cannot(kind: ItemKind) -> OkmError:
    return OkmError(
        ErrorKind.UNSUPPORTED_CAPABILITY,
        f"KiCad's API cannot write a {kind.name} while the board is open.",
        capability=f"ipc_{kind.name}_edit",
        hint="Close the board in KiCad and retry.",
    )


def _check_api_keeps(kind: ItemKind, node: Node, operation: str, version: Version) -> None:
    if kind.fill is None:
        raise _api_cannot(kind)
    if lost := kind.lost_by_api(node, version):
        raise OkmError(
            ErrorKind.PLAN_BLOCKED,
            f"Sending this {kind.name} through KiCad's API would lose {lost}.",
            reason="api_unrepresentable_item",
            hint="Change it in KiCad, or close the board and retry.",
            operation=operation,
            reasons=[
                {
                    "code": "api_unrepresentable_item",
                    "message": f"The API does not carry {lost}.",
                    "uuid": item_id(node),
                    "kind": node.head,
                }
            ],
        )


@dataclass
class BoardResult(Generic[T]):
    """What an edit did. ``board`` is read back, so report values from it."""

    board: BoardDoc
    #: What the plan returned.
    value: T
    changed: bool
    source: Literal["live", "file"]
    fallback_reason: dict[str, str] | None = None
    undo_steps: int = 0

    def fields(self) -> dict[str, Any]:
        """The fields every mutation returns (P14)."""
        live = self.source == "live"
        return {
            "source": self.source,
            "fallback_reason": self.fallback_reason,
            "revision": self.board.revision,
            "changed": self.changed,
            "undo": {"steps": self.undo_steps} if live else None,
            "saved": False if live else None,
        }

    def item(self, node: Node) -> Node:
        """The item as it is on the board now."""
        found = self.board.item(item_id(node) or "")
        assert found is not None  # the read-back check has seen it
        return found


_live_edits: dict[str, asyncio.Lock] = {}


async def edit_board(
    ctx: ToolContext,
    raw: str,
    plan: Callable[[BoardEdit], T],
    *,
    operation: str,
    expected_revision: str | None = None,
    file_only: bool = False,
) -> BoardResult[T]:
    """Change a board where it is authoritative, or refuse.

    ``plan`` gets a :class:`BoardEdit` and may raise to refuse; nothing is written then. When
    KiCad holds the board the change is one KiCad commit and the file is never touched. Otherwise
    it is one atomic file write. ``file_only`` is for changes that KiCad's API does not offer.
    """
    path = board_path(ctx, raw)
    ipc = ctx.kicad.ipc()
    route = await route_board(ipc, path)
    if route.refusal is not None:
        raise route.refusal
    if route.write == "file":
        return _edit_file(ctx, path, plan, operation, expected_revision, route.fallback)
    if file_only:
        raise OkmError(
            ErrorKind.NOT_PERMITTED,
            f"KiCad has {path.name} open, and its API cannot make this change.",
            reason="file_open_in_kicad",
            hint=f"Close {path.name} in KiCad and retry, or use File > Board Setup in KiCad.",
            path=str(path),
        )
    assert route.identity.document is not None
    live = LiveBoard(ipc, route.identity.document, path)
    async with _live_edits.setdefault(canonical_path(path), asyncio.Lock()):
        try:
            return await _edit_live(live, plan, operation, expected_revision)
        except OkmError as exc:
            exc.message = f"{exc.message} The board file was not changed."
            raise


def _expect(board: BoardDoc, expected: str | None, path: Path) -> None:
    if expected is not None and expected != board.revision:
        raise OkmError(
            ErrorKind.CONFLICT,
            f"{path.name} changed since it was read.",
            reason="revision_mismatch",
            hint="Read the board again and retry with its current revision.",
            paths=[str(path)],
            expected_revision=expected,
            current_revision=board.revision,
        )


def prepare_board_file(
    ctx: ToolContext,
    path: Path,
    plan: Callable[[BoardEdit], T],
    operation: str,
    expected: str | None = None,
    fallback: dict[str, str] | None = None,
) -> tuple[FileChange | None, BoardResult[T]]:
    """Plan a change of a closed board's file, checked and read back, without writing it.

    The change is None when the plan changes nothing. Its ``before`` is the revision that was
    read, so a writer that compares it refuses a board that changed in between.
    """
    board = _read_file(ctx, path)
    _expect(board, expected, path)
    board.info.require_writable()
    before = board.revision
    edit = BoardEdit(board, live=False)
    value = plan(edit)
    if not edit.changed:
        return None, BoardResult(board, value, False, "file", fallback)
    edit.check_recorded()
    data = board.document.to_bytes()
    # Check what will be written while nothing has been written yet.
    after = _written(edit, data, path)
    if wrong := _mismatches(edit, after):
        raise _readback(operation, wrong, "The board file was not changed.")
    if not edit.settings:  # the edited board is what the file now holds
        board.revision = after.revision
        after = board
    return FileChange(path, before, data), BoardResult(after, value, True, "file", fallback)


#: Top-level lists of which a board may have thousands.
_MANY = ITEM_HEADS | {"group", "generated"}


def _written(edit: BoardEdit, data: bytes, path: Path) -> BoardDoc:
    """What a reader of ``data`` finds, as far as the read-back check needs it.

    Lists that the edit left alone are written byte for byte as they were read, so only the
    changed top-level lists and the board's header are parsed again: a large board is not parsed
    twice per edit. A setting may depend on anything, so then the whole file is parsed.
    """
    if edit.settings:
        return BoardDoc.parse(data, file_revision, path=str(path))
    root = edit.board.root
    lists = [
        Document(node, prefix="", suffix="").to_bytes()
        for node in root.nodes()
        if node.changed or node.head not in _MANY
    ]
    text = b"(" + root.head.encode() + b"\n" + b"\n".join(lists) + b"\n)\n"
    return BoardDoc.parse(text, lambda _: file_revision(data), path=str(path))


def _edit_file(
    ctx: ToolContext,
    path: Path,
    plan: Callable[[BoardEdit], T],
    operation: str,
    expected: str | None,
    fallback: dict[str, str] | None,
) -> BoardResult[T]:
    change, result = prepare_board_file(ctx, path, plan, operation, expected, fallback)
    if change is not None:
        assert change.data is not None
        write_document(
            path,
            change.data,
            lock_dir=ctx.settings.lock_dir,
            expected_revision=change.before,
            backup=ctx.settings.backup_policy,
        )
        ctx.warn(
            "file_edit_not_in_editor",
            "The board file was changed. A KiCad that opens it later shows the change; one that "
            "already has it open without its API enabled does not.",
        )
    return result


async def _edit_live(
    live: LiveBoard, plan: Callable[[BoardEdit], T], operation: str, expected: str | None
) -> BoardResult[T]:
    before = await live.snapshot()
    _expect(before, expected, live.path)
    edit = BoardEdit(before, live=True, version=await live.version())
    value = plan(edit)
    if not edit.changed:
        return BoardResult(before, value, False, "live")
    edit.check_recorded()
    commanded = {id(node) for node, *_ in edit.commands}
    later = [u for u in edit.updated if id(u[0]) in commanded]
    whole = {id(node): node for node, _ in edit.rebuilt}
    now = [u for u in edit.updated if u not in later and id(u[0]) not in whole]
    updates = await _updated_messages(live, now, live.query)
    for node in whole.values():
        build = kind_of(node).build
        assert build is not None
        updates.append(build(node, before))
    committed = bool(edit.created or updates or edit.deleted or edit.commands)
    if committed:
        async with live.ipc.commit(live.document, operation.replace("_", " "), operation) as commit:
            if edit.commands:
                await _run_commands(live, commit, edit, operation)
                updates += await _updated_messages(live, later, commit.run)
            if edit.deleted:
                await commit.run(lambda b: _delete(b, edit.deleted))
            if updates:
                await commit.run(lambda b: _send(b, updates, create=False))
            created = [edit._messages[id(n)] for n in edit.created]  # pyright: ignore[reportPrivateUsage]
            for i in range(0, len(created), CREATE_CHUNK):
                part = created[i : i + CREATE_CHUNK]
                await commit.run(lambda b, part=part: _send(b, part, create=True))
    for setting in edit.settings:
        assert setting.send is not None
        await live.command(setting.send, operation=operation, capability=setting.capability)
    try:
        after = await live.snapshot()
        wrong = _mismatches(edit, after)
        waited = 0.0
        while wrong and waited < SETTLE_S:
            await asyncio.sleep(0.1)
            waited += 0.1
            after = await live.snapshot()
            wrong = _mismatches(edit, after)
    except OkmError as exc:
        failure = exc.fields.get("ipc_failure")
        raise outcome_uncertain(operation, "readback_failed", ipc_failure=failure) from exc
    if wrong:
        raise _readback(
            operation,
            wrong,
            "KiCad did not make the change as asked. Check the board there and use Undo if needed.",
        )
    return BoardResult(after, value, True, "live", undo_steps=int(committed))


async def _run_commands(
    live: LiveBoard, commit: LiveCommit, edit: BoardEdit, operation: str
) -> None:
    """Send the commands of an open commit and check them. Any failure drops the commit."""
    dropped = "The change was dropped; nothing was changed."
    try:
        for _, send, _ in edit.commands:
            await commit.run(send)
        after = await commit.run(lambda b: b.get_as_string())
    except (ApiError, IpcTransportError) as exc:
        # The commit replaces this error when it cannot be sure of the drop.
        error = live.failure(exc, f"ipc_{operation}")
        error.message = f"{error.message.rstrip('.')}. {dropped}"
        raise error from exc
    board = live.parse(after)
    if wrong := [
        m for node, _, check in edit.commands for m in _item_mismatch(node, check, board, live=True)
    ]:
        raise _readback(operation, wrong, dropped)


#: KiCad 9.0.6 and 10.0.6 store a shape's "default" stroke as "solid" after any API update.
_SAME_LIVE = {"stroke_style": {"default", "solid"}}


def _item_mismatch(node: Node, wanted: Facts, after: BoardDoc, *, live: bool) -> list[str]:
    found = after.item(item_id(node) or "")
    if found is None or found.head != node.head:
        return [f"{node.head} {item_id(node)} is missing"]
    got = facts_of(found)
    names = [
        name
        for name in differences(wanted, got)
        if not (live and name in _SAME_LIVE and {wanted[name], got.get(name)} <= _SAME_LIVE[name])
    ]
    return [f"{node.head} {item_id(node)} differs in {', '.join(names)}"] if names else []


def _mismatches(edit: BoardEdit, after: BoardDoc) -> list[str]:
    """What the board does not show although the edit asked for it."""
    ids = {item_id(n): n for n in after.root.nodes()}
    wrong = [f"{n.head} {item_id(n)} is still there" for n in edit.deleted if item_id(n) in ids]
    # Checked against the edited tree, so the facts that were not named must also have survived.
    commanded = {id(node) for node, *_ in edit.commands} if edit.live else set[int]()
    changed = (*edit.updated, *edit.rebuilt)
    created = {id(node) for node in edit.created}
    for node in dict.fromkeys([*edit.created, *(n for n, _ in changed)]):
        if node not in edit.deleted and id(node) not in commanded:
            facts = facts_of(node)
            if id(node) in created and edit.live:
                # KiCad gives the texts inside a new footprint new UUIDs, which are their keys.
                facts.pop("texts", None)
            wrong += _item_mismatch(node, facts, after, live=edit.live is not None)
    for node, same in edit.rebuilt:
        found = after.item(item_id(node) or "")
        if found is not None and not same(node, found):
            wrong.append(f"{node.head} {item_id(node)} differs in its contents")
    for node, _, check in edit.commands:  # updates may have followed, so compare with the tree
        names = set(check).union(*(facts for n, facts in edit.updated if n is node))
        facts = {name: value for name, value in facts_of(node).items() if name in names}
        wrong += _item_mismatch(node, facts, after, live=edit.live is not None)
    wrong += [
        f"a setting is {s.read(after)}, not {s.read(edit.board)}"
        for s in edit.settings
        if s.read(after) != s.read(edit.board)
    ]
    return wrong


def _readback(operation: str, details: list[str], consequence: str) -> OkmError:
    return OkmError(
        ErrorKind.READBACK_MISMATCH,
        f"The result does not match the request: {details[0]}. {consequence}",
        operation=operation,
        details=details,
    )


# Requests whose item statuses kicad-python does not look at.


def _header(message: Any, document: DocumentSpecifier) -> None:
    message.header.document.CopyFrom(document)


async def _updated_messages(
    live: LiveBoard, updated: Sequence[tuple[Node, Facts]], ask: Callable[..., Awaitable[Any]]
) -> list[Message]:
    """KiCad's own message for each updated item, with only the changed facts replaced."""
    wanted: dict[str, tuple[ItemKind, Node]] = {
        item_id(node) or "": (kind_of(node), node) for node, _ in updated
    }
    if not wanted:
        return []
    types = {kind.object_type for kind, _ in wanted.values()}
    request = editor_commands_pb2.GetItems()
    _header(request, live.document.specifier)
    request.types.extend(types)  # pyright: ignore[reportArgumentType]
    reply = await ask(lambda b: b.client.send(request, editor_commands_pb2.GetItemsResponse))
    changed: dict[str, set[str]] = {}
    for node, facts in updated:
        changed.setdefault(item_id(node) or "", {"type"}).update(facts)
    message_types = {kind.message for kind, _ in wanted.values() if kind.message}
    found: dict[str, Message] = {}
    for packed in reply.items:
        for make in message_types:
            message: Any = make()
            uuid: str = message.id.value if packed.Unpack(message) else ""
            if uuid in wanted:
                kind, node = wanted[uuid]
                names = changed[uuid]
                if names & kind.geometry:  # a shape is only complete with all of its points
                    names |= kind.geometry
                facts = {name: v for name, v in kind.read(node).items() if name in names}
                assert kind.fill is not None
                kind.fill(message, facts)
                found[uuid] = message
    if missing := sorted(wanted.keys() - found.keys()):
        raise OkmError(
            ErrorKind.NOT_FOUND,
            "KiCad no longer has the item to change. Nothing was changed.",
            what="item",
            name=missing[0],
        )
    return list(found.values())


def _send(board: Board, messages: Sequence[Any], *, create: bool) -> None:
    """Create or update items. Raises when KiCad refuses any of them, which drops the commit."""
    request = editor_commands_pb2.CreateItems() if create else editor_commands_pb2.UpdateItems()
    _header(request, board.document)
    for message in messages:
        packed = AnyMessage()
        packed.Pack(message)
        request.items.append(packed)
    if create:
        reply = board.client.send(request, editor_commands_pb2.CreateItemsResponse)
        results = reply.created_items
    else:
        reply = board.client.send(request, editor_commands_pb2.UpdateItemsResponse)
        results = reply.updated_items
    _check_request(reply.status)
    codes = editor_commands_pb2.ItemStatusCode
    refused = [
        (message, result.status)
        for message, result in zip(messages, results, strict=False)
        if result.status.code != codes.ISC_OK
    ]
    if refused or len(results) != len(messages):
        raise _refused(
            [
                (message.id.value, codes.Name(status.code), status.error_message)
                for message, status in refused
            ]
            or [("", "ISC_UNKNOWN", "KiCad did not report on every item")]
        )


def _delete(board: Board, nodes: Sequence[Node]) -> None:
    """Delete items. KiCad 9 and 10 send no status per item, so the read-back is the proof."""
    request = editor_commands_pb2.DeleteItems()
    _header(request, board.document)
    for node in nodes:
        request.item_ids.add().value = item_id(node) or ""
    reply = board.client.send(request, editor_commands_pb2.DeleteItemsResponse)
    _check_request(reply.status)
    codes = editor_commands_pb2.ItemDeletionStatus
    refused = [r for r in reply.deleted_items if r.status != codes.IDS_OK]
    if refused:
        raise _refused([(r.id.value, codes.Name(r.status), "") for r in refused])


def _check_request(status: ItemRequestStatus.ValueType) -> None:
    if status != ItemRequestStatus.IRS_OK:
        raise _refused([("", ItemRequestStatus.Name(status), "KiCad refused the whole request")])


def _refused(items: list[tuple[str, str, str]]) -> OkmError:
    _uuid, code, text = items[0]
    return OkmError(
        ErrorKind.PLAN_BLOCKED,
        f"KiCad refused {len(items)} item(s): {text or code}. The whole change was dropped.",
        reason="kicad_refused_item",
        operation="commit",
        reasons=[
            {"code": "kicad_refused_item", "message": text or code, "status": code, "uuid": uuid}
            for uuid, code, text in items
        ],
    )
