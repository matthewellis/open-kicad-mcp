# SPDX-License-Identifier: Apache-2.0
"""list_design_blocks, save_design_block, place_design_block and update_design_block.

Every library is registered in a project table under tmp_path, and the user's global tables are
replaced by a private config folder.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

import pytest

from open_kicad_mcp.kicad.cli import CliRunner, Output
from open_kicad_mcp.kicad.documents import blank_board, new_uuid
from open_kicad_mcp.kicad.netlist import export_netlist
from open_kicad_mcp.kicad.schematic.hierarchy import node_property
from open_kicad_mcp.kicad.sexpr import Document, parse
from tests.helpers import Tools

from .builder import Design
from .conftest import KiCadTools

Json = dict[str, Any]


@pytest.fixture
def private_config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """No global design-block table of the user's: an empty private config folder."""
    for name in [n for n in os.environ if n.startswith("KICAD") and "CLI" not in n]:
        monkeypatch.delenv(name)
    config = tmp_path / "config"
    config.mkdir()
    monkeypatch.setenv("KICAD_CONFIG_HOME", str(config))
    monkeypatch.setenv("KICAD_DOCUMENTS_HOME", str(tmp_path / "documents"))
    return config


def register(project: Path, nickname: str = "blocks") -> Path:
    """A library folder in the project, registered in the project's table."""
    folder = project / f"{nickname}.kicad_blocks"
    folder.mkdir(parents=True, exist_ok=True)
    (project / "design-block-lib-table").write_text(
        "(design_block_lib_table\n  (version 7)\n"
        f'  (lib (name "{nickname}")(type "KiCad")(uri "${{KIPRJMOD}}/{nickname}.kicad_blocks")'
        '(options "")(descr ""))\n)\n'
    )
    return folder


class Source:
    """R1 and R2 joined by the labelled wire MID; R2 also has a wire that leaves the block."""

    def __init__(self, folder: Path, major: int = 10) -> None:
        design = Design(folder, major=major, name="src")
        root = design.root
        self.r1 = root.symbol("R", "R1", (50.8, 50.8))
        self.r2 = root.symbol("R", "R2", (50.8, 63.5))
        self.mid = root.wire((50.8, 54.61), (50.8, 59.69))
        self.label = root.label("MID", (50.8, 57.15))
        self.out = root.wire((50.8, 67.31), (50.8, 80.01))
        self.root = design.write()
        self.folder = folder
        self.library = register(folder)

    def with_footprints(self, lib_id: str = "R:R_0603") -> None:
        """Give R1 and R2 a Footprint field, as a sync needs."""
        document = parse(self.root.read_bytes())
        for symbol in document.root.find_all("symbol"):
            if symbol.find("lib_id") is None:
                continue
            value = next(p for p in symbol.find_all("property") if p.get(0) == "Value")
            symbol.insert_after(
                value,
                parse(
                    f'(property "Footprint" "{lib_id}" (at 0 0 0) '
                    "(hide yes) (effects (font (size 1.27 1.27))))"
                ).root,
            )
        self.root.write_bytes(document.to_bytes())


async def save(tools: Tools, src: Source, name: str = "pair", **extra: Any) -> Json:
    arguments: Json = {
        "project": str(src.folder),
        "library": "blocks",
        "name": name,
        "source": {
            "schematic": str(src.root),
            "references": ["R1", "R2"],
            "uuids": [src.mid, src.label],
        },
        "description": "Two resistors in series",
        "keywords": "divider series",
        "fields": {"Purpose": "test"},
        **extra,
    }
    return await tools.ok("save_design_block", **arguments)


def target(folder: Path, major: int = 10) -> Path:
    root = Design(folder, major=major, name="dst").write()
    register(folder)
    return root


def copy_block(src: Source, folder: Path, name: str = "pair") -> None:
    """Make the block of ``src`` visible to another project too."""
    library = register(folder)
    block = src.library / f"{name}.kicad_block"
    dest = library / block.name
    dest.mkdir()
    for file in block.iterdir():
        (dest / file.name).write_bytes(file.read_bytes())


