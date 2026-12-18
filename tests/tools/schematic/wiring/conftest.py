# SPDX-License-Identifier: Apache-2.0
"""Runs each scenario on our own trace, and again with KiCad 9 and 10 as the judge."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import pytest

from open_kicad_mcp.kicad.cli import CliRunner, run_erc
from open_kicad_mcp.kicad.discovery import private_env
from open_kicad_mcp.kicad.documents import LibTableRow, library_table
from open_kicad_mcp.kicad.formats import FileType
from open_kicad_mcp.kicad.netlist import export_netlist
from open_kicad_mcp.kicad.sandbox import find_sandbox_installs
from open_kicad_mcp.kicad.schematic import DesignTrace, walk_hierarchy
from tests.helpers import Tools
from tests.kicad.schematic.oracle import assert_same_nets, kicad_nets, traced_nets

from ..builder import Design, write_library

Json = dict[str, Any]
VERSION = re.compile(rb"\(version \d+\)")
LIBRARY = ["R", "ASYM", "IC", "OPAMP2", "GND", "+3V3", "+5V", "VCC", "PWR_FLAG"]
INSTALLS = {int(i.version.split(".")[0]): i for i in find_sandbox_installs()}


class Bench:
    """A design, the tools, and a judge that looks at the design after every write.

    ``ok`` compares our trace with KiCad's netlist of the result. ``fail`` checks that no file
    has changed.
    """

    def __init__(self, tmp_path: Path, major: int, runner: CliRunner | None, cli: str) -> None:
        self.major, self.runner = major, runner
        self.folder = tmp_path / "p"
        self.design = Design(self.folder, major=major)
        self.sheet = self.design.root
        self.tools = Tools(tmp_path, kicad_cli=cli)
        self.written = False

    @property
    def path(self) -> Path:
        return self.sheet.path

    def write(self, *extra: str) -> None:
        """Write the design, with its parts and power symbols also in project libraries."""
        self.design.write()
        write_library(self.folder, [*LIBRARY, *extra], major=self.major)
        rows = [LibTableRow(name, "${KIPRJMOD}/lib.kicad_sym") for name in ("lib", "power")]
        table = library_table(FileType.SYMBOL_LIB_TABLE, rows)
        (self.folder / "sym-lib-table").write_bytes(table.to_bytes())
        self.written = True

    async def ok(self, tool: str, /, *, sheet: Any = None, **arguments: Any) -> Json:
        if not self.written:
            self.write()
        path: Path = sheet or self.path
        before = path.read_bytes()
        body = await self.tools.ok(tool, schematic=str(path), **arguments)
        after = path.read_bytes()
        assert body["changed"] == (after != before)
        assert VERSION.findall(after) == VERSION.findall(before)
        if body["changed"] and self.runner:
            await assert_same_nets(self.runner, self.design.root.path)
        return body

    async def fail(self, tool: str, /, *, sheet: Any = None, **arguments: Any) -> Json:
        if not self.written:
            self.write()
        before = self.files()
        error = await self.tools.fail(tool, schematic=str(sheet or self.path), **arguments)
        assert self.files() == before
        return error

    async def reasons(self, tool: str, /, **arguments: Any) -> list[str]:
        """The codes of a refused plan."""
        error = await self.fail(tool, **arguments)
        assert error["kind"] == "plan_blocked", error
        return [r["code"] for r in error["reasons"]]

    def files(self) -> dict[str, bytes]:
        return {p.name: p.read_bytes() for p in self.folder.iterdir() if p.is_file()}

    async def nets(self) -> dict[str, set[str]]:
        """The component pins of every named net, from KiCad if there is one."""
        if not self.written:
            self.write()
        root = self.design.root.path
        if self.runner:
            nets = kicad_nets(await export_netlist(self.runner, root))
        else:
            nets = traced_nets(DesignTrace(walk_hierarchy(root)))
        return {name: {".".join(p) for p in pins} for pins, name in nets.items() if name}

    async def joined(self) -> set[frozenset[str]]:
        """The component pins that are connected to each other, whatever the net is called."""
        root = self.design.root.path
        if self.runner:
            nets = kicad_nets(await export_netlist(self.runner, root))
        else:
            nets = traced_nets(DesignTrace(walk_hierarchy(root)))
        return {frozenset(".".join(p) for p in pins) for pins in nets if len(pins) > 1}

    async def erc(self) -> list[str]:
        """The rules that KiCad finds broken. Only for tests that checked ``runner``."""
        assert self.runner is not None
        report, _ = await run_erc(self.runner, self.design.root.path)
        return [v.rule for v in report.violations]


@pytest.fixture(
    params=[
        pytest.param(None, id="trace"),
        *(pytest.param(major, id=f"kicad-{major}", marks=pytest.mark.kicad) for major in (9, 10)),
    ]
)
def bench(request: pytest.FixtureRequest, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Bench:
    environment = private_env(tmp_path / "env")
    for name, value in environment.items():
        monkeypatch.setenv(name, value)
    if request.param is None:
        return Bench(tmp_path, 10, None, "no-kicad-cli")
    if request.param not in INSTALLS:
        pytest.skip(f"no KiCad {request.param} installed")
    cli = INSTALLS[request.param].cli
    runner = CliRunner(cli, timeout_s=90, env=environment)
    return Bench(tmp_path, request.param, runner, str(cli))
