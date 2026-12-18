# SPDX-License-Identifier: Apache-2.0
"""manage_embedded_files."""

from __future__ import annotations

import hashlib
import json
import os
import struct
import sys
from pathlib import Path
from typing import Any, cast

import pytest
from google.protobuf.empty_pb2 import Empty
from google.protobuf.message import Message
from kipy.proto.board import board_commands_pb2
from kipy.proto.common import ApiRequest
from kipy.proto.common.commands import base_commands_pb2
from kipy.proto.common.commands.editor_commands_pb2 import SavedDocumentResponse
from kipy.proto.common.types import embedded_files_pb2

from open_kicad_mcp.kicad import embedded_files as embedded
from open_kicad_mcp.kicad import system_fonts
from open_kicad_mcp.kicad.sandbox import KiCadSandbox, SandboxInstall, SandboxUnavailable
from open_kicad_mcp.kicad.sexpr import Node, build, parse_file
from open_kicad_mcp.kicad.system_fonts import find_font
from tests.helpers import Tools
from tests.kicad.board_fakes import serve_board
from tests.kicad.test_ipc import FakeKiCad, fake

from .conftest import KiCadTools
from .demo import codes, edit_json, without_state, write_demo
from .test_project_live import until_ready

__all__ = ["fake"]  # a fixture

PDF = b"%PDF-1.4\n" + os.urandom(3000)
TOOL = "manage_embedded_files"
SHEET = b"""(kicad_wks (version 20231118) (generator "pl_editor")
(setup (textsize 1.5 1.5) (linewidth 0.15) (textlinewidth 0.15)
(left_margin 10) (right_margin 10) (top_margin 10) (bottom_margin 10))
(tbtext "OWN SHEET" (name "t") (pos 50 50)))"""


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def make_font(family: str, *, style: int = 0, rights: int = 0) -> bytes:
    """The tables of a font that a search by name reads."""
    text = family.encode("utf-16-be")
    tables = {
        b"OS/2": bytes(8) + struct.pack(">H", rights) + bytes(70),
        b"head": bytes(44) + struct.pack(">H", style) + bytes(8),
        b"name": struct.pack(">HHH6H", 0, 1, 18, 3, 1, 0x409, 1, len(text), 0) + text,
    }
    data, body = struct.pack(">IHHHH", 0x10000, len(tables), 0, 0, 0), b""
    for tag, table in tables.items():
        data += tag + struct.pack(">III", 0, 12 + 16 * len(tables) + len(body), len(table))
        body += table
    return data + body


def model(path: str) -> Node:
    return build(
        "model",
        path,
        build("offset", build("xyz", 0, 0, 0)),
        build("scale", build("xyz", 1, 1, 1)),
        build("rotate", build("xyz", 0, 0, 0)),
    )


def set_models(board: Path, *paths: str) -> None:
    document = parse_file(board)
    [first, *_] = document.root.find_all("footprint")
    for node in list(first.find_all("model")):
        first.remove(node)
    for path in paths:
        first.append(model(path))
    board.write_bytes(document.to_bytes())


def board_text(face: str, *style: Node) -> Node:
    font = build("font", build("face", face), build("size", 2, 2), *style)
    return build(
        "gr_text", "Agh", build("at", 10, 10, 0), build("layer", "F.Cu"), build("effects", font)
    )


@pytest.fixture
def tools(tmp_path: Path) -> Tools:
    return Tools(tmp_path, kicad_cli=str(tmp_path / "no-kicad-cli"))


async def round_trip(tools: Tools, tmp_path: Path, **owner: Any) -> None:
    """SC-INV-PRJ-007 on any kind of document."""
    pdf = tmp_path / "source.pdf"
    pdf.write_bytes(PDF)
    path = Path(owner["file"])
    before = path.read_bytes()
    done = await tools.ok(TOOL, **owner, action="add", path=str(pdf), name="ds.pdf")
    assert (done["added"], done["changed"]) == (["ds.pdf"], True)
    listed = await tools.ok(TOOL, **owner, action="list")
    assert listed["files"] == done["files"]
    assert listed["revision"] == done["revision"]
    assert listed["files"] == [
        {
            "name": "ds.pdf",
            "kind": "datasheet",
            "size_bytes": len(PDF),
            "sha256": sha(PDF),
            "compressed": True,
        }
    ]
    error = await tools.fail(TOOL, **owner, action="add", path=str(pdf), name="ds.pdf")
    assert (error["kind"], error["reason"]) == ("conflict", "name_exists")
    out = tmp_path / "out"
    out.mkdir(exist_ok=True)
    taken = await tools.ok(TOOL, **owner, action="extract", name="ds.pdf", output=str(out))
    assert taken["written"] == [{"path": str(out / "ds.pdf"), "size": len(PDF)}]
    assert (out / "ds.pdf").read_bytes() == PDF
    assert not taken["changed"]
    error = await tools.fail(TOOL, **owner, action="extract", name="ds.pdf", output=str(out))
    assert (error["kind"], error["reason"]) == ("conflict", "target_exists")
    (out / "ds.pdf").unlink()
    done = await tools.ok(TOOL, **owner, action="remove", name="ds.pdf")
    assert (done["removed"], done["files"]) == (["ds.pdf"], [])
    assert path.read_bytes() == before