def symbols(path: Path) -> list[Any]:
    return list(parse(path.read_bytes()).root.find_all("symbol"))


def references(path: Path) -> list[str]:
    return sorted(node_property(s, "Reference") for s in symbols(path))


# Saving and listing -----------------------------------------------------------------------------


async def test_save_list_and_conflict(tools: Tools, tmp_path: Path, private_config: Path) -> None:
    """SC-INV-SCH-023 and the schematic half of SC-INV-SCH-024."""
    src = Source(tmp_path / "src")
    body = await save(tools, src)
    block = src.library / "pair.kicad_block"
    assert body["id"] == "blocks:pair"
    assert body["path"] == str(block)
    assert body["symbol_count"] == 2
    assert not body["has_board"]
    assert sorted(Path(p).name for p in body["files_written"]) == ["pair.json", "pair.kicad_sch"]
    warnings = [w["code"] for w in body["warnings"]]
    assert "dangling_selection" in warnings
    meta = json.loads((block / "pair.json").read_text())
    assert meta == {
        "description": "Two resistors in series",
        "keywords": "divider series",
        "fields": {"Purpose": "test"},
    }
    sheet = parse((block / "pair.kicad_sch").read_bytes()).root
    assert sorted(node_property(s, "Reference") for s in sheet.find_all("symbol")) == ["R1", "R2"]
    assert len(list(sheet.find_all("wire"))) == 1
    assert sheet.find("label") is not None
    assert sheet.find("lib_symbols").find("symbol").get(0) == "lib:R"  # type: ignore[union-attr]
    path = f"/{sheet.value_of('uuid')}"
    for symbol in sheet.find_all("symbol"):
        entry = symbol.find("instances").find("project").find("path")  # type: ignore[union-attr]
        assert entry.get(0) == path  # type: ignore[union-attr]

    again = await tools.fail(
        "save_design_block",
        project=str(src.folder),
        library="blocks",
        name="pair",
        source={"schematic": str(src.root), "references": ["R1"]},
    )
    assert again["kind"] == "conflict"
    assert again["reason"] == "block_exists"

    await save(tools, src, name="led", source={"schematic": str(src.root), "references": ["R1"]})
    listed = await tools.ok("list_design_blocks", project=str(src.folder))
    assert [b["id"] for b in listed["blocks"]] == ["blocks:led", "blocks:pair"]
    pair = listed["blocks"][1]
    assert pair["symbol_count"] == 2
    assert pair["has_schematic"]
    assert not pair["has_board"]
    assert pair["fields"] == {"Purpose": "test"}
    assert pair["keywords"] == "divider series"
    assert listed["libraries"] == [
        {
            "nickname": "blocks",
            "uri": "${KIPRJMOD}/blocks.kicad_blocks",
            "scope": "project",
            "status": "ok",
        }
    ]
    queried = await tools.ok("list_design_blocks", project=str(src.folder), query="series")
    assert [b["name"] for b in queried["blocks"]] == ["led", "pair"]
    queried = await tools.ok("list_design_blocks", project=str(src.folder), query="pai")
    assert [b["name"] for b in queried["blocks"]] == ["pair"]
    limited = await tools.ok("list_design_blocks", project=str(src.folder), limit=1)
    assert limited["truncated"]
    assert len(limited["blocks"]) == 1
    none = await tools.ok("list_design_blocks")
    assert none["blocks"] == []
    assert none["libraries"] == []
    missing = await tools.fail("list_design_blocks", project=str(src.folder), library="nope")
    assert missing["kind"] == "not_found"


