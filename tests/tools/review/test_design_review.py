# SPDX-License-Identifier: Apache-2.0
"""The consolidated review and its verdict."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from open_kicad_mcp.handles import file_revision
from open_kicad_mcp.kicad.board import BoardDoc
from open_kicad_mcp.kicad.discovery import private_env
from open_kicad_mcp.kicad.sandbox import SandboxInstall
from open_kicad_mcp.kicad.sexpr import build, parse_file
from tests.fixtures.generator import FixtureProject, write_divider_project
from tests.helpers import Tools

from .circuits import audited, tree

Json = dict[str, Any]
CHECKS = ["erc", "decoupling", "connections", "power_rails", "bom_health", "manufacturing", "drc"]


def tidy_divider(folder: Path, major: int) -> FixtureProject:
    """The divider, without a supply name, with part numbers: it passes every check."""
    project = write_divider_project(folder, major=major)
    for path in (project.schematic, project.board):
        path.write_bytes(path.read_bytes().replace(b"VIN", b"SIG"))
    document = parse_file(project.schematic)
    for symbol in document.root.find_all("symbol"):
        if symbol.find("lib_id") is not None:
            font = build("effects", build("font", build("size", 1.27, 1.27)), build("hide", True))
            symbol.append(build("property", "MPN", "X-1", build("at", 0, 0, 0), font))
    project.schematic.write_bytes(document.to_bytes())
    board = BoardDoc.parse(project.board.read_bytes(), file_revision)
    for i, footprint in enumerate(board.footprints()):
        font = build("effects", build("font", build("size", 1, 1)))
        footprint.append(
            build(
                "property",
                "MPN",
                "X-1",
                build("at", 0, 0, 0),
                build("layer", "F.Fab"),
                build("hide", True),
                build("uuid", f"00000000-0000-4000-9000-{i:012d}"),
                font,
            )
        )
    project.board.write_bytes(board.document.to_bytes())
    return project


class Bench:
    def __init__(self, tmp_path: Path, install: SandboxInstall | None, cli: Path | None = None):
        self.root = tmp_path
        self.major = int(install.version.split(".")[0]) if install else 10
        found = cli or (install.cli if install else tmp_path / "no-kicad-cli")
        self.tools = Tools(tmp_path, kicad_cli=str(found))

    async def review(self, schematic: Path, **arguments: Any) -> Json:
        return await self.tools.ok("run_design_review", schematic=str(schematic), **arguments)


@pytest.fixture
def bench(tmp_path: Path) -> Bench:
    return Bench(tmp_path, None)


@pytest.fixture
def kicad_bench(
    kicad_install: SandboxInstall, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Bench:
    for name, value in private_env(tmp_path / "env").items():
        monkeypatch.setenv(name, value)
    return Bench(tmp_path, kicad_install)


def diagnostics(body: Json) -> set[str]:
    return {d["code"] for d in body["diagnostics"]}


async def test_without_kicad_nothing_is_ready(bench: Bench) -> None:
    project = tidy_divider(bench.root / "p", 10)
    body = await bench.review(project.schematic, run_erc=False)
    assert (body["verdict"], body["gate"], body["status"]) == ("INCOMPLETE", "blocked", "partial")
    assert list(body["checks"]) == CHECKS
    states = {name: check["status"] for name, check in body["checks"].items()}
    assert states == {
        "erc": "skipped",
        "decoupling": "failed",
        "connections": "failed",
        "power_rails": "failed",
        "bom_health": "complete",
        "manufacturing": "skipped",
        "drc": "skipped",
    }
    assert body["checks"]["drc"]["skipped_reason"] == "no board given"
    assert {"netlist_export_failed", "check_failed"} <= diagnostics(body)
    assert body["retry"]["scope"] == ["decoupling", "connections", "power_rails"]
    assert body["coverage"]["schematic"]["symbol_instances"] == 3
    assert body["coverage"]["schematic"]["named_nets"] is None
    assert {"check": "drc", "reason": "no board given"} in body["not_checked"]


async def test_scn_sc_rev_016(bench: Bench) -> None:
    design = audited(bench.root / "p")
    design.root.symbols.clear()
    design.root.items.clear()
    body = await bench.review(design.write(), run_erc=False)
    assert "zero_symbol_instances" in diagnostics(body)
    assert body["verdict"] == "INCOMPLETE"


async def test_scn_sc_rev_017_without_kicad(bench: Bench) -> None:
    design = tree(bench.root / "p")
    design.write()
    body = await bench.review(design.sheets["ch.kicad_sch"].path, run_erc=False)
    assert "not_root_sheet" in diagnostics(body)
    assert body["checks"]["erc"]["status"] == "skipped"
    assert body["verdict"] == "INCOMPLETE"


async def test_bad_arguments_are_errors(bench: Bench) -> None:
    project = tidy_divider(bench.root / "p", 10)
    tools, schematic = bench.tools, str(project.schematic)
    error = await tools.fail("run_design_review", schematic=schematic, fab_house="acme")
    assert error["reason"] == "unknown_fab_house"
    error = await tools.fail(
        "run_design_review", schematic=schematic, board=str(bench.root / "x.kicad_pcb")
    )
    assert error["kind"] == "not_found"
    error = await tools.fail("run_design_review", schematic=schematic, max_findings_per_check=0)
    assert error["kind"] == "invalid_argument"


@pytest.mark.kicad
async def test_scn_sc_rev_013(kicad_bench: Bench) -> None:
    project = tidy_divider(kicad_bench.root / "p", kicad_bench.major)
    body = await kicad_bench.review(project.schematic, board=str(project.board))
    assert (body["diagnostics"], body["findings"]) == ([], [])
    assert (body["verdict"], body["gate"], body["status"]) == ("READY", "pass", "complete")
    assert {c["status"] for c in body["checks"].values()} == {"complete"}
    assert body["coverage"]["board"] == {"footprints": 3, "pads": 7, "named_nets": 3}
    assert body["coverage"]["schematic"]["named_nets"] == 3
    assert body["retry"] is None


@pytest.mark.kicad
async def test_scn_sc_rev_017(kicad_bench: Bench) -> None:
    project = tidy_divider(kicad_bench.root / "p", kicad_bench.major)
    body = await kicad_bench.review(project.schematic)
    assert (body["verdict"], body["status"]) == ("READY", "complete")
    assert {"check": "drc", "reason": "no board given"} in body["not_checked"]
    body = await kicad_bench.review(project.schematic, board=str(project.board), run_drc=False)
    assert (body["checks"]["drc"]["status"], body["verdict"]) == ("skipped", "INCOMPLETE")


@pytest.mark.kicad
async def test_scn_sc_rev_014(
    kicad_install: SandboxInstall, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for name, value in private_env(tmp_path / "env").items():
        monkeypatch.setenv(name, value)
    stub = tmp_path / "stub" / "kicad-cli"
    stub.parent.mkdir()
    stub.write_text(
        "#!/bin/sh\n"
        f'"{kicad_install.cli}" "$@"\n'
        'status=$?\n[ "$1 $2" = "pcb drc" ] && exit 1\nexit $status\n'
    )
    stub.chmod(0o700)
    bench = Bench(tmp_path, kicad_install, stub)
    project = tidy_divider(tmp_path / "p", bench.major)
    body = await bench.review(project.schematic, board=str(project.board))
    assert "drc_unavailable" in diagnostics(body)
    assert (body["status"], body["verdict"], body["gate"]) == ("partial", "INCOMPLETE", "blocked")
    assert body["retry"]["scope"] == ["drc"]
    assert body["checks"]["erc"]["status"] == "complete"


@pytest.mark.kicad
async def test_scn_sc_rev_015(kicad_bench: Bench) -> None:
    project = tidy_divider(kicad_bench.root / "p", kicad_bench.major)
    doc = BoardDoc.parse(project.board.read_bytes(), file_revision)
    for i in range(70):
        x, y = 106 + (i % 10) * 2, 96 + (i // 10) * 2
        doc.add(
            build(
                "segment",
                build("start", x, y),
                build("end", x + 0.5, y),
                build("width", 0.25),
                build("layer", "B.Cu"),
                doc.net_node("/OUT"),
                build("uuid", f"00000000-0000-4000-8000-{i:012d}"),
            )
        )
    project.board.write_bytes(doc.document.to_bytes())
    board = str(project.board)
    body = await kicad_bench.review(
        project.schematic, board=board, severity_filter="info", max_findings_per_check=50
    )
    drc = body["checks"]["drc"]
    assert sum(drc["counts"].values()) >= 70
    assert (drc["findings_listed"], drc["findings_truncated"]) == (50, True)
    assert sum(f["check"] == "drc" for f in body["findings"]) == 50
    assert body["counts"] == {
        level: sum(c["counts"][level] for c in body["checks"].values())
        for level in ("error", "warning", "info")
    }
    errors_only = await kicad_bench.review(project.schematic, board=board, severity_filter="error")
    assert errors_only["counts"] == body["counts"]
    assert {f["severity"] for f in errors_only["findings"]} <= {"error"}
    assert errors_only["verdict"] == body["verdict"] != "READY"
    sample = next(f for f in body["findings"] if f["check"] == "drc")
    assert sample["rule"]
    assert sample["items"]
    assert sample["location"]


@pytest.mark.kicad
async def test_audit_findings_reach_the_review(kicad_bench: Bench) -> None:
    path = audited(kicad_bench.root / "p", major=kicad_bench.major).write()
    body = await kicad_bench.review(path, run_erc=False, severity_filter="info")
    found = {(f["check"], f["code"]) for f in body["findings"]}
    assert ("decoupling", "missing_decoupling") in found
    assert ("connections", "missing_i2c_pullup") in found
    assert ("power_rails", "rail_without_test_point") in found
    assert body["counts"]["error"] >= 1
