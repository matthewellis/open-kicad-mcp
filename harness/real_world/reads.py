# SPDX-License-Identifier: Apache-2.0
"""Read-only tools at scale: every real-world project through OKM's stdio server.

Each repo is copied to a throwaway folder, then each of its projects gets the read tools of the
schematic, pcb, project, review and verification toolsets, called as a client would. A call is
``ok``, ``refused`` (a typed refusal such as ``not_found``), ``internal_error``, ``failure``
(crash, timeout or broken reply) or ``implausible`` (a count disagrees with kicad-cli or the file).

Nothing is copied into the repo. Results name repos, projects and tools, and keep the server's own
error messages for the local report only.
"""

from __future__ import annotations

import contextlib
import re
import shutil
import subprocess
import time
from collections.abc import AsyncIterator, Iterator
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Literal

import psutil

from harness.real_world import Design
from harness.runner.drivers import Reply, Server, connect, okm_config
from open_kicad_mcp.kicad.discovery import private_env

#: Boards above this are not read; their board tools count as ``too_big``.
MAX_BOARD_BYTES = 30 * 1024 * 1024
KICAD_CLI = Path("/Applications/KiCad/KiCad.app/Contents/MacOS/kicad-cli")
CLI_TIMEOUT_S = 180

Outcome = Literal["ok", "refused", "internal_error", "failure", "implausible", "too_big"]
#: Refusals that are a fault of OKM or of this runner, not of the design.
SUSPECT_REFUSALS = {"invalid_argument", "unknown_tool"}


@dataclass
class Call:
    repo: str
    project: str
    tool: str
    outcome: Outcome
    seconds: float = 0.0
    kind: str | None = None
    detail: str = ""


@dataclass
class ProjectRun:
    repo: str
    project: str
    calls: list[Call] = field(default_factory=list[Call])
    server_rss_mb: float | None = None
    seconds: float = 0.0


# Which projects ---------------------------------------------------------------------------------


def projects(design: Design, folder: Path, main_pcb: str | None, limit: int) -> list[Path]:
    """The repo's projects in ``folder``: the main board's first, then in path order."""
    found = sorted(
        p
        for p in folder.rglob("*.kicad_pro")
        if ".git" not in p.parts and not p.name.startswith("_autosave")
    )
    if main_pcb:
        board = folder / main_pcb
        main = [p for p in found if p.parent == board.parent and p.stem == board.stem]
        main = main or [p for p in found if p.parent == board.parent]
        found = main[:1] + [p for p in found if p not in main[:1]]
    del design
    return found[:limit]


# What to call -----------------------------------------------------------------------------------


@dataclass(frozen=True)
class Planned:
    label: str
    tool: str
    arguments: dict[str, Any]
    needs: Literal["project", "schematic", "board"]


