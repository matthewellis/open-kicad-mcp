# SPDX-License-Identifier: Apache-2.0
"""Run briefs through Claude Code and open-kicad-mcp, then score and draw the results.

    uv run python -m harness.prompt_eval --list
    uv run python -m harness.prompt_eval --show ldo-breakout     # the exact prompt, nothing runs
    uv run python -m harness.prompt_eval ldo-breakout led-blinker
    uv run python -m harness.prompt_eval --all --model opus
    uv run python -m harness.prompt_eval --review harness/runs/prompt-eval/<run>   # review again
    uv run python -m harness.prompt_eval --write-briefs sonde_xilinx   # reference briefs
    uv run python -m harness.prompt_eval ref-sonde_xilinx-functional ref-sonde_xilinx-detailed

Exit codes: 0 every design complete, 1 a design incomplete, 2 a bad request, 3 no isolation.
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import shutil
import subprocess
import sys
import tomllib
from pathlib import Path
from typing import Any

from harness.rebuild.compare import Cli
from harness.runner.isolation import IsolationError, new_root, prove, remove_root

from . import reference, report, review, score, trace
from .session import (
    IsolationBroken,
    SessionOptions,
    find_claude,
    find_freerouting,
    find_java,
    instructions,
    run_session,
)

BRIEFS = Path(__file__).resolve().parent / "briefs"
RUNS = Path(__file__).resolve().parents[1] / "runs" / "prompt-eval"
REPOSITORY = Path(__file__).resolve().parents[2]


def all_briefs(library: Path = reference.LIBRARY) -> dict[str, dict[str, Any]]:
    return {**load_briefs(), **reference.load_reference_briefs(library)}


def load_briefs(folder: Path = BRIEFS) -> dict[str, dict[str, Any]]:
    briefs = {}
    for path in sorted(folder.glob("*.toml")):
        data = tomllib.loads(path.read_text("utf-8"))
        data.setdefault("id", path.stem)
        data["prompt"] = data["prompt"].strip()
        briefs[data["id"]] = data
    return briefs


def instructions_for(work: Path, skills: bool, narrate: bool = True) -> str:
    return instructions(work, skills=skills, narrate=narrate)


def _say(text: str) -> None:
    print(text, file=sys.stderr, flush=True)  # noqa: T201


def write_trace(case: Path, title: str) -> Path | None:
    log = case / "transcript.jsonl"
    if not log.exists():
        return None
    path = case / "trace.md"
    path.write_text(trace.markdown(trace.read_events(log), title), "utf-8")
    return path


def compare_with_original(
    name: str, work: Path, root: Path, case: Path, cli: Cli, library: Path
) -> dict[str, Any]:
    original = root / "original"
    shutil.copytree(library / name, original, ignore=shutil.ignore_patterns("briefs"))
    found = reference.facts(original, root / "original-checks", cli)
    built = reference.facts(work, root / "built-checks", cli)
    pictures = reference.render_original(original, case / "original-pictures", cli)
    return {
        "original": reference.strip_netlists(found),
        "comparison": reference.compare(found, built),
        "original_pictures": {k: str(p.relative_to(case.parent)) for k, p in pictures.items()},
    }


def run_case(
    brief: dict[str, Any],
    run: Path,
    options: SessionOptions,
    library: Path = reference.LIBRARY,
) -> dict[str, Any]:
    case = run / brief["id"]
    case.mkdir(parents=True)
    root = new_root("prompt")
    work = root / brief["id"]
    work.mkdir()
    result: dict[str, Any] = {
        "brief": brief,
        "folder": str(case),
        "instructions": instructions_for(work, options.skills, options.narrate),
    }
    try:
        try:
            transcript = run_session(
                brief["prompt"], root, work, case / "transcript.jsonl", options
            )
        except IsolationBroken as exc:
            result["isolation"] = str(exc)
            _say(f"    stopped: the session was not isolated ({exc})")
            return result
        write_trace(case, brief["id"])
        result["session"] = transcript.summary()
        result["calls_in_order"] = transcript.calls_in_order
        shutil.copytree(work, case / "design", ignore=shutil.ignore_patterns(".okm"))
        _say("    scoring with kicad-cli")
        cli = Cli(root / "judge")
        result["score"] = score.score(work, case / "checks", cli, brief.get("expect", {}))
        project = score.find_project(work)
        if project is not None:
            schematic, board = project.with_suffix(".kicad_sch"), project.with_suffix(".kicad_pcb")
            result["pictures"] = score.render(
                cli,
                schematic if schematic.exists() else None,
                board if board.exists() else None,
                case / "pictures",
            )
        if "reference" in brief:
            _say(f"    comparing with the original {brief['reference']}")
            result |= compare_with_original(brief["reference"], work, root, case, cli, library)
    finally:
        remove_root(root)
        (case / "case.json").write_text(json.dumps(result, indent=2, default=str), "utf-8")
    return result


def commit() -> str | None:
    done = subprocess.run(
        ["git", "-C", str(REPOSITORY), "describe", "--always", "--dirty"],
        capture_output=True, text=True, check=False,
    )  # fmt: skip
    return done.stdout.strip() or None


def history_entry(case: dict[str, Any], run: Path, options: SessionOptions) -> dict[str, Any]:
    checks = (case.get("score") or {}).get("checks") or {}
    session = case.get("session") or {}
    rated = ((case.get("review") or {}).get("review")) or {}
    return {
        "run": run.name,
        "brief": case["brief"]["id"],
        "commit": commit(),
        "model": session.get("model"),
        "skills": options.skills,
        "starter_kit": options.eager_toolsets is False,
        "checks_passed": sum(1 for ok in checks.values() if ok),
        "checks_total": len(checks),
        "complete": (case.get("score") or {}).get("complete"),
        "overall": rated.get("overall"),
        "ratings": rated.get("ratings"),
        "tool_calls": session.get("tool_calls"),
        "tool_errors": session.get("tool_errors"),
        "duration_s": session.get("duration_s"),
        "similarity": (rated.get("similarity") or {}).get("score"),
        "value_overlap": (case.get("comparison") or {}).get("value_overlap"),
    }


def read_history(output: Path) -> list[dict[str, Any]]:
    path = output / "history.jsonl"
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text("utf-8").splitlines() if line.strip()]


def finish(run: Path, cases: list[dict[str, Any]], output: Path) -> Path:
    (run / "feedback.md").write_text(review.feedback_markdown(cases), "utf-8")
    return report.write(run, cases, read_history(output))


def review_run(run: Path, claude: str, model: str | None) -> int:
    """Review an earlier run again (after changing the reviewer, or with another model)."""
    cases = []
    for path in sorted(run.glob("*/case.json")):
        case = json.loads(path.read_text("utf-8"))
        write_trace(path.parent, case["brief"]["id"])
        if "score" in case:
            _say(f"{case['brief']['id']}: reviewing")
            case["review"] = review.review_case(case, path.parent, run, claude, model)
            path.write_text(json.dumps(case, indent=2, default=str), "utf-8")
        cases.append(case)
    _say(f"report: {finish(run, cases, run.parent)}")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m harness.prompt_eval",
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("briefs", nargs="*", help="brief ids (see --list)")
    parser.add_argument("--all", action="store_true", help="every brief")
    parser.add_argument("--list", action="store_true", help="list the briefs and stop")
    parser.add_argument("--show", metavar="ID", help="print the exact prompt for a brief and stop")
    parser.add_argument("--model", help="Claude model (default: Claude Code's)")
    parser.add_argument("--timeout-min", type=float, default=45, help="per brief (default 45)")
    parser.add_argument("--no-skills", action="store_true", help="leave out the plugin's skills")
    parser.add_argument(
        "--starter-kit",
        action="store_true",
        help="list only the starter kit and let Claude load toolsets (default: every tool)",
    )
    parser.add_argument("--no-router", action="store_true", help="do not offer Freerouting")
    parser.add_argument("--no-review", action="store_true", help="skip the reviewer agent")
    parser.add_argument(
        "--no-narrate", action="store_true", help="do not ask the agent to narrate its steps"
    )
    parser.add_argument(
        "--quiet", action="store_true", help="one progress line a minute instead of the live trace"
    )
    parser.add_argument("--review-model", help="model for the reviewer (default: Claude Code's)")
    parser.add_argument(
        "--review", type=Path, metavar="RUN", help="review an earlier run's folder again and stop"
    )
    parser.add_argument(
        "--write-briefs",
        metavar="DESIGN",
        help="write the functional and detailed briefs for a reference design, then stop",
    )
    parser.add_argument(
        "--library", type=Path, default=reference.LIBRARY, help="the reference design library"
    )
    parser.add_argument("--claude", help="path to the claude executable")
    parser.add_argument("--output", type=Path, default=RUNS, help=f"default {RUNS}")
    args = parser.parse_args(argv)

    briefs = all_briefs(args.library)
    if args.list:
        for brief in briefs.values():
            print(f"{brief['id']:30} {brief.get('title', '')}")  # noqa: T201
        return 0
    if args.show:
        if args.show not in briefs:
            _say(f"no brief {args.show!r}")
            return 2
        example = Path("<case folder>") / args.show
        print("=== system instructions (appended to Claude Code's own) ===")  # noqa: T201
        print(instructions_for(example, not args.no_skills, not args.no_narrate))  # noqa: T201
        print("\n=== user message ===")  # noqa: T201
        print(briefs[args.show]["prompt"])  # noqa: T201
        return 0
    if args.write_briefs:
        claude = find_claude(args.claude)
        if claude is None or args.write_briefs not in reference.designs(args.library):
            _say("claude was not found" if claude is None else "no such reference design")
            return 2
        for level, path in reference.write_briefs(
            args.write_briefs, claude, args.review_model, args.library
        ).items():
            _say(f"{level}: {path}")
        return 0
    if args.review:
        claude = find_claude(args.claude)
        if claude is None or not args.review.is_dir():
            _say("claude was not found" if claude is None else f"no run folder {args.review}")
            return 2
        return review_run(args.review, claude, args.review_model)
    chosen = list(briefs) if args.all else args.briefs
    unknown = [b for b in chosen if b not in briefs]
    if not chosen or unknown:
        _say(f"unknown briefs: {unknown}" if unknown else "name a brief, or use --all or --list")
        return 2
    claude = find_claude(args.claude)
    if claude is None:
        _say("claude was not found; give --claude")
        return 2
    try:
        prove()
    except IsolationError as exc:
        _say(f"isolation cannot be proven: {exc}")
        return 3

    options = SessionOptions(
        claude=claude,
        model=args.model,
        timeout_s=args.timeout_min * 60,
        skills=not args.no_skills,
        eager_toolsets=False if args.starter_kit else None,
        freerouting_jar=None if args.no_router else find_freerouting(),
        java=None if args.no_router else find_java(),
        narrate=not args.no_narrate,
        live=not args.quiet,
    )
    run = args.output / dt.datetime.now(dt.UTC).strftime("%Y%m%d-%H%M%S")
    run.mkdir(parents=True)
    cases = []
    for brief_id in chosen:
        _say(f"{brief_id}: running (limit {args.timeout_min:g} min)")
        case = run_case(briefs[brief_id], run, options, args.library)
        checks = (case.get("score") or {}).get("checks") or {}
        _say(f"{brief_id}: {sum(checks.values())}/{len(checks)} checks pass")
        if "score" in case and not args.no_review:
            _say(f"{brief_id}: reviewing")
            case["review"] = review.review_case(
                case, run / brief_id, run, claude, args.review_model
            )
            rated = (case["review"].get("review") or {}).get("overall")
            _say(f"{brief_id}: reviewer rates it {rated}/10")
            (run / brief_id / "case.json").write_text(
                json.dumps(case, indent=2, default=str), "utf-8"
            )
        cases.append(case)
        with (args.output / "history.jsonl").open("a", encoding="utf-8") as history:
            history.write(json.dumps(history_entry(case, run, options)) + "\n")
        finish(run, cases, args.output)
    _say(f"report: {finish(run, cases, args.output)}")
    if any(c.get("isolation") for c in cases):
        return 3
    return 0 if all((c.get("score") or {}).get("complete") for c in cases) else 1


if __name__ == "__main__":
    sys.exit(main())
