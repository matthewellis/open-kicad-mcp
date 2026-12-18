# SPDX-License-Identifier: Apache-2.0
"""Safe file writes: atomic replacement, KiCad lock files, backups and multi-file transactions.

See docs/spec/00-architecture.md section 11. Directories for locks and backups are parameters;
this module reads no settings. The one exception is the test hook ``OKM_TEST_FAULT``.
"""

from __future__ import annotations

import base64
import binascii
import contextlib
import errno
import hashlib
import json
import logging
import os
import re
import secrets
import stat
import sys
import time
from collections.abc import Callable, Collection, Iterable, Iterator, Sequence
from contextvars import ContextVar
from dataclasses import asdict, dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Literal

from ..errors import ErrorKind, OkmError
from ..handles import file_revision
from .spelling import on_disk

FAULT_ENV = "OKM_TEST_FAULT"
FAULT_JOURNAL_AFTER_FIRST = "journal_after_first"
FAULT_BEFORE_EDIT_RECORD = "before_edit_record"
STATE_DIR = Path(".okm")
JOURNAL_DIR = STATE_DIR / "journal"
EDITS_DIR = JOURNAL_DIR / "edits"
MAX_EDITS = 200

#: The tool that is running. The server sets it, so that recorded edits name their tool.
current_tool: ContextVar[str] = ContextVar("current_tool", default="")

logger = logging.getLogger(__name__)

_JOURNAL_SCHEMA = 1
_JOURNAL_ID = re.compile(r"[0-9]{8}T[0-9]{12}-[0-9a-f]{8}\Z")
_STAMP_FORMAT = "%Y%m%dT%H%M%S%f"
_BACKUP_NAME = re.compile(r"([0-9]{8}T[0-9]{12})-[0-9a-f]{4}-")


# KiCad lock files -------------------------------------------------------------------------------


def kicad_lock_path(path: Path) -> Path:
    """The lock file KiCad keeps beside a document it has open."""
    return path.with_name(f"~{path.name}.lck")


def check_not_open_in_kicad(path: Path) -> None:
    """Fail when KiCad holds ``path``. Lock files are only read, never removed or judged stale."""
    for candidate in dict.fromkeys((path, _real(path))):
        lock = kicad_lock_path(candidate)
        try:
            lock.lstat()
            lock.read_bytes()
        except (FileNotFoundError, NotADirectoryError):
            if not lock.is_symlink():
                continue
        except OSError as exc:
            raise OkmError(
                ErrorKind.NOT_PERMITTED,
                f"Cannot tell whether KiCad has {path.name} open: its lock file is unreadable.",
                reason="file_lock_unreadable",
                hint=f"Check the permissions of {lock}.",
                path=str(path),
                lock_file=str(lock),
            ) from exc
        raise OkmError(
            ErrorKind.NOT_PERMITTED,
            f"KiCad has {path.name} open, so it cannot be changed on disk.",
            reason="file_open_in_kicad",
            hint=f"Close {path.name} in KiCad and retry.",
            path=str(path),
            lock_file=str(lock),
        )


# Single files -----------------------------------------------------------------------------------


def current_revision(path: Path) -> str | None:
    """The revision of the file on disk, or None when there is no file."""
    data = _read(path)
    return None if data is None else file_revision(data)


def atomic_write(
    path: Path,
    data: bytes,
    *,
    expected_revision: str | None = None,
    must_not_exist: bool = False,
) -> str:
    """Replace or create ``path`` in one step and return its new revision, read back from disk.

    ``expected_revision`` is compared just before the replacement. Symbolic links are followed.
    """
    return _atomic_write(
        path, data, expected_revision=expected_revision, must_not_exist=must_not_exist
    )


