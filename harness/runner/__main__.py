# SPDX-License-Identifier: Apache-2.0
"""``python -m harness.runner``: run the scenarios and write a report to ``harness/runs/``."""

from __future__ import annotations

import argparse
import asyncio
import dataclasses
import sys
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from open_kicad_mcp.kicad.sandbox import find_sandbox_installs

from . import report
from .drivers import HARNESS, okm_config
from .engine import Engine
from .isolation import IsolationError, base_env, new_root, prove, remove_root
from .oracles import Oracles
from .scenarios import KICAD_VERSIONS, NIGHTLY, load_scenarios


async def run(options: argparse.Namespace) -> int:
    scenarios = load_scenarios(HARNESS / "scenarios", options.domain)
    if options.scenario:
        unknown = set(options.scenario) - {s.id for s in scenarios}
        if unknown:
            print(f"unknown scenarios: {', '.join(sorted(unknown))}", file=sys.stderr)
            return 2
        scenarios = [s for s in scenarios if s.id in options.scenario]
    if options.shard:
        # CI splits the scenarios over jobs: every n-th one, so each job gets every domain.
        index, count = options.shard
        scenarios = scenarios[index - 1 :: count]
    if options.kicad in KICAD_VERSIONS:
        # Scenarios that name no release run on the one asked for; pinned ones keep theirs.
        # KiCad 11 has no file format of its own yet, so there they keep the newest one.
        scenarios = [
            s if s.kicad_version else dataclasses.replace(s, kicad_version=options.kicad)
            for s in scenarios
        ]

    try:
        proof = prove()
    except (IsolationError, OSError) as exc:
        print(f"refusing to start any server: {exc}", file=sys.stderr)
        return 3
    print("isolation proven: " + ", ".join(f"{k} {v}" for k, v in proof.verdicts.items()))

    installs = find_sandbox_installs()
    if options.kicad:
        # The oracles and report follow the release asked for.
        chosen = [i for i in installs if str(i.series) == options.kicad]
        if not chosen:
            print(f"KiCad {options.kicad} is not installed", file=sys.stderr)
            return 2
        installs = chosen + [i for i in installs if i not in chosen]
    root = new_root("oracle")
    oracles = Oracles(installs[0].cli, base_env(root)) if installs else None
    engine = Engine(okm_config(), oracles, installs)
    meta: dict[str, Any] = {
        "started": datetime.now(UTC).isoformat(timespec="seconds"),
        "kicad_cli": installs[0].version if installs else "not available",
        "isolation": proof.verdicts,
    }
    try:
        for scenario in scenarios:
            start = time.monotonic()
            await engine.run(scenario)
            took = time.monotonic() - start
            print(f"{scenario.id} {scenario.title} ({took:.1f} s)", flush=True)
    finally:
        remove_root(root)
    paths = report.write(engine.results, meta, Path(options.output))
    print(f"\n{paths[1].read_text('utf-8')}\nJSON: {paths[0]}\nMarkdown: {paths[1]}")
    return 1 if any(step.verdict not in ("pass", "skipped") for step in engine.results.okm) else 0


def _shard(text: str) -> tuple[int, int]:
    index, _, count = text.partition("/")
    if not (index.isdigit() and count.isdigit() and 1 <= int(index) <= int(count)):
        raise argparse.ArgumentTypeError(f"expected I/N with 1 <= I <= N, not {text!r}")
    return int(index), int(count)


def main() -> int:
    parser = argparse.ArgumentParser(prog="python -m harness.runner", description=__doc__)
    parser.add_argument("--scenario", action="append", metavar="ID", help="run only this one")
    parser.add_argument(
        "--domain",
        action="append",
        choices=sorted(path.stem for path in (HARNESS / "scenarios").glob("*.toml")),
        help="run only the scenarios of this domain's file",
    )
    parser.add_argument(
        "--kicad",
        choices=[*KICAD_VERSIONS, NIGHTLY],
        help=f"run every scenario that names no KiCad release on this one (default: the newest);"
        f" {NIGHTLY} is a nightly build, given fixtures in the newest known format",
    )
    parser.add_argument(
        "--shard",
        type=_shard,
        metavar="I/N",
        help="run only share I of N of the scenarios (every N-th, starting at the I-th)",
    )
    parser.add_argument("--output", default=str(HARNESS / "runs"), metavar="DIR")
    return asyncio.run(run(parser.parse_args()))


if __name__ == "__main__":
    sys.exit(main())