def plan(project: Path) -> list[Planned]:
    pro, sch, pcb = (
        str(project),
        str(project.with_suffix(".kicad_sch")),
        str(project.with_suffix(".kicad_pcb")),
    )
    saved = {"board": pcb, "board_source": "saved"}
    hier = {"schematic": sch, "schematic_scope": "hierarchy"}
    rows: list[tuple[str, str, dict[str, Any], Literal["project", "schematic", "board"]]] = [
        ("get_project_info", "get_project_info", {"project": pro}, "project"),
        ("get_kicad_project_settings", "get_kicad_project_settings", {"project": pro}, "project"),
        ("get_design_rules", "get_design_rules", {"project": pro}, "project"),
        ("get_predefined_sizes", "get_predefined_sizes", {"project": pro}, "project"),
        (
            "get_check_settings[erc]",
            "get_check_settings",
            {"project": pro, "kind": "erc"},
            "project",
        ),
        (
            "get_check_settings[drc]",
            "get_check_settings",
            {"project": pro, "kind": "drc"},
            "project",
        ),
        ("get_netclasses", "get_netclasses", {"project": pro}, "project"),
        ("list_variants", "list_variants", {"project": pro}, "project"),
        ("get_design_requirements", "get_design_requirements", {"project": pro}, "project"),
        ("get_drawing_sheet", "get_drawing_sheet", {"project": pro}, "project"),
        ("list_design_blocks", "list_design_blocks", {"project": pro}, "project"),
        ("get_sheet_hierarchy", "get_sheet_hierarchy", {"schematic": sch}, "schematic"),
        (
            "validate_schematic_file",
            "validate_schematic_file",
            {"schematic": sch, "run_kicad_cli": False},
            "schematic",
        ),
        ("list_schematic_components", "list_schematic_components", {"schematic": sch}, "schematic"),
        (
            "list_schematic_nets",
            "list_schematic_nets",
            {"schematic": sch, "scope": "hierarchy"},
            "schematic",
        ),
        ("list_schematic_labels", "list_schematic_labels", {"schematic": sch}, "schematic"),
        ("list_schematic_wires", "list_schematic_wires", {"schematic": sch}, "schematic"),
        ("list_schematic_texts", "list_schematic_texts", {"schematic": sch}, "schematic"),
        ("list_schematic_rectangles", "list_schematic_rectangles", {"schematic": sch}, "schematic"),
        ("get_netlist_summary", "get_netlist_summary", {"schematic": sch}, "schematic"),
        (
            "get_netlist_summary[file_trace]",
            "get_netlist_summary",
            {"schematic": sch, "connectivity_source": "file_trace"},
            "schematic",
        ),
        ("find_orphan_items", "find_orphan_items", {"schematic": sch}, "schematic"),
        ("find_single_pin_nets", "find_single_pin_nets", {"schematic": sch}, "schematic"),
        ("find_shorted_nets", "find_shorted_nets", {"schematic": sch}, "schematic"),
        (
            "validate_component_connections",
            "validate_component_connections",
            {"schematic": sch},
            "schematic",
        ),
        ("validate_wire_connections", "validate_wire_connections", {"schematic": sch}, "schematic"),
        ("validate_sheet_pins", "validate_sheet_pins", {"schematic": sch}, "schematic"),
        ("check_schematic_overlaps", "check_schematic_overlaps", {"schematic": sch}, "schematic"),
        ("get_schematic_layout", "get_schematic_layout", {"schematic": sch}, "schematic"),
        (
            "check_schematic_legibility",
            "check_schematic_legibility",
            {"schematic": sch},
            "schematic",
        ),
        (
            "find_wires_crossing_symbols",
            "find_wires_crossing_symbols",
            {"schematic": sch},
            "schematic",
        ),
        ("audit_connections", "audit_connections", hier, "schematic"),
        ("audit_power_rails", "audit_power_rails", hier, "schematic"),
        ("audit_decoupling", "audit_decoupling", hier, "schematic"),
        ("check_bom_health", "check_bom_health", hier, "schematic"),
        ("get_board_info", "get_board_info", saved, "board"),
        ("get_board_extents", "get_board_extents", saved, "board"),
        ("get_layer_list", "get_layer_list", saved, "board"),
        ("get_board_stackup", "get_board_stackup", saved, "board"),
        ("get_board_origin", "get_board_origin", saved, "board"),
        ("get_board_setup", "get_board_setup", saved, "board"),
        ("get_board_statistics", "get_board_statistics", saved, "board"),
        ("list_board_graphics", "list_board_graphics", saved, "board"),
        ("list_footprints", "list_footprints", saved, "board"),
        ("list_nets", "list_nets", saved, "board"),
        ("list_zones", "list_zones", saved, "board"),
        ("query_traces", "query_traces", {**saved, "limit": 50}, "board"),
        ("query_vias", "query_vias", {**saved, "limit": 50}, "board"),
        ("summarize_vias", "summarize_vias", saved, "board"),
        ("get_net_lengths", "get_net_lengths", saved, "board"),
        ("get_netclasses[board]", "get_netclasses", saved, "board"),
        ("get_design_rules[board]", "get_design_rules", {"board": pcb}, "board"),
        ("get_custom_rules", "get_custom_rules", {"board": pcb}, "board"),
        ("audit_manufacturing", "audit_manufacturing", {"board": pcb}, "board"),
    ]
    return [Planned(*row) for row in rows]


# Independent counts -----------------------------------------------------------------------------

# kicadxml, as OKM asks for: KiCad's own format leaves out parts excluded from the board.
_COMP = re.compile(rb"<comp ref=")
_SHEET = re.compile(rb"<sheet number=")
_FOOTPRINT = re.compile(rb"^\s*\((?:footprint|module) ", re.MULTILINE)


@dataclass(frozen=True)
class Oracle:
    components: int | None = None
    sheets: int | None = None
    footprints: int | None = None
    netlist_failed: bool = False


def oracle(project: Path, scratch: Path) -> Oracle:
    """Counts from kicad-cli's netlist and from the board text, without OKM."""
    sch, pcb = project.with_suffix(".kicad_sch"), project.with_suffix(".kicad_pcb")
    components = sheets = footprints = None
    failed = False
    if sch.is_file() and KICAD_CLI.is_file():
        out = scratch / "oracle.net"
        out.unlink(missing_ok=True)
        try:
            subprocess.run(
                [str(KICAD_CLI), "sch", "export", "netlist", "--format", "kicadxml"]
                + ["-o", str(out), str(sch)],
                env=private_env(scratch / "cli-env"),
                capture_output=True,
                timeout=CLI_TIMEOUT_S,
                check=False,
            )
        except subprocess.TimeoutExpired:
            failed = True
        if out.is_file():
            text = out.read_bytes()
            components, sheets = len(_COMP.findall(text)), len(_SHEET.findall(text))
        else:
            failed = True
    if pcb.is_file() and pcb.stat().st_size <= MAX_BOARD_BYTES:
        footprints = len(_FOOTPRINT.findall(pcb.read_bytes()))
    return Oracle(components, sheets, footprints, failed)


