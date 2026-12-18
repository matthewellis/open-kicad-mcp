# SPDX-License-Identifier: Apache-2.0
"""A second Claude session that reviews and rates one result, for the improvement loop.

The reviewer can only read files in the case folder (the brief, the measurements, the pictures,
the transcript and the design itself). It has no MCP servers, no shell and no write access. It
rates the design and the session against a fixed rubric and proposes concrete changes to the
server, its skills, the brief or the harness, each with the evidence that prompted it.
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from .session import Transcript, check_init, run_claude

RATINGS = {
    "brief_fit": "Does the design do what the brief asked: parts, values, interfaces, size?",
    "electrical": "Is the circuit right: connections, values, decoupling, pin use, ratings?",
    "schematic": "Is the schematic readable: placement, wiring, labels, power symbols?",
    "layout": "Placement, routing, track widths for power, pours, silkscreen, mounting.",
    "manufacturability": "Clean DRC, sensible footprints, complete fabrication outputs.",
    "process": "Was the session efficient: wasted calls, errors, recoveries, guessing?",
}
TARGETS = ("server", "skills", "brief", "harness")
#: Read, plus the tool --json-schema adds for the answer.
REVIEWER_TOOLS = frozenset({"Read", "StructuredOutput"})

SCHEMA: dict[str, Any] = {
    "type": "object",
    "required": ["overall", "ratings", "verdict", "findings", "improvements"],
    "properties": {
        "overall": {"type": "integer", "minimum": 1, "maximum": 10},
        "ratings": {
            "type": "object",
            "required": list(RATINGS),
            "properties": {k: {"type": "integer", "minimum": 1, "maximum": 5} for k in RATINGS},
        },
        "verdict": {"type": "string"},
        "findings": {
            "type": "array",
            "items": {
                "type": "object",
                "required": ["severity", "area", "finding", "evidence"],
                "properties": {
                    "severity": {"enum": ["high", "medium", "low"]},
                    "area": {"enum": list(RATINGS)},
                    "finding": {"type": "string"},
                    "evidence": {"type": "string"},
                },
            },
        },
        "similarity": {
            "type": "object",
            "required": ["score", "reasons"],
            "properties": {
                "score": {"type": "integer", "minimum": 1, "maximum": 10},
                "reasons": {"type": "string"},
            },
        },
        "improvements": {
            "type": "array",
            "items": {
                "type": "object",
                "required": ["target", "change", "why", "evidence"],
                "properties": {
                    "target": {"enum": list(TARGETS)},
                    "change": {"type": "string"},
                    "why": {"type": "string"},
                    "evidence": {"type": "string"},
                },
            },
        },
    },
}

REVIEWER = """\
You review designs that another Claude session built with the open-kicad-mcp server from a \
written brief. Your review feeds an improvement loop: the people who maintain the server, its \
skills and these briefs act on what you find, then run the brief again.

Read review-input.md in the current folder first. It lists everything else you may read: the \
pictures (look at every one), the measurements, the session's errors and the design files.

Be a strict, specific hardware reviewer. Judge the design as an engineer would before ordering \
boards, not by whether the checks passed. Every finding and improvement must cite evidence: a \
reference designator, a net, a check, a picture, or a tool call and its error.

Ratings are 1 (poor) to 5 (excellent):
{ratings}
overall is 1 to 10 for the design as a whole.

Improvements say what to change so the next run goes better, and where:
- server: a tool's behaviour, error message, defaults or description in open-kicad-mcp;
- skills: the guidance the building session was given (shown in review-input.md);
- brief: the brief was unclear or asked for something impossible;
- harness: the evaluation itself measured or showed something wrongly.
Prefer a few precise, high-value improvements over many vague ones.

