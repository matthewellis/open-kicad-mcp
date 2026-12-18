# SPDX-License-Identifier: Apache-2.0
"""Run OKM's read-only tools over the real-world designs and report counts and failures.

    uv run python scripts/real_world_reads.py [--name owner/repo ...] [--max-projects 3]

One stdio server at a time, restarted every ``--restart-every`` projects and after any failure.
Boards above 30 MB are counted ``too_big``. The report (JSON lines and Markdown) goes to
``--output``, outside version control by default. It names repos, projects and tools; it keeps
the server's own messages and never copies design files.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import re
import shutil
import sys
import tempfile
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any

REPOSITORY = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPOSITORY))

from harness.real_world import catalog_entries, designs, root  # noqa: E402
from harness.real_world.reads import (  # noqa: E402
    SUSPECT_REFUSALS,
    ProjectRun,
    as_rows,
    copy_repo,
    okm_server,
    projects,
    run_project,
)

BAD = ("internal_error", "failure", "implausible")


async def main(args: argparse.Namespace) -> int:
    tiers = tuple(args.tier) if args.tier else ("A", "B")
    chosen = [d for d in designs(tiers) if not args.name or d.name in args.name]
    if args.start:
        chosen = chosen[[d.name for d in chosen].index(args.start) :]
    chosen = chosen[: args.limit] if args.limit else chosen
    main_pcb = {e["name"]: e.get("main_pcb") for e in catalog_entries()}
    output = Path(args.output)
    output.mkdir(parents=True, exist_ok=True)
    log = output / "calls.jsonl"
    if not args.append:
        log.unlink(missing_ok=True)
    scratch = Path(tempfile.mkdtemp(prefix="okm-rw-")).resolve()
    runs: list[ProjectRun] = []
    served = 0
    stack: contextlib.AsyncExitStack | None = None
    server = None
    try:
        for number, design in enumerate(chosen, 1):
            if not design.folder.is_dir():
                continue
            work = scratch / "work"
            copied = copy_repo(design, work)
            found = projects(design, copied, main_pcb.get(design.name), args.max_projects)
            for project in found:
                if server is None or served >= args.restart_every:
                    if stack is not None:
                        await stack.aclose()
                    stack = contextlib.AsyncExitStack()
                    server = await stack.enter_async_context(okm_server(scratch / "root", work))
                    served = 0
                run = await run_project(server, design.name, project, copied)
                served += 1
                runs.append(run)
                with log.open("a") as sink:
                    for row in as_rows([run]):
                        sink.write(json.dumps(row) + "\n")
                    sink.write(
                        json.dumps(
                            {
                                "project_end": run.project,
                                "repo": run.repo,
                                "rss_mb": run.server_rss_mb,
                                "seconds": run.seconds,
                            }
                        )
                        + "\n"
                    )
                bad = sum(c.outcome in BAD for c in run.calls)
                print(
                    f"[{number}/{len(chosen)}] {design.name} {run.project}: {len(run.calls)} calls,"
                    f" {bad} bad, {run.seconds:.0f} s, server {run.server_rss_mb or 0:.0f} MB",
                    flush=True,
                )
                if any(c.outcome == "failure" for c in run.calls):
                    served = args.restart_every  # restart before the next project
            shutil.rmtree(copied, ignore_errors=True)
    finally:
        if stack is not None:
            with contextlib.suppress(Exception):
                await stack.aclose()
        shutil.rmtree(scratch, ignore_errors=True)
    report(log, output / "report.md")
    print(f"Report: {output / 'report.md'}")
    return 0


def _cause(row: dict[str, Any]) -> str:
    """A failure's group: tool, outcome and its message with numbers and quoted text blanked."""
    detail = re.sub(r"'[^']*'|\"[^\"]*\"", "<…>", row.get("detail") or "")
    detail = re.sub(r"\d+(\.\d+)?", "N", detail)[:120]
    return f"{row['tool']} | {row['outcome']} {row.get('kind') or ''} | {detail}"


