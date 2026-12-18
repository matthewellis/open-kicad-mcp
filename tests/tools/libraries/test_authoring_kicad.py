# SPDX-License-Identifier: Apache-2.0
"""KiCad itself must load every library that the authoring tools write."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any

import pytest

from open_kicad_mcp.kicad.discovery import private_env
from open_kicad_mcp.kicad.libraries import load_symbols
from open_kicad_mcp.kicad.sandbox import SandboxInstall
from tests.fixtures.generator import write_divider_project, write_empty_project
from tests.helpers import Tools

from .conftest import World

pytestmark = pytest.mark.kicad
Args = dict[str, Any]


class Cli:
    def __init__(self, install: SandboxInstall, root: Path) -> None:
        self.major = int(install.version.split(".")[0])
        self._cli = str(install.cli)
        self._root = root
        self._env = private_env(root / "env")

    def __call__(self, *args: str) -> None:
        done = subprocess.run(
            [self._cli, *args],
            env=self._env,
            capture_output=True,
            text=True,
            timeout=90,
            check=False,
        )
        assert done.returncode == 0, done.stdout + done.stderr

    def loads(self, library: Path) -> Path:
        """Draw every symbol, and let KiCad save the library again; return that copy."""
        drawn = self._root / f"svg-{library.name}"
        drawn.mkdir()
        self("sym", "export", "svg", "-o", str(drawn), str(library))
        assert len(list(drawn.glob("*.svg"))) >= len(load_symbols(library))
        saved = self._root / f"saved-{library.name}"
        self("sym", "upgrade", "--force", "-o", str(saved), str(library))
        return saved


@pytest.fixture
def cli(kicad_install: SandboxInstall, tmp_path: Path) -> Cli:
    return Cli(kicad_install, tmp_path)


def signal(number: int, name: str, kind: str, **more: Any) -> Args:
    return {"number": str(number), "name": name, "type": kind, **more}


INPUTS = [signal(1, "A", "input"), signal(2, "B", "input")]
OUTPUT = signal(3, "Y", "output")
POWER = [signal(14, "VCC", "power_in"), signal(7, "GND", "power_in")]
POINTS = [{"x": 0, "y": 0}, {"x": 2.54, "y": 2.54}, {"x": 5.08, "y": 0}]
STYLE = {"stroke_width": 0.1, "fill": "outline"}
SHAPES: list[Args] = [
    {"type": "line", "start": POINTS[0], "end": POINTS[1]},
    {"type": "arc", "start": POINTS[0], "mid": POINTS[1], "end": POINTS[2], **STYLE},
    {"type": "rect", "start": POINTS[0], "end": POINTS[1]},
    {"type": "circle", "center": POINTS[0], "radius": 1.5, **STYLE},
    {"type": "poly", "points": POINTS},
]


async def test_scn_sc_lib_041_to_049_created_symbols_load(
    tools: Tools, cli: Cli, tmp_path: Path
) -> None:
    project = write_empty_project(tmp_path / "p", major=cli.major).project.parent
    library = project / "made.kicad_sym"
    everything = [signal(i, f"P{i}", t) for i, t in enumerate(_PIN_TYPES, 1)]
    styled = [signal(i, f"S{i}", "input", style=s) for i, s in enumerate(_PIN_STYLES, 1)]
    styled[0] |= {"alternates": [{"name": "ALT", "type": "output", "style": "clock"}]}
    styled[1] |= {"hidden": True}
    cases: dict[str, Args] = {
        "types": {"pins": everything, "properties": {"MPN": 'a"b\\c'}, "keywords": "k"},
        "styles": {"pins": styled, "show_pin_numbers": False},
        "shapes": {"pins": [signal(1, "", "passive", x=0, y=0)], "graphics": SHAPES},
        "two_units": {
            "units": [{"pins": [*INPUTS, OUTPUT], "glyph": "nand"}, {"pins": everything}],
            "power_pins": [{**p, "number": f"P{p['number']}"} for p in POWER],
        },
        "PWR": {"pins": [signal(1, "PWR", "power_in")], "power": True},
    }
    for glyph in ("opamp", "and", "nand", "or", "nor", "xor", "xnor"):
        cases[glyph] = {"pins": [*INPUTS, OUTPUT, *POWER], "glyph": glyph}
    for glyph in ("buffer", "inverter", "schmitt", "schmitt_inverter"):
        cases[glyph] = {"pins": [INPUTS[0], OUTPUT], "glyph": glyph}
    if cli.major >= 10:
        cases["LOCAL"] = {**cases["PWR"], "power": "local"}
        cases["styled"] = {"pins": INPUTS, "body_style_names": ["One", "Two"]}
    for name, args in cases.items():
        await tools.ok("create_symbol", library=str(library), name=name, **args)
    made = load_symbols(library)
    saved = load_symbols(cli.loads(library))
    assert sorted(saved.names) == sorted(cases)
    assert saved.format_version == made.format_version
    for name in cases:  # KiCad reads the same pins and fields that we do
        ours, theirs = made.symbol(name), saved.symbol(name)
        assert ours.pins() == theirs.pins(), name
        assert made.properties(name) == saved.properties(name)
        assert ours.unit_count == theirs.unit_count
    assert made.properties("types")["MPN"] == 'a"b\\c'


async def test_scn_sc_lib_030_to_054_edited_libraries_load(
    tools: Tools, cli: Cli, tmp_path: Path, kicad_install: SandboxInstall
) -> None:
    folder = write_empty_project(tmp_path / "p", major=cli.major).project.parent
    stock = tmp_path / "74xx.kicad_sym"
    shared = kicad_install.cli.parent.parent / "SharedSupport/symbols/74xx.kicad_sym"
    stock.write_bytes(shared.read_bytes())
    library = folder / "copy.kicad_sym"
    copy: Args = {"source_library": str(stock), "target_library": str(library)}
    await tools.ok("copy_symbol", **copy, symbol="74HC00")
    await tools.ok("copy_symbol", **copy, symbol="74HC04", include_parents="flatten")
    await tools.ok("copy_symbol", **copy, symbol="74LS14", new_name="Other")
    edit: Args = {"library": str(library)}
    await tools.ok("rename_symbol", **edit, old_name="74LS00", new_name="Base")
    await tools.ok("set_symbol_property", **edit, symbols="*", name="MPN", value="x")
    await tools.ok("set_symbol_property", **edit, symbol="74HC00", name="Datasheet", value="d")
    plan = await tools.ok("set_symbol_pin_type", **edit, type="passive", symbols=["Base"])
    assert plan["change_count"] > 10
    await tools.ok(
        "set_symbol_pin_type",
        **edit,
        type="passive",
        symbols=["Base"],
        dry_run=False,
        expected_plan_revision=plan["plan_revision"],
    )
    await tools.ok("delete_symbol", **edit, name="Other")
    output = folder / "one.kicad_sym"
    await tools.ok("export_symbol", **edit, symbol="74HC00", output=str(output))
    saved = load_symbols(cli.loads(library))
    assert sorted(saved.names) == ["74HC00", "74HC04", "74HC14", "Base"]
    assert saved.extends("74HC00") == "Base"
    assert saved.extends("74HC04") is None
    assert saved.properties("74HC00")["MPN"] == "x"
    assert {p.type for p in saved.symbol("74HC00").pins()} == {"passive"}
    alone = load_symbols(cli.loads(output))
    assert alone.names == ["74HC00"]
    assert alone.symbol("74HC00").pins() == saved.symbol("74HC00").pins()


async def test_copy_from_kicad_9_to_10(tools: Tools, cli: Cli, tmp_path: Path) -> None:
    if cli.major < 10:
        pytest.skip("KiCad 9 cannot open KiCad 10 files")
    source = tmp_path / "nine.kicad_sym"
    fixture = write_divider_project(tmp_path / "nine", major=9)
    source.write_text(fixture.symbol_library.read_text().replace('(name ""', '(name "~"'))
    target = tmp_path / "ten.kicad_sym"
    for name in ("R", "Conn_01x03"):
        await tools.ok(
            "copy_symbol", source_library=str(source), symbol=name, target_library=str(target)
        )
    saved = load_symbols(cli.loads(target))
    assert {p.name for p in saved.symbol("R").pins()} == {""}


async def test_scn_sc_lib_035_symdir_loads(tools: Tools, cli: Cli, tmp_path: Path) -> None:
    if cli.major < 10:
        pytest.skip("KiCad 9 has no symbol library folders")
    folder = tmp_path / "d.kicad_symdir"
    for name in ("A", "B"):
        await tools.ok("create_symbol", library=str(folder), name=name, pins=INPUTS)
    args: Args = {"library": str(folder), "type": "passive", "symbols": ["A"]}
    plan = await tools.ok("set_symbol_pin_type", **args)
    apply: Args = {"dry_run": False, "expected_plan_revision": plan["plan_revision"]}
    await tools.ok("set_symbol_pin_type", **args, **apply)
    drawn = tmp_path / "svg"
    drawn.mkdir()
    cli("sym", "export", "svg", "-o", str(drawn), str(folder))
    assert len(list(drawn.glob("*.svg"))) == 2


async def test_scn_sc_lib_039_and_040_repaired_files_load(
    tools: Tools, cli: Cli, tmp_path: Path
) -> None:
    fixture = write_divider_project(tmp_path / "p", major=cli.major)
    report = tmp_path / "erc.json"

    def erc() -> list[str]:
        cli("sch", "erc", "--format", "json", "-o", str(report), str(fixture.schematic))
        found = json.loads(report.read_bytes())["sheets"]
        return sorted(v["type"] for sheet in found for v in sheet["violations"])

    before = erc()
    for path in (fixture.symbol_library, fixture.schematic):
        # Open the units: drop the line that starts each one and its closing line.
        kept: list[str] = []
        closing = ""
        for line in path.read_text().splitlines():
            if line.strip().startswith('(symbol "') and line.strip().endswith(('_0_1"', '_1_1"')):
                closing = line[: len(line) - len(line.lstrip())] + ")"
            elif line == closing:
                closing = ""
            else:
                kept.append(line)
        path.write_text("\n".join(kept) + "\n")
        plan = await tools.ok("repair_flat_symbols", path=str(path))
        assert len(plan["flat_symbols"]) == 2
        apply: Args = {"dry_run": False, "expected_plan_revision": plan["plan_revision"]}
        await tools.ok("repair_flat_symbols", path=str(path), **apply)
    saved = load_symbols(cli.loads(fixture.symbol_library))
    assert [len(saved.symbol(n).pins()) for n in ("R", "Conn_01x03")] == [2, 3]
    assert erc() == before


async def test_registered_library_is_found_by_kicad(
    tools: Tools, world: World, cli: Cli, tmp_path: Path
) -> None:
    fixture = write_divider_project(tmp_path / "p", major=cli.major)
    table = fixture.project.parent / "sym-lib-table"
    table.unlink()
    report = tmp_path / "erc.json"

    def library_problems() -> int:
        cli("sch", "erc", "--format", "json", "-o", str(report), "--severity-all",
            str(fixture.schematic))  # fmt: skip
        return report.read_text().count("lib_symbol_issues")

    assert library_problems() > 0
    project = str(fixture.project)
    await tools.ok(
        "register_symbol_library",
        library_path=str(fixture.symbol_library),
        project=project,
        description="Back\\slash and (brackets)",
    )
    assert library_problems() == 0
    args: Args = {"table_type": "symbol", "project": project, "nickname": "okm_fixture"}
    await tools.ok("set_library_table_uri", **args, enabled=False)
    assert library_problems() > 0
    await tools.ok("set_library_table_uri", **args, enabled=True, hidden=True)
    assert library_problems() == 0


_PIN_TYPES = """input output bidirectional tri_state passive free unspecified power_in power_out
open_collector open_emitter no_connect""".split()  # noqa: SIM905
_PIN_STYLES = """line inverted clock inverted_clock input_low clock_low output_low edge_clock_high
non_logic""".split()  # noqa: SIM905
