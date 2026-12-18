# SPDX-License-Identifier: Apache-2.0
"""Numbering designators, also checked by KiCad (A-SCH-16, A-INV-SCH-18)."""

from __future__ import annotations

from pathlib import Path

import pytest

from open_kicad_mcp.errors import ErrorKind, OkmError
from open_kicad_mcp.kicad.cli import CliRunner, run_erc
from open_kicad_mcp.kicad.netlist import export_netlist
from open_kicad_mcp.kicad.schematic import find_hierarchy
from open_kicad_mcp.kicad.schematic.annotation import Annotation, Options, annotate, read_design
from open_kicad_mcp.kicad.schematic.edit import DesignEdit, edit_design
from tests.kicad.board_fakes import context
from tests.tools.schematic.builder import Design


async def number(
    path: Path, options: Options | None = None, *, all_sheets: bool = False
) -> Annotation:
    def plan(design: DesignEdit) -> Annotation:
        hierarchy = find_hierarchy(path)
        files = list(hierarchy.files) if all_sheets else [path]
        return annotate(design, hierarchy, files, options or Options())

    return (await edit_design(context(path.parent), plan)).value


def found(path: Path) -> list[tuple[str, str, int]]:
    """The path's last part, designator and unit of everything placed."""
    rows = read_design(find_hierarchy(path))
    return [(str(r.page), r.reference, r.unit) for r in rows]


def names(path: Path) -> list[str]:
    return [r for _, r, _ in found(path)]


async def test_order_and_reserved_numbers(tmp_path: Path) -> None:
    design = Design(tmp_path)
    for x, y, reference in ((30.48, 10.16, "R?"), (10.16, 20.32, "R?"), (10.16, 10.16, "R?")):
        design.root.symbol("R", reference, (x, y))
    design.root.symbol("R", "R2", (50.8, 50.8))
    path = design.write()
    saved = path.read_bytes()
    result = await number(path)
    assert (result.open_before, names(path)) == (3, ["R4", "R3", "R1", "R2"])
    path.write_bytes(saved)
    await number(path, Options(order="y", start=10))
    assert names(path) == ["R11", "R12", "R10", "R2"]
    again = path.read_bytes()
    assert (await number(path)).assigned == []
    assert path.read_bytes() == again


async def test_units_fill_packages(tmp_path: Path) -> None:
    design = Design(tmp_path)
    for i, (unit, value) in enumerate(((1, None), (1, None), (2, None), (3, None), (2, "other"))):
        design.root.symbol("OPAMP2", "U?", (25.4 * (i + 1), 50.8), unit=unit, value=value)
    path = design.write()
    await number(path)
    assert names(path) == ["U1", "U2", "U1", "U1", "U3"]


async def test_duplicates(tmp_path: Path) -> None:
    design = Design(tmp_path)
    for x in (30.48, 20.32):
        design.root.symbol("R", "R5", (x, 50.8))
    design.root.symbol("OPAMP2", "U1", (50.8, 50.8), unit=1)
    design.root.symbol("OPAMP2", "U1", (76.2, 50.8), unit=2)
    path = design.write()
    result = await number(path)
    assert [d.reference for d in result.unresolved] == ["R5"]
    assert result.assigned == []
    result = await number(path, Options(resolve_duplicates=True))
    assert (names(path)[:2], result.unresolved) == (["R1", "R5"], [])


async def test_reannotate_clear_and_renumber(tmp_path: Path) -> None:
    design = Design(tmp_path)
    for x, reference in ((10.16, "RX1"), (20.32, "R1"), (30.48, "R7")):
        design.root.symbol("R", reference, (x, 50.8))
    design.root.power("GND", (50.8, 50.8))
    path = design.write()
    assert (await number(path, Options(reannotate={"RX1": "R"}))).renumbered == 1
    assert names(path) == ["R2", "R1", "R7", "#PWR001"]
    saved = path.read_bytes()
    for bad, kind in (
        ({"ZZ9": "R"}, ErrorKind.NOT_FOUND),
        ({"R1": "R1"}, ErrorKind.INVALID_ARGUMENT),
    ):
        with pytest.raises(OkmError) as caught:
            await number(path, Options(reannotate=bad))
        assert caught.value.kind is kind
    assert path.read_bytes() == saved
    await number(path, Options(only_unannotated=False))
    assert names(path) == ["R3", "R4", "R5", "#PWR02"]
    path.write_bytes(saved)
    await number(path, Options(only_unannotated=False, allow_reuse=True))
    assert names(path) == ["R1", "R2", "R3", "#PWR01"]
    await number(path, Options(clear=True))
    assert names(path) == ["R?", "R?", "R?", "#PWR01"]


def two_uses(folder: Path, major: int) -> Design:
    design = Design(folder, major=major)
    child = design.sheet("child.kicad_sch")
    design.root.box("A", child, (100, 100))
    design.root.box("B", child, (150, 100), page="3")
    design.root.symbol("R", "R1", (50.8, 50.8))
    design.root.symbol("ASYM", "A?", (76.2, 50.8))
    child.symbol("R", "R?", (50.8, 76.2))
    child.symbol("R", "R?", (76.2, 50.8))
    child.symbol("OPAMP2", "O?", (101.6, 50.8), unit=1)
    child.symbol("OPAMP2", "O?", (127, 50.8), unit=2)
    return design


async def test_pages_number_in_blocks(tmp_path: Path) -> None:
    path = two_uses(tmp_path, 10).write()
    await number(path, Options(order="y", page_block=100), all_sheets=True)
    assert found(path) == [
        ("1", "R1", 1),
        ("1", "A101", 1),
        *(
            (str(page), f"{prefix}{page}{n:02}", unit)
            for page in (2, 3)
            for prefix, n, unit in (("R", 2, 1), ("R", 1, 1), ("O", 1, 1), ("O", 1, 2))
        ),
    ]


async def test_missing_entries_are_added(tmp_path: Path) -> None:
    design = two_uses(tmp_path, 10)
    path = design.write()
    child = design.sheets["child.kicad_sch"].path
    await number(child)
    assert names(path)[2:] == ["R2", "R3", "O1", "O1", "R4", "R5", "O2", "O2"]
    # Drop the second use of every part of the child sheet.
    from open_kicad_mcp.kicad.sexpr import parse

    document = parse(child.read_bytes())
    for symbol in document.root.find_all("symbol"):
        project = next(n for n in symbol.walk() if n.head == "project")
        project.remove(list(project.find_all("path"))[1])
    child.write_bytes(document.to_bytes())
    result = await number(child)
    assert names(path)[2:] == ["R2", "R3", "O1", "O1", "R4", "R5", "O2", "O2"]
    assert len(result.assigned) == 4


@pytest.mark.kicad
async def test_kicad_reads_the_numbers(runner: CliRunner, major: int, tmp_path: Path) -> None:
    path = two_uses(tmp_path, major).write()
    await number(path, all_sheets=True)
    netlist = await export_netlist(runner, path)
    assert (
        sorted(c.reference for c in netlist.components)
        == sorted(set(names(path)))
        == ["A1", "O1", "O2", "R1", "R2", "R3", "R4", "R5"]
    )
    report, _ = await run_erc(runner, path)
    rules = {v.rule for v in report.violations}
    assert not rules & {"unannotated", "duplicate_reference", "different_unit_value"}
