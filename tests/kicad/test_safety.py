# SPDX-License-Identifier: Apache-2.0
from __future__ import annotations

import json
import stat
import threading
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from open_kicad_mcp.errors import ErrorKind, OkmError
from open_kicad_mcp.handles import file_revision
from open_kicad_mcp.kicad import safety
from open_kicad_mcp.kicad.safety import (
    BackupPolicy,
    FileChange,
    abandon_transaction,
    atomic_write,
    backup_file,
    begin_transaction,
    check_not_open_in_kicad,
    document_lock,
    list_backups,
    recover_transactions,
    run_transaction,
    transaction_status,
    write_document,
)


@pytest.fixture
def project(tmp_path: Path) -> Path:
    folder = tmp_path / "project"
    folder.mkdir()
    (folder / "a").write_bytes(b"a1")
    (folder / "b").write_bytes(b"b1")
    return folder


@pytest.fixture
def locks(tmp_path: Path) -> Path:
    return tmp_path / "locks"


def rev(data: bytes) -> str:
    return file_revision(data)


def changes(project: Path) -> list[FileChange]:
    return [
        FileChange(project / "a", rev(b"a1"), b"a2"),
        FileChange(project / "b", rev(b"b1"), b"b2"),
    ]


def journals(project: Path) -> list[str]:
    return sorted(p.name for p in (project / ".okm/journal").glob("*"))


# Single files


def test_atomic_write_creates_and_replaces(tmp_path: Path) -> None:
    path = tmp_path / "new" / "deep" / "f"
    assert atomic_write(path, b"1") == rev(b"1")
    path.chmod(0o640)
    assert atomic_write(path, b"2", expected_revision=rev(b"1")) == rev(b"2")
    assert stat.S_IMODE(path.stat().st_mode) == 0o640
    assert [p.name for p in path.parent.iterdir()] == ["f"]


def test_revision_mismatch_leaves_everything(tmp_path: Path) -> None:
    path = tmp_path / "f"
    path.write_bytes(b"other")
    with pytest.raises(OkmError) as info:
        atomic_write(path, b"2", expected_revision=rev(b"1"))
    assert (info.value.kind, info.value.reason) == (ErrorKind.CONFLICT, "revision_mismatch")
    assert info.value.fields["paths"] == [str(path)]
    assert path.read_bytes() == b"other"
    assert [p.name for p in tmp_path.iterdir()] == ["f"]


@pytest.mark.parametrize("hard_links", [True, False])
def test_must_not_exist(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, hard_links: bool) -> None:
    if not hard_links:

        def no_link(*_: object) -> None:
            raise OSError(safety.errno.ENOTSUP, "not supported")

        monkeypatch.setattr(safety.os, "link", no_link)
    path = tmp_path / "f"
    atomic_write(path, b"1", must_not_exist=True)
    with pytest.raises(OkmError) as info:
        atomic_write(path, b"2", must_not_exist=True)
    assert (info.value.kind, info.value.reason) == (ErrorKind.CONFLICT, "exists")
    assert path.read_bytes() == b"1"
    assert [p.name for p in tmp_path.iterdir()] == ["f"]


def test_symlink_is_followed(tmp_path: Path) -> None:
    (tmp_path / "real").write_bytes(b"1")
    (tmp_path / "link").symlink_to(tmp_path / "real")
    atomic_write(tmp_path / "link", b"2")
    assert (tmp_path / "link").is_symlink()
    assert (tmp_path / "real").read_bytes() == b"2"