async def test_save_refusals(tools: Tools, tmp_path: Path, private_config: Path) -> None:
    src = Source(tmp_path / "src", major=9)
    bad = await tools.fail(
        "save_design_block",
        project=str(src.folder),
        library="blocks",
        name="a/b",
        source={"schematic": str(src.root), "references": ["R1"]},
    )
    assert bad["reason"] == "bad_name"
    empty = await tools.fail(
        "save_design_block",
        project=str(src.folder),
        library="blocks",
        name="x",
        source={"schematic": str(src.root), "region": {"x1": 0, "y1": 0, "x2": 1, "y2": 1}},
    )
    assert empty["reason"] == "empty_selection"
    board = src.folder / "src.kicad_pcb"
    board.write_bytes(Document(blank_board(major=9).root).to_bytes())
    refused = await tools.fail(
        "save_design_block",
        project=str(src.folder),
        library="blocks",
        name="x",
        source={"schematic": str(src.root), "references": ["R1"]},
        board={"board": str(board)},
    )
    assert refused["kind"] == "unsupported_capability"
    assert refused["capability"] == "fmt_design_block_pcb"
    assert not (src.library / "x.kicad_block").exists()
    unknown = await tools.fail(
        "save_design_block",
        project=str(src.folder),
        library="nope",
        name="x",
        source={"schematic": str(src.root), "references": ["R1"]},
    )
    assert unknown["kind"] == "not_found"


# Placing ---------------------------------------------------------------------------------------


async def test_place_inline_repeated(tools: Tools, tmp_path: Path, private_config: Path) -> None:
    src = Source(tmp_path / "src")
    await save(tools, src)
    root = target(tmp_path / "dst")
    copy_block(src, tmp_path / "dst")
    plan = await tools.ok(
        "place_design_block",
        block="blocks:pair",
        schematic=str(root),
        x=100,
        y=100,
        repeat={"count": 2, "dx": 20},
        annotation="increment",
    )
    assert plan["dry_run"]
    assert not plan["changed"]
    assert references(root) == []
    planned = sorted(p["reference"] for p in plan["plan"] if p["kind"] == "symbol")
    assert planned == ["R1", "R2", "R3", "R4"]
    stale = await tools.fail(
        "place_design_block",
        block="blocks:pair",
        schematic=str(root),
        x=100,
        y=100,
        repeat={"count": 2, "dx": 20},
        annotation="increment",
        dry_run=False,
        expected_plan_revision="p1:0",
    )
    assert stale["kind"] == "stale_target"
    body = await tools.ok(
        "place_design_block",
        block="blocks:pair",
        schematic=str(root),
        x=100,
        y=100,
        repeat={"count": 2, "dx": 20},
        annotation="increment",
        dry_run=False,
        expected_plan_revision=plan["plan_revision"],
    )
    assert body["changed"]
    assert body["plan_revision"] == plan["plan_revision"]
    assert references(root) == ["R1", "R2", "R3", "R4"]
    xs = sorted({s.find("at").get_float(0) for s in symbols(root)})  # type: ignore[union-attr]
    assert xs[1] - xs[0] == pytest.approx(20.32)
    assert body["group"] is None


async def test_place_as_sheet(tools: Tools, tmp_path: Path, private_config: Path) -> None:
    src = Source(tmp_path / "src")
    await save(tools, src)
    root = target(tmp_path / "dst")
    copy_block(src, tmp_path / "dst")
    body = await tools.ok(
        "place_design_block",
        block="blocks:pair",
        schematic=str(root),
        mode="sheet",
        x=50.8,
        y=50.8,
        dry_run=False,
    )
    child = tmp_path / "dst" / "pair.kicad_sch"
    assert body["sheet"]["file"] == str(child)
    assert body["sheet"]["names"] == ["pair"]
    box = next(parse(root.read_bytes()).root.find_all("sheet"))
    assert node_property(box, "Sheetfile") == "pair.kicad_sch"
    assert node_property(box, "Purpose") == "test"
    sheet = parse(child.read_bytes()).root
    parent = parse(root.read_bytes()).root.value_of("uuid")
    for symbol in sheet.find_all("symbol"):
        entry = symbol.find("instances").find("project").find("path")  # type: ignore[union-attr]
        assert entry.get(0) == f"/{parent}/{box.value_of('uuid')}"  # type: ignore[union-attr]
        assert entry.value_of("reference") == "R?"  # type: ignore[union-attr]
    again = await tools.fail(
        "place_design_block",
        block="blocks:pair",
        schematic=str(root),
        mode="sheet",
        x=50.8,
        y=101.6,
        dry_run=False,
    )
    assert again["reason"] == "target_exists"


