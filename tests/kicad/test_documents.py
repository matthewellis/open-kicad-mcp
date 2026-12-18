# SPDX-License-Identifier: Apache-2.0
from __future__ import annotations

import json
from pathlib import Path

import pytest

from open_kicad_mcp.kicad.documents import blank_board, blank_footprint, blank_schematic
from open_kicad_mcp.kicad.formats import FileType, inspect_file, stamp
from open_kicad_mcp.kicad.sexpr import parse, parse_file
from tests.fixtures.generator import write_divider_project


@pytest.mark.parametrize("major", [9, 10])
def test_generated_files_parse_and_repeat(tmp_path: Path, major: int) -> None:
    first = write_divider_project(tmp_path / "1", major=major)
    second = write_divider_project(tmp_path / "2", major=major)
    files = [p for p in first.folder.rglob("*") if p.is_file()]
    assert len(files) == 8
    for path in files:
        data = path.read_bytes()
        assert data == (second.folder / path.relative_to(first.folder)).read_bytes()
        if path.suffix == ".kicad_pro":
            assert json.loads(data)["meta"]["filename"] == path.name
            continue
        assert parse_file(path).to_bytes() == data
        info = inspect_file(path)
        assert info.major in (major, None)
        assert info.writable


def test_net_table_follows_the_format() -> None:
    assert blank_board(major=9).root.find("net") is not None
    assert blank_board(major=10).root.find("net") is None


def test_blank_options() -> None:
    layers = blank_board(copper_layers=4).root.find("layers")
    assert layers is not None
    assert [(n.head, n.get(0)) for n in layers.nodes()][:4] == [
        ("0", "F.Cu"),
        ("4", "In1.Cu"),
        ("6", "In2.Cu"),
        ("2", "B.Cu"),
    ]
    with pytest.raises(ValueError, match="even number"):
        blank_board(copper_layers=3)
    assert blank_schematic(page=None).root.find("sheet_instances") is None


@pytest.mark.parametrize("major", [9, 10])
def test_blank_footprint(major: int) -> None:
    root = parse(blank_footprint('odd "name"', major=major).to_bytes()).root
    assert root.get(0) == 'odd "name"'
    assert root.value_of("version") == str(stamp(FileType.FOOTPRINT, major))
    assert root.value_of("layer") == "F.Cu"
