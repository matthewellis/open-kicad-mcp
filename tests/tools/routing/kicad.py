# SPDX-License-Identifier: Apache-2.0
"""What KiCad itself says about a routed board."""

from __future__ import annotations

import shutil
from collections import Counter
from pathlib import Path

from open_kicad_mcp.kicad.cli import CliRunner, Violation, run_drc
from open_kicad_mcp.kicad.discovery import private_env
from open_kicad_mcp.kicad.sandbox import SandboxInstall

#: What DRC calls copper of two nets that overlaps.
SHORTS = {"shorting_items", "tracks_crossing"}


def runner(install: SandboxInstall, home: Path) -> CliRunner:
    home.mkdir(parents=True, exist_ok=True)
    return CliRunner(install.cli, env=private_env(home), timeout_s=120)


async def drc(install: SandboxInstall, board: Path, work: Path) -> list[Violation]:
    """All violations of a copy of the board, so that KiCad never writes beside the original."""
    work.mkdir(parents=True, exist_ok=True)
    for file in (board, board.with_suffix(".kicad_pro"), board.with_suffix(".kicad_dru")):
        if file.exists():
            shutil.copy(file, work / file.name)
    cli = runner(install, work / "home")
    report, _ = await run_drc(cli, work / board.name, extra_args=["--all-track-errors"])
    return list(report.violations or ())


async def shorts(install: SandboxInstall, board: Path, work: Path) -> Counter[str]:
    found = await drc(install, board, work)
    return Counter(v.rule for v in found if v.rule in SHORTS)
