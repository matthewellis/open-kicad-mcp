# SPDX-License-Identifier: Apache-2.0
"""Checks our files and stamps against the real kicad-cli 9 and 10."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path

import pytest

from open_kicad_mcp.kicad.formats import FileType, inspect_file, stamp
from open_kicad_mcp.kicad.libraries import share_of
from open_kicad_mcp.kicad.sandbox import find_sandbox_installs
from open_kicad_mcp.kicad.sexpr import build, parse, parse_file
from tests.fixtures.generator import (
    EXPECTED_NETLIST,
    LIBRARY,
    write_divider_project,
    write_empty_project,
)

pytestmark = pytest.mark.kicad

#: The kicad-cli of each installed major, newest release first.
INSTALLS: dict[int, Path] = {}
for _install in find_sandbox_installs():
    INSTALLS.setdefault(int(_install.version.split(".")[0]), _install.cli)


@dataclass
class Cli:
    major: int
    home: Path

    @property
    def shared(self) -> Path:
        return share_of(str(INSTALLS[self.major]))

    def run(self, *args: str | Path) -> str:
        # All three folders are private: kicad-cli otherwise reads the user's own libraries.
        env = {k: v for k, v in os.environ.items() if not k.startswith("KICAD")}
        for key in ("HOME", "KICAD_CONFIG_HOME", "KICAD_DOCUMENTS_HOME"):
            folder = self.home / key.lower()
            folder.mkdir(exist_ok=True)
            env[key] = str(folder)
        done = subprocess.run(
            [INSTALLS[self.major], *args],
            env=env,
            capture_output=True,
            text=True,
            timeout=90,
            check=False,
        )
        output = done.stdout + done.stderr
        assert done.returncode == 0, output
        return output


@pytest.fixture(scope="module", params=[9, 10])
def cli(request: pytest.FixtureRequest, tmp_path_factory: pytest.TempPathFactory) -> Cli:
    if request.param not in INSTALLS:
        pytest.skip(f"KiCad {request.param} is not installed")
    return Cli(request.param, tmp_path_factory.mktemp(f"home{request.param}"))


def errors(report: Path, *groups: str) -> list[str]:
    body = json.loads(report.read_text())
    items = [v for g in groups for v in body.get(g, [])]
    items += [v for sheet in body.get("sheets", []) for v in sheet["violations"]]
    return [f"{v['severity']}: {v['type']}: {v['description']}" for v in items]


# A KiCad 10 install must also load the 9 format.
@pytest.mark.parametrize("major", [9, 10])
def test_divider_passes_erc_drc_and_netlist(cli: Cli, major: int, tmp_path: Path) -> None:
    if major > cli.major:
        pytest.skip("older KiCad cannot load newer formats")
    fixture = write_divider_project(tmp_path / "p", major=major)
    netlist, report = tmp_path / "out.net", tmp_path / "report.json"
    cli.run("sch", "export", "netlist", "-o", netlist, fixture.schematic)
    nets = parse_file(netlist).root.find("nets")
    assert nets is not None
    assert {
        (n.value_of("name") or "").lstrip("/"): {
            (p.value_of("ref"), p.value_of("pin")) for p in n.find_all("node")
        }
        for n in nets.find_all("net")
    } == EXPECTED_NETLIST

    cli.run("sch", "erc", "--format", "json", "-o", report, fixture.schematic)
    assert errors(report) == []
    cli.run("pcb", "drc", "--schematic-parity", "--format", "json", "-o", report, fixture.board)
    assert errors(report, "violations", "unconnected_items", "schematic_parity") == []


def test_empty_project_loads(cli: Cli, tmp_path: Path) -> None:
    fixture = write_empty_project(tmp_path / "p", major=cli.major)
    cli.run("sch", "erc", "-o", tmp_path / "erc.rpt", fixture.schematic)
    cli.run("pcb", "drc", "-o", tmp_path / "drc.rpt", fixture.board)


def test_libraries_load_and_stamps_match(cli: Cli, tmp_path: Path) -> None:
    fixture = write_divider_project(tmp_path / "p", major=9)
    symbols, footprints = tmp_path / "s.kicad_sym", tmp_path / "f.pretty"
    cli.run("sym", "upgrade", "--force", "-o", symbols, fixture.symbol_library)
    cli.run("fp", "upgrade", "--force", "-o", footprints, fixture.footprint_library)
    native = write_divider_project(tmp_path / "native", major=cli.major)
    cli.run("sym", "export", "svg", "-o", tmp_path, native.symbol_library)
    cli.run("fp", "export", "svg", "-o", tmp_path, native.footprint_library)
    written = [
        (symbols, FileType.SYMBOL_LIBRARY),
        (footprints / "R_0805.kicad_mod", FileType.FOOTPRINT),
    ]
    if cli.major >= 10:
        cli.run("sch", "upgrade", "--force", fixture.schematic)
        cli.run("pcb", "upgrade", "--force", fixture.board)
        written += [(fixture.schematic, FileType.SCHEMATIC), (fixture.board, FileType.BOARD)]
    for path, file_type in written:
        assert inspect_file(path).version == stamp(file_type, cli.major)
        assert parse_file(path).to_bytes() == path.read_bytes()


def test_kicad_9_stamps_for_schematic_and_board(cli: Cli) -> None:
    # kicad-cli 9 cannot save these two, so use files shipped with it.
    if cli.major != 9:
        pytest.skip("checked through kicad-cli upgrade")
    for suffix, file_type in (("sch", FileType.SCHEMATIC), ("pcb", FileType.BOARD)):
        versions = [
            inspect_file(p).version for p in (cli.shared / "template").rglob(f"*.kicad_{suffix}")
        ]
        assert versions
        newest = max(v or 0 for v in versions)
        assert newest <= stamp(file_type, 9)
        if newest < stamp(file_type, 9):  # the Linux 9.0.9 packages ship older templates
            pytest.skip(f"the templates shipped with this KiCad 9 predate its {suffix} format")


def test_shipped_files_round_trip(cli: Cli) -> None:
    files = sorted((cli.shared / "symbols").glob("[A-D]*.kicad_sym"))
    files += sorted((cli.shared / "footprints/Resistor_SMD.pretty").glob("*.kicad_mod"))
    files += sorted((cli.shared / "template").rglob("*.kicad_pcb"))
    files += sorted((cli.shared / "template").rglob("*.kicad_sch"))
    files += sorted((cli.shared / "template").glob("*-lib-table"))
    assert len(files) > 50
    for path in files:
        data = path.read_bytes()
        assert parse(data, path=path).to_bytes() == data, path


def test_edited_files_still_load(cli: Cli, tmp_path: Path) -> None:
    fixture = write_divider_project(tmp_path / "p", major=cli.major)
    shutil.copy(fixture.board, tmp_path / "before")
    doc = parse_file(fixture.board)
    footprint = doc.root.find("footprint")
    assert footprint is not None
    footprint.set_child("at", 118.5, 100)
    doc.root.append(
        build(
            "gr_text",
            f'{LIBRARY} "é"',
            build("at", 116, 108, 0),
            build("layer", "F.Fab"),
            build("uuid", "11111111-2222-4333-8444-555555555555"),
            build("effects", build("font", build("size", 1, 1), build("thickness", 0.15))),
        )
    )
    fixture.board.write_bytes(doc.to_bytes())
    cli.run(
        "pcb",
        "export",
        "svg",
        "-l",
        "F.Cu,F.Fab",
        "--mode-single",
        "-o",
        tmp_path / "x.svg",
        fixture.board,
    )
    assert inspect_file(fixture.board).major == cli.major
