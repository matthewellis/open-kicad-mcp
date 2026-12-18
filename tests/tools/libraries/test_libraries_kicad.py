# SPDX-License-Identifier: Apache-2.0
"""The tools against the stock libraries of the installed KiCad 9 and 10.

No GUI is started. kicad-cli runs with private folders, one at a time.
"""

from __future__ import annotations

import subprocess
import time
from pathlib import Path

import pytest

from open_kicad_mcp.kicad.discovery import private_env
from open_kicad_mcp.kicad.documents import blank_schematic
from open_kicad_mcp.kicad.libraries import load_symbols
from open_kicad_mcp.kicad.sandbox import SandboxInstall
from open_kicad_mcp.kicad.sexpr import build, parse_file, quote
from tests.helpers import Tools

from .conftest import World

pytestmark = pytest.mark.kicad

# A resistor, polarised and multi-unit parts, derived symbols, two body styles, and a big part.
SAMPLES = (
    "Device:R",
    "Device:LED",
    "Amplifier_Operational:LM358",
    "74xx:74LS00",
    "Regulator_Linear:AMS1117-3.3",
    "MCU_ST_STM32F4:STM32F405RGTx",
)


@pytest.fixture
def stock(
    world: World, kicad_install: SandboxInstall, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Tools:
    """Tools that see the installed stock libraries through an empty private config."""
    for name in ("SYMBOL", "FOOTPRINT", "TEMPLATE"):
        monkeypatch.delenv(f"KICAD10_{name}_DIR")
    world.config.rmdir()
    return Tools(tmp_path, kicad_cli=str(kicad_install.cli))


async def test_stock_tables(stock: Tools, kicad_install: SandboxInstall) -> None:
    share = kicad_install.cli.parent.parent / "SharedSupport"
    for tool, table in (
        ("list_symbol_libraries", "sym-lib-table"),
        ("list_footprint_libraries", "fp-lib-table"),
    ):
        result = await stock.ok(tool)
        assert result["global_table_source"] == "kicad_template"
        assert not result["warnings"]
        assert Path(result["global_table"]).samefile(share / "template" / table)
        assert result["count"] > 100
        assert all(row["exists"] for row in result["libraries"])


async def test_search_finds_every_stock_symbol(stock: Tools) -> None:
    started = time.monotonic()
    result = await stock.ok("search_symbols", query="lm358")
    cold = time.monotonic() - started
    started = time.monotonic()
    await stock.ok("search_symbols", query="op amp")
    warm = time.monotonic() - started
    assert result["results"][0]["lib_id"] == "Amplifier_Operational:LM358"
    assert cold < 30
    assert warm < 2
    counted = await stock.ok("list_symbol_libraries", include_counts=True)
    assert sum(row["symbol_count"] for row in counted["libraries"]) > 20_000


async def test_index_agrees_with_the_full_parser(stock: Tools) -> None:
    for name in ("Device", "74xx", "power", "Amplifier_Operational"):
        path = Path((await stock.ok("list_library_symbols", library=name))["path"])
        library, root = load_symbols(path), parse_file(path).root
        nodes = {node.get(0): node for node in root.find_all("symbol")}
        assert library.names == list(nodes)
        for symbol, node in nodes.items():
            own = dict([a.value for a in p.atoms()][-2:] for p in node.find_all("property"))
            assert own.items() <= library.properties(symbol or "").items()
            assert library.extends(symbol or "") == node.value_of("extends")


async def test_footprint_info(stock: Tools) -> None:
    found = await stock.ok("search_footprints", query="R_0402_1005Metric")
    assert found["results"][0]["match"] == "exact"
    info = await stock.ok("get_footprint_info", footprint=found["results"][0]["lib_id"])
    assert info["pad_numbers"] == ["1", "2"]
    assert info["has_3d_model"]
    front = info["courtyard"]["front"]
    assert (front["width"], front["height"]) == (1.86, 0.94)


async def test_pins_match_kicads_netlist(
    stock: Tools, kicad_install: SandboxInstall, tmp_path: Path
) -> None:
    """KiCad reports the pins of each library part that a schematic uses."""
    major = int(kicad_install.version.split(".")[0])
    result = await stock.ok("list_symbol_pins", symbols=list(SAMPLES))
    sheet = blank_schematic(major=major)
    cache, tail = sheet.root.find("lib_symbols"), sheet.root.find("sheet_instances")
    assert cache is not None
    assert tail is not None
    for i, lib_id in enumerate(SAMPLES):
        name = lib_id.partition(":")[2]
        info = await stock.ok("get_symbol_info", symbol=lib_id)
        symbol = load_symbols(Path(info["path"])).symbol(name)
        node = symbol.base.copy()  # flattened: the root ancestor under the child's name
        for unit in node.find_all("symbol"):
            suffix = (unit.get(0) or "").removeprefix(symbol.chain.names[-1])
            unit.set(0, name + suffix)
        node.set(0, lib_id)
        cache.append(node)
        sheet.root.insert_before(
            tail,
            build(
                "symbol",
                build("lib_id", lib_id),
                build("at", 50.8 * (i + 1), 101.6, 0),
                build("unit", 1),
                build("uuid", f"00000000-0000-4000-8000-00000000000{i}"),
                build("property", "Reference", f"U{i + 1}", build("at", 0, 0, 0)),
                build("property", "Value", name, build("at", 0, 0, 0)),
            ),
        )
    schematic, netlist = tmp_path / "pins.kicad_sch", tmp_path / "pins.net"
    schematic.write_bytes(sheet.to_bytes())
    command = [str(kicad_install.cli), "sch", "export", "netlist", "-o", str(netlist)]
    done = subprocess.run(
        [*command, str(schematic)],
        env=private_env(tmp_path / "env"),
        capture_output=True,
        text=True,
        timeout=90,
        check=False,
    )
    assert done.returncode == 0, done.stdout + done.stderr
    parts = parse_file(netlist).root.find("libparts")
    assert parts is not None
    seen = 0
    for part in parts.find_all("libpart"):
        ours = result["results"][f"{part.value_of('lib')}:{part.value_of('part')}"]["pins"]
        pins = part.find("pins")
        assert pins is not None
        theirs = {(p.value_of("num"), p.value_of("name"), p.value_of("type")) for p in pins.nodes()}
        assert {
            (p["number"], "" if p["name"] == "~" else p["name"], p["type"]) for p in ours
        } == theirs, quote(part.value_of("part") or "")
        seen += 1
    assert seen == len(SAMPLES)
