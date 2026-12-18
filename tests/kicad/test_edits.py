# SPDX-License-Identifier: Apache-2.0
"""The edit journal and undo."""

from __future__ import annotations

import json
import shutil
from datetime import UTC, datetime
from pathlib import Path

import pytest

from open_kicad_mcp.errors import ErrorKind, OkmError
from open_kicad_mcp.handles import file_revision
from open_kicad_mcp.kicad.edits import UndoPlan, apply_undo, plan_undo
from open_kicad_mcp.kicad.safety import (
    EDITS_DIR,
    BackupPolicy,
    FileChange,
    content_hash,
    edit_ids,
    load_edit,
    run_transaction,
    write_document,
)


class Env:
    def __init__(self, root: Path) -> None:
        self.project = root / "demo"
        self.project.mkdir(parents=True)
        (self.project / "demo.kicad_pro").write_bytes(b"{}")
        self.sch = self.project / "demo.kicad_sch"
        self.sch.write_bytes(b"one")
        self.locks = root / "locks"
        self.policy = BackupPolicy(root / "backups")

    def write(self, data: bytes, path: Path | None = None) -> None:
        write_document(path or self.sch, data, lock_dir=self.locks, backup=self.policy)

    def plan(self, steps: int = 1, edit_id: str | None = None) -> UndoPlan:
        return plan_undo(self.project, steps=steps, edit_id=edit_id, policy=self.policy)

    def undo(self, steps: int = 1, edit_id: str | None = None) -> None:
        apply_undo(self.plan(steps, edit_id), lock_dir=self.locks, policy=self.policy)

    def refused(self, steps: int = 1) -> OkmError:
        before = {p: p.read_bytes() for p in self.project.rglob("*") if p.is_file()}
        with pytest.raises(OkmError) as caught:
            self.undo(steps)
        assert before == {p: p.read_bytes() for p in self.project.rglob("*") if p.is_file()}
        return caught.value

    def forge(self, **changes: object) -> None:
        """Change the first file of the newest entry by hand."""
        entry = self.project / EDITS_DIR / f"{edit_ids(self.project)[0]}.json"
        body = json.loads(entry.read_bytes())
        body["files"][0].update(changes)
        entry.write_text(json.dumps(body), "utf-8")


@pytest.fixture
def env(tmp_path: Path) -> Env:
    return Env(tmp_path)


def test_undo_and_undo_of_undo(env: Env) -> None:
    env.write(b"two")
    env.write(b"three")
    env.undo()
    assert env.sch.read_bytes() == b"two"
    assert load_edit(env.project, edit_ids(env.project)[0]).reverts
    env.undo()
    assert env.sch.read_bytes() == b"three"


def test_several_steps_and_back_to_an_entry(env: Env) -> None:
    env.write(b"two")
    env.write(b"three")
    second, first = edit_ids(env.project)
    env.undo(steps=2)
    assert env.sch.read_bytes() == b"one"
    env.undo()
    env.undo(edit_id=second)
    assert env.sch.read_bytes() == b"two"
    env.undo(edit_id=first)
    assert env.sch.read_bytes() == b"one"


def test_transaction_is_one_edit(env: Env) -> None:
    new = env.project / "child.kicad_sch"
    changes = [FileChange(env.sch, file_revision(b"one"), None), FileChange(new, None, b"child")]
    run_transaction(env.project, changes, lock_dir=env.locks, backup=env.policy, label="split")
    assert load_edit(env.project, edit_ids(env.project)[0]).tool == "split"
    env.undo()
    assert env.sch.read_bytes() == b"one"
    assert not new.exists()
    env.undo()
    assert new.read_bytes() == b"child"
    assert not env.sch.exists()


def test_outside_change_after_or_between_edits(env: Env) -> None:
    env.write(b"two")
    env.sch.write_bytes(b"user work")
    assert env.refused().reason == "modified_outside_okm"
    env.write(b"three")
    error = env.refused(steps=2)
    assert error.reason == "modified_outside_okm"
    assert error.fields["paths"] == [str(env.sch)]
    env.undo()
    assert env.sch.read_bytes() == b"user work"


def test_change_between_plan_and_apply(env: Env) -> None:
    env.write(b"two")
    plan = env.plan()
    env.sch.write_bytes(b"user work")
    with pytest.raises(OkmError) as caught:
        apply_undo(plan, lock_dir=env.locks, policy=env.policy)
    assert caught.value.kind is ErrorKind.CONFLICT
    assert env.sch.read_bytes() == b"user work"