def test_failed_replace_is_reported_and_cleaned_up(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "f"
    path.write_bytes(b"1")

    def fail(*_: object) -> None:
        raise OSError(safety.errno.ENOSPC, "No space left on device")

    monkeypatch.setattr(safety.os, "replace", fail)
    with pytest.raises(OkmError) as info:
        atomic_write(path, b"2")
    assert info.value.reason == "write_failed"
    assert path.read_bytes() == b"1"
    assert [p.name for p in tmp_path.iterdir()] == ["f"]


def test_kicad_lock_blocks_writes(project: Path) -> None:
    lock = project / "~a.lck"
    lock.write_text('{"hostname": "h", "username": "u"}')
    with pytest.raises(OkmError) as info:
        atomic_write(project / "a", b"x")
    assert (info.value.kind, info.value.reason) == (ErrorKind.NOT_PERMITTED, "file_open_in_kicad")
    assert (project / "a").read_bytes() == b"a1"
    assert lock.exists()
    (project / "link").symlink_to(project / "a")
    with pytest.raises(OkmError):
        atomic_write(project / "link", b"x")


def test_unreadable_kicad_lock(project: Path) -> None:
    (project / "~a.lck").mkdir()
    with pytest.raises(OkmError) as info:
        check_not_open_in_kicad(project / "a")
    assert info.value.reason == "file_lock_unreadable"


def test_document_lock_excludes_threads(project: Path, locks: Path) -> None:
    errors: list[str | None] = []

    def other() -> None:
        try:
            with document_lock(project / "." / "a", locks, timeout=0.05):
                errors.append("acquired")
        except OkmError as exc:
            errors.append(exc.reason)

    for expected in ("document_busy", "acquired"):
        if expected == "document_busy":
            with document_lock(project / "a", locks):
                thread = threading.Thread(target=other)
                thread.start()
                thread.join()
        else:
            other()
        assert errors.pop() == expected


# Backups


def test_backups_are_pruned_by_count_and_age(project: Path, tmp_path: Path) -> None:
    policy = BackupPolicy(tmp_path / "backups", max_age_days=10, max_count=3)
    start = datetime(2026, 1, 1, tzinfo=UTC)
    backup_file(project / "b", policy, now=start)
    for day in range(5):
        (project / "a").write_bytes(b"v%d" % day)
        backup_file(project / "a", policy, now=start + timedelta(days=day))
    assert [p.read_bytes() for p in list_backups(project / "a", policy)] == [b"v4", b"v3", b"v2"]
    assert len(list_backups(project / "b", policy)) == 1
    newest = backup_file(project / "a", policy, now=start + timedelta(days=100))
    assert list_backups(project / "a", policy) == [newest]
    assert list_backups(project / "b", policy) == []


def test_write_document_backs_up_unless_disabled(
    project: Path, tmp_path: Path, locks: Path
) -> None:
    on = BackupPolicy(tmp_path / "backups")
    off = BackupPolicy(tmp_path / "backups", enabled=False)
    write_document(project / "a", b"a2", lock_dir=locks, expected_revision=rev(b"a1"), backup=on)
    write_document(project / "a", b"a3", lock_dir=locks, backup=off)
    assert [p.read_bytes() for p in list_backups(project / "a", on)] == [b"a1"]
    with pytest.raises(OkmError):
        write_document(project / "a", b"x", lock_dir=locks, expected_revision="r1:0", backup=on)
    assert len(list_backups(project / "a", on)) == 1


# Transactions


def test_transaction_changes_creates_and_deletes(project: Path, locks: Path) -> None:
    result = run_transaction(
        project,
        [
            FileChange(project / "a", rev(b"a1"), b"a2"),
            FileChange(Path("sub/c"), None, b"c"),
            FileChange(project / "b", rev(b"b1"), None),
        ],
        lock_dir=locks,
    )
    assert sorted(map(str, result.values())) == sorted([rev(b"a2"), rev(b"c"), "None"])
    assert (project / "a").read_bytes() == b"a2"
    assert (project / "sub/c").read_bytes() == b"c"
    assert not (project / "b").exists()
    assert journals(project) == []


def test_begin_checks_before_images(project: Path, locks: Path) -> None:
    bad = [changes(project)[0], FileChange(project / "b", None, b"x")]
    with pytest.raises(OkmError) as info:
        begin_transaction(project, bad, lock_dir=locks)
    assert info.value.reason == "exists"
    assert journals(project) == []
    assert (project / "a").read_bytes() == b"a1"


def test_journal_is_private_and_exit_rolls_back(project: Path, locks: Path) -> None:
    with begin_transaction(project, changes(project), lock_dir=locks) as transaction:
        assert stat.S_IMODE(transaction.journal.stat().st_mode) == 0o600
        assert [t.state for t in transaction_status(project)[0].targets] == ["pending"] * 2
    assert journals(project) == []
    assert (project / "a").read_bytes() == b"a1"


def test_failure_midway_rolls_back(project: Path, locks: Path) -> None:
    transaction = begin_transaction(project, changes(project), lock_dir=locks)
    (project / "b").write_bytes(b"edited")
    with pytest.raises(OkmError) as info:
        transaction.commit()
    assert info.value.reason == "revision_mismatch"
    assert (project / "a").read_bytes() == b"a1"
    assert (project / "b").read_bytes() == b"edited"
    assert journals(project) == []


def test_incomplete_rollback_keeps_journal(
    project: Path, locks: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    transaction = begin_transaction(project, changes(project), lock_dir=locks)
    real_apply = safety._apply

    def apply(change: FileChange) -> None:
        if change.path.name == "b":
            (project / "a").write_bytes(b"someone else")
            raise OkmError(ErrorKind.INTERNAL_ERROR, "boom")
        real_apply(change)

    monkeypatch.setattr(safety, "_apply", apply)
    with pytest.raises(OkmError) as info:
        transaction.commit()
    assert info.value.kind is ErrorKind.OUTCOME_UNCERTAIN
    assert (project / "a").read_bytes() == b"someone else"
    assert len(journals(project)) == 1


def crash(project: Path, locks: Path, monkeypatch: pytest.MonkeyPatch) -> str:
    monkeypatch.setenv("OKM_TEST_FAULT", "journal_after_first")
    with pytest.raises(OkmError) as info:
        run_transaction(project, changes(project), lock_dir=locks)
    assert info.value.reason == "transaction_interrupted"
    monkeypatch.delenv("OKM_TEST_FAULT")
    (status,) = transaction_status(project)
    assert [t.state for t in status.targets] == ["applied", "pending"]
    return status.id


def test_recover_after_crash(project: Path, locks: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    journal_id = crash(project, locks, monkeypatch)
    (done,) = recover_transactions(project, lock_dir=locks)
    assert done.id == journal_id
    assert len(done.paths("applied")) == 2
    assert (project / "b").read_bytes() == b"b2"
    assert journals(project) == []


def test_divergent_target_blocks_then_abandon(
    project: Path, locks: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    journal_id = crash(project, locks, monkeypatch)
    (project / "a").write_bytes(b"mine")
    with pytest.raises(OkmError) as info:
        recover_transactions(project, lock_dir=locks)
    assert info.value.reason == "transaction_divergent"
    assert len(info.value.fields["paths"]) == 1
    assert (project / "b").read_bytes() == b"b1"
    assert journals(project) == [f"{journal_id}.json"]
    with pytest.raises(OkmError):
        abandon_transaction(project, journal_id)
    abandon_transaction(project, journal_id, force=True)
    assert journals(project) == [f"{journal_id}.abandoned.json"]
    assert transaction_status(project) == []
    assert (project / "a").read_bytes() == b"mine"
    for bad in (journal_id, "../x"):
        with pytest.raises(OkmError) as info:
            abandon_transaction(project, bad, force=True)
        assert info.value.kind is ErrorKind.NOT_FOUND


def test_targets_outside_the_project_are_refused(
    project: Path, locks: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    outside = FileChange(tmp_path / "x", None, b"x")
    with pytest.raises(OkmError) as info:
        begin_transaction(project, [outside], lock_dir=locks)
    assert info.value.kind is ErrorKind.PATH_NOT_ALLOWED
    run_transaction(project, [outside], lock_dir=locks, allowed_roots=[tmp_path])
    journal = project / ".okm/journal" / f"{crash(project, locks, monkeypatch)}.json"
    body = json.loads(journal.read_text())
    body["targets"][1]["path"] = "../evil"
    journal.write_text(json.dumps(body))
    with pytest.raises(OkmError) as info:
        recover_transactions(project, lock_dir=locks)
    assert info.value.kind is ErrorKind.PATH_NOT_ALLOWED
    assert not (tmp_path / "evil").exists()
