# SPDX-License-Identifier: Apache-2.0
"""validate_schematic_file and validate_symbol_library_file scenarios."""

from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Any

import pytest

from open_kicad_mcp.kicad.discovery import private_env
from open_kicad_mcp.kicad.sandbox import SandboxInstall
from open_kicad_mcp.kicad.sexpr import build
from tests.fixtures.generator import write_divider_project
from tests.helpers import Tools
from tests.tools.export_manufacturing.conftest import KiCadTools
from tests.tools.export_manufacturing.fixtures import edit, symbol, void


def codes(result: dict[str, Any]) -> list[str]:
    return [i["code"] for i in result["issues"]]


@pytest.mark.kicad
async def test_scn_sc_ver_026(
    tools: KiCadTools, kicad_install: SandboxInstall, tmp_path: Path
) -> None:
    path = write_divider_project(tmp_path / "p", major=tools.major).schematic
    if tools.major >= 10:  # let KiCad write the file itself
        command = [str(kicad_install.cli), "sch", "upgrade", "--force", str(path)]
        env = private_env(tmp_path / "env")
        subprocess.run(command, env=env, check=True, capture_output=True, timeout=90)
    good = path.read_text()
    result = await tools.ok("validate_schematic_file", schematic=str(path))
    assert result["valid"]
    assert result["issues"] == []
    assert result["component_count"] == 3
    # KiCad 9 has no command that only loads a schematic.
    assert result["kicad_cli"]["ran"] is (tools.major >= 10)
    assert path.read_text() == good

    cut = good.index("\n\t)\n", len(good) // 2)
    path.write_text(good[: cut + 2] + good[cut + 3 :])
    result = await tools.ok("validate_schematic_file", schematic=str(path))
    assert {"unclosed_form", "indent_depth_mismatch"} <= set(codes(result))
    assert not result["valid"]
    assert result["semantic_checks_ran"] is False
    assert result["component_count"] is None
    assert "kicad_cli_rejected" not in codes(result)

    later = good.rindex("\n\t)\n")
    path.write_text(good[: cut + 2] + good[cut + 3 : later] + "\n\t))\n" + good[later + 4 :])
    result = await tools.ok("validate_schematic_file", schematic=str(path))
    assert codes(result)[0] == "indent_depth_mismatch"
    assert result["issues"][0]["line"] == good.count("\n", 0, cut) + 3

    path.write_text(good.replace('"10k"', '"Cap (X7R"'))
    assert (await tools.ok("validate_schematic_file", schematic=str(path)))["valid"]


async def test_scn_sc_ver_027(tmp_path: Path) -> None:
    tools = Tools(tmp_path, kicad_cli=str(tmp_path / "nowhere"))
    path = write_divider_project(tmp_path / "p").schematic
    good = path.read_bytes()

    async def check(change: Any) -> dict[str, Any]:
        path.write_bytes(good)
        edit(path, change)
        return await tools.ok("validate_schematic_file", schematic=str(path), run_kicad_cli=False)

    def misplace(root: Any) -> None:
        part = symbol(root, "R1")
        root.remove(part)
        root.find("sheet_instances").append(part)

    def rename(root: Any) -> None:
        next(p for p in symbol(root, "R1").find_all("property")).set(1, "R99")

    assert codes(await check(lambda r: void(r.append(build("property", "a", "b"))))) == [
        "orphan_fragment"
    ]
    assert codes(await check(misplace)).count("item_in_sheet_instances") == 1
    renamed = await check(rename)
    assert codes(renamed) == ["reference_mismatch"]
    assert renamed["valid"]
    assert "R99" in renamed["issues"][0]["message"]
    assert "R1" in renamed["issues"][0]["message"]
    result = await check(lambda r: r.remove(r.find("lib_symbols")))
    assert codes(result) == ["missing_lib_symbols"]
    assert result["kicad_cli"]["ran"] is False
    assert result["kicad_cli"]["reason"]
    # A missing kicad-cli only means that the file is not confirmed.
    result = await tools.ok("validate_schematic_file", schematic=str(path))
    assert "not found" in result["kicad_cli"]["reason"]


@pytest.mark.kicad
async def test_scn_sc_ver_027_unknown_token(tools: KiCadTools, tmp_path: Path) -> None:
    project = write_divider_project(tmp_path / "p", major=tools.major)
    edit(project.symbol_library, lambda r: void(r.append(build("zork", 1))))
    result = await tools.ok("validate_symbol_library_file", library=str(project.symbol_library))
    assert codes(result) == ["kicad_cli_rejected"]
    assert not result["valid"]
    assert result["kicad_cli"]["ok"] is False
    assert result["kicad_cli"]["output"]
    edit(project.schematic, lambda r: void(r.append(build("zork", 1))))
    result = await tools.ok("validate_schematic_file", schematic=str(project.schematic))
    assert codes(result) == (["kicad_cli_rejected"] if tools.major >= 10 else [])


@pytest.mark.kicad
async def test_newer_library_is_not_called_damaged(tools: KiCadTools, tmp_path: Path) -> None:
    library = write_divider_project(tmp_path / "p", major=10).symbol_library
    result = await tools.ok("validate_symbol_library_file", library=str(library))
    assert result["valid"]
    assert result["symbol_count"] == 2
    assert result["kicad_cli"]["ran"] is (tools.major >= 10)


async def test_scn_sc_ver_028(tmp_path: Path) -> None:
    tools = Tools(tmp_path)
    path = tmp_path / "a.kicad_sym"

    async def check(body: str) -> dict[str, Any]:
        path.write_text(body)
        return await tools.ok(
            "validate_symbol_library_file", library=str(path), run_kicad_cli=False
        )

    def library(*symbols: str) -> str:
        return f"(kicad_symbol_lib {' '.join(symbols)})"

    assert codes(await check(library('(symbol "Bar" (symbol "Foo_1_1"))'))) == [
        "unit_name_mismatch"
    ]
    escaped = await check(library('(symbol "Foo")', '(symbol "Foo_1_1")'))
    assert codes(escaped) == ["escaped_unit"]
    assert escaped["symbol_count"] == 2
    assert codes(await check(library('(symbol "Foo")', '(symbol "Foo")'))) == ["duplicate_symbol"]
    assert codes(await check("(kicad_sch)")) == ["wrong_root"]
    missing = await tools.fail("validate_symbol_library_file", library=str(tmp_path / "no"))
    assert missing["kind"] == "not_found"
    path.write_bytes(b"(kicad_symbol_lib \xff)")
    error = await tools.fail("validate_symbol_library_file", library=str(path))
    assert (error["kind"], error["reason"]) == ("invalid_argument", "not_utf8")