async def test_linked_place_and_update(tools: Tools, tmp_path: Path, private_config: Path) -> None:
    """SC-INV-SCH-027 on files: the library block gains a part; placements follow it."""
    src = Source(tmp_path / "src")
    await save(tools, src)
    root = target(tmp_path / "dst")
    copy_block(src, tmp_path / "dst")
    placed = await tools.ok(
        "place_design_block",
        block="blocks:pair",
        schematic=str(root),
        x=100,
        y=100,
        annotation="increment",
        linked=True,
        dry_run=False,
    )
    group_uuid = placed["group"][0]
    group = next(parse(root.read_bytes()).root.find_all("group"))
    assert group.value_of("lib_id") == "blocks:pair"
    assert group.value_of("uuid") == group_uuid
    assert len(group.find("members").atoms()) == 4  # type: ignore[union-attr]
    # The user renumbers R2 to R7 on the sheet; then the library block gains R3.
    text = root.read_text().replace('"R2"', '"R7"')
    root.write_text(text)
    block = tmp_path / "dst" / "blocks.kicad_blocks" / "pair.kicad_block" / "pair.kicad_sch"
    extra = Design(tmp_path / "scratch", name="x")
    extra.root.symbol("R", "R3", (76.2, 63.5))
    extra_root = extra.write()
    added = next(parse(extra_root.read_bytes()).root.find_all("symbol"))
    sheet = parse(block.read_bytes())
    sheet.root.insert_before(sheet.root.find("sheet_instances"), added.copy())  # type: ignore[arg-type]
    block.write_bytes(sheet.to_bytes())

    plan = await tools.ok(
        "update_design_block",
        action="update_instances",
        block="blocks:pair",
        project=str(tmp_path / "dst"),
    )
    assert plan["dry_run"]
    assert len(plan["plan"]) == 1
    step = plan["plan"][0]
    assert sorted(step["kept"]) == ["R1", "R7"]
    assert step["added"] == ["R3"]
    assert step["removed"] == []
    assert step["wires_changed"] == 0
    body = await tools.ok(
        "update_design_block",
        action="update_instances",
        block="blocks:pair",
        project=str(tmp_path / "dst"),
        dry_run=False,
        expected_plan_revision=plan["plan_revision"],
    )
    assert body["changed"]
    assert references(root) == ["R1", "R2", "R7"]
    group = next(parse(root.read_bytes()).root.find_all("group"))
    assert group.value_of("uuid") == group_uuid
    assert len(group.find("members").atoms()) == 5  # type: ignore[union-attr]

    saved = await tools.ok(
        "update_design_block",
        action="save_from_selection",
        block="blocks:pair",
        project=str(tmp_path / "dst"),
        source={"schematic": str(root), "group": group_uuid},
        dry_run=False,
    )
    assert saved["changed"]
    meta = json.loads((block.parent / "pair.json").read_text())
    assert meta["fields"] == {"Purpose": "test"}
    assert sorted(node_property(s, "Reference") for s in symbols(block)) == ["R1", "R2", "R7"]


async def test_linked_needs_kicad_10(tools: Tools, tmp_path: Path, private_config: Path) -> None:
    src = Source(tmp_path / "src", major=9)
    await save(tools, src)
    root = target(tmp_path / "dst", major=9)
    copy_block(src, tmp_path / "dst")
    refused = await tools.fail(
        "place_design_block", block="blocks:pair", schematic=str(root), x=0, y=0, linked=True
    )
    assert refused["capability"] == "fmt_groups_sch"
    missing = await tools.fail(
        "place_design_block", block="blocks:nope", schematic=str(root), x=0, y=0
    )
    assert missing["kind"] == "not_found"


