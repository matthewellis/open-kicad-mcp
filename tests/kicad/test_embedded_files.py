# SPDX-License-Identifier: Apache-2.0
"""Files embedded in KiCad documents."""

from __future__ import annotations

import base64
import json
import os
import subprocess
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path

import pytest
import zstandard

from open_kicad_mcp.errors import OkmError
from open_kicad_mcp.kicad import embedded_files as embedded
from open_kicad_mcp.kicad.discovery import private_env
from open_kicad_mcp.kicad.sandbox import SandboxInstall
from open_kicad_mcp.kicad.schematic.edit import SheetEdit, edit_schematic
from open_kicad_mcp.kicad.sexpr import Document, Node, parse, parse_file
from tests.fixtures.generator import write_divider_project
from tests.kicad.board_fakes import context

# As kicad-cli 10.0.6 wrote it.
WRITTEN = b"""(footprint "T"
	(version 20260206)
	(layer "F.Cu")
	(embedded_fonts no)
	(embedded_files
		(file
			(name "datasheet.x")
			(type datasheet)
			(data |KLUv/SA3jQAAWGhlbGxvIHdvcmxkAQDZLF4=|)
			(checksum "E0D2119BC47D55019800A474A7604540")
		)
	)
)
"""
HELLO = b"hello world" * 5


CHECKSUMS = [
    (0, "0A8AD5D826E19AE9B0771881583631B3"),
    (1, "5A2DA779195CF1C3FA928C4A714B9261"),
    (11, "DDB8FE5AF070BF71500D04C994835C23"),
    (12, "0FC02384A29118F69FFB8F37551022E3"),
    (15, "0FC02384A29118F69FFB8F37551022E3"),
    (16, "895284C154CFDF0C40F83982FD3ACC4C"),
    (17, "0BB1EED8F00F3E89CA34202D62E40905"),
    (33, "98B8B097BCF5C9887622678A888877EC"),
]


def entry(data: bytes = HELLO, name: str = "a.txt") -> embedded.EmbeddedFile:
    return embedded.pack(name, "other", data)


def reason_of(call: Callable[[], object]) -> str | None:
    with pytest.raises(OkmError) as caught:
        call()
    return caught.value.reason


def document() -> Document:
    return parse(WRITTEN)


def test_reads_what_kicad_wrote() -> None:
    [found] = embedded.read(document().root)
    assert (found.name, found.kind) == ("datasheet.x", "datasheet")
    assert embedded.unpack(found) == HELLO


# kicad-cli 9.0.6 and 10.0.6 accept every one of these and reject any other checksum.
@pytest.mark.parametrize(("length", "expected"), CHECKSUMS)
def test_checksum(length: int, expected: str) -> None:
    assert embedded.checksum(bytes(range(65, 65 + length))) == expected


def test_add_replace_and_remove_keep_the_rest() -> None:
    doc = document()
    data = os.urandom(5000)
    embedded.add(doc.root, entry(data))
    text = doc.to_bytes()
    assert WRITTEN[: WRITTEN.rindex(b"\t)\n)")] in text
    assert max(map(len, text.splitlines())) < 100
    again = parse(text)
    assert [f.name for f in embedded.read(again.root)] == ["datasheet.x", "a.txt"]
    assert embedded.unpack(embedded.find(again.root, "a.txt")) == data
    assert reason_of(lambda: embedded.add(again.root, entry())) == "name_exists"
    embedded.add(again.root, entry(b"new"), replace=True)
    assert embedded.unpack(embedded.find(again.root, "a.txt")) == b"new"
    embedded.remove(again.root, "a.txt")
    assert again.to_bytes() == WRITTEN
    embedded.remove(again.root, "datasheet.x")
    assert b"embedded_files" not in again.to_bytes()
    with pytest.raises(OkmError):
        embedded.remove(again.root, "datasheet.x")


