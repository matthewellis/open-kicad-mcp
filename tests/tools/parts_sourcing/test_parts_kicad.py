# SPDX-License-Identifier: Apache-2.0
"""What the parts tools say about KiCad's own libraries, checked against KiCad 9 and 10."""

from __future__ import annotations

from pathlib import Path

import pytest

from open_kicad_mcp.kicad.libraries import find_paths
from open_kicad_mcp.kicad.sandbox import SandboxInstall
from open_kicad_mcp.providers.packages import (
    CHIP_METRIC,
    STOCK_FOOTPRINTS,
    footprint_hints,
    parse_package,
)

pytestmark = pytest.mark.kicad


def test_every_hint_is_a_stock_footprint(kicad_install: SandboxInstall) -> None:
    major = int(kicad_install.version.split(".")[0])
    stock = find_paths(str(kicad_install.cli), major).stock.values()
    folder = next(p for p in stock if p.name == "footprints")
    hints = set(STOCK_FOOTPRINTS)
    for code in CHIP_METRIC:
        for category in ("Resistors", "Capacitors", "LED"):
            hints |= set(footprint_hints(parse_package(code), category))
    assert len(hints) > 40
    for hint in hints:
        library, _, name = hint.partition(":")
        assert Path(folder, f"{library}.pretty", f"{name}.kicad_mod").is_file(), hint
