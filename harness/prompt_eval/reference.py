# SPDX-License-Identifier: Apache-2.0
"""Reference briefs: describe a known open design, have Claude build it, and measure how close
the result comes to the original.

The designs live in the reference library outside this repository (the one the rebuild check
uses), with their own licences. Briefs written from a design are stored beside it, in
``<library>/<design>/briefs/``, never in this repository.

A brief-writer agent reads a summary of the original (parts, nets, board facts) and its
pictures, and writes two briefs: ``functional`` (what a customer would ask for) and ``detailed``
(the part list and the key connections). A person reviews both before any run.
"""

from __future__ import annotations

import json
import re
import shutil
from collections import Counter
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from harness.rebuild.compare import Cli, compare_netlists, counts, netlist
from harness.rebuild.source import read_board
from harness.runner.isolation import new_root, remove_root

from . import score
from .session import Transcript, check_init, run_claude

LIBRARY = Path.home() / "projects" / "okm-reference-designs"
LEVELS = ("functional", "detailed")

WRITER = """\
You write design briefs for an evaluation. Another Claude session will get one of your briefs, \
with no other information, and must design a KiCad project from it. Its result is then compared \
with the original design you are looking at.

Read original-summary.md in the current folder, and look at every picture it lists. Then write \
two briefs for the same design:

- functional: what a customer would ask an engineer for. The purpose, the interfaces and \
connectors, power, the main ICs only where the function depends on them, board size and layer \
count, and any mechanical needs. No part list, no designators, no net names.
- detailed: everything the functional brief says, plus the full part list (type, value, \
package) and how the main parts connect (which IC pins go to which connector, pull-ups, \
decoupling). No designators and no net names: describe connections by function.

Write as a person would in a ticket: plain, specific, and complete enough that a good engineer \
could build an equivalent board. State the board outline size in mm. Do not mention that an \
original exists.
"""

WRITER_SCHEMA: dict[str, Any] = {
    "type": "object",
    "required": ["title", *LEVELS, "notes"],
    "properties": {
        "title": {"type": "string"},
        "functional": {"type": "string"},
        "detailed": {"type": "string"},
        "notes": {"type": "string"},
    },
}


def designs(library: Path = LIBRARY) -> list[str]:
    if not library.is_dir():
        return []
    return sorted(
        p.name for p in library.iterdir() if p.is_dir() and not p.name.startswith(("_", "."))
    )


def load_reference_briefs(library: Path = LIBRARY) -> dict[str, dict[str, Any]]:
    """Every brief written for a library design, as ``ref-<design>-<level>``."""
    import tomllib

    briefs: dict[str, dict[str, Any]] = {}
    for name in designs(library):
        for level in LEVELS:
            path = library / name / "briefs" / f"{level}.toml"
            if not path.exists():
                continue
            data = tomllib.loads(path.read_text("utf-8"))
            brief_id = f"ref-{name}-{level}"
            briefs[brief_id] = {
                **data,
                "id": brief_id,
                "prompt": str(data["prompt"]).strip(),
                "reference": name,
                "level": level,
            }
    return briefs


# Describing the original


def _value_key(value: str) -> str:
    """A component value in a comparable form: 4k7, 4.7k and 4,7K are the same."""
    text = value.strip().lower().replace(" ", "").replace(",", ".").replace("Ω", "")
    text = re.sub(r"ohms?$", "", text)
    match = re.fullmatch(r"(\d+)([pnuµmkr])(\d+)", text)
    if match:
        whole, unit, fraction = match.groups()
        text = f"{whole}.{fraction}{'' if unit == 'r' else unit}"
    text = text.replace("µ", "u")
    return re.sub(r"(f|h)$", "", text) if re.fullmatch(r"[\d.]+[pnum]?[fh]", text) else text


def _kind(reference: str) -> str:
    match = re.match(r"[A-Za-z#]+", reference)
    return match.group(0).upper() if match else "?"


def _footprint_key(footprint: str) -> str:
    return footprint.split(":", 1)[-1].lower()