@pytest.mark.parametrize("text", ["other) (evil 1", "|) (evil 1) (data |", "AA==\n", 'A"', "("])
def test_an_entry_cannot_inject_text(text: str) -> None:
    doc = document()
    for changes in ({"kind": text}, {"packed": text}):
        bad = replace(entry(), **changes)
        reason = "unknown_kind" if "kind" in changes else "corrupt_data"
        assert reason_of(lambda bad=bad: embedded.add(doc.root, bad)) == reason
    assert doc.to_bytes() == WRITTEN
    odd = 'a) (evil 1) "b'
    embedded.add(doc.root, replace(entry(), checksum=odd))
    again = parse(doc.to_bytes()).root
    assert embedded.find(again, "a.txt").checksum == odd
    assert not any(node.head == "evil" for node in again.walk())


def test_damaged_content_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    good = entry()
    for changes, reason in (
        ({"checksum": "0" * 32}, "checksum_mismatch"),
        ({"checksum": ""}, "checksum_mismatch"),
        ({"packed": good.packed[:-8]}, "corrupt_data"),
        ({"packed": "!!!!"}, "corrupt_data"),
        ({"packed": base64.b64encode(b"not zstd").decode()}, "corrupt_data"),
        ({"packed": ""}, "checksum_mismatch"),
    ):
        bad = replace(good, **changes)
        found = reason_of(lambda bad=bad: embedded.unpack(bad))
        assert found in {reason, "checksum_mismatch"}, changes
    monkeypatch.setattr(embedded, "MAX_TOTAL_BYTES", 100)
    files = [entry(), entry()]
    assert reason_of(lambda: list(embedded.unpack_all(files))) == "too_large"


def test_a_bomb_is_stopped_early() -> None:
    bomb = base64.b64encode(zstandard.compress(bytes(200 * 1024 * 1024))).decode()
    assert len(bomb) < 100_000
    file = embedded.EmbeddedFile("a", "other", bomb, "0" * 32)
    assert reason_of(lambda: embedded.unpack(file)) == "too_large"


