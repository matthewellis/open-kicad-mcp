# SPDX-License-Identifier: Apache-2.0
"""Check that every KiCad feature and every tool is accounted for.

Fails when a feature in the inventory has no row, or a row with neither a tool nor an exclusion
reason; when a row names a tool the spec does not define; when a spec tool is missing from the
harness mapping, or the reverse; and when a registered tool has no spec entry.
"""

from __future__ import annotations

import csv
import re
import sys
from collections import Counter
from pathlib import Path

from open_kicad_mcp.server import build_server
from open_kicad_mcp.settings import Settings

DOCS = Path(__file__).resolve().parent.parent / "docs"
FEATURE = re.compile(r"^\| (F-[A-Z0-9-]+-\d+[a-z]?) \|", re.MULTILINE)
TOOL_ENTRY = re.compile(r"^### `([a-z0-9_]+)`(.*)$", re.MULTILINE)


def rows(path: Path) -> list[dict[str, str]]:
    with path.open(encoding="utf-8", newline="") as stream:
        return list(csv.DictReader(stream, delimiter="\t", quoting=csv.QUOTE_NONE))


def duplicates(values: list[str]) -> list[str]:
    return sorted(v for v, n in Counter(values).items() if n > 1)


def check() -> tuple[list[str], dict[str, int]]:
    problems: list[str] = []
    features = FEATURE.findall((DOCS / "kicad-feature-inventory.md").read_text(encoding="utf-8"))
    # TOOL-* rows record excluded tools, not KiCad features.
    coverage = [r for r in rows(DOCS / "coverage.tsv") if not r["Feature ID"].startswith("TOOL-")]
    covered = [r["Feature ID"] for r in coverage]
    markdown = FEATURE.findall((DOCS / "coverage.md").read_text(encoding="utf-8"))

    spec: dict[str, bool] = {}
    for path in sorted((DOCS / "spec" / "01-tools").glob("*.md")):
        if path.name == "README.md":  # holds the entry template, not tools
            continue
        for name, rest in TOOL_ENTRY.findall(path.read_text(encoding="utf-8")):
            spec[name] = not re.search(r"\((excluded|dropped)\)", rest)
    mapping = {r["tool"]: r["status"] for r in rows(DOCS / "spec" / "harness-mapping.tsv")}
    registered = set(build_server(Settings()).registry.tools)

    def report(text: str, names: set[str] | list[str]) -> None:
        problems.extend(f"{text}: {name}" for name in sorted(names))

    report("feature listed twice in the inventory", duplicates(features))
    report("feature listed twice in coverage.tsv", duplicates(covered))
    report("feature has no coverage row", set(features) - set(covered))
    report("coverage row for an unknown feature", set(covered) - set(features))
    report("coverage.md and coverage.tsv differ", set(markdown) ^ set(covered))
    for row in coverage:
        feature, status = row["Feature ID"], row["Status"]
        tools = re.sub(r"\([^)]*\)|\[[^]]*\]", "", row["Tool(s)"])
        names = re.findall(r"\b[a-z][a-z0-9]*(?:_[a-z0-9]+)+\b", tools)
        if status == "excluded":
            if not (row["Exclusion reason"] or "").strip():
                problems.append(f"exclusion without a reason: {feature}")
        elif not names:
            problems.append(f"feature has neither a tool nor an exclusion: {feature}")
        problems.extend(
            f"{feature} names a tool that the spec does not define: {name}"
            for name in names
            if status != "excluded" and not spec.get(name)
        )
    active = {name for name, status in mapping.items() if status == "active"}
    report("spec tool missing from the harness mapping", {n for n, a in spec.items() if a} - active)
    report("harness mapping names a tool without a spec entry", active - spec.keys())
    report("registered tool has no spec entry", {t for t in registered if not spec.get(t)})
    totals = {
        "features": len(features),
        "excluded": sum(r["Status"] == "excluded" for r in coverage),
        "spec tools": sum(spec.values()),
        "registered tools": len(registered),
    }
    return problems, totals


def main() -> int:
    problems, totals = check()
    print(", ".join(f"{name}: {count}" for name, count in totals.items()))
    for problem in problems:
        print(f"  {problem}")
    print(f"{len(problems)} problems" if problems else "coverage check passed")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