def facts(design_dir: Path, scratch: Path, cli: Cli) -> dict[str, Any]:
    """Comparable facts about a design: its parts, nets and board."""
    project = score.find_project(design_dir)
    if project is None:
        return {"error": "no project"}
    result: dict[str, Any] = {"project": project.name}
    schematic, board = project.with_suffix(".kicad_sch"), project.with_suffix(".kicad_pcb")
    scratch.mkdir(parents=True, exist_ok=True)
    if schematic.exists():
        nets = netlist(cli, schematic, scratch / f"{project.stem}-netlist.xml")
        if nets and "error" not in nets:
            parts = nets["components"]
            result["netlist"] = nets
            result["parts"] = {
                ref: {"value": c["value"], "footprint": c["footprint"], "lib_id": c["lib_id"]}
                for ref, c in sorted(parts.items())
            }
            result["kinds"] = dict(sorted(Counter(_kind(r) for r in parts).items()))
            result["nets"] = len(nets["nets"])
    if board.exists():
        result["board"] = counts(read_board(board))
        result["outline"] = score.outline(board)
    return result


def summary_markdown(found: Mapping[str, Any], pictures: Mapping[str, Path]) -> str:
    """What the brief writer reads about the original."""
    lines = ["# The original design", ""]
    board = found.get("board") or {}
    shape = found.get("outline") or {}
    lines += [
        f"- copper layers: {board.get('copper_layers')}",
        f"- board outline: {shape.get('width_mm')} x {shape.get('height_mm')} mm",
        f"- footprints: {board.get('footprints')}, nets: {found.get('nets')}",
        "",
        "## Parts",
        "",
        "| ref | value | footprint | symbol |",
        "|---|---|---|---|",
    ]
    for ref, part in (found.get("parts") or {}).items():
        lines.append(f"| {ref} | {part['value']} | {part['footprint']} | {part['lib_id']} |")
    lines += ["", "## Nets (name: pins)", ""]
    nets = (found.get("netlist") or {}).get("nets") or {}
    for nodes, name in sorted(nets.items(), key=lambda item: item[1]):
        pins = ", ".join(f"{r}.{p}" for r, p in sorted(nodes))
        lines.append(f"- {name or '(unnamed)'}: {pins}")
    lines += ["", "## Pictures (look at every one)", ""]
    lines += [f"- {path}" for path in pictures.values()]
    return "\n".join(lines) + "\n"


def render_original(design_dir: Path, out: Path, cli: Cli) -> dict[str, Path]:
    project = score.find_project(design_dir)
    if project is None:
        return {}
    schematic, board = project.with_suffix(".kicad_sch"), project.with_suffix(".kicad_pcb")
    # render() gives paths from two levels up; keep them absolute here.
    relative = score.render(
        cli,
        schematic if schematic.exists() else None,
        board if board.exists() else None,
        out,
    )
    return {name: out.parent.parent / path for name, path in relative.items()}


def write_briefs(
    name: str, claude: str, model: str | None, library: Path = LIBRARY
) -> dict[str, Path]:
    """Run the brief-writer agent on a throwaway copy of ``name`` and store its two briefs."""
    root = new_root("brief")
    try:
        design = root / "design"
        shutil.copytree(library / name, design, ignore=shutil.ignore_patterns("briefs"))
        desk = root / "desk" / "original"
        desk.mkdir(parents=True)
        cli = Cli(root / "judge")
        found = facts(design, root / "scratch", cli)
        pictures = render_original(design, desk / "pictures", cli)
        (desk / "original-summary.md").write_text(summary_markdown(found, pictures), "utf-8")
        command = [
            claude, "--print", "--output-format", "stream-json", "--verbose",
            "--tools", "Read", "--allowedTools", f"Read({desk.resolve()}/**)",
            "--strict-mcp-config", "--permission-prompts", "none",
            "--setting-sources", "project", "--disable-slash-commands",
            "--no-session-persistence", "--json-schema", json.dumps(WRITER_SCHEMA),
            "--append-system-prompt", WRITER,
            *(["--model", model] if model else []),
            "Write the two briefs. Start with original-summary.md.",
        ]  # fmt: skip
        transcript = run_claude(
            command,
            desk,
            root / "writer.jsonl",
            20 * 60,
            lambda init: check_init(
                init, tools=frozenset({"Read", "StructuredOutput"}), servers=frozenset()
            ),
        )
        written = _structured(transcript)
        if written is None:
            raise RuntimeError("the brief writer gave no briefs")
        folder = library / name / "briefs"
        folder.mkdir(exist_ok=True)
        expect = _expectations(found)
        paths = {}
        for level in LEVELS:
            path = folder / f"{level}.toml"
            path.write_text(_toml(written["title"], level, written[level], expect), "utf-8")
            paths[level] = path
        (folder / "writer-notes.md").write_text(str(written.get("notes", "")) + "\n", "utf-8")
        return paths
    finally:
        remove_root(root)


