# SPDX-License-Identifier: Apache-2.0
"""KiCad 9 and 10 load what generate_footprint writes."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from open_kicad_mcp.kicad.sandbox import SandboxInstall
from open_kicad_mcp.standards import PACKAGED
from tests.fixtures.generator import write_divider_project
from tests.helpers import Tools

from .test_authoring_kicad import Cli
from .test_generating import CHIP, FPC, OVERRIDE, QFN, install

pytestmark = pytest.mark.kicad


@pytest.fixture
def cli(kicad_install: SandboxInstall, tmp_path: Path) -> Cli:
    return Cli(kicad_install, tmp_path)


async def test_kicad_loads_generated_footprints(tools: Tools, cli: Cli, tmp_path: Path) -> None:
    shipped = json.loads((PACKAGED / "ipc7351b_land.json").read_text())
    install(tools, dict(OVERRIDE, families={**OVERRIDE["families"], **shipped["families"]}))
    fixture = write_divider_project(tmp_path / "p", major=cli.major)
    pretty = fixture.footprint_library  # holds a footprint in the project's format already
    before = len(list(pretty.glob("*.kicad_mod")))
    soic = {
        "body": {"length": 4.9, "width": 3.9, "height": 1.75},
        "pins": 8,
        "pitch": 1.27,
        "lead_span": {"min": 5.8, "max": 6.2},
        "lead_width": {"min": 0.31, "max": 0.51},
        "lead_length": {"min": 0.4, "max": 1.27},
    }
    bga = {
        "body": {"length": 9, "width": 9},
        "pins": {"rows": 10, "columns": 10},
        "pitch": 0.8,
        "ball_diameter": 0.4,
        "depopulated": ["A1"],
    }
    vias = dict(QFN["exposed_pad"], vias={"rows": 2, "cols": 2, "drill": 0.3})
    parts: list[tuple[str, dict[str, object]]] = [
        ("chip", CHIP),
        ("soic", soic),
        ("qfn", dict(QFN, exposed_pad=vias)),
        ("bga", bga),
        ("dip", {"pins": 8, "row_spacing": 7.62, "lead_width": {"min": 0.4, "max": 0.5}}),
        ("pin_header", {"pins": 4, "drill": 1.0}),
        ("fpc", FPC),
        ("qr_code", {"qr": {"text": "https://example.org"}}),
    ]
    for kind, package in parts:
        await tools.ok(
            "generate_footprint",
            library=str(pretty),
            kind=kind,
            package=package,
            model={"kind": "placeholder_box"} if kind == "soic" else {"kind": "none"},
        )
    drawn = tmp_path / "fp-svg"
    drawn.mkdir()  # kicad-cli does not create it
    cli("fp", "export", "svg", "-o", str(drawn), str(pretty))
    assert len(list(drawn.glob("*.svg"))) == before + len(parts)
