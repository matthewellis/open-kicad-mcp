# SPDX-License-Identifier: Apache-2.0
"""Undo of recorded edits (docs/spec/01-tools/project.md, undo_last_edit).

``safety`` records every edit of a project file. Undo walks those entries from the newest to the
oldest and follows the hash of each file, starting from the disk. A hash that an entry did not
leave behind means that something else changed the file, and then nothing is restored.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

from ..errors import ErrorKind, OkmError
from ..handles import file_revision
from .safety import (
    BackupPolicy,
    Edit,
    FileChange,
    check_not_open_in_kicad,
    checked_target,
    content_hash,
    edit_ids,
    load_edit,
    run_transaction,
)
from .sexpr import read_bytes


@dataclass(frozen=True)
class Restore:
    change: FileChange
    backup: Path | None  # None when undoing means deleting the file
    before: str | None
    after: str | None


@dataclass(frozen=True)
class UndoPlan:
    project: Path
    edits: tuple[Edit, ...]
    restores: tuple[Restore, ...]
    older_edits: int


def plan_undo(
    project: Path,
    *,
    steps: int = 1,
    edit_id: str | None = None,
    policy: BackupPolicy,
    allowed_roots: Sequence[Path] = (),
) -> UndoPlan:
    """Work out how to revert the newest ``steps`` edits, or all back to ``edit_id``."""
    project = project.resolve()
    ids = edit_ids(project)
    if edit_id is not None:
        if edit_id not in ids:
            raise OkmError(
                ErrorKind.NOT_FOUND,
                f"This project has no recorded edit {edit_id!r}.",
                reason="unknown_journal_id",
                journal_id=edit_id,
            )
        steps = ids.index(edit_id) + 1
    if not ids:
        raise OkmError(
            ErrorKind.NOT_FOUND,
            "No edits are recorded for this project, so there is nothing to undo.",
            reason="no_journal_entries",
        )
    edits = tuple(load_edit(project, i) for i in ids[:steps])

    on_disk: dict[Path, bytes | None] = {}
    state: dict[Path, str | None] = {}
    copies: dict[Path, str | None] = {}
    foreign: dict[Path, None] = {}
    for edit in edits:
        for file in edit.files:
            path = checked_target(project, Path(file.path), allowed_roots)
            if path not in on_disk:
                on_disk[path] = read_bytes(path) if path.is_file() else None
                state[path] = content_hash(on_disk[path])
            if state[path] != file.after:
                foreign[path] = None
            state[path], copies[path] = file.before, file.backup
    if foreign:
        raise OkmError(
            ErrorKind.CONFLICT,
            "Files were changed by something else since these edits, so nothing was restored.",
            reason="modified_outside_okm",
            hint="Undo works only while the files are as this server left them.",
            paths=[str(p) for p in foreign],
        )

    restores: list[Restore] = []
    for path, data in on_disk.items():
        before = content_hash(data)
        if state[path] == before:
            continue
        check_not_open_in_kicad(path)
        copy, content = None, None
        if state[path] is not None:
            copy, content = _from_backup(path, copies[path], state[path], policy)
        elif not path.is_relative_to(project):
            # The journal alone must not be able to make us delete a file anywhere else.
            raise OkmError(
                ErrorKind.PATH_NOT_ALLOWED,
                f"Undo does not delete files outside the project: {path}.",
                reason="outside_project",
                path=str(path),
            )
        revision = None if data is None else file_revision(data)
        change = FileChange(path, revision, content)
        restores.append(Restore(change, copy, before, state[path]))
    return UndoPlan(project, edits, tuple(restores), len(ids) - len(edits))


def apply_undo(
    plan: UndoPlan, *, lock_dir: Path, policy: BackupPolicy, allowed_roots: Sequence[Path] = ()
) -> None:
    """Restore every file or none. This is recorded as an edit, so it can be undone too."""
    if plan.restores:
        run_transaction(
            plan.project,
            [r.change for r in plan.restores],
            lock_dir=lock_dir,
            backup=policy,
            label="undo_last_edit",
            allowed_roots=allowed_roots,
            reverts=[e.id for e in plan.edits],
        )


def _from_backup(
    path: Path, name: str | None, wanted: str | None, policy: BackupPolicy
) -> tuple[Path, bytes]:
    folder = policy.directory.resolve()
    copy = None if name is None else (folder / name).resolve()
    if copy is not None and copy.is_relative_to(folder) and copy.is_file():
        content = copy.read_bytes()
        if content_hash(content) == wanted:
            return copy, content
    if name is None:
        hint = "Backups were off when this edit was made. OKM_BACKUPS turns them on for new edits."
    else:
        hint = (
            f"Backups are kept for {policy.max_age_days:g} days (OKM_BACKUP_MAX_AGE_DAYS), at most "
            f"{policy.max_count} per file (OKM_BACKUP_MAX_COUNT), so undo reaches no further back."
        )
    raise OkmError(
        ErrorKind.NOT_FOUND,
        f"The earlier content of {path.name} is no longer in the backups.",
        reason="backup_missing",
        hint=hint,
        path=str(path),
        setting="OKM_BACKUPS" if name is None else "OKM_BACKUP_MAX_COUNT",
    )