# The board half --------------------------------------------------------------------------------


def _footprint(reference: str, symbol: str, at: tuple[float, float], nets: tuple[str, str]) -> str:
    pads = "".join(
        f'(pad "{n}" smd rect (at {x} 0) (size 0.8 0.9) (layers "F.Cu" "F.Paste" "F.Mask") '
        f'(net "{net}") (uuid "{new_uuid()}"))'
        for n, x, net in (("1", -0.8, nets[0]), ("2", 0.8, nets[1]))
    )
    texts = "".join(
        f'(property "{k}" "{v}" (at 0 {dy}) (layer "{layer}") (uuid "{new_uuid()}") '
        "(effects (font (size 1 1) (thickness 0.15))))"
        for k, v, dy, layer in (
            ("Reference", reference, -1.5, "F.SilkS"),
            ("Value", "R", 1.5, "F.Fab"),
        )
    )
    return (
        f'(footprint "R:R_0603" (layer "F.Cu") (uuid "{new_uuid()}") (at {at[0]} {at[1]}) '
        f'{texts} (path "/{symbol}") (attr smd) {pads})'
    )


def source_board(src: Source) -> Path:
    document = blank_board(major=10)
    items = [
        _footprint("R1", src.r1, (100, 100), ("IN", "MID")),
        _footprint("R2", src.r2, (105, 100), ("MID", "OUT")),
        _footprint("R9", new_uuid(), (110, 100), ("OUT", "GND")),
        (
            f'(segment (start 100.8 100) (end 104.2 100) (width 0.25) (layer "F.Cu") (net "MID") '
            f'(uuid "{new_uuid()}"))'
        ),
        (
            f'(segment (start 105.8 100) (end 109.2 100) (width 0.25) (layer "F.Cu") (net "OUT") '
            f'(uuid "{new_uuid()}"))'
        ),
    ]
    for item in items:
        document.root.insert_before(document.root.find("embedded_fonts"), parse(item).root)  # type: ignore[arg-type]
    path = src.folder / "src.kicad_pcb"
    path.write_bytes(document.to_bytes())
    return path


async def test_board_save(tools: Tools, tmp_path: Path, private_config: Path) -> None:
    """SC-INV-SCH-024: the board half keeps the footprints and the copper between them."""
    src = Source(tmp_path / "src")
    board = source_board(src)
    body = await save(tools, src, board={"board": str(board)})
    assert body["has_board"]
    assert body["footprint_count"] == 2
    block_board = parse((src.library / "pair.kicad_block" / "pair.kicad_pcb").read_bytes()).root
    footprints = list(block_board.find_all("footprint"))
    assert sorted(f.value_of("path") for f in footprints) == sorted(  # type: ignore[type-var]
        [f"/{src.r1}", f"/{src.r2}"]
    )
    segments = list(block_board.find_all("segment"))
    assert [s.find("net").get(0) for s in segments] == ["MID"]  # type: ignore[union-attr]


async def test_board_needs_both_place_coordinates(
    tools: Tools, tmp_path: Path, private_config: Path
) -> None:
    src = Source(tmp_path / "src")
    await save(tools, src, board={"board": str(source_board(src))})
    root = target(tmp_path / "dst")
    copy_block(src, tmp_path / "dst")
    pcb = tmp_path / "dst" / "dst.kicad_pcb"
    pcb.write_bytes(blank_board(major=10).to_bytes())
    error = await tools.fail(
        "place_design_block",
        block="blocks:pair",
        schematic=str(root),
        x=100,
        y=100,
        board=str(pcb),
        board_mode="place",
        board_x=50,
        dry_run=False,
    )
    assert error["reason"] == "missing_argument"
    assert references(root) == []