async def test_scn_sc_inv_prj_007(tools: Tools, tmp_path: Path) -> None:
    demo = write_demo(tmp_path / "demo")
    footprint = next(demo.footprint_library.glob("*.kicad_mod"))
    symbol = parse_file(demo.symbol_library).root.find("symbol")
    assert symbol is not None
    for owner in (
        {"file": str(demo.schematic)},
        {"file": str(demo.board)},
        {"file": str(footprint)},
        {"file": str(demo.symbol_library), "symbol": symbol.get(0)},
    ):
        await round_trip(tools, tmp_path, **owner)


async def test_requests_that_make_no_sense(tools: Tools, tmp_path: Path) -> None:
    demo = write_demo(tmp_path / "demo")
    sheet, library = {"file": str(demo.schematic)}, {"file": str(demo.symbol_library)}
    before = without_state(demo.folder)
    for args, kind, reason in (
        ({**sheet, "action": "add"}, "invalid_argument", "missing"),
        ({**sheet, "action": "remove"}, "invalid_argument", "missing"),
        ({**sheet, "action": "extract", "name": "a"}, "invalid_argument", "missing"),
        ({**sheet, "action": "list", "symbol": "R"}, "invalid_argument", "symbol"),
        ({**library, "action": "list"}, "invalid_argument", "symbol"),
        ({**library, "action": "list", "symbol": "no"}, "not_found", None),
        ({"file": str(demo.project), "action": "list"}, "invalid_argument", None),
        ({"file": str(tmp_path / "no.kicad_sch"), "action": "list"}, "not_found", None),
        ({**sheet, "action": "add", "path": "/etc/hosts"}, "path_not_allowed", None),
        ({**sheet, "action": "add", "path": str(tmp_path / "no")}, "not_found", None),
        ({**sheet, "action": "remove", "name": "no"}, "not_found", None),
        (
            {**sheet, "action": "add", "path": str(demo.project), "name": "../x"},
            "invalid_argument",
            "unsafe_name",
        ),
        (
            {**sheet, "action": "remove", "name": "x", "expected_revision": "r1:0"},
            "conflict",
            "revision_mismatch",
        ),
    ):
        error = await tools.fail(TOOL, **args)
        assert error["kind"] == kind, (args, error)
        assert reason in (None, error.get("reason")), (args, error)
    assert without_state(demo.folder) == before
    old = demo.schematic.read_text().replace("(version 2026", "(version 2023", 1)
    demo.schematic.write_text(old)
    error = await tools.fail(TOOL, **sheet, action="add", path=str(demo.project))
    assert (error["capability"], error["required_version"]) == ("fmt_embedded_files", "9")


async def test_damaged_entries_and_dangling_references(tools: Tools, tmp_path: Path) -> None:
    demo = write_demo(tmp_path / "demo")
    set_models(demo.board, f"{embedded.URI}part.step")
    document = parse_file(demo.board)
    good = embedded.pack("part.step", "model", b"ISO-10303-21;")
    embedded.add(document.root, good)
    bad = embedded.EmbeddedFile("bad.bin", "other", good.packed, "0" * 32)
    embedded.add(document.root, bad)
    demo.board.write_bytes(document.to_bytes())
    board = {"file": str(demo.board)}
    listed = await tools.ok(TOOL, **board, action="list")
    sizes = {f["name"]: f["size_bytes"] for f in listed["files"]}
    assert sizes == {"part.step": 13, "bad.bin": None}
    assert codes(listed) >= {"embedded_file_unreadable"}
    error = await tools.fail(
        TOOL, **board, action="extract", name="bad.bin", output=str(tmp_path / "x")
    )
    assert error["reason"] == "checksum_mismatch"
    assert not (tmp_path / "x").exists()
    done = await tools.ok(TOOL, **board, action="remove", name="bad.bin")
    assert "dangling_embed_reference" not in codes(done)
    done = await tools.ok(TOOL, **board, action="remove", name="part.step")
    assert "dangling_embed_reference" in codes(done)


