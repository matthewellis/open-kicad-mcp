# SPDX-License-Identifier: Apache-2.0
"""Paths as the disk spells them: resolve_path and the document locks."""

from __future__ import annotations

from pathlib import Path

import pytest

from open_kicad_mcp.errors import OkmError
from open_kicad_mcp.kicad.safety import document_lock
from open_kicad_mcp.kicad.spelling import on_disk
from open_kicad_mcp.settings import Settings, resolve_path


def case_insensitive(folder: Path) -> bool:
    probe = folder / "case_probe"
    probe.write_text("")
    try:
        return (folder / "CASE_PROBE").exists()
    finally:
        probe.unlink()


@pytest.fixture
def folded(tmp_path: Path) -> Path:
    """A folder on a case-insensitive file system, as macOS and Windows have by default."""
    if not case_insensitive(tmp_path):
        pytest.skip("The temporary folder is on a case-sensitive file system.")
    return tmp_path


def test_existing_and_missing_parts(tmp_path: Path) -> None:
    (tmp_path / "sub").mkdir()
    assert on_disk(tmp_path / "sub") == tmp_path / "sub"
    assert on_disk(tmp_path / "sub" / "New" / "x.kicad_sch") == tmp_path / "sub/New/x.kicad_sch"
    assert on_disk(Path("relative/x")) == Path("relative/x")


def test_resolve_path_gives_the_disk_spelling(folded: Path) -> None:
    (folded / "proj").mkdir()
    (folded / "proj" / "child.kicad_sch").write_text("")
    settings = Settings(allowed_roots=(folded,), test_sandbox=True)
    found = resolve_path(str(folded / "PROJ" / "Child.kicad_sch"), settings)
    assert found == folded.resolve() / "proj" / "child.kicad_sch"
    assert found.parts[-2:] == ("proj", "child.kicad_sch")
    new = resolve_path(str(folded / "Proj" / "New.kicad_sch"), settings)
    assert new.parts[-2:] == ("proj", "New.kicad_sch")
    upper_root = Settings(allowed_roots=(folded / "PROJ",), test_sandbox=True)
    assert resolve_path(str(folded / "proj" / "child.kicad_sch"), upper_root) == found


def test_one_lock_for_both_spellings(folded: Path) -> None:
    (folded / "child.kicad_sch").write_text("")
    locks = folded / "locks"
    with (
        document_lock(folded / "child.kicad_sch", locks),
        pytest.raises(OkmError) as caught,
        document_lock(folded / "Child.kicad_sch", locks, timeout=0.1),
    ):
        pass
    assert caught.value.reason == "document_busy"