def _atomic_write(
    path: Path,
    data: bytes,
    *,
    expected_revision: str | None = None,
    must_not_exist: bool = False,
    new_mode: int = 0o666,
) -> str:
    check_not_open_in_kicad(path)
    target = _real(path)
    temp = target.with_name(f".{target.name}.okm-{secrets.token_hex(6)}.tmp")
    revision = file_revision(data)
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        # The kernel applies the umask to new files; existing files keep their permissions.
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0)
        with os.fdopen(os.open(temp, flags, new_mode), "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        with contextlib.suppress(FileNotFoundError):
            temp.chmod(stat.S_IMODE(target.stat().st_mode))
        if expected_revision is not None:
            _expect_revision(path, expected_revision)
        check_not_open_in_kicad(path)
        if must_not_exist:
            _publish_new(temp, target)
        else:
            temp.replace(target)
        _fsync_dir(target.parent)
    except FileExistsError as exc:
        raise OkmError(
            ErrorKind.CONFLICT,
            f"{path} already exists.",
            reason="exists",
            paths=[str(path)],
        ) from exc
    except OSError as exc:
        _raise_write_failure(path, exc, published=not temp.exists() and _matches(target, revision))
    finally:
        with contextlib.suppress(OSError):
            temp.unlink()
    written = current_revision(target)
    if written != revision:
        raise OkmError(
            ErrorKind.READBACK_MISMATCH,
            f"{path} does not hold the data that was just written.",
            reason="content_differs",
            path=str(path),
        )
    return revision


def _publish_new(temp: Path, target: Path) -> None:
    """Move ``temp`` to ``target`` without ever replacing a file."""
    if sys.platform == "win32":
        temp.rename(target)  # fails on Windows when the target exists
        return
    try:
        os.link(temp, target)
    except OSError as exc:
        if exc.errno not in (errno.EPERM, errno.ENOTSUP, errno.EOPNOTSUPP, errno.ENOSYS):
            raise
        # No hard links on this file system: claim the name, then fill it.
        os.close(os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL))
        temp.replace(target)


def _delete(path: Path, expected_revision: str) -> None:
    check_not_open_in_kicad(path)
    _expect_revision(path, expected_revision)
    try:
        path.unlink()
        _fsync_dir(path.parent)
    except OSError as exc:
        _raise_write_failure(path, exc, published=not path.exists())


def _expect_revision(path: Path, expected: str) -> None:
    actual = current_revision(path)
    if actual != expected:
        raise OkmError(
            ErrorKind.CONFLICT,
            f"{path} changed since it was read."
            if actual is not None
            else f"{path} no longer exists.",
            reason="revision_mismatch",
            hint="Read the file again and retry with its current revision.",
            paths=[str(path)],
            expected_revision=expected,
            current_revision=actual,
        )


def _raise_write_failure(path: Path, exc: OSError, *, published: bool) -> None:
    if published:
        raise OkmError(
            ErrorKind.OUTCOME_UNCERTAIN,
            f"{path} was changed, but the change may not be safely on disk: {exc.strerror}.",
            reason="sync_failed",
            path=str(path),
        ) from exc
    denied = exc.errno in (errno.EACCES, errno.EPERM, errno.EROFS)
    raise OkmError(
        ErrorKind.NOT_PERMITTED if denied else ErrorKind.INTERNAL_ERROR,
        f"Cannot write {path}: {exc.strerror}. The file was not changed.",
        reason="write_denied" if denied else "write_failed",
        path=str(path),
    ) from exc


def _read(path: Path) -> bytes | None:
    try:
        return path.read_bytes()
    except (FileNotFoundError, NotADirectoryError):
        return None
    except OSError as exc:
        raise OkmError(
            ErrorKind.NOT_PERMITTED,
            f"Cannot read {path}: {exc.strerror}.",
            reason="read_failed",
            path=str(path),
        ) from exc


def _matches(path: Path, revision: str) -> bool:
    try:
        return current_revision(path) == revision
    except OkmError:
        return False


def _real(path: Path) -> Path:
    return on_disk(Path(os.path.realpath(path)))


def _fsync_dir(directory: Path) -> None:
    if sys.platform == "win32":
        return
    fd = os.open(directory, os.O_RDONLY)
    try:
        os.fsync(fd)
    except OSError as exc:
        if exc.errno not in (errno.EINVAL, errno.ENOTSUP):  # not offered by some file systems
            raise
    finally:
        os.close(fd)