def test_counts_are_limited(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(embedded, "MAX_FILES", 1)
    doc = document()
    assert reason_of(lambda: embedded.add(doc.root, entry())) == "too_many_files"
    monkeypatch.setattr(embedded, "MAX_FILES", 0)
    assert reason_of(lambda: embedded.read(doc.root)) == "too_many_files"


def test_extract_stays_in_the_folder(tmp_path: Path) -> None:
    folder = tmp_path / "out"
    made = embedded.extract(entry(), folder)
    assert made == folder / "a.txt"
    assert made.read_bytes() == HELLO
    assert reason_of(lambda: embedded.extract(entry(), folder)) == "target_exists"
    (folder / "link").symlink_to(tmp_path / "outside")
    assert reason_of(lambda: embedded.extract(entry(), folder, "link")) == "target_exists"
    for name in (
        "../x",
        "/x",
        "a/b",
        "a\\b",
        "C:x",
        "..",
        ".",
        "",
        "a\0b",
        "nul.txt",
        "x ",
        "\ud800",
    ):
        file = replace(entry(), name=name)
        assert reason_of(lambda file=file: embedded.extract(file, folder)) == "unsafe_name", name
    assert (
        reason_of(lambda: embedded.extract(replace(entry(), checksum="1"), folder, "b"))
        == "checksum_mismatch"
    )
    assert sorted(p.name for p in tmp_path.rglob("*")) == ["a.txt", "link", "out"]
    assert embedded.extract(replace(entry(), name="../x"), folder, "safe").parent == folder


async def test_an_added_file_passes_the_readback_of_an_edit(tmp_path: Path) -> None:
    path = write_divider_project(tmp_path).schematic
    data = os.urandom(1000)

    def plan(sheet: SheetEdit) -> None:
        embedded.add(sheet.root, embedded.pack("é ok.bin", "other", data))

    result = await edit_schematic(context(tmp_path), str(path), plan)
    assert result.changed
    [(file, content)] = embedded.unpack_all(embedded.read(parse_file(path).root))
    assert (file.name, content) == ("é ok.bin", data)


# Real KiCad -------------------------------------------------------------------------------------


def symbol_of(root: Node) -> Node:
    return next(s for s in root.find_all("symbol") if s.get(0) == "R")


def private_cli(install: SandboxInstall, tmp_path: Path) -> Callable[..., None]:
    env = private_env(tmp_path / "env")

    def cli(*args: object) -> None:
        command = [str(install.cli), *map(str, args)]
        done = subprocess.run(
            command, env=env, capture_output=True, text=True, timeout=100, check=False
        )
        assert done.returncode == 0, done.stderr
        assert "Checksum error" not in done.stderr, done.stderr

    return cli


@pytest.mark.kicad
def test_kicad_keeps_what_we_embed(kicad_install: SandboxInstall, tmp_path: Path) -> None:
    """kicad-cli rewrites each kind of document, which drops or refuses a file it cannot read."""
    major = int(kicad_install.version.split(".")[0])
    demo = write_divider_project(tmp_path / "demo", major=major)
    contents = {f"f{n}.bin": os.urandom(n) for n in (0, 7, 12, 15, 16, 70_000)}
    footprint = demo.footprint_library / "R_0805.kicad_mod"
    for path in (demo.board, demo.symbol_library, footprint):
        doc = parse_file(path)
        owner = symbol_of(doc.root) if path == demo.symbol_library else doc.root
        for name, data in contents.items():
            embedded.add(owner, embedded.pack(name, "datasheet", data))
        path.write_bytes(doc.to_bytes())
    cli = private_cli(kicad_install, tmp_path)
    library, folder = tmp_path / "new.kicad_sym", tmp_path / "new.pretty"
    cli("sym", "upgrade", "--force", "-o", library, demo.symbol_library)
    cli("fp", "upgrade", "--force", "-o", folder, demo.footprint_library)
    owners = [symbol_of(parse_file(library).root), parse_file(folder / footprint.name).root]
    if major >= 10:
        cli("pcb", "upgrade", "--force", demo.board)
        owners.append(parse_file(demo.board).root)
    for owner in owners:
        assert {f.name: data for f, data in embedded.unpack_all(embedded.read(owner))} == contents


DRAWING_SHEET = b"""(kicad_wks (version 20231118) (generator "pl_editor")
(setup (textsize 1.5 1.5) (linewidth 0.15) (textlinewidth 0.15)
(left_margin 10) (right_margin 10) (top_margin 10) (bottom_margin 10))
(tbtext "FROM THE DOCUMENT" (name "t") (pos 50 50)))"""


@pytest.mark.kicad
def test_kicad_uses_an_embedded_drawing_sheet(
    kicad_install: SandboxInstall, tmp_path: Path
) -> None:
    major = int(kicad_install.version.split(".")[0])
    demo = write_divider_project(tmp_path / "demo", major=major)
    project = json.loads(demo.project.read_bytes())
    for path, section in ((demo.schematic, "schematic"), (demo.board, "pcbnew")):
        doc = parse_file(path)
        embedded.add(doc.root, embedded.pack("sheet.kicad_wks", "worksheet", DRAWING_SHEET))
        path.write_bytes(doc.to_bytes())
        project.setdefault(section, {})["page_layout_descr_file"] = f"{embedded.URI}sheet.kicad_wks"
    demo.project.write_text(json.dumps(project))
    cli = private_cli(kicad_install, tmp_path)
    folder, board = tmp_path / "sch", tmp_path / "board.svg"
    cli("sch", "export", "svg", "-o", folder, demo.schematic)
    page = ("--page-size-mode", "0", "--mode-single", "-l", "F.Cu")
    cli("pcb", "export", "svg", *page, "-o", board, demo.board)
    for svg in (*folder.glob("*.svg"), board):
        assert "FROM THE DOCUMENT" in svg.read_text("utf-8")
