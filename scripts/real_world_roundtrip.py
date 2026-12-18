# SPDX-License-Identifier: Apache-2.0
"""Round-trip every real-world schematic, board, symbol library and footprint through sexpr.

    uv run python scripts/real_world_roundtrip.py [--name owner/repo] [--output DIR]

Reads the fetched designs in place, one file at a time in this one process, and writes a
report in the harness style (JSON and Markdown) to ``harness/runs/real_world/``, which is
not committed. Counts and failures are by repo and file kind. Not for CI.
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from collections import Counter, defaultdict
from datetime import UTC, datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from harness.real_world import KINDS, designs, root  # noqa: E402
from harness.real_world.roundtrip import Result, round_trip  # noqa: E402

FAILURES = ("parse_error", "byte_difference", "slow", "unreadable")
OUTCOMES = ("identical", *FAILURES, "malformed", "too_big")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0] if __doc__ else None)
    parser.add_argument("--name", action="append", help="only these owner/repo names")
    parser.add_argument("--output", type=Path, default=ROOT / "harness" / "runs" / "real_world")
    args = parser.parse_args()
    if not root().is_dir():
        print(f"The real-world designs are not fetched: {root()}", file=sys.stderr)
        return 2
    chosen = [d for d in designs() if not args.name or d.name in args.name]
    started = datetime.now(UTC)
    by_repo: dict[str, Counter[str]] = defaultdict(Counter)
    by_kind: dict[str, Counter[str]] = defaultdict(Counter)
    seconds: defaultdict[str, float] = defaultdict(float)
    sizes: Counter[str] = Counter()
    failures: list[dict[str, object]] = []
    slowest: list[tuple[float, str, int]] = []
    clock = time.monotonic()
    for number, design in enumerate(chosen, 1):
        if not design.folder.is_dir():
            by_repo[design.name]["not_fetched"] += 1
            continue
        for path in design.files():
            result: Result = round_trip(path)
            kind = path.suffix
            by_repo[design.name][result.outcome] += 1
            by_kind[kind][result.outcome] += 1
            seconds[kind] += result.seconds
            sizes[kind] += result.size
            where = str(path.relative_to(design.folder))
            slowest = sorted([*slowest, (result.seconds, f"{design.name}:{where}", result.size)])
            slowest = slowest[-10:]
            if result.outcome in (*FAILURES, "malformed"):
                failures.append(
                    {
                        "repo": design.name,
                        "file": where,
                        "kind": kind,
                        "cause": result.outcome,
                        "bytes": result.size,
                        "seconds": round(result.seconds, 3),
                        "detail": result.detail,
                    }
                )
        print(
            f"[{number}/{len(chosen)}] {design.name} {dict(by_repo[design.name])}",
            file=sys.stderr,
            flush=True,
        )
    elapsed = time.monotonic() - clock
    totals = Counter[str]()
    for counts in by_kind.values():
        totals.update(counts)
    report = {
        "started": started.isoformat(timespec="seconds"),
        "elapsed_s": round(elapsed, 1),
        "root": str(root()),
        "designs": len(chosen),
        "totals": dict(totals),
        "by_kind": {
            k: {
                **dict(c),
                "seconds": round(seconds[k], 1),
                "mb": round(sizes[k] / 1e6, 1),
            }
            for k, c in sorted(by_kind.items())
        },
        "by_repo": {r: dict(c) for r, c in sorted(by_repo.items())},
        "slowest": [{"file": f, "seconds": round(s, 3), "bytes": b} for s, f, b in slowest[::-1]],
        "failures": failures,
    }
    args.output.mkdir(parents=True, exist_ok=True)
    stem = args.output / started.strftime("%Y-%m-%dT%H%M%SZ")
    stem.with_suffix(".json").write_text(json.dumps(report, indent=1) + "\n")
    stem.with_suffix(".md").write_text(_markdown(report))
    print(f"JSON: {stem.with_suffix('.json')}\nMarkdown: {stem.with_suffix('.md')}")
    print(json.dumps({"totals": report["totals"], "elapsed_s": report["elapsed_s"]}))
    return 0


def _markdown(report: dict[str, object]) -> str:
    lines = [
        "# Real-world S-expression round trip",
        "",
        f"- Started: {report['started']}",
        f"- Designs: {report['designs']}, read in place from `{report['root']}`",
        f"- Elapsed: {report['elapsed_s']} s",
        "",
        "| Kind | " + " | ".join(OUTCOMES) + " | MB | seconds |",
        "|---|" + "---|" * (len(OUTCOMES) + 2),
    ]
    by_kind: dict[str, dict[str, object]] = report["by_kind"]  # type: ignore[assignment]
    for kind in KINDS:
        counts = by_kind.get(kind, {})
        cells = [str(counts.get(o, 0)) for o in OUTCOMES]
        lines.append(
            f"| `{kind}` | "
            + " | ".join(cells)
            + f" | {counts.get('mb', 0)} | {counts.get('seconds', 0)} |"
        )
    totals: dict[str, int] = report["totals"]  # type: ignore[assignment]
    lines += ["", "**Totals:** " + ", ".join(f"{o} {totals.get(o, 0)}" for o in OUTCOMES), ""]
    lines += ["## Repos with failures", "", "| Repo | " + " | ".join(OUTCOMES) + " |"]
    lines.append("|---|" + "---|" * len(OUTCOMES))
    by_repo: dict[str, dict[str, int]] = report["by_repo"]  # type: ignore[assignment]
    for repo, counts in by_repo.items():
        if any(counts.get(o) for o in (*FAILURES, "not_fetched")):
            cells = " | ".join(str(counts.get(o, 0)) for o in OUTCOMES)
            lines.append(f"| {repo} | {cells} |")
    failures: list[dict[str, object]] = report["failures"]  # type: ignore[assignment]
    for cause in (*FAILURES, "malformed"):
        found = [f for f in failures if f["cause"] == cause]
        if found:
            lines += ["", f"## {cause} ({len(found)})", ""]
            lines += [f"- {f['repo']}: `{f['file']}`: {f['detail']}" for f in found]
    slowest: list[dict[str, object]] = report["slowest"]  # type: ignore[assignment]
    lines += ["", "## Slowest files", ""]
    lines += [f"- {s['file']}: {s['seconds']} s, {s['bytes']} bytes" for s in slowest]
    return "\n".join(lines) + "\n"


if __name__ == "__main__":
    raise SystemExit(main())