@pytest.mark.parametrize("transaction", [False, True])
def test_crash_before_recording_gives_a_conflict(
    env: Env, monkeypatch: pytest.MonkeyPatch, transaction: bool
) -> None:
    env.write(b"two")
    monkeypatch.setenv("OKM_TEST_FAULT", "before_edit_record")

    def edit() -> None:
        if transaction:
            change = FileChange(env.sch, file_revision(b"two"), b"three")
            run_transaction(env.project, [change], lock_dir=env.locks, backup=env.policy)
        else:
            env.write(b"three")

    with pytest.raises(OkmError):
        edit()
    monkeypatch.delenv("OKM_TEST_FAULT")
    assert env.sch.read_bytes() == b"three"
    assert len(edit_ids(env.project)) == 1
    assert env.refused().reason == "modified_outside_okm"


def test_unrecordable_edit_still_succeeds(env: Env) -> None:
    (env.project / ".okm").write_bytes(b"not a folder")
    env.write(b"two")
    assert env.sch.read_bytes() == b"two"
    assert not edit_ids(env.project)


def test_missing_backup(env: Env) -> None:
    env.write(b"two")
    shutil.rmtree(env.policy.directory)
    error = env.refused()
    assert error.reason == "backup_missing"
    assert "OKM_BACKUP_MAX_COUNT" in (error.hint or "")
    env.policy = BackupPolicy(env.policy.directory, enabled=False)
    env.write(b"three")
    error = env.refused()
    assert error.reason == "backup_missing"
    assert "OKM_BACKUPS" in (error.hint or "")


def test_pruning_spares_every_backup_of_one_transaction(env: Env) -> None:
    policy = BackupPolicy(env.policy.directory, max_age_days=1e-12, max_count=1)
    other = env.project / "other.kicad_sch"
    other.write_bytes(b"a")
    changes = [
        FileChange(env.sch, file_revision(b"one"), b"two"),
        FileChange(other, file_revision(b"a"), b"b"),
    ]
    run_transaction(env.project, changes, lock_dir=env.locks, backup=policy)
    env.undo()
    assert (env.sch.read_bytes(), other.read_bytes()) == (b"one", b"a")


def test_kicad_lock(env: Env) -> None:
    env.write(b"two")
    (env.project / "~demo.kicad_sch.lck").write_bytes(b"")
    assert env.refused().reason == "file_open_in_kicad"


def test_moved_project(env: Env) -> None:
    env.write(b"two")
    env.project = env.project.rename(env.project.with_name("moved"))
    env.undo()
    assert (env.project / "demo.kicad_sch").read_bytes() == b"one"


def test_forged_entries_cannot_reach_other_files(env: Env, tmp_path: Path) -> None:
    secret = tmp_path / "secret"
    secret.write_bytes(b"x")
    env.write(b"two")
    for path in ("../secret", str(secret)):
        env.forge(path=path, before=None, after=content_hash(b"x"))
        assert env.refused().kind is ErrorKind.PATH_NOT_ALLOWED
        with pytest.raises(OkmError) as caught:  # nor delete one inside the allowed roots
            plan_undo(env.project, policy=env.policy, allowed_roots=(tmp_path,))
        assert caught.value.kind is ErrorKind.PATH_NOT_ALLOWED
    (env.project / "link").symlink_to(tmp_path)
    env.forge(path="link/secret")
    assert env.refused().kind is ErrorKind.PATH_NOT_ALLOWED
    env.forge(path="demo.kicad_sch", after=content_hash(b"two"), before=content_hash(b"x"))
    env.forge(backup="../secret")
    assert env.refused().reason == "backup_missing"
    assert secret.read_bytes() == b"x"


def test_damaged_entry_and_empty_journal(env: Env) -> None:
    assert env.refused().reason == "no_journal_entries"
    env.write(b"two")
    (env.project / EDITS_DIR / f"{edit_ids(env.project)[0]}.json").write_text("[]", "utf-8")
    assert env.refused().reason == "journal_unreadable"


def test_what_is_recorded(env: Env, tmp_path: Path) -> None:
    env.write(b"one")  # no change
    env.write(b"x", tmp_path / "global.kicad_sym")  # outside a project
    assert not edit_ids(env.project)
    env.write(b"x", env.project / "lib.pretty" / "R.kicad_mod")
    entry = load_edit(env.project, edit_ids(env.project)[0])
    assert entry.files[0].path == "lib.pretty/R.kicad_mod"
    assert entry.files[0].before is None
    assert datetime.fromisoformat(entry.timestamp) <= datetime.now(UTC)
    assert (env.project / ".okm" / ".gitignore").read_text("utf-8") == "journal/\nsnapshots/\n"