def implausible(label: str, data: Any, truth: Oracle) -> str:
    """Why a successful reply's counts cannot be right, or ''."""
    if not isinstance(data, dict):
        return "reply is not an object"
    if label.startswith("get_netlist_summary") and truth.components is not None:
        found = data.get("component_count")
        if found != truth.components:
            return f"component_count {found}, kicad-cli netlist {truth.components}"
    if label == "get_sheet_hierarchy" and truth.sheets is not None:
        found = data.get("sheet_count")
        if found not in (truth.sheets, truth.sheets - 1):
            return f"sheet_count {found}, kicad-cli netlist {truth.sheets} sheets"
    if label == "list_footprints" and truth.footprints is not None:
        found = data.get("count")
        if found != truth.footprints:
            return f"count {found}, board file {truth.footprints} footprints"
    for key in ("count", "component_count", "net_count", "sheet_count"):
        value = data.get(key)
        if isinstance(value, int) and value < 0:
            return f"{key} is negative"
    return ""


# Running ----------------------------------------------------------------------------------------


def server_rss_mb() -> float | None:
    """Resident memory of our own OKM server process, if one is running."""
    total = 0
    for child in psutil.Process().children(recursive=True):
        with contextlib.suppress(psutil.Error):
            if "open_kicad_mcp" in " ".join(child.cmdline()):
                total += child.memory_info().rss
    return total / 1e6 if total else None


def classify(reply: Reply) -> tuple[Outcome, str | None, str]:
    if reply.failure:
        return "failure", None, reply.failure
    if reply.ok:
        return "ok", None, ""
    kind = reply.error_kind or "unknown"
    message = ""
    if isinstance(reply.data, dict) and isinstance(reply.data.get("error"), dict):
        message = str(reply.data["error"].get("message", ""))[:300]
    if kind == "internal_error":
        return "internal_error", kind, message
    return "refused", kind, message


async def run_project(server: Server, repo: str, project: Path, base: Path) -> ProjectRun:
    run = ProjectRun(repo, str(project.relative_to(base)))
    started = time.perf_counter()
    truth = oracle(project, base.parent)
    have = {
        "project": True,
        "schematic": project.with_suffix(".kicad_sch").is_file(),
        "board": project.with_suffix(".kicad_pcb").is_file(),
    }
    big = have["board"] and project.with_suffix(".kicad_pcb").stat().st_size > MAX_BOARD_BYTES
    for step in plan(project):
        if not have[step.needs]:
            continue
        if step.needs == "board" and big:
            run.calls.append(Call(repo, run.project, step.label, "too_big"))
            continue
        begin = time.perf_counter()
        reply = await server.call(step.tool, step.arguments)
        seconds = time.perf_counter() - begin
        outcome, kind, detail = classify(reply)
        if outcome == "ok" and (why := implausible(step.label, reply.data, truth)):
            outcome, detail = "implausible", why
        run.calls.append(Call(repo, run.project, step.label, outcome, seconds, kind, detail))
        if outcome == "failure":
            break  # the server may be stuck; the caller restarts it
    if truth.netlist_failed:
        run.calls.append(Call(repo, run.project, "kicad-cli netlist", "refused", 0.0, "oracle"))
    run.server_rss_mb = server_rss_mb()
    run.seconds = time.perf_counter() - started
    return run


@contextlib.asynccontextmanager
async def okm_server(root: Path, work: Path) -> AsyncIterator[Server]:
    root.mkdir(parents=True, exist_ok=True)
    work.mkdir(parents=True, exist_ok=True)
    env = {"OKM_KICAD_CLI": str(KICAD_CLI)} if KICAD_CLI.is_file() else {}
    async with connect(okm_config(), root, work=work, okm_env=env) as server:
        yield server


def copy_repo(design: Design, work: Path) -> Path:
    target = work / design.folder.name
    shutil.rmtree(target, ignore_errors=True)
    shutil.copytree(design.folder, target, ignore=shutil.ignore_patterns(".git"), symlinks=True)
    return target


def as_rows(runs: list[ProjectRun]) -> Iterator[dict[str, Any]]:
    for run in runs:
        for call in run.calls:
            yield asdict(call)