# Cooperative locks ------------------------------------------------------------------------------


@contextlib.contextmanager
def document_lock(path: Path, lock_dir: Path, *, timeout: float = 10.0) -> Iterator[None]:
    """Hold the open-kicad-mcp lock for one document, across threads and processes.

    The operating system releases the lock when a process dies. The lock is not re-entrant.
    """
    lock_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    key = hashlib.sha256(os.fsencode(os.path.normcase(_real(path)))).hexdigest()[:32]
    fd = os.open(lock_dir / f"{key}.lock", os.O_RDWR | os.O_CREAT, 0o600)
    try:
        deadline = time.monotonic() + timeout
        while not _try_lock(fd):
            if time.monotonic() >= deadline:
                raise OkmError(
                    ErrorKind.CONFLICT,
                    f"Another open-kicad-mcp operation is still changing {path}.",
                    reason="document_busy",
                    hint="Retry when it has finished.",
                    paths=[str(path)],
                )
            time.sleep(0.02)
        yield
    finally:
        os.close(fd)


@contextlib.contextmanager
def document_locks(
    paths: Iterable[Path], lock_dir: Path, *, timeout: float = 10.0
) -> Iterator[None]:
    """Hold the locks of several documents, taken in a fixed order so callers cannot deadlock."""
    with contextlib.ExitStack() as stack:
        for real in sorted({_real(p) for p in paths}):
            stack.enter_context(document_lock(real, lock_dir, timeout=timeout))
        yield


if sys.platform == "win32":
    import msvcrt

    def _try_lock(fd: int) -> bool:
        try:
            os.lseek(fd, 0, os.SEEK_SET)
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
        except OSError:
            return False
        return True
else:
    import fcntl

    def _try_lock(fd: int) -> bool:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return False
        return True


# Backups ----------------------------------------------------------------------------------------


@dataclass(frozen=True)
class BackupPolicy:
    """Where backups go and how long they stay. ``directory`` must be outside any project."""

    directory: Path
    enabled: bool = True
    max_age_days: float = 30
    max_count: int = 20  # per document


def _backup_folder(path: Path, policy: BackupPolicy) -> Path:
    real = _real(path)
    key = hashlib.sha256(os.fsencode(os.path.normcase(real))).hexdigest()[:16]
    return policy.directory / f"{key}-{real.stem[:40]}"


def backup_file(path: Path, policy: BackupPolicy, *, now: datetime | None = None) -> Path | None:
    """Copy ``path`` to the backup folder, prune old copies, and return the copy.

    Returns None when backups are off or there is no file yet.
    """
    return _back_up([(path, _read(path))], policy, now=now)[0]


def _back_up(
    files: Sequence[tuple[Path, bytes | None]],
    policy: BackupPolicy | None,
    *,
    now: datetime | None = None,
) -> list[Path | None]:
    """Store the given contents, then prune without touching any copy made here."""
    if policy is None or not policy.enabled:
        return [None] * len(files)
    moment = now or datetime.now(UTC)
    copies: list[Path | None] = []
    for path, data in files:
        if data is None:
            copies.append(None)
            continue
        folder = _backup_folder(path, policy)
        policy.directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        folder.mkdir(exist_ok=True, mode=0o700)
        name = f"{moment.strftime(_STAMP_FORMAT)}-{secrets.token_hex(2)}-{_real(path).name}"
        _atomic_write(folder / name, data, must_not_exist=True, new_mode=0o600)
        copies.append(folder / name)
    prune_backups(policy, now=moment, keep=[c for c in copies if c is not None])
    return copies


def list_backups(path: Path, policy: BackupPolicy) -> list[Path]:
    """The backups of one document, newest first."""
    return _backups_in(_backup_folder(path, policy))