# KiCad reads what was written ------------------------------------------------------------------


@pytest.mark.kicad
async def test_kicad_loads_blocks_and_placements(kicad_tools: KiCadTools, tmp_path: Path) -> None:
    """SC-INV-SCH-025: inline twice and as a sheet; KiCad's netlist has every part."""
    major = kicad_tools.major
    src = Source(tmp_path / "src", major=major)
    await save(kicad_tools, src)
    runner = CliRunner(str(kicad_tools.server.settings.kicad_cli), timeout_s=90)
    block = src.library / "pair.kicad_block" / "pair.kicad_sch"
    own = await export_netlist(runner, block)
    assert sorted(c.reference for c in own.components) == ["R1", "R2"]

    root = target(tmp_path / "dst", major=major)
    copy_block(src, tmp_path / "dst")
    await kicad_tools.ok(
        "place_design_block",
        block="blocks:pair",
        schematic=str(root),
        x=100,
        y=100,
        repeat={"count": 2, "dx": 20},
        annotation="increment",
        linked=major >= 10,
        dry_run=False,
    )
    await kicad_tools.ok(
        "place_design_block",
        block="blocks:pair",
        schematic=str(root),
        mode="sheet",
        x=50.8,
        y=50.8,
        annotation="increment",
        dry_run=False,
    )
    netlist = await export_netlist(runner, root)
    assert sorted(c.reference for c in netlist.components) == [
        "R1",
        "R2",
        "R3",
        "R4",
        "R5",
        "R6",
    ]
    mids = sorted(n.name for n in netlist.nets if n.name.endswith("MID"))
    assert mids == ["/MID", "/pair/MID"]
    out = Output("erc.json")
    result = await runner.run(["sch", "erc", "--format", "json", "-o", out, root])
    assert out.name in result.contents


async def _board_world(tools: KiCadTools, tmp_path: Path) -> tuple[Source, Path, Path]:
    """KiCad 10 files: a design block with a layout needs KiCad 10.

    Its refusal on KiCad 9 is in test_save_refusals.
    """
    src = Source(tmp_path / "src")
    src.with_footprints()
    await save(tools, src, board={"board": str(source_board(src))})
    root = target(tmp_path / "dst")
    copy_block(src, tmp_path / "dst")
    pcb = tmp_path / "dst" / "dst.kicad_pcb"
    pcb.write_bytes(blank_board(major=10).to_bytes())
    if tools.major < 10:
        # The older kicad-cli cannot read the KiCad 10 schematic, and says so.
        error = await tools.fail(
            "place_design_block", block="blocks:pair", schematic=str(root), x=100, y=100,
            board=str(pcb), board_mode="place", board_x=50, board_y=60, dry_run=False,
        )  # fmt: skip
        assert (error["kind"], error["capability"]) == ("unsupported_capability", "file_format")
        pytest.skip("design blocks with a layout need KiCad 10")
    return src, root, pcb


def _positions(pcb: Path) -> dict[str, tuple[float, float]]:
    found = {}
    for footprint in parse(pcb.read_bytes()).root.find_all("footprint"):
        at = footprint.find("at")
        assert at is not None
        found[node_property(footprint, "Reference")] = (at.get_float(0), at.get_float(1))
    return found  # type: ignore[return-value]


async def _svg(tools: KiCadTools, path: Path) -> None:
    runner = CliRunner(str(tools.server.settings.kicad_cli), timeout_s=90)
    out = Output("b.svg")
    result = await runner.run(
        ["pcb", "export", "svg", "--layers", "F.Cu", "--mode-single", "-o", out, path]
    )
    assert out.name in result.contents
    assert b"<path" in result.contents[out.name]


