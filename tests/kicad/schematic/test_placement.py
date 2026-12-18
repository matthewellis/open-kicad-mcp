# SPDX-License-Identifier: Apache-2.0
"""Embedding, designators and new symbols, also checked by KiCad."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from open_kicad_mcp.errors import ErrorKind, OkmError
from open_kicad_mcp.kicad.cli import CliRunner, run_erc
from open_kicad_mcp.kicad.documents import LibTableRow, blank_schematic, library_table
from open_kicad_mcp.kicad.formats import FileType
from open_kicad_mcp.kicad.libraries import share_of
from open_kicad_mcp.kicad.netlist import export_netlist
from open_kicad_mcp.kicad.sandbox import SandboxInstall
from open_kicad_mcp.kicad.schematic import mm, read_symbols
from open_kicad_mcp.kicad.schematic.edit import SheetEdit, SheetResult, edit_schematic
from open_kicad_mcp.kicad.schematic.embedding import body_styles, embedded, unit_count
from open_kicad_mcp.kicad.schematic.instances import Numbers, instance_entries, split_reference
from open_kicad_mcp.kicad.schematic.placement import NewSymbol, Placer, snap_point
from open_kicad_mcp.kicad.sexpr import Node, build, sym
from tests.kicad.board_fakes import context
from tests.tools.schematic.builder import Design, write_library

from .oracle import assert_same_nets

NAMES = ["R", "ASYM", "OPAMP2", "SHARED", "GND", "PWR_FLAG"]


@pytest.fixture(autouse=True)
def _private_config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("KICAD_CONFIG_HOME", str(tmp_path / "config"))


async def place(path: Path, *new: NewSymbol, cli: Path | str = "none") -> SheetResult[list[Node]]:
    ctx = context(path.parent)
    ctx.kicad.settings = replace(ctx.settings, kicad_cli=Path(cli))

    def plan(edit: SheetEdit) -> list[Node]:
        placer = Placer(edit)
        return [placer.place(n) for n in new]

    return await edit_schematic(ctx, str(path), plan)


async def refused(path: Path, *new: NewSymbol) -> OkmError:
    before = path.read_bytes()
    with pytest.raises(OkmError) as caught:
        await place(path, *new)
    assert path.read_bytes() == before
    return caught.value


def refs(symbol: Node) -> list[str | None]:
    return [node.value_of("reference") for _, node in instance_entries(symbol, "p")]


def test_numbers() -> None:
    assert split_reference("R12") == ("R", "12")
    assert split_reference("U?") == ("U", "")
    numbers = Numbers(["R1", "R3", "#PWR02", "C?"])
    assert [numbers.next("R") for _ in range(3)] == ["R2", "R4", "R5"]
    assert [numbers.next("#PWR") for _ in range(2)] == ["#PWR01", "#PWR03"]
    assert numbers.next("C", start=10) == "C10"


@pytest.mark.parametrize("major", [9, 10])
async def test_written_form(tmp_path: Path, major: int) -> None:
    path = Design(tmp_path, major=major).write()
    write_library(tmp_path, NAMES)
    at = snap_point(100.1, 50)
    new = NewSymbol("lib:R", at, "R1", "10k", "L:F", {"MPN": "X"}, 90, "x")
    result = await place(path, new, replace(new, reference="R2"))
    symbols = list(result.root.find_all("symbol"))
    assert [refs(s) for s in symbols] == [["R1"], ["R2"]]
    first = symbols[0]
    assert [a.value for a in first.find("at").atoms()] == ["100.33", "49.53", "90"]  # type: ignore[union-attr]
    modern = major == 10
    assert (first.find("in_pos_files") is not None) is modern
    assert (first.find("body_style") is not None) is modern
    fields = {p.get(0): p for p in first.find_all("property")}
    assert {k: p.get(1) for k, p in fields.items()} == {
        "Reference": "R1",
        "Value": "10k",
        "Footprint": "L:F",
        "Datasheet": "",
        "Description": "",
        "MPN": "X",
    }
    hidden = fields["MPN"] if modern else fields["MPN"].find("effects")
    assert hidden is not None
    assert hidden.value_of("hide") == "yes"
    library = result.root.find("lib_symbols")
    assert library is not None
    assert len(list(library.find_all("symbol"))) == 1
    assert result.root.value_of("version") == blank_schematic(major=major).root.value_of("version")


def derived(name: str, parent: str, **properties: str) -> Node:
    node = build("symbol", name, build("extends", parent), build("in_bom", sym("no")))
    for key, value in properties.items():
        node.append(build("property", key, value, build("at", 0, 0, 0)))
    return node


async def test_derived_symbol_is_flattened(tmp_path: Path) -> None:
    path = Design(tmp_path).write()
    library = write_library(tmp_path, NAMES)
    tail = library.read_text().rstrip().removesuffix(")")
    from open_kicad_mcp.kicad.sexpr import Document

    chain = [
        derived("CHILD", "ASYM", Value="CHILD", Extra="1"),
        derived("LEAF", "CHILD", Value="L"),
    ]
    chain += [derived("ORPHAN", "NONE", Value="O"), derived("LOOP", "LOOP", Value="O")]
    body = "".join(Document(n).to_bytes().decode() for n in chain)
    library.write_text(f"{tail}{body})\n")
    result = await place(path, NewSymbol("lib:LEAF", (0, 0), "U1"))
    found = embedded(result.root, "lib:LEAF")
    assert found is not None
    assert found.find("extends") is None
    assert [b.get(0) for b in found.find_all("symbol")] == ["LEAF_1_1"]
    assert {p.get(0): p.get(1) for p in found.find_all("property")} == {
        "Reference": "A",
        "Value": "L",
        "Extra": "1",
    }
    symbol = read_symbols(result.root)[0]
    assert [p.number for p in symbol.pins] == ["1", "2", "3", "4"]
    assert symbol.node.value_of("in_bom") == "no"
    for name, parent in (("ORPHAN", "NONE"), ("LOOP", "LOOP")):
        error = await refused(path, NewSymbol(f"lib:{name}", (0, 0)))
        assert (error.kind, error.fields["what"]) == (ErrorKind.NOT_FOUND, "parent_symbol")
        assert error.fields["name"] == parent


async def test_refusals(tmp_path: Path) -> None:
    path = Design(tmp_path).write()
    write_library(tmp_path, NAMES)
    for lib_id, kind, what in (
        ("Nope:Nada", ErrorKind.NOT_FOUND, "symbol_library"),
        ("lib:ASYN", ErrorKind.NOT_FOUND, "symbol"),
        ("R", ErrorKind.INVALID_ARGUMENT, None),
    ):
        error = await refused(path, NewSymbol(lib_id, (0, 0)))
        assert (error.kind, error.fields.get("what")) == (kind, what)
    error = await refused(path, NewSymbol("lib:OPAMP2", (0, 0), unit=7))
    assert "1..3" in error.message
    assert "1..1" in (await refused(path, NewSymbol("lib:R", (0, 0), body_style=2))).message


async def test_sheet_used_twice_and_power_numbers(tmp_path: Path) -> None:
    design = Design(tmp_path)
    child = design.sheet("child.kicad_sch")
    design.root.box("A", child, (100, 100))
    design.root.box("B", child, (150, 100), page="3")
    design.root.symbol("R", "R1", (50.8, 50.8))
    child.symbol("OPAMP2", ("U1", "U7"), (50.8, 50.8))
    child.symbol("GND", ("#PWR01", "#PWR02"), (50.8, 101.6))
    root = design.write()
    write_library(tmp_path, NAMES)
    result = await place(
        child.path,
        NewSymbol("lib:R", (0, 0), "R5"),
        NewSymbol("lib:R", (0, 0)),
        NewSymbol("lib:OPAMP2", (0, 0), "U1", unit=2),
        NewSymbol("lib:GND", (0, 0)),
    )
    placed = list(result.root.find_all("symbol"))[2:]
    assert [refs(s) for s in placed] == [
        ["R5", "R2"],
        ["R?", "R?"],
        ["U1", "U7"],
        ["#PWR03", "#PWR04"],
    ]
    on_root = await place(root, NewSymbol("lib:GND", (0, 0)), NewSymbol("lib:PWR_FLAG", (0, 0)))
    assert [refs(s) for s in on_root.root.find_all("symbol")][1:] == [["#PWR05"], ["#FLG01"]]


async def test_ownership_and_stale_instances(tmp_path: Path) -> None:
    root = Design(tmp_path).write()
    write_library(tmp_path, NAMES)
    loose = tmp_path / "loose.kicad_sch"
    loose.write_bytes(blank_schematic().to_bytes())
    error = await refused(loose, NewSymbol("lib:R", (0, 0)))
    assert (error.kind, error.reason) == (ErrorKind.CONFLICT, "no_unique_project_owner")
    assert error.fields["candidates"] == [str(root)]
    await place(root, NewSymbol("lib:R", (0, 0), "R1"))
    root.write_text(
        root.read_text().replace('(path "/', '(path "/x', 2).replace('(path "/x"', '(path "/"')
    )
    error = await refused(root, NewSymbol("lib:R", (0, 0)))
    assert (error.kind, error.reason) == (ErrorKind.STALE_TARGET, "stale_instance_metadata")
    assert error.fields["symbols"][0]["reference"] == "R1"
    assert error.fields["symbols"][0]["observed_paths"][0].startswith("/x")


def stock(major: int) -> Sequence[dict[str, Any]]:
    """KiCad's own symbols: plain, derived, with several units, with a second body style."""
    return [
        {"lib_id": "Device:R", "reference": "R"},
        {"lib_id": "Device:C_Polarized", "reference": "C"},
        {"lib_id": "Amplifier_Operational:LM358", "reference": "U", "unit": 2},
        {"lib_id": "Amplifier_Operational:OPA333xxD", "reference": "U"},
        {"lib_id": "74xx:74LS00", "reference": "U", "unit": 3, "body_style": 2},
        {"lib_id": "Transistor_FET:BSS138", "reference": "Q"},
        {"lib_id": "Connector:USB_C_Receptacle_USB2.0_16P", "reference": "J"},
    ]