def prune_backups(
    policy: BackupPolicy, *, now: datetime | None = None, keep: Collection[Path] = ()
) -> list[Path]:
    """Delete backups over the age or count limit for every document; return what was deleted."""
    oldest = ((now or datetime.now(UTC)) - timedelta(days=policy.max_age_days)).strftime(
        _STAMP_FORMAT
    )
    removed: list[Path] = []
    if not policy.directory.is_dir():
        return removed
    for folder in policy.directory.iterdir():
        for position, copy in enumerate(_backups_in(folder)):
            if copy not in keep and (position >= policy.max_count or copy.name[:21] < oldest):
                with contextlib.suppress(OSError):
                    copy.unlink()
                    removed.append(copy)
        with contextlib.suppress(OSError):
            folder.rmdir()  # only succeeds when empty
    return removed


def _backups_in(folder: Path) -> list[Path]:
    if not folder.is_dir():
        return []
    return sorted((p for p in folder.iterdir() if _BACKUP_NAME.match(p.name)), reverse=True)


def write_document(
    path: Path,
    data: bytes,
    *,
    lock_dir: Path,
    expected_revision: str | None = None,
    must_not_exist: bool = False,
    backup: BackupPolicy | None = None,
) -> str:
    """The normal way to save one document: lock it, back it up, replace it, record the edit."""
    with document_lock(path, lock_dir):
        check_not_open_in_kicad(path)
        if expected_revision is not None:
            _expect_revision(path, expected_revision)
        original = _read(path)
        if original is not None and must_not_exist:
            _expect_before(FileChange(path, None, data), original)
        copies = _back_up([(path, original)], backup)
        project = _project_of(_real(path).parent)
        # The file must still hold what was backed up, or undo would restore the wrong content.
        revision = _atomic_write(
            path,
            data,
            expected_revision=None if original is None else file_revision(original),
            must_not_exist=original is None,
        )
        _record_edit(project, [(_real(path), original, data)], copies, backup)
        return revision


# Edit journal -----------------------------------------------------------------------------------


@dataclass(frozen=True)
class EditedFile:
    """One file of an edit. A hash is None when the file did not exist."""

    path: str  # relative to the project when inside it
    before: str | None
    after: str | None
    backup: str | None  # relative to the backup folder


@dataclass(frozen=True)
class Edit:
    """A finished change to the files of a project. ``undo_last_edit`` works from these."""

    id: str
    tool: str
    timestamp: str
    files: tuple[EditedFile, ...]
    reverts: tuple[str, ...] = ()


def content_hash(data: bytes | None) -> str | None:
    return None if data is None else hashlib.sha256(data).hexdigest()


def _project_of(folder: Path) -> Path | None:
    """The nearest folder, from ``folder`` upwards, that holds a KiCad project."""
    return next(
        (f for f in (folder, *folder.parents) if any(f.glob("*.kicad_pro"))),
        None,
    )


def ensure_state_dir(project: Path) -> Path:
    """Create ``.okm/`` with a .gitignore that keeps journals and snapshots out of git."""
    state = project / STATE_DIR
    state.mkdir(parents=True, exist_ok=True)
    with contextlib.suppress(FileExistsError), (state / ".gitignore").open("xb") as stream:
        stream.write(b"journal/\nsnapshots/\n")
    return state


def _record_edit(
    project: Path | None,
    files: Sequence[tuple[Path, bytes | None, bytes | None]],
    copies: Sequence[Path | None],
    policy: BackupPolicy | None,
    *,
    label: str = "",
    reverts: Sequence[str] = (),
) -> None:
    """Journal a finished edit while its locks are held. ``files`` is (path, before, after).

    The edit has happened, so a failure here is only logged. Undo then finds a content it does
    not know and refuses; the same holds when the process dies before this point.
    """
    if os.environ.get(FAULT_ENV) == FAULT_BEFORE_EDIT_RECORD:
        raise OkmError(
            ErrorKind.OUTCOME_UNCERTAIN,
            "Injected fault: stopped before the edit was recorded.",
            reason="edit_not_recorded",
        )
    changed = tuple(
        EditedFile(
            _portable(path, project),
            content_hash(before),
            content_hash(after),
            copy.relative_to(policy.directory).as_posix() if copy and policy else None,
        )
        for (path, before, after), copy in zip(files, copies, strict=True)
        if project is not None and before != after
    )
    if project is None or not changed:
        return
    now = datetime.now(UTC)
    tool = current_tool.get() or label
    edit = Edit(_new_id(now), tool, now.isoformat(), changed, tuple(reverts))
    try:
        ensure_state_dir(project)
        folder = project / EDITS_DIR
        folder.parent.mkdir(exist_ok=True, mode=0o700)
        folder.mkdir(exist_ok=True, mode=0o700)
        body = json.dumps({"schema": _JOURNAL_SCHEMA, **asdict(edit)}, indent=1).encode()
        _atomic_write(folder / f"{edit.id}.json", body, must_not_exist=True, new_mode=0o600)
        for old in edit_ids(project)[MAX_EDITS:]:
            (folder / f"{old}.json").unlink(missing_ok=True)
    except (OSError, OkmError) as exc:
        logger.warning("the edit of %s cannot be undone later: %s", project, exc)