@pytest.mark.kicad
async def test_kicad_board_place(kicad_tools: KiCadTools, tmp_path: Path) -> None:
    """SC-INV-SCH-026, board_mode place: the schematic and board change as one transaction."""
    src, root, pcb = await _board_world(kicad_tools, tmp_path)
    placed = await kicad_tools.ok(
        "place_design_block",
        block="blocks:pair",
        schematic=str(root),
        x=100,
        y=100,
        annotation="increment",
        board=str(pcb),
        board_mode="place",
        board_x=50,
        board_y=60,
        dry_run=False,
    )
    assert placed["tracks_added"] == 1
    assert str(pcb) in placed["revisions"]
    assert _positions(pcb) == {"R1": (50.0, 60.0), "R2": (55.0, 60.0)}
    after = parse(pcb.read_bytes()).root
    new_symbols = {s.value_of("uuid"): node_property(s, "Reference") for s in symbols(root)}
    for footprint in after.find_all("footprint"):
        symbol = (footprint.value_of("path") or "").lstrip("/")
        assert new_symbols[symbol] == node_property(footprint, "Reference")
    segment = after.find("segment")
    assert segment is not None
    assert segment.find("net").get(0) == "/MID"  # type: ignore[union-attr]
    assert segment.find("start").get_float(0) == pytest.approx(50.8)  # type: ignore[union-attr]
    for path in (src.library / "pair.kicad_block" / "pair.kicad_pcb", pcb):
        await _svg(kicad_tools, path)


@pytest.mark.kicad
async def test_kicad_board_apply_layout(kicad_tools: KiCadTools, tmp_path: Path) -> None:
    """F-PCB-DB-002: the sync brings the footprints, then the block's layout arranges them."""
    _, root, pcb = await _board_world(kicad_tools, tmp_path)
    plan = await kicad_tools.ok(
        "place_design_block",
        block="blocks:pair",
        schematic=str(root),
        x=100,
        y=100,
        annotation="increment",
        board=str(pcb),
        board_x=20,
        board_y=30,
    )
    assert plan["dry_run"]
    assert plan["footprints_added"] == 2
    assert _positions(pcb) == {}
    body = await kicad_tools.ok(
        "place_design_block",
        block="blocks:pair",
        schematic=str(root),
        x=100,
        y=100,
        annotation="increment",
        board=str(pcb),
        board_x=20,
        board_y=30,
        dry_run=False,
        expected_plan_revision=plan["plan_revision"],
    )
    assert body["footprints_added"] == 2
    assert body["tracks_added"] == 1
    assert _positions(pcb) == {"R1": (20.0, 30.0), "R2": (25.0, 30.0)}
    after = parse(pcb.read_bytes()).root
    nets = {
        node_property(f, "Reference"): [p.find("net").get(0) for p in f.find_all("pad")]  # type: ignore[union-attr]
        for f in after.find_all("footprint")
    }
    assert nets["R1"][1] == "/MID"
    assert nets["R2"][0] == "/MID"
    assert after.find("segment").find("net").get(0) == "/MID"  # type: ignore[union-attr]
    await _svg(kicad_tools, pcb)


@pytest.mark.kicad
async def test_kicad_board_changed_meanwhile(
    kicad_tools: KiCadTools, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The board is written only if its bytes are still those the plan was made from."""
    from open_kicad_mcp.tools.schematic.design_blocks import placing

    _, root, pcb = await _board_world(kicad_tools, tmp_path)
    before = root.read_bytes()
    original = placing.planned_netlist

    def meddle(*args: Any) -> Any:
        found = original(*args)
        pcb.write_bytes(pcb.read_bytes() + b"\n")
        return found

    monkeypatch.setattr(placing, "planned_netlist", meddle)
    error = await kicad_tools.fail(
        "place_design_block",
        block="blocks:pair",
        schematic=str(root),
        x=100,
        y=100,
        annotation="increment",
        board=str(pcb),
        board_x=20,
        board_y=30,
        dry_run=False,
    )
    assert error["kind"] == "conflict", error
    assert root.read_bytes() == before
    assert _positions(pcb) == {}
