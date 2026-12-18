# SPDX-License-Identifier: Apache-2.0
from __future__ import annotations

from pathlib import Path

import pytest

from open_kicad_mcp.errors import ErrorKind, OkmError
from open_kicad_mcp.kicad.formats import (
    NEWER_FORMAT_WARNING,
    FileType,
    detect_file_type,
    inspect,
    inspect_file,
    stamp,
)
from open_kicad_mcp.kicad.sexpr import parse


def test_inspect_reads_header_only(tmp_path: Path) -> None:
    data = (
        b'(kicad_pcb\r\n\t(version 20241229)\r\n\t(generator "pcbnew")'
        b'\r\n\t(generator_version "9.0") (br'
    )
    path = tmp_path / "a.kicad_pcb"
    path.write_bytes(data)
    info = inspect_file(path)
    assert (info.file_type, info.version, info.major) == (FileType.BOARD, 20241229, 9)
    assert (info.generator, info.generator_version) == ("pcbnew", "9.0")
    assert info.writable
    assert not info.warnings


def test_inspect_document_and_named_footprint() -> None:
    text = '(footprint "R (x)" (version 20260206) (generator "a") (layer "F.Cu"))'
    assert inspect(text) == inspect(parse(text))
    assert inspect(text).major == 10


@pytest.mark.parametrize(
    ("head", "version", "major", "newer", "writable"),
    [
        ("kicad_sch", 20230121, 7, False, False),
        ("kicad_sch", 20250114, 9, False, True),
        ("kicad_sch", 20250115, 10, False, True),
        ("kicad_sch", 20260306, 10, False, True),
        ("kicad_sch", 20991231, 11, True, True),
        ("kicad_pcb", 20171130, 5, False, False),
        ("sym_lib_table", 7, None, False, True),
    ],
)
def test_majors(head: str, version: int, major: int | None, newer: bool, writable: bool) -> None:
    info = inspect(f"({head} (version {version}))")
    assert (info.major, info.newer_than_known, info.writable) == (major, newer, writable)
    assert info.warnings == ((NEWER_FORMAT_WARNING,) if newer else ())
    if not writable:
        with pytest.raises(OkmError):
            info.require_writable()


def test_capabilities() -> None:
    nine = inspect("(kicad_pcb (version 20241229))")
    ten = inspect("(kicad_pcb (version 20260206))")
    assert nine.supports("net_table")
    assert not nine.supports("nets_by_name")
    assert ten.supports("nets_by_name")
    assert not ten.supports("net_table")
    for info, name, needed in ((nine, "footprint_units", "10.0"), (ten, "net_table", "9.0")):
        with pytest.raises(OkmError) as error:
            info.require(name)
        assert error.value.kind is ErrorKind.UNSUPPORTED_CAPABILITY
        assert error.value.fields["required_version"] == needed
    assert not nine.supports("fmt_in_pos_files")
    table = inspect("(fp_lib_table)")
    assert not table.supports("fmt_nested_lib_tables")
    assert table.supports("fmt_nested_lib_tables", kicad_major=10)
    assert not table.supports("fmt_lib_table_hidden", kicad_major=9)
    assert table.supports("fmt_lib_table_hidden", kicad_major=10)
    with pytest.raises(ValueError, match="unknown capability"):
        ten.supports("typo")


def test_unsupported_content() -> None:
    assert detect_file_type("(drawing (version 1))") is None
    assert detect_file_type("hello") is None
    assert detect_file_type("(kicad_sch (version abc))") is None
    assert inspect("(kicad_sch)").major is None
    with pytest.raises(ValueError, match="no board format"):
        stamp(FileType.BOARD, 4)