def edit_ids(project_dir: Path) -> list[str]:
    """The recorded edits of a project, newest first."""
    folder = _real(project_dir) / EDITS_DIR
    return sorted(
        (p.stem for p in folder.glob("*.json") if _JOURNAL_ID.match(p.stem)), reverse=True
    )


def load_edit(project_dir: Path, edit_id: str) -> Edit:
    """Read one edit. Anyone can change the file, so its paths still need checking."""
    path = _real(project_dir) / EDITS_DIR / f"{edit_id}.json"

    def text(value: Any) -> str | None:
        if value is not None and not isinstance(value, str):
            raise TypeError("expected text")
        return value

    try:
        body: dict[str, Any] = json.loads(_read(path) or b"")
        if body["schema"] != _JOURNAL_SCHEMA:
            raise ValueError("unknown schema")
        files = tuple(
            EditedFile(str(f["path"]), text(f["before"]), text(f["after"]), text(f["backup"]))
            for f in body["files"]
        )
        reverts = tuple(str(r) for r in body["reverts"])
        return Edit(edit_id, str(body["tool"]), str(body["timestamp"]), files, reverts)
    except (ValueError, KeyError, TypeError) as exc:
        raise OkmError(
            ErrorKind.INVALID_ARGUMENT,
            f"The edit journal entry {path} is damaged.",
            reason="journal_unreadable",
            path=str(path),
        ) from exc


def _portable(path: Path, project: Path | None) -> str:
    """Relative to the project when inside it, so that the project folder can move."""
    if project is not None and path.is_relative_to(project):
        return path.relative_to(project).as_posix()
    return str(path)


def _new_id(now: datetime) -> str:
    return f"{now.strftime(_STAMP_FORMAT)}-{secrets.token_hex(4)}"


# Multi-file transactions ------------------------------------------------------------------------


@dataclass(frozen=True)
class FileChange:
    """One target of a transaction.

    ``before`` is the revision the file must have now, or None when it must not exist.
    ``data`` is the full new content, or None to delete the file.
    """

    path: Path
    before: str | None
    data: bytes | None

    @property
    def after(self) -> str | None:
        return None if self.data is None else file_revision(self.data)


TargetState = Literal["pending", "applied", "divergent"]


@dataclass(frozen=True)
class TargetStatus:
    path: Path
    state: TargetState


@dataclass(frozen=True)
class JournalStatus:
    id: str
    created: str
    label: str
    targets: tuple[TargetStatus, ...]

    def paths(self, state: TargetState) -> list[str]:
        return [str(t.path) for t in self.targets if t.state == state]


