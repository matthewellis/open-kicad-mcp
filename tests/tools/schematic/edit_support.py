# SPDX-License-Identifier: Apache-2.0
"""What the tests of the editing tools share."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from open_kicad_mcp.kicad.cli import CliRunner, run_erc
from open_kicad_mcp.kicad.discovery import private_env
from open_kicad_mcp.kicad.documents import LibTableRow, blank_schematic, library_table
from open_kicad_mcp.kicad.formats import FileType
from open_kicad_mcp.kicad.libraries import share_of
from open_kicad_mcp.kicad.netlist import Netlist, export_netlist
from open_kicad_mcp.kicad.sexpr import Node, parse
from tests.helpers import Tools

from .builder import write_library
from .conftest import KiCadTools

NAMES = ["R", "ASYM", "OPAMP2", "SHARED", "IC", "GND", "VCC", "PWR_FLAG"]


def blank(folder: Path, *, major: int = 10) -> Path:
    """A sheet of its own in a folder with the test library."""
    path = folder / "main.kicad_sch"
    path.write_bytes(blank_schematic(major=major).to_bytes())
    write_library(folder, NAMES, major=major)
    return path


def read(path: Path) -> Node:
    return parse(path.read_bytes()).root


async def refused(tools: Tools, path: Path, name: str, /, **arguments: Any) -> dict[str, Any]:
    """The error of a call that must leave the file alone."""
    before = path.read_bytes()
    error = await tools.fail(name, schematic=str(path), **arguments)
    assert path.read_bytes() == before
    return error


async def netlist(tools: KiCadTools, path: Path) -> Netlist:
    return await export_netlist(_runner(tools), path)


async def broken_rules(tools: KiCadTools, path: Path) -> set[str]:
    report, _ = await run_erc(_runner(tools), path)
    return {v.rule for v in report.violations}


async def exported(tools: KiCadTools, path: Path, *kind: str) -> str:
    """What ``kicad-cli sch export`` writes, to a file or for svg to a folder."""
    out = tools.root / "exported"
    if kind != ("svg",):
        out = out.with_suffix(".txt")
    result = await _runner(tools).run(["sch", "export", *kind, "-o", str(out), str(path)])
    assert result.exit_code == 0, result.stderr_tail
    return (out / f"{path.stem}.svg" if out.is_dir() else out).read_text()


def _runner(tools: KiCadTools) -> CliRunner:
    cli = tools.server.settings.kicad_cli
    assert cli is not None
    return CliRunner(cli, timeout_s=90, env=private_env(tools.root / "env"))


def stock_libraries(tools: KiCadTools, *names: str) -> None:
    """Give the folder a table with some of the installed KiCad's own libraries."""
    cli = tools.server.settings.kicad_cli
    assert cli is not None
    symbols = share_of(cli) / "symbols"
    rows = [LibTableRow(n, str(symbols / f"{n}.kicad_sym")) for n in names]
    table = library_table(FileType.SYMBOL_LIB_TABLE, rows)
    (tools.root / "sym-lib-table").write_bytes(table.to_bytes())


def nets(found: Netlist) -> set[frozenset[tuple[str, str]]]:
    return {frozenset((n.reference, n.pin) for n in net.nodes) for net in found.nets}