@pytest.mark.kicad
@pytest.mark.parametrize("file_major", [9, 10])
async def test_kicad_agrees_about_placed_stock_symbols(
    kicad_install: SandboxInstall, runner: CliRunner, major: int, tmp_path: Path, file_major: int
) -> None:
    """Every orientation of symbols from the installed libraries, with a label on each pin."""
    if file_major > major:
        pytest.skip("KiCad 9 cannot read KiCad 10 files")
    path = Design(tmp_path, major=file_major).write()
    # With its libraries known, KiCad's rule check compares them with what we embedded.
    symbols = share_of(str(kicad_install.cli)) / "symbols"
    names = {str(item["lib_id"]).partition(":")[0] for item in stock(major)} | {"power"}
    rows = [LibTableRow(n, str(symbols / f"{n}.kicad_sym")) for n in sorted(names)]
    table = library_table(FileType.SYMBOL_LIB_TABLE, rows)
    (tmp_path / "sym-lib-table").write_bytes(table.to_bytes())
    new: list[NewSymbol] = []
    for rotation in (0, 90, 180, 270):
        for mirror in ("none", "x", "y"):
            for item in stock(major):
                at = snap_point(50 + 60 * (len(new) % 12), 50 + 60 * (len(new) // 12))
                spec = {**item, "reference": f"{item['reference']}{len(new) + 1}"}
                new.append(NewSymbol(at=at, rotation=rotation, mirror=mirror, **spec))
    new += [
        NewSymbol(f"power:{name}", snap_point(x, 600), mirror="x")
        for name, x in (("GND", 50), ("+3V3", 60))
    ]
    await place(path, *new, cli=kicad_install.cli)

    def label_pins(edit: SheetEdit) -> None:
        points = {
            p.at: None
            for s in read_symbols(edit.root)
            if not s.is_power
            for p in s.pins
            if p.type != "no_connect"
        }
        for i, (x, y) in enumerate(points):
            effects = build("effects", build("font", build("size", 1.27, 1.27)))
            edit.add(build("label", f"N{i}", build("at", mm(x), mm(y), 0), effects))

    await edit_schematic(context(tmp_path), str(path), label_pins, allow_net_merge=True)
    await assert_same_nets(runner, path)
    netlist = await export_netlist(runner, path)
    assert {c.reference for c in netlist.components} == {n.reference for n in new if n.reference}
    report, _ = await run_erc(runner, path)
    kinds = {v.rule for v in report.violations}
    assert not kinds & {"lib_symbol_mismatch", "lib_symbol_issues", "duplicate_reference"}


def test_units_and_styles() -> None:
    node = build("symbol", "X", build("symbol", "X_2_1"), build("symbol", "X_1_2"))
    assert (unit_count(node), body_styles(node)) == (2, ["1", "2"])
    node.append(build("body_styles", "A", "B", "C"))
    assert body_styles(node) == ["A", "B", "C"]