class Transaction:
    """A group of file changes that is applied completely or not at all.

    Made by :func:`begin_transaction`, which writes the journal. Use it as a context manager:
    leaving the block without :meth:`commit` rolls back and releases the document locks.
    """

    def __init__(
        self,
        journal: Path,
        changes: Sequence[FileChange],
        originals: Sequence[bytes | None],
        locks: contextlib.ExitStack,
        record: Callable[[], None],
    ) -> None:
        self.id = journal.stem
        self.journal = journal
        self._changes = changes
        self._originals = originals
        self._locks = locks
        self._record = record
        self._replaced = 0
        self._open = True

    def __enter__(self) -> Transaction:
        return self

    def __exit__(self, *exc_info: object) -> None:
        if self._open:
            self.rollback()

    def commit(self) -> dict[Path, str | None]:
        """Apply every change; return the new revision of each path (None when deleted)."""
        if not self._open:
            raise RuntimeError("transaction is already finished")
        try:
            for change in self._changes:
                try:
                    _apply(change)
                except BaseException as exc:
                    # An expected failure means "not replaced", except for these two kinds.
                    # An interruption can come at any point, so let the rollback look.
                    if not isinstance(exc, OkmError) or exc.kind in (
                        ErrorKind.OUTCOME_UNCERTAIN,
                        ErrorKind.READBACK_MISMATCH,
                    ):
                        self._replaced += 1
                    raise
                self._replaced += 1
                if self._replaced == 1 and os.environ.get(FAULT_ENV) == FAULT_JOURNAL_AFTER_FIRST:
                    self._finish()
                    raise OkmError(
                        ErrorKind.OUTCOME_UNCERTAIN,
                        "Injected fault: stopped after the first file.",
                        reason="transaction_interrupted",
                        transaction=self.id,
                    )
            for change in self._changes:
                if current_revision(change.path) != change.after:
                    raise OkmError(
                        ErrorKind.READBACK_MISMATCH,
                        f"{change.path} changed while several files were being saved.",
                        reason="content_differs",
                        path=str(change.path),
                    )
            _remove_journal(self.journal)
        except BaseException:
            if self._open:
                self.rollback()
            raise
        try:
            self._record()
        finally:
            self._finish()
        return {change.path: change.after for change in self._changes}

    def rollback(self) -> None:
        """Restore every file that still holds its replacement, then drop the journal.

        When a file cannot be restored the journal stays and ``outcome_uncertain`` is raised.
        """
        if not self._open:
            return
        stuck: list[str] = []
        try:
            for change, original in reversed(
                list(zip(self._changes, self._originals, strict=True))[: self._replaced]
            ):
                try:
                    _restore(change, original)
                except (OkmError, OSError):
                    stuck.append(str(change.path))
            if not stuck:
                _remove_journal(self.journal)
        finally:
            self._finish()
        if stuck:
            raise OkmError(
                ErrorKind.OUTCOME_UNCERTAIN,
                "A change to several files failed, and some files could not be restored.",
                reason="rollback_incomplete",
                hint="Inspect the files, then recover or abandon the transaction.",
                transaction=self.id,
                paths=stuck,
            )

    def _finish(self) -> None:
        self._open = False
        self._locks.close()


def begin_transaction(
    project_dir: Path,
    changes: Sequence[FileChange],
    *,
    lock_dir: Path,
    backup: BackupPolicy | None = None,
    label: str = "",
    allowed_roots: Sequence[Path] = (),
    reverts: Sequence[str] = (),
) -> Transaction:
    """Lock the targets, write the journal and check every before-image.

    Targets must be inside ``project_dir`` or one of ``allowed_roots``. Committing records one
    edit; ``reverts`` names the edits that it undoes.
    """
    if not changes:
        raise ValueError("a transaction needs at least one change")
    project = _real(project_dir)
    resolved = [
        FileChange(checked_target(project, c.path, allowed_roots), c.before, c.data)
        for c in changes
    ]
    if len({c.path for c in resolved}) != len(resolved):
        raise ValueError("a transaction cannot change the same file twice")
    with contextlib.ExitStack() as stack:
        stack.enter_context(document_locks([c.path for c in resolved], lock_dir))
        for change in resolved:
            check_not_open_in_kicad(change.path)
        owner = _project_of(project)
        journal = _write_journal(project, resolved, label)
        try:
            originals = [_read(c.path) for c in resolved]
            for change, original in zip(resolved, originals, strict=True):
                _expect_before(change, original)
            paths = [c.path for c in resolved]
            copies = _back_up(list(zip(paths, originals, strict=True)), backup)
        except BaseException:
            _remove_journal(journal)
            raise
        files = [(c.path, o, c.data) for c, o in zip(resolved, originals, strict=True)]

        def record() -> None:
            _record_edit(owner, files, copies, backup, label=label, reverts=reverts)

        return Transaction(journal, resolved, originals, stack.pop_all(), record)
    raise AssertionError("unreachable")


