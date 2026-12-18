# SPDX-License-Identifier: Apache-2.0
"""Rebuild reference designs from scratch with our tools, then compare them with the originals.

    uv run python -m harness.rebuild                      # every design in the library
    uv run python -m harness.rebuild --design ecc83 --skip-board
    uv run python -m harness.rebuild --library ~/projects/okm-reference-designs --out /tmp/rebuild

The library lives outside this repository (its designs have their own licences); see its
MANIFEST.md. Results go to <out>/<design>/result.json and <out>/summary.json.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
import time
from pathlib import Path
from typing import Any

from open_kicad_mcp.kicad.discovery import private_env

from . import compare
from .board import STOCK_FOOTPRINTS, rebuild_board
from .caller import Caller
from .schematic import rebuild_schematic, write_symbol_libraries
from .source import Design, designators, read_design

DEFAULT_LIBRARY = Path.home() / "projects" / "okm-reference-designs"

#: name: (folder in the library, project file stem)
DESIGNS: dict[str, tuple[str, str]] = {
    "ecc83": ("ecc83", "ecc83-pp"),
    "sonde_xilinx": ("sonde_xilinx", "sonde xilinx"),
    "interf_u": ("interf_u", "interf_u"),
    "complex_hierarchy": ("complex_hierarchy", "complex_hierarchy"),
    "pic_programmer": ("pic_programmer", "pic_programmer"),
    "multichannel": ("multichannel", "multichannel_mixer"),
    "microwave": ("microwave", "microwave"),
    "stickhub": ("stickhub", "StickHub"),
    "coldfire": ("kit-dev-coldfire-xilinx_5213", "kit-dev-coldfire-xilinx_5213"),
    "video": ("video", "video"),
    "tpl_raspberrypi_hat": ("tpl_RaspberryPi-HAT", "RaspberryPi-HAT"),
    "tpl_arduino_uno": ("tpl_Arduino_Uno", "Arduino_Uno"),
}


async def rebuild(
    name: str, library: Path, out: Path, *, board: bool, cli: compare.Cli
) -> dict[str, Any]:
    folder, stem = DESIGNS[name]
    design = read_design(name, library / folder, stem)
    work = out / name
    project_dir = work / "rebuilt"
    if work.exists():
        import shutil

        shutil.rmtree(work)
    project_dir.mkdir(parents=True)
    caller = Caller((library.resolve(), work.resolve(), STOCK_FOOTPRINTS), work / "server-data")
    notes: list[str] = []
    started = time.monotonic()
    project_name = stem.replace(" ", "_")
    created = await caller.ok("create_project", directory=str(project_dir), name=project_name)
    if created is None:
        return {"design": name, "error": "create_project failed", "tools": caller.summary()}
    project = project_dir / f"{project_name}.kicad_pro"
    await caller.call("initialize_library_tables", mode="defaults", kind="all", replace=True)
    for kind, severities in (
        ("erc", design.pro.get("erc", {}).get("rule_severities")),
        ("drc", design.pro.get("board", {}).get("design_settings", {}).get("rule_severities")),
    ):
        if severities:
            good, body = await caller.call(
                "set_check_settings", project=str(project), kind=kind, severities=severities
            )
            if not good and (known_rules := body.get("error", {}).get("known_rules")):
                unknown = sorted(set(severities) - set(known_rules))
                notes.append(f"{kind} severities KiCad 10 does not know, dropped: {unknown}")
                known = {k: v for k, v in severities.items() if k in known_rules}
                await caller.call(
                    "set_check_settings", project=str(project), kind=kind, severities=known
                )
    libs = project_dir / "libs"
    for nick, path in write_symbol_libraries(design, libs).items():
        await caller.call(
            "register_symbol_library",
            library_path=str(path),
            nickname=nick,
            project=str(project),
            replace_existing=True,
        )
    refmap: dict[str, str] = {}
    if design.has_schematic():
        await rebuild_schematic(design, caller, project, notes)
        refmap = await _restore_designators(design, caller, project, notes)
        if refmap and design.board is not None:
            for fp in design.board.footprints:
                fp["reference"] = refmap.get(fp["reference"], fp["reference"])
    schematic_seconds = time.monotonic() - started
    renamed: dict[str, str] = {}
    if board and design.board is not None:
        renamed = await rebuild_board(design, caller, project, libs, notes)
    result: dict[str, Any] = {
        "design": name,
        "seconds": {
            "schematic": round(schematic_seconds, 1),
            "total": round(time.monotonic() - started, 1),
        },
        "notes": notes,
        "source_other_items": {f: s.other for f, s in design.sheets.items() if s.other}
        | ({"board": design.board.other} if design.board and design.board.other else {}),
    }
    checks = work / "checks"
    checks.mkdir()
    if design.has_schematic():
        original = compare.netlist(cli, design.root_sheet, checks / "original.net.xml")
        rebuilt = compare.netlist(
            cli, project.with_suffix(".kicad_sch"), checks / "rebuilt.net.xml"
        )
        result["netlist"] = compare.compare_netlists(
            compare.renamed_netlist(original or {}, refmap), rebuilt or {}
        )
        result["erc"] = {
            "original": compare.erc(cli, design.root_sheet, checks / "original.erc.json"),
            "rebuilt": compare.erc(
                cli, project.with_suffix(".kicad_sch"), checks / "rebuilt.erc.json"
            ),
        }
    if board and design.board is not None:
        rebuilt_pcb = project.with_suffix(".kicad_pcb")
        result["board"] = compare.compare_boards(design.board, rebuilt_pcb, renamed)
        result["drc"] = {
            "original": compare.drc(cli, design.board.path, checks / "original.drc.json"),
            "rebuilt": compare.drc(cli, rebuilt_pcb, checks / "rebuilt.drc.json"),
        }
    result["tools"] = caller.summary()
    (work / "result.json").write_text(json.dumps(result, indent=1, default=str), "utf-8")
    return result


def _reference_map(design: Design, project: Path) -> tuple[dict[str, str], list[tuple[Any, ...]]]:
    """Original designator -> rebuilt one where they differ, and the differing (key, old, new)."""
    rebuilt = read_design(design.name, project.parent, project.stem)
    rebuilt.sheets = {
        original: rebuilt.sheets[name]
        for original, name in zip(design.sheets, rebuilt.sheets, strict=False)
    }
    theirs = designators(rebuilt)
    refmap: dict[str, str] = {}
    differing = []
    for key, reference in designators(design).items():
        new = theirs.get(key)
        if new and new != reference:
            refmap[reference] = new
            differing.append((key, reference, new))
    return refmap, differing


async def _restore_designators(
    design: Design, caller: Caller, project: Path, notes: list[str]
) -> dict[str, str]:
    """Give each use of a shared sheet the original's designators, one sheet instance at a time.

    Renames go through temporary designators first, so that two parts that swap numbers within
    one use never clash.
    """
    refmap, differing = _reference_map(design, project)
    if not differing:
        return refmap
    renames: dict[tuple[str, str, str], str] = {}  # (file, instance path, rebuilt ref) -> original
    for (chain, file, *_), original, rebuilt in differing:
        renames[(file, "/" + "".join(f"{name}/" for name in chain), rebuilt)] = original
    files = {file: project.parent / file for file in design.sheets}
    files[next(iter(design.sheets))] = project.with_suffix(".kicad_sch")
    temporary = {}
    for n, ((file, path, rebuilt), original) in enumerate(sorted(renames.items())):
        prefix = original.rstrip("0123456789") or "X"
        temporary[(file, path, rebuilt)] = f"{prefix}{90000 + n}"
        await caller.call(
            "edit_schematic_component",
            schematic=str(files[file]),
            reference=rebuilt,
            new_reference=temporary[(file, path, rebuilt)],
            sheet_instance_path=path,
        )
    for key, original in sorted(renames.items()):
        await caller.call(
            "edit_schematic_component",
            schematic=str(files[key[0]]),
            reference=temporary[key],
            new_reference=original,
            sheet_instance_path=key[1],
        )
    refmap, _ = _reference_map(design, project)
    notes.append(
        f"{len(renames)} designators of shared sheets set per use with edit_schematic_component; "
        f"{len(refmap)} still differ: {list(refmap.items())[:6]}"
    )
    return refmap


def _isolate(out: Path) -> None:
    """Private KiCad config, documents and home for the server and kicad-cli in this process."""
    env = private_env(out / "env")
    for name in ("KICAD_API_SOCKET", "KICAD_API_TOKEN", "OKM_IPC_ENDPOINT", "OKM_SANDBOX_SOCKETS"):
        env.pop(name, None)
    env["OKM_TEST_SANDBOX"] = "1"
    os.environ.clear()
    os.environ.update(env)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="harness.rebuild", description=(__doc__ or "").splitlines()[0]
    )
    parser.add_argument("--library", type=Path, default=DEFAULT_LIBRARY)
    parser.add_argument("--out", type=Path, default=Path("harness/rebuild/runs"))
    parser.add_argument("--design", action="append", choices=sorted(DESIGNS))
    parser.add_argument("--skip-board", action="store_true")
    args = parser.parse_args(argv)
    out = args.out.resolve()
    out.mkdir(parents=True, exist_ok=True)
    _isolate(out)
    cli = compare.Cli(out)
    summary = {}
    for name in args.design or list(DESIGNS):
        print(f"rebuilding {name} ...", flush=True)
        result = asyncio.run(
            rebuild(
                name, args.library.expanduser().resolve(), out, board=not args.skip_board, cli=cli
            )
        )
        net = result.get("netlist", {})
        print(
            f"  {name}: {result.get('seconds')} netlist equivalent={net.get('equivalent')} "
            f"board counts equal={result.get('board', {}).get('counts_equal')}",
            flush=True,
        )
        summary[name] = {
            k: result.get(k) for k in ("seconds", "netlist", "erc", "drc", "notes")
        } | {"board": result.get("board")}
    (out / "summary.json").write_text(json.dumps(summary, indent=1, default=str), "utf-8")
    return 0


if __name__ == "__main__":
    code = main()
    sys.stdout.flush()
    os._exit(code)  # skip the final garbage collection of large parsed boards, which takes minutes