When review-input.md has a section "The original design", the brief was written from that \
design. Then also give similarity: 1 (unrelated) to 10 (equivalent circuit and board), judged \
on function, circuit, parts and board, not on designators or drawing style, with reasons. Look \
at the original's pictures beside the build's. A build that differs from the original but \
meets the brief better is not penalised in the other ratings. Leave similarity out otherwise.
"""


def review_input(case: Mapping[str, Any], case_dir: Path, run: Path) -> str:
    """The reviewer's starting document, written into the case folder."""
    session = case.get("session") or {}
    scores = case.get("score") or {}
    pictures = [run / path for path in (case.get("pictures") or {}).values()]
    design = sorted(
        p for p in (case_dir / "design").rglob("*") if p.suffix in (".kicad_sch", ".kicad_pcb")
    )
    calls = [name.split("__")[-1] for name in case.get("calls_in_order") or []]
    lines = [
        f"# Review: {case['brief']['id']}",
        "",
        "## The brief (the user message the building session got)",
        "",
        case["brief"]["prompt"],
        "",
        "## Instructions and guidance the building session got",
        "",
        "```",
        case.get("instructions", ""),
        "```",
        "",
        "## Automatic checks (kicad-cli)",
        "",
        *[f"- {'PASS' if ok else 'FAIL'}: {name}" for name, ok in scores.get("checks", {}).items()],
        "",
        "## Measurements",
        "",
        "```json",
        json.dumps({k: v for k, v in scores.items() if k != "checks"}, indent=1),
        "```",
        "",
        "## The session",
        "",
        f"- turns {session.get('turns')}, {session.get('duration_s')} s, "
        f"{session.get('tool_calls')} tool calls, {session.get('tool_errors')} errors, "
        f"stopped by harness: {session.get('stopped') or 'no'}",
        f"- calls in order: {', '.join(calls)}",
        "",
        "### Tool errors",
        "",
        *[f"- {e['tool']}: {e['text']}" for e in session.get("error_texts") or []],
        "",
        "### The building session's own summary",
        "",
        session.get("final_message") or "(none)",
        "",
        *original_section(case, run),
        "## Files to read",
        "",
        "Pictures (read every one):",
        *[f"- {p}" for p in pictures],
        "",
        "The building session's narration, tool calls and results, step by step:",
        f"- {case_dir / 'trace.md'}",
        "",
        "Design files (read them for detail; they are KiCad S-expressions):",
        *[f"- {p}" for p in design],
    ]
    return "\n".join(lines) + "\n"


def original_section(case: Mapping[str, Any], run: Path) -> list[str]:
    if "comparison" not in case:
        return []
    original = case.get("original") or {}
    parts = original.get("parts") or {}
    return [
        f"## The original design ({case['brief'].get('reference')}, "
        f"brief level: {case['brief'].get('level')})",
        "",
        "Measured comparison with the build:",
        "",
        "```json",
        json.dumps(case["comparison"], indent=1),
        "```",
        "",
        "Original parts:",
        "",
        *[f"- {ref}: {p['value']} ({p['footprint']})" for ref, p in parts.items()],
        "",
        "Original pictures (read every one):",
        *[f"- {run / path}" for path in (case.get("original_pictures") or {}).values()],
        "",
    ]


def parse_review(transcript: Transcript) -> dict[str, Any] | None:
    """The structured review, from the result event or a JSON block in the final message."""
    structured = transcript.result.get("structured_output")
    if isinstance(structured, Mapping):
        return dict(structured)
    text = str(transcript.result.get("result") or "")
    for candidate in [*re.findall(r"```(?:json)?\s*(\{.*?\})\s*```", text, re.DOTALL), text]:
        try:
            data = json.loads(candidate)
        except json.JSONDecodeError:
            continue
        if isinstance(data, Mapping) and "overall" in data:
            return dict(data)
    return None


def reviewer_command(claude: str, case_dir: Path, model: str | None) -> list[str]:
    ratings = "\n".join(f"- {name}: {question}" for name, question in RATINGS.items())
    command = [
        claude,
        "--print",
        "--output-format", "stream-json",
        "--verbose",
        "--tools", "Read",
        "--allowedTools", f"Read({case_dir.resolve()}/**)",
        "--strict-mcp-config",
        "--permission-prompts", "none",
        "--setting-sources", "project",
        "--disable-slash-commands",
        "--no-session-persistence",
        "--json-schema", json.dumps(SCHEMA),
        "--append-system-prompt", REVIEWER.format(ratings=ratings),
    ]  # fmt: skip
    if model:
        command += ["--model", model]
    return [*command, "Review this result. Start with review-input.md."]


def review_case(
    case: dict[str, Any], case_dir: Path, run: Path, claude: str, model: str | None
) -> dict[str, Any]:
    (case_dir / "review-input.md").write_text(review_input(case, case_dir, run), "utf-8")
    transcript = run_claude(
        reviewer_command(claude, case_dir, model),
        case_dir,
        case_dir / "review-transcript.jsonl",
        20 * 60,
        lambda init: check_init(init, tools=REVIEWER_TOOLS, servers=frozenset()),
    )
    review = parse_review(transcript)
    result = {
        "review": review,
        "model": transcript.init.get("model"),
        "files_read": transcript.tool_calls.get("Read", 0),
        "stopped": transcript.stopped,
    }
    (case_dir / "review.json").write_text(json.dumps(result, indent=2), "utf-8")
    return result


def feedback_markdown(cases: Sequence[Mapping[str, Any]]) -> str:
    """Every improvement from a run, grouped by where the change belongs."""
    lines = ["# Improvements proposed by the reviewer", ""]
    for target in TARGETS:
        items = [
            (case["brief"]["id"], item)
            for case in cases
            for item in ((case.get("review") or {}).get("review") or {}).get("improvements", [])
            if item.get("target") == target
        ]
        if not items:
            continue
        lines += [f"## {target}", ""]
        for brief_id, item in items:
            lines.append(f"- **{item.get('change')}** ({brief_id})")
            lines.append(f"  - why: {item.get('why')}")
            lines.append(f"  - evidence: {item.get('evidence')}")
        lines.append("")
    return "\n".join(lines)