def report(log: Path, target: Path) -> None:
    rows = [json.loads(line) for line in log.read_text().splitlines() if line.strip()]
    calls = [r for r in rows if "tool" in r]
    ends = [r for r in rows if "project_end" in r]
    by_tool: dict[str, Counter[str]] = defaultdict(Counter)
    by_repo: dict[str, Counter[str]] = defaultdict(Counter)
    kinds: Counter[str] = Counter()
    for row in calls:
        by_tool[row["tool"]][row["outcome"]] += 1
        by_repo[row["repo"]][row["outcome"]] += 1
        if row["outcome"] == "refused":
            kinds[f"{row['tool']}: {row['kind']}"] += 1
    totals = Counter(r["outcome"] for r in calls)
    outcomes = ["ok", "refused", "internal_error", "failure", "implausible", "too_big"]
    lines = [
        "# Real-world read-only tools",
        "",
        f"Repos: {len(by_repo)}. Projects: {len(ends)}. Calls: {len(calls)}.",
        "",
        "| " + " | ".join(outcomes) + " |",
        "|" + "---|" * len(outcomes),
        "| " + " | ".join(str(totals[o]) for o in outcomes) + " |",
        "",
        "## By tool",
        "",
        "| Tool | " + " | ".join(outcomes) + " | mean s |",
        "|---|" + "---|" * (len(outcomes) + 1),
    ]
    seconds: dict[str, list[float]] = defaultdict(list)
    for row in calls:
        seconds[row["tool"]].append(row.get("seconds") or 0.0)
    for tool in sorted(by_tool):
        mean = sum(seconds[tool]) / max(1, len(seconds[tool]))
        counts = " | ".join(str(by_tool[tool][o]) for o in outcomes)
        lines.append(f"| `{tool}` | {counts} | {mean:.2f} |")
    lines += [
        "",
        "## Repos with bad calls",
        "",
        "| Repo | " + " | ".join(BAD) + " |",
        "|---|---|---|---|",
    ]
    for repo in sorted(by_repo):
        if any(by_repo[repo][o] for o in BAD):
            lines.append(f"| {repo} | " + " | ".join(str(by_repo[repo][o]) for o in BAD) + " |")
    groups: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for row in calls:
        if row["outcome"] in BAD or row.get("kind") in SUSPECT_REFUSALS:
            groups[_cause(row)].append(row)
    lines += ["", "## Failures by cause", ""]
    for cause, members in sorted(groups.items(), key=lambda g: -len(g[1])):
        where = sorted({f"{m['repo']}:{m['project']}" for m in members})
        lines.append(f"- **{len(members)}** {cause}  \n  e.g. {', '.join(where[:3])}")
    lines += ["", "## Refusals by tool and kind", ""]
    lines += [f"- {n} {k}" for k, n in kinds.most_common()]
    rss = [e["rss_mb"] for e in ends if e.get("rss_mb")]
    if rss:
        lines += [
            "",
            "## Server memory",
            "",
            (
                f"RSS after each project: first {rss[0]:.0f} MB, max {max(rss):.0f} MB, "
                f"last {rss[-1]:.0f} MB, over {len(rss)} projects."
            ),
        ]
    target.write_text("\n".join(lines) + "\n")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--name", action="append", help="only this repo (owner/repo)")
    parser.add_argument("--tier", action="append", choices=("A", "B"), help="only this tier")
    parser.add_argument("--start", help="begin at this repo, in catalog order")
    parser.add_argument("--limit", type=int, default=0, help="at most this many repos")
    parser.add_argument("--max-projects", type=int, default=3, help="projects per repo")
    parser.add_argument("--restart-every", type=int, default=20)
    parser.add_argument("--append", action="store_true", help="add to an earlier calls.jsonl")
    parser.add_argument("--report-only", action="store_true")
    parser.add_argument("--output", default=str(REPOSITORY / ".scratch" / "real-world-reads"))
    parsed = parser.parse_args()
    if parsed.report_only:
        report(Path(parsed.output) / "calls.jsonl", Path(parsed.output) / "report.md")
        raise SystemExit(0)
    if not root().is_dir():
        raise SystemExit(f"The real-world designs are not fetched ({root()}).")
    raise SystemExit(asyncio.run(main(parsed)))