async def test_embed_referenced(
    tools: Tools, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    demo = write_demo(tmp_path / "demo")
    parts = demo.folder / "parts"
    (parts / "other").mkdir(parents=True)
    (parts / "a.step").write_bytes(b"one")
    (parts / "other/a.step").write_bytes(b"two")
    (parts / "secret.txt").write_bytes(b"no model")
    (demo.folder / "own.kicad_wks").write_bytes(SHEET)
    references = (
        "${KIPRJMOD}/parts/a.step",
        "parts/a.step",
        "parts/other/a.step",
        "parts/missing.step",
        "parts/secret.txt",
        "${NO_SUCH}/a.step",
        "/etc/a.step",
    )
    set_models(demo.board, *references)
    fonts = tmp_path / "fonts"
    fonts.mkdir()
    monkeypatch.setattr(system_fonts, "font_folders", lambda: (fonts,))
    regular, bold = make_font("My Sans"), make_font("My Sans", style=1)
    (fonts / "a.ttf").write_bytes(regular)
    (fonts / "b.ttf").write_bytes(bold)
    (fonts / "c.ttf").write_bytes(make_font("Closed", rights=2))
    document = parse_file(demo.board)
    for text in (
        board_text("My Sans", build("bold", True)),
        board_text("Closed"),
        board_text("Gone"),
    ):
        document.root.append(text)
    demo.board.write_bytes(document.to_bytes())
    edit_json(
        demo.project,
        lambda body: body.setdefault("pcbnew", {}).update(page_layout_descr_file="own.kicad_wks"),
    )
    project, board = demo.project.read_bytes(), demo.board.read_bytes()

    args = {"file": str(demo.board), "action": "embed_referenced"}
    done = await tools.ok(TOOL, **args)
    assert done["added"] == ["a.step", "a-2.step", "b.ttf", "own.kicad_wks"]
    assert {u["reference"]: u["reason"] for u in done["unresolved"]} == {
        "parts/missing.step": "not_found",
        "parts/secret.txt": "wrong_file_type",
        "${NO_SUCH}/a.step": "unknown_variable",
        "/etc/a.step": "path_not_allowed",
        "Closed": "embedding_not_permitted",
        "Gone": "font_not_installed",
    }
    assert [r["new"] for r in done["rewritten_references"]] == [
        "kicad-embed://a.step",
        "kicad-embed://a.step",
        "kicad-embed://a-2.step",
        "kicad-embed://own.kicad_wks",
    ]
    root = parse_file(demo.board).root
    contents = {f.name: data for f, data in embedded.unpack_all(embedded.read(root))}
    assert contents == {
        "a.step": b"one",
        "a-2.step": b"two",
        "b.ttf": bold,
        "own.kicad_wks": SHEET,
    }
    assert root.value_of("embedded_fonts") == "yes"
    body = json.loads(demo.project.read_bytes())
    assert body["pcbnew"]["page_layout_descr_file"] == "kicad-embed://own.kicad_wks"
    again = await tools.ok(TOOL, **args)
    assert not again["changed"]
    assert not again["added"]
    assert len(again["files"]) == 4

    # Board and project file are one edit.
    await tools.ok("undo_last_edit", project=str(demo.project), dry_run=False)
    assert (demo.project.read_bytes(), demo.board.read_bytes()) == (project, board)
    done = await tools.ok(TOOL, **args, referenced_kinds=["model"], rewrite_references=False)
    assert done["added"] == ["a.step", "a-2.step"]
    assert done["rewritten_references"] == []
    assert demo.project.read_bytes() == project


def test_find_font(tmp_path: Path) -> None:
    (tmp_path / "junk.ttf").write_bytes(b"\0\1\0\0\xff\xff")
    (tmp_path / "empty.otf").write_bytes(b"")
    (tmp_path / "r.ttf").write_bytes(make_font("Thing"))
    (tmp_path / "bi.TTF").write_bytes(make_font("Thing", style=3))
    single = make_font("Second")
    shifted = bytearray(make_font("Second"))
    for i in range(3):  # a collection counts its offsets from the start of the file
        at = 12 + 16 * i + 8
        shifted[at : at + 4] = struct.pack(">I", struct.unpack_from(">I", single, at)[0] + 16)
    (tmp_path / "c.ttc").write_bytes(b"ttcf" + struct.pack(">III", 0x10000, 1, 16) + shifted)

    def name(face: str, bold: bool = False, italic: bool = False) -> str | None:
        font = find_font(face, bold=bold, italic=italic, folders=(tmp_path, tmp_path / "no"))
        return font and font.path.name

    assert name("thing") == "r.ttf"
    assert name("Thing", bold=True, italic=True) == "bi.TTF"
    assert name("Second", bold=True) == "c.ttc"
    assert name("Third") is None


# A pretend KiCad, because the API has had these commands only since 10.0.7 ------------------------


@pytest.mark.skipif(sys.platform == "win32", reason="uses Unix sockets")
async def test_open_board_through_the_api(
    fake: FakeKiCad, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    board = write_demo(fake.board.parent, name="B").board
    document = parse_file(board)
    serve_board(fake, monkeypatch, board.read_text())
    patch = 7

    def version(_: Message) -> Message:
        reply = base_commands_pb2.GetVersionResponse()
        reply.version.major, reply.version.patch = 10, patch
        return reply

    def listed(_: Message) -> Message:
        reply = embedded_files_pb2.EmbeddedFiles()
        for file in embedded.read(document.root):
            kind = embedded_files_pb2.EmbeddedFileType.Value(f"EFT_{file.kind.upper()}")
            reply.files.add(name=file.name, type=kind, data=file.packed.encode())
        return reply

    def change(request: Message, asked: Any, *, clear: bool) -> Message:
        cast(ApiRequest, request).message.Unpack(asked)
        for file in embedded.read(document.root) if clear else ():
            embedded.remove(document.root, file.name)
        for file in asked.files.files:
            assert file.type == embedded_files_pb2.EmbeddedFileType.EFT_DATASHEET
            data = file.data.decode()
            embedded.add(
                document.root,
                embedded.EmbeddedFile(file.name, "datasheet", data, embedded.checksum(PDF)),
            )
        text = document.to_bytes().decode()
        fake.handlers["SaveDocumentToString"] = lambda _: SavedDocumentResponse(contents=text)
        return Empty()

    fake.handlers["GetVersion"] = version
    fake.handlers["GetEmbeddedFiles"] = listed
    fake.handlers["AddEmbeddedFiles"] = lambda request: change(
        request, board_commands_pb2.AddEmbeddedFiles(), clear=False
    )
    fake.handlers["SetEmbeddedFiles"] = lambda request: change(
        request, board_commands_pb2.SetEmbeddedFiles(), clear=True
    )
    before = board.read_bytes()
    for name in ("a.pdf", "b.pdf"):
        (tmp_path / name).write_bytes(PDF)
    tools = Tools(tmp_path, allowed_roots=(tmp_path, board.parent))
    for name in ("a.pdf", "b.pdf"):
        args = {"file": str(board), "action": "add", "path": str(tmp_path / name)}
        done = await tools.ok(TOOL, **args)
        assert (done["source"], done["files"][-1]["sha256"]) == ("live", sha(PDF))
    done = await tools.ok(TOOL, file=str(board), action="remove", name="a.pdf")
    assert [f["name"] for f in done["files"]] == ["b.pdf"]
    patch = 6
    log = len(fake.log)
    error = await tools.fail(TOOL, file=str(board), action="remove", name="b.pdf")
    assert (error["kind"], error["reason"]) == ("not_permitted", "file_open_in_kicad")
    assert "SetEmbeddedFiles" not in fake.log[log:]
    assert board.read_bytes() == before


# Real KiCad -------------------------------------------------------------------------------------


@pytest.mark.kicad
async def test_scn_sc_inv_prj_007_kicad(kicad_tools: KiCadTools, tmp_path: Path) -> None:
    demo = write_demo(tmp_path / "demo", major=kicad_tools.major)
    pdf = tmp_path / "source.pdf"
    pdf.write_bytes(PDF)
    sheet, report = {"file": str(demo.schematic)}, tmp_path / "erc.rpt"
    await kicad_tools.ok(TOOL, **sheet, action="add", path=str(pdf), name="ds.pdf")
    for _ in range(2):
        text = kicad_tools.cli("sch", "erc", "-o", report, demo.schematic)
        assert report.exists()
        assert "Checksum error" not in text
        report.unlink()
        if (await kicad_tools.ok(TOOL, **sheet, action="list"))["files"]:
            await kicad_tools.ok(TOOL, **sheet, action="remove", name="ds.pdf")


@pytest.mark.kicad
async def test_scn_sc_inv_prj_008_closed_board(kicad_tools: KiCadTools, tmp_path: Path) -> None:
    demo = write_demo(tmp_path / "demo", major=kicad_tools.major)
    part, step = demo.folder / "part.step", tmp_path / "out.step"
    kicad_tools.cli("pcb", "export", "step", "--board-only", "-o", part, demo.board)
    set_models(demo.board, "${KIPRJMOD}/part.step")
    done = await kicad_tools.ok(
        TOOL, file=str(demo.board), action="embed_referenced", referenced_kinds=["model"]
    )
    assert [r["new"] for r in done["rewritten_references"]] == ["kicad-embed://part.step"]
    part.unlink()
    text = kicad_tools.cli("pcb", "export", "step", "-o", step, demo.board)
    assert "Could not add 3D model for R1" not in text
    assert "kicad-embed" not in text
    with_model = step.stat().st_size
    await kicad_tools.ok(TOOL, file=str(demo.board), action="remove", name="part.step")
    text = kicad_tools.cli("pcb", "export", "step", "-f", "-o", step, demo.board)
    assert "kicad-embed://part.step" in text
    assert step.stat().st_size < with_model - 5000


@pytest.mark.kicad
async def test_kicad_uses_embedded_fonts(kicad_tools: KiCadTools, tmp_path: Path) -> None:
    font = find_font("Georgia", bold=False, italic=False)
    if font is None:
        pytest.skip("the font Georgia is not installed")
    data = font.path.read_bytes()
    for codec in ("utf-16-be", "ascii"):  # a name that no installed font has
        data = data.replace("Georgia".encode(codec), "Qqorgia".encode(codec))
    (tmp_path / "q.ttf").write_bytes(data)
    demo = write_demo(tmp_path / "demo", major=kicad_tools.major)
    document = parse_file(demo.board)
    document.root.append(board_text("Qqorgia"))
    demo.board.write_bytes(document.to_bytes())
    plot = ("pcb", "export", "svg", "--mode-single", "-l", "F.Cu", "-o", tmp_path / "x.svg")
    assert "'Qqorgia' not found" in kicad_tools.cli(*plot, demo.board)
    done = await kicad_tools.ok(
        TOOL, file=str(demo.board), action="add", path=str(tmp_path / "q.ttf")
    )
    assert done["files"][0]["kind"] == "font"
    assert "not found" not in kicad_tools.cli(*plot, demo.board)


@pytest.mark.kicad
async def test_scn_sc_inv_prj_008_open_board(
    kicad_install: SandboxInstall, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """KiCad 9, and KiCad 10 before 10.0.7, cannot change the files of an open board."""
    major = int(kicad_install.version.split(".")[0])
    sandbox = KiCadSandbox(kicad_install, write_demo(tmp_path / "demo", major=major).board)
    try:
        sandbox.start()
    except SandboxUnavailable as exc:
        pytest.skip(str(exc))
    try:
        for name, value in sandbox.client_env.items():
            monkeypatch.setenv(name, value)
        board = sandbox.board
        tools = Tools(tmp_path, allowed_roots=(tmp_path, sandbox.project_dir))
        await until_ready(tools, board)
        before = board.read_bytes()
        (tmp_path / "a.pdf").write_bytes(PDF)
        add = {"file": str(board), "action": "add", "path": str(tmp_path / "a.pdf")}
        if tuple(map(int, kicad_install.version.split("."))) >= (10, 0, 7):
            done = await tools.ok(TOOL, **add)
            assert done["source"] == "live"
            assert done["files"][0]["sha256"] == sha(PDF)
            done = await tools.ok(TOOL, file=str(board), action="remove", name="a.pdf")
            assert done["files"] == []
        else:
            error = await tools.fail(TOOL, **add)
            assert (error["kind"], error["reason"]) == ("not_permitted", "file_open_in_kicad")
        error = await tools.fail(TOOL, file=str(board), action="embed_referenced")
        assert error["reason"] == "file_open_in_kicad"
        listed = await tools.ok(TOOL, file=str(board), action="list")
        assert (listed["source"], listed["files"]) == ("live", [])
        assert board.read_bytes() == before
    finally:
        sandbox.stop()
