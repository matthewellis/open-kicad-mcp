# SPDX-License-Identifier: Apache-2.0
"""Write a run as JSON and as a markdown summary. Both describe observed behaviour only."""

from __future__ import annotations

import json
from collections import Counter
from dataclasses import asdict
from pathlib import Path
from typing import Any

from .engine import Results


def to_json(results: Results, meta: dict[str, Any]) -> dict[str, Any]:
    return {
        **meta,
        "server_version": results.version,
        "okm": [asdict(step) for step in results.okm],
    }


def to_markdown(results: Results, meta: dict[str, Any]) -> str:
    out = ["# Harness run", "", f"- Started: {meta['started']}"]
    out.append(f"- open-kicad-mcp: {results.version or 'did not start'}")
    out.append(f"- kicad-cli: {meta['kicad_cli']}")
    totals = Counter(step.verdict for step in results.okm)
    out.append("- Steps: " + ", ".join(f"{n} {v}" for v, n in sorted(totals.items())))
    out += ["", "| Tool | Steps |", "|---|---|"]
    tools = sorted({step.tool for step in results.okm if step.tool != "file action"})
    for tool in tools:
        verdicts = Counter(step.verdict for step in results.okm if step.tool == tool)
        found = ", ".join(f"{count} {verdict}" for verdict, count in sorted(verdicts.items()))
        out.append(f"| `{tool}` | {found} |")
    sections = (("Failures", "fail"), ("Missing tools", "missing"), ("Skipped", "skipped"))
    for title, wanted in sections:
        steps = [step for step in results.okm if step.verdict == wanted]
        if not steps:
            continue
        out += ["", f"## {title}", ""]
        for step in steps:
            out.append(f"- {step.scenario} step {step.step} `{step.tool}`")
            out += [f"  - {problem}" for problem in step.problems]
    unchecked = [step for step in results.okm if step.not_checked]
    if unchecked:
        out += ["", "## Not checked while KiCad runs on this machine", ""]
        for step in unchecked:
            paths = ", ".join(step.not_checked)
            out.append(f"- {step.scenario} step {step.step} `{step.tool}`: {paths}")
    return "\n".join(out) + "\n"


def write(results: Results, meta: dict[str, Any], folder: Path) -> tuple[Path, Path]:
    folder.mkdir(parents=True, exist_ok=True)
    stem = folder / str(meta["started"]).replace(":", "").replace("+0000", "Z")
    paths = stem.with_name(stem.name + ".json"), stem.with_name(stem.name + ".md")
    text = json.dumps(to_json(results, meta), indent=2, ensure_ascii=False, default=str)
    paths[0].write_text(text + "\n", "utf-8")
    paths[1].write_text(to_markdown(results, meta), "utf-8")
    return paths