def run_transaction(
    project_dir: Path,
    changes: Sequence[FileChange],
    *,
    lock_dir: Path,
    backup: BackupPolicy | None = None,
    label: str = "",
    allowed_roots: Sequence[Path] = (),
    reverts: Sequence[str] = (),
) -> dict[Path, str | None]:
    """Begin and commit in one call."""
    with begin_transaction(
        project_dir,
        changes,
        lock_dir=lock_dir,
        backup=backup,
        label=label,
        allowed_roots=allowed_roots,
        reverts=reverts,
    ) as transaction:
        return transaction.commit()


def transaction_status(
    project_dir: Path, *, allowed_roots: Sequence[Path] = ()
) -> list[JournalStatus]:
    """Unfinished transactions of a project, oldest first."""
    folder = _real(project_dir) / JOURNAL_DIR
    if not folder.is_dir():
        return []
    ids = sorted(p.stem for p in folder.glob("*.json") if _JOURNAL_ID.match(p.stem))
    return [_load_journal(project_dir, i, allowed_roots)[0] for i in ids]


def recover_transactions(
    project_dir: Path,
    *,
    lock_dir: Path,
    transaction_id: str | None = None,
    backup: BackupPolicy | None = None,
    allowed_roots: Sequence[Path] = (),
) -> list[JournalStatus]:
    """Finish unfinished transactions by applying their pending targets.

    A transaction with a divergent target is refused before any of its files is touched, and its
    journal stays. Returns the final status of each recovered transaction.
    """
    if transaction_id is None:
        ids = [s.id for s in transaction_status(project_dir, allowed_roots=allowed_roots)]
    else:
        ids = [transaction_id]
    done: list[JournalStatus] = []
    for journal_id in ids:
        _, changes = _load_journal(project_dir, journal_id, allowed_roots)
        with document_locks([c.path for c in changes], lock_dir):
            status, changes = _load_journal(project_dir, journal_id, allowed_roots)
            divergent = status.paths("divergent")
            if divergent:
                raise OkmError(
                    ErrorKind.CONFLICT,
                    f"Transaction {journal_id} cannot be recovered: some files were changed.",
                    reason="transaction_divergent",
                    hint="Restore those files, or abandon the transaction.",
                    transaction=journal_id,
                    paths=divergent,
                )
            pending = set(status.paths("pending"))
            todo = [c for c in changes if str(c.path) in pending]
            for change in todo:
                check_not_open_in_kicad(change.path)
            _back_up([(c.path, _read(c.path)) for c in todo], backup)
            for change in todo:
                _apply(change)
            _remove_journal(_journal_path(project_dir, journal_id))
        done.append(
            JournalStatus(
                status.id,
                status.created,
                status.label,
                tuple(TargetStatus(c.path, "applied") for c in changes),
            )
        )
    return done


def abandon_transaction(project_dir: Path, transaction_id: str, *, force: bool = False) -> Path:
    """Set a journal aside as ``<id>.abandoned.json`` without touching its targets."""
    journal = _journal_path(project_dir, transaction_id)
    if not force:
        raise OkmError(
            ErrorKind.INVALID_ARGUMENT,
            "Abandoning a transaction leaves its files as they are, so it must be forced.",
            reason="force_required",
            field="force",
        )
    aside = journal.with_name(f"{transaction_id}.abandoned.json")
    try:
        journal.replace(aside)
    except FileNotFoundError as exc:
        raise _no_journal(transaction_id) from exc
    _fsync_dir(aside.parent)
    return aside


def _apply(change: FileChange) -> None:
    if change.data is None:
        if change.before is not None:
            _delete(change.path, change.before)
    else:
        _atomic_write(
            change.path,
            change.data,
            expected_revision=change.before,
            must_not_exist=change.before is None,
        )


