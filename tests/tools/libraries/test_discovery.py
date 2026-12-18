# SPDX-License-Identifier: Apache-2.0
"""Finding KiCad's configuration and stock folders, and the index behind the tools."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from open_kicad_mcp.errors import OkmError
from open_kicad_mcp.kicad import libraries
from open_kicad_mcp.kicad.libraries import (
    Kind,
    Libraries,
    NamePattern,
    find_paths,
    load_symbols,
    natural_key,
    nearest,
    split_lib_id,
)

from .conftest import World, pin, symbol


@pytest.mark.parametrize(
    ("platform", "env", "config", "third_party"),
    [
        ("darwin", {}, "Library/Preferences/kicad", "Documents/KiCad/9.0/3rdparty"),
        ("linux", {}, ".config/kicad", ".local/share/kicad/9.0/3rdparty"),
        ("linux", {"XDG_CONFIG_HOME": "relative"}, ".config/kicad", None),
        ("linux", {"XDG_CONFIG_HOME": "{home}/xdg"}, "xdg/kicad", None),
        ("win32", {"APPDATA": "{home}/Roaming"}, "Roaming/kicad", "Documents/KiCad/9.0/3rdparty"),
        ("win32", {"KICAD_CONFIG_HOME": "{home}/own"}, "own", None),
    ],
)
def test_platform_folders(
    tmp_path: Path, platform: str, env: dict[str, str], config: str, third_party: str | None
) -> None:
    (tmp_path / config / "9.0").mkdir(parents=True)
    values = {k: v.format(home=tmp_path) for k, v in env.items()}
    paths = find_paths(None, 10, env={"HOME": str(tmp_path), **values}, platform=platform)
    assert paths.config_dir == tmp_path / config / "9.0"
    if third_party:
        assert paths.third_party == tmp_path / third_party


@pytest.mark.parametrize("platform", ["linux", "win32", "darwin"])
def test_stock_data_home(tmp_path: Path, platform: str) -> None:
    (tmp_path / "stock/symbols").mkdir(parents=True)
    env = {"HOME": str(tmp_path), "KICAD_STOCK_DATA_HOME": str(tmp_path / "stock")}
    found = find_paths(None, 10, env=env, platform=platform).variable("KICAD10_SYMBOL_DIR")
    assert (found == str(tmp_path / "stock/symbols")) == (platform != "darwin")


def test_config_version_follows_the_detected_kicad(tmp_path: Path) -> None:
    env = {"HOME": str(tmp_path), "KICAD_CONFIG_HOME": str(tmp_path)}
    for version in ("9.0", "10.0", "11.0"):
        (tmp_path / version).mkdir()
    for major, version in ((9, "9.0"), (10, "10.0"), (11, "11.0"), (None, "10.0")):
        assert find_paths(None, major, env=env).config_dir == tmp_path / version


def test_variables(world: World, tmp_path: Path) -> None:
    common = world.config / "kicad_common.json"
    common.write_text(json.dumps({"environment": {"vars": {"MY_LIBS": "${BASE}/libs"}}}))
    env = {
        "HOME": str(tmp_path),
        "KICAD_CONFIG_HOME": str(tmp_path / "config"),
        "KICAD10_SYMBOL_DIR": str(world.symbols),
        "BASE": "/base",
        "MY_LIBS": "/hidden by the user's own value",
    }
    paths = find_paths(None, 10, env=env)
    assert paths.expand("${MY_LIBS}/a", {}) == ("/base/libs/a", [])
    for name in ("KICAD9_SYMBOL_DIR", "KICAD_SYMBOL_DIR", "KISYSSYM"):
        assert paths.variable(name) == str(world.symbols)
    assert paths.expand("${NO}/${KIPRJMOD}", {}) == ("${NO}/${KIPRJMOD}", ["NO", "KIPRJMOD"])
    common.write_text('{"environment": {"vars": null}}')
    assert find_paths(None, 10, env=env).user_variables == {}


def test_moved_app_bundle(world: World, tmp_path: Path) -> None:
    contents = tmp_path / "New/KiCad.app/Contents"
    cli = contents / "MacOS/kicad-cli"
    library = contents / "SharedSupport/symbols/Device.kicad_sym"
    for file in (cli, library):
        file.parent.mkdir(parents=True)
        file.write_text("")
    row = "/Old/KiCad.app/Contents/SharedSupport/symbols/Device.kicad_sym"
    world.table(world.config / "sym-lib-table", [("Device", row)])
    libs = Libraries(find_paths(str(cli), 10, platform="darwin"), None, lambda code, text: None)
    found = libs.listing(Kind.SYMBOL)[0].row.path
    assert found is not None
    assert found.samefile(library)


def test_cache_follows_the_file_and_is_bounded(
    tmp_path: Path, world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(libraries, "_symbol_cache", libraries._Cache(5))  # pyright: ignore[reportPrivateUsage]
    path = world.symbol_library(tmp_path / "a.kicad_sym", symbol("A", pin("1")))
    first = load_symbols(path)
    assert load_symbols(path) is first
    for i in range(4):
        load_symbols(world.symbol_library(tmp_path / f"{i}.kicad_sym", symbol("X")))
    assert load_symbols(path) is not first
    stale = load_symbols(path)
    world.symbol_library(path, symbol("Longer", pin("1")))
    assert load_symbols(path).names == ["Longer"]
    with pytest.raises(OkmError, match="changed while"):
        stale.symbol("A")


def test_names() -> None:
    assert split_lib_id("Device:R") == ("Device", "R")
    assert split_lib_id("Lib:a:b") == ("Lib", "a:b")
    assert [split_lib_id(t) for t in ("C:\\x", "C:/x", "R", "a/b:c", "Lib:", ":R")] == [None] * 6
    assert split_lib_id("L:R") == ("L", "R")  # KiCad accepts one-letter nicknames
    assert sorted(["10", "A10", "2", "A2", "1"], key=natural_key) == ["1", "2", "10", "A2", "A10"]
    assert NamePattern("a*b").found_in("xxAzzB")
    assert not NamePattern("b*a").found_in("ab")
    assert NamePattern("*b").match("ab") == "substring"
    assert nearest("lm385", ["LM358", "LM385", "XX385", "NE555"])[:2] == ["LM385", "LM358"]
    assert nearest("R", ["C", "L", "r"]) == ["r"]