def _structured(transcript: Transcript) -> dict[str, Any] | None:
    data = transcript.result.get("structured_output")
    return dict(data) if isinstance(data, Mapping) else None


def _expectations(found: Mapping[str, Any]) -> dict[str, Any]:
    board, shape = found.get("board") or {}, found.get("outline") or {}
    expect: dict[str, Any] = {}
    if board.get("copper_layers"):
        expect["copper_layers"] = board["copper_layers"]
    if shape.get("width_mm"):
        # A little room: the brief states the size, the build may round it.
        expect["max_width_mm"] = round(shape["width_mm"] * 1.1, 1)
        expect["max_height_mm"] = round(shape["height_mm"] * 1.1, 1)
    return expect


def _toml(title: str, level: str, prompt: str, expect: Mapping[str, Any]) -> str:
    body = prompt.strip().replace('"""', '\\"\\"\\"')
    lines = [
        "# Written by the prompt evaluation's brief writer from the design in this folder,",
        "# and under that design's licence. Review it before running.",
        f"title = {json.dumps(f'{title} ({level})')}",
        f'prompt = """\n{body}\n"""',
        "",
        "[expect]",
        *[f"{key} = {json.dumps(value)}" for key, value in expect.items()],
    ]
    return "\n".join(lines) + "\n"


# Comparing a build with the original


def _jaccard(a: Counter[str], b: Counter[str]) -> float | None:
    union = sum((a | b).values())
    return round(sum((a & b).values()) / union, 3) if union else None


def compare(original: Mapping[str, Any], built: Mapping[str, Any]) -> dict[str, Any]:
    """How close ``built`` is to ``original``, measured without judgement."""
    if "parts" not in original or "parts" not in built:
        return {"error": "a netlist is missing"}
    a, b = original["parts"], built["parts"]
    kinds_a, kinds_b = Counter(_kind(r) for r in a), Counter(_kind(r) for r in b)
    values_a = Counter(f"{_kind(r)}:{_value_key(p['value'])}" for r, p in a.items())
    values_b = Counter(f"{_kind(r)}:{_value_key(p['value'])}" for r, p in b.items())
    prints_a = Counter(_footprint_key(p["footprint"]) for p in a.values())
    prints_b = Counter(_footprint_key(p["footprint"]) for p in b.values())
    board_a, board_b = original.get("board") or {}, built.get("board") or {}
    shape_a, shape_b = original.get("outline") or {}, built.get("outline") or {}
    result: dict[str, Any] = {
        "parts": {"original": len(a), "built": len(b)},
        "kinds": {
            kind: {"original": kinds_a.get(kind, 0), "built": kinds_b.get(kind, 0)}
            for kind in sorted(set(kinds_a) | set(kinds_b))
        },
        "value_overlap": _jaccard(values_a, values_b),
        "footprint_overlap": _jaccard(prints_a, prints_b),
        "missing_values": sorted((values_a - values_b).elements())[:30],
        "extra_values": sorted((values_b - values_a).elements())[:30],
        "nets": {"original": original.get("nets"), "built": built.get("nets")},
        "copper_layers": {
            "original": board_a.get("copper_layers"),
            "built": board_b.get("copper_layers"),
        },
        "outline_mm": {
            "original": [shape_a.get("width_mm"), shape_a.get("height_mm")],
            "built": [shape_b.get("width_mm"), shape_b.get("height_mm")],
        },
    }
    if set(a) == set(b):
        # Designators line up, so the connections can be compared pin for pin.
        nets = compare_netlists(original["netlist"], built["netlist"])
        result["netlist"] = {
            "equivalent": nets.get("equivalent"),
            "nets_equal_by_pins": (nets.get("nets") or {}).get("equal_by_pins"),
        }
    return result


def strip_netlists(found: Mapping[str, Any]) -> dict[str, Any]:
    """``facts`` without the raw netlist, for JSON files and the reviewer."""
    return {k: v for k, v in found.items() if k != "netlist"}