def _restore(change: FileChange, original: bytes | None) -> None:
    now = current_revision(change.path)
    if now == change.before:
        return
    if now != change.after:
        _expect_revision(change.path, change.after or "")
    if original is None:
        assert now is not None
        _delete(change.path, now)
    else:
        _atomic_write(change.path, original, expected_revision=now, must_not_exist=now is None)


def _expect_before(change: FileChange, original: bytes | None) -> None:
    if change.before is not None:
        _expect_revision(change.path, change.before)
    elif original is not None:
        raise OkmError(
            ErrorKind.CONFLICT,
            f"{change.path} already exists.",
            reason="exists",
            paths=[str(change.path)],
        )


def checked_target(project: Path, path: Path, allowed_roots: Sequence[Path]) -> Path:
    """Resolve a journalled path, following links, and refuse one that leads elsewhere."""
    real = _real(project / path)
    if not any(real.is_relative_to(_real(root)) for root in (project, *allowed_roots)):
        raise OkmError(
            ErrorKind.PATH_NOT_ALLOWED,
            f"{real} is outside the project.",
            reason="outside_project",
            path=str(real),
        )
    return real


def _journal_path(project_dir: Path, transaction_id: str) -> Path:
    if not _JOURNAL_ID.match(transaction_id):
        raise _no_journal(transaction_id)
    return _real(project_dir) / JOURNAL_DIR / f"{transaction_id}.json"


def _no_journal(transaction_id: str) -> OkmError:
    return OkmError(
        ErrorKind.NOT_FOUND,
        f"No unfinished transaction {transaction_id!r} in this project.",
        transaction=transaction_id,
    )


def _write_journal(project: Path, changes: Sequence[FileChange], label: str) -> Path:
    now = datetime.now(UTC)
    journal_id = _new_id(now)
    body = {
        "schema": _JOURNAL_SCHEMA,
        "id": journal_id,
        "created": now.isoformat(),
        "label": label,
        "targets": [
            {
                "path": _portable(c.path, project),
                "before": c.before,
                "data": None if c.data is None else base64.b64encode(c.data).decode(),
            }
            for c in changes
        ],
    }
    journal = project / JOURNAL_DIR / f"{journal_id}.json"
    ensure_state_dir(project)
    journal.parent.mkdir(exist_ok=True, mode=0o700)
    _atomic_write(journal, json.dumps(body, indent=1).encode(), must_not_exist=True, new_mode=0o600)
    return journal


def _load_journal(
    project_dir: Path, transaction_id: str, allowed_roots: Sequence[Path]
) -> tuple[JournalStatus, list[FileChange]]:
    """Read a journal. Its paths are checked again, because a project can come from anywhere."""
    journal = _journal_path(project_dir, transaction_id)
    data = _read(journal)
    if data is None:
        raise _no_journal(transaction_id)
    project = _real(project_dir)
    try:
        body: dict[str, Any] = json.loads(data)
        if body["schema"] != _JOURNAL_SCHEMA:
            raise ValueError("unknown schema")
        changes = [
            FileChange(
                checked_target(project, Path(t["path"]), allowed_roots),
                t["before"],
                None if t["data"] is None else base64.b64decode(t["data"], validate=True),
            )
            for t in body["targets"]
        ]
        created, label = str(body["created"]), str(body["label"])
    except (ValueError, KeyError, TypeError, binascii.Error) as exc:
        raise OkmError(
            ErrorKind.INVALID_ARGUMENT,
            f"The transaction journal {journal} is damaged.",
            reason="journal_unreadable",
            path=str(journal),
            transaction=transaction_id,
        ) from exc
    targets = tuple(TargetStatus(c.path, _target_state(c)) for c in changes)
    return JournalStatus(transaction_id, created, label, targets), changes


def _target_state(change: FileChange) -> TargetState:
    now = current_revision(change.path)
    if now == change.after:
        return "applied"
    return "pending" if now == change.before else "divergent"


def _remove_journal(journal: Path) -> None:
    journal.unlink(missing_ok=True)
    _fsync_dir(journal.parent)
