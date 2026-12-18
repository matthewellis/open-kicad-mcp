# SPDX-License-Identifier: Apache-2.0
"""A repository from somebody else must not be able to run programs through our git questions."""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest

from open_kicad_mcp.kicad.git import Git

pytestmark = pytest.mark.skipif(shutil.which("git") is None, reason="needs git")


def git(folder: Path, *args: str) -> None:
    who = ("-c", "user.name=t", "-c", "user.email=t@example.invalid")
    subprocess.run(["git", *who, *args], cwd=folder, check=True, capture_output=True)


def repository(folder: Path, marker: Path) -> Path:
    """One commit, and settings that would create ``marker`` if git ran any of their programs."""
    folder.mkdir()
    git(folder, "init", "-q")
    (folder / ".gitattributes").write_text("*.txt filter=own\n")
    (folder / "a.txt").write_text("one")
    git(folder, "add", "-A")
    git(folder, "commit", "-qm", "first")
    script = f"sh -c 'touch \"{marker}\"; cat'"
    for key in ("filter.own.clean", "filter.own.process", "core.fsmonitor", "core.pager"):
        git(folder, "config", key, script)
    git(folder, "config", "filter.own.required", "true")
    return folder


def rewrite(file: Path, text: str) -> None:
    """Same length and another time, so that git has to read the file."""
    file.write_text(text)
    os.utime(file, (1_000_000_000, 1_000_000_000))


def test_filters_of_the_repository_do_not_run(tmp_path: Path) -> None:
    marker = tmp_path / "ran"
    folder = repository(tmp_path / "r", marker)
    rewrite(folder / "a.txt", "one")
    assert Git(folder).run("status", "--porcelain") == ""
    rewrite(folder / "a.txt", "two")
    assert Git(folder).run("status", "--porcelain") == "M a.txt"
    assert Git(folder).run("log", "-1", "--format=%s") == "first"
    assert not marker.exists()
    # Plain git does run them.
    subprocess.run(["git", "status"], cwd=folder, check=False, capture_output=True)
    assert marker.exists()


def test_a_submodule_is_not_entered(tmp_path: Path) -> None:
    marker = tmp_path / "ran"
    inner, outer = repository(tmp_path / "inner", marker), tmp_path / "outer"
    outer.mkdir()
    shutil.copytree(inner, outer / "sub")
    git(outer, "init", "-q")
    git(outer, "add", "sub")
    git(outer, "commit", "-qm", "outer")
    rewrite(outer / "sub" / "a.txt", "two")
    marker.unlink(missing_ok=True)
    assert Git(outer).run("status", "--porcelain") == ""
    assert not marker.exists()


def test_read_gives_the_exit_code_and_exact_bytes(tmp_path: Path) -> None:
    marker = tmp_path / "ran"
    folder = repository(tmp_path / "r", marker)
    marker.unlink(missing_ok=True)
    (folder / "b.bin").write_bytes(b" \xff\r\n\n")
    command = ["git", "hash-object", "-w", "--no-filters", "b.bin"]
    sha = subprocess.run(command, cwd=folder, check=True, capture_output=True).stdout.decode()
    assert Git(folder).read("cat-file", "blob", sha.strip()) == (0, b" \xff\r\n\n")
    assert Git(folder).read("cat-file", "blob", "HEAD:a.txt") == (0, b"one")
    code, out = Git(folder).read("rev-parse", "--verify", "--quiet", "nothing")
    assert code != 0
    assert out == b""
    assert not marker.exists()


def test_read_without_git(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(shutil, "which", lambda _: None)
    with pytest.raises(FileNotFoundError):
        Git(tmp_path).read("rev-parse", "HEAD")
