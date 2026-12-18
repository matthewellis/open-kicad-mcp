# SPDX-License-Identifier: Apache-2.0
"""Scores what a session left in its folder, with kicad-cli as the judge, and draws it."""

from __future__ import annotations

import json
import math
import shutil
import subprocess
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from harness.rebuild.compare import Cli, counts, erc, netlist
from harness.rebuild.source import read_board

FAB_KINDS = {
    "gerbers": (".gbr", ".gtl", ".gbl", ".gto", ".gbo", ".gts", ".gbs", ".gm1", ".gko"),
    "drill": (".drl", ".xln", ".exc"),
    "bom": (".csv", ".xml"),
    "positions": (".pos",),
}


def find_project(work: Path) -> Path | None:
    projects = sorted(work.rglob("*.kicad_pro"), key=lambda p: (len(p.parts), str(p)))
    return projects[0] if projects else None


def drc_report(cli: Cli, board: Path, out: Path) -> dict[str, Any]:
    code, text = cli.run(
        "pcb", "drc", "--format", "json", "--severity-all", "--schematic-parity",
        "-o", str(out), str(board),
    )  # fmt: skip
    if not out.exists():
        return {"error": f"drc failed ({code}): {text}"}
    report = json.loads(out.read_text("utf-8"))
    by_severity: dict[str, int] = {}
    by_type: dict[str, int] = {}
    for item in report.get("violations", []):
        severity = str(item.get("severity"))
        by_severity[severity] = by_severity.get(severity, 0) + 1
        key = f"{severity}:{item.get('type')}"
        by_type[key] = by_type.get(key, 0) + 1
    return {
        "errors": by_severity.get("error", 0),
        "warnings": by_severity.get("warning", 0),
        "unconnected": len(report.get("unconnected_items", [])),
        "parity": len(report.get("schematic_parity", [])),
        "by_type": dict(sorted(by_type.items())),
    }


def outline(board_path: Path) -> dict[str, Any] | None:
    """The Edge.Cuts bounding box, in mm, from the board's own graphics."""
    board = read_board(board_path)
    xs: list[float] = []
    ys: list[float] = []
    for item in board.graphics:
        if item.get("layer") != "Edge.Cuts":
            continue
        points = [item[k] for k in ("start", "mid", "end") if k in item]
        points += list(item.get("points") or [])
        if item.get("kind") == "circle" and "center" in item and "end" in item:
            (cx, cy), (ex, ey) = item["center"], item["end"]
            r = math.hypot(ex - cx, ey - cy)
            points += [(cx - r, cy - r), (cx + r, cy + r)]
        for x, y in points:
            xs.append(float(x))
            ys.append(float(y))
    if not xs:
        return None
    return {"width_mm": round(max(xs) - min(xs), 2), "height_mm": round(max(ys) - min(ys), 2)}


def fab_outputs(folder: Path) -> dict[str, int]:
    if not folder.is_dir():
        return {}
    found = {kind: 0 for kind in FAB_KINDS}
    for path in folder.rglob("*"):
        suffix = path.suffix.lower()
        for kind, suffixes in FAB_KINDS.items():
            if suffix in suffixes or (kind == "gerbers" and suffix.startswith(".g")):
                found[kind] += 1
                break
    return found


def _png_pages(pdf: Path, prefix: Path, *, trim: bool, dpi: int = 150) -> list[Path]:
    """Each page of ``pdf`` as a PNG (poppler's pdftoppm), cropped to its drawing if asked."""
    pdftoppm, magick = shutil.which("pdftoppm"), shutil.which("magick")
    if pdftoppm is None or not pdf.exists():
        return []
    subprocess.run(
        [pdftoppm, "-png", "-r", str(dpi), str(pdf), str(prefix)],
        capture_output=True, timeout=120, check=False,
    )  # fmt: skip
    pages = sorted(prefix.parent.glob(f"{prefix.name}*.png"))
    if trim and magick is not None:
        for page in pages:
            subprocess.run(
                [magick, str(page), "-trim", "-bordercolor", "white", "-border", "40",
                 "+repage", str(page)],
                capture_output=True, timeout=120, check=False,
            )  # fmt: skip
    return pages


def render(cli: Cli, schematic: Path | None, board: Path | None, out: Path) -> dict[str, str]:
    """PNG pictures for the report and the reviewer, as paths from the run folder."""
    out.mkdir(parents=True, exist_ok=True)
    run = out.parent.parent
    pictures: dict[str, str] = {}
    if schematic is not None:
        pdf = out / "schematic.pdf"
        cli.run("sch", "export", "pdf", "-o", str(pdf), str(schematic))
        for index, page in enumerate(_png_pages(pdf, out / "schematic", trim=False)):
            pictures[f"schematic page {index + 1}"] = str(page.relative_to(run))
    if board is not None:
        for name, layers in {
            "board top": "Edge.Cuts,F.Cu,F.SilkS,F.Mask",
            "board bottom": "Edge.Cuts,B.Cu,B.SilkS",
        }.items():
            stem = name.replace(" ", "-")
            pdf = out / f"{stem}.pdf"
            cli.run(
                "pcb", "export", "pdf", "--layers", layers, "--mode-single",
                *(["--mirror"] if "bottom" in name else []), "-o", str(pdf), str(board),
            )  # fmt: skip
            for page in _png_pages(pdf, out / stem, trim=True, dpi=600)[:1]:
                pictures[name] = str(page.relative_to(run))
        for side in ("top", "bottom"):
            png = out / f"3d-{side}.png"
            cli.run(
                "pcb", "render", "--side", side, "--width", "1200", "--height", "900",
                "--quality", "basic", "-o", str(png), str(board),
            )  # fmt: skip
            if png.exists():
                pictures[f"3D {side}"] = str(png.relative_to(run))
    return pictures


def score(work: Path, scratch: Path, cli: Cli, expect: Mapping[str, Any]) -> dict[str, Any]:
    """Everything that can be measured about the design in ``work``."""
    project = find_project(work)
    if project is None:
        return {"project": None, "checks": {"project exists": False}, "complete": False}
    schematic = project.with_suffix(".kicad_sch")
    board = project.with_suffix(".kicad_pcb")
    result: dict[str, Any] = {"project": str(project.relative_to(work))}
    scratch.mkdir(parents=True, exist_ok=True)
    if schematic.exists():
        nets = netlist(cli, schematic, scratch / "netlist.xml")
        if nets and "error" not in nets:
            components = nets["components"]
            result["schematic"] = {
                "components": len(components),
                "nets": len(nets["nets"]),
                "without_footprint": sorted(r for r, c in components.items() if not c["footprint"]),
                "without_value": sorted(r for r, c in components.items() if not c["value"]),
            }
        else:
            result["schematic"] = nets
        result["erc"] = erc(cli, schematic, scratch / "erc.json")
    if board.exists():
        result["board"] = counts(read_board(board))
        result["outline"] = outline(board)
        result["drc"] = drc_report(cli, board, scratch / "drc.json")
        gerbers = scratch / "gerbers"
        code, _ = cli.run("pcb", "export", "gerbers", "-o", str(gerbers) + "/", str(board))
        result["gerbers_export"] = code == 0 and any(gerbers.glob("*"))
    result["fab_folder"] = fab_outputs(work / "fab")
    result["checks"] = checks(result, expect)
    result["complete"] = all(result["checks"].values())
    return result


def _erc_errors(erc_result: Mapping[str, Any] | None) -> int | None:
    if not erc_result or "error" in erc_result:
        return None
    return sum(n for k, n in erc_result.get("by_type", {}).items() if k.startswith("error:"))


def checks(result: Mapping[str, Any], expect: Mapping[str, Any]) -> dict[str, bool]:
    """Pass or fail for each thing the instructions asked for, plus the brief's own limits."""
    schematic = result.get("schematic") or {}
    drc = result.get("drc") or {}
    board = result.get("board") or {}
    shape = result.get("outline") or {}
    fab = result.get("fab_folder") or {}
    found: dict[str, bool] = {
        "project exists": True,
        "schematic has parts": schematic.get("components", 0) > 0,
        "every part has a footprint": schematic.get("components", 0) > 0
        and not schematic.get("without_footprint"),
        "ERC has no errors": _erc_errors(result.get("erc")) == 0,
        "board has an outline": bool(shape),
        "every part is on the board": board.get("footprints", -1)
        >= schematic.get("components", 0)
        > 0,
        "board is routed": "unconnected" in drc
        and drc["unconnected"] == 0
        and board.get("segments", 0) + board.get("arcs", 0) > 0,
        "DRC has no errors": drc.get("errors", 1) == 0,
        "board matches schematic": drc.get("parity", 1) == 0,
        "Gerbers export": bool(result.get("gerbers_export")),
        "fab outputs written": all(fab.get(kind, 0) > 0 for kind in FAB_KINDS),
    }
    if "copper_layers" in expect:
        found[f"{expect['copper_layers']} copper layers"] = (
            board.get("copper_layers") == expect["copper_layers"]
        )
    if "max_width_mm" in expect or "max_height_mm" in expect:
        width, height = shape.get("width_mm"), shape.get("height_mm")
        limit_w = expect.get("max_width_mm", math.inf)
        limit_h = expect.get("max_height_mm", math.inf)
        fits = (
            width is not None
            and height is not None
            and (
                (width <= limit_w + 0.01 and height <= limit_h + 0.01)
                or (height <= limit_w + 0.01 and width <= limit_h + 0.01)
            )
        )
        found[f"fits {limit_w}x{limit_h} mm"] = fits
    if "min_components" in expect:
        found[f"at least {expect['min_components']} parts"] = (
            schematic.get("components", 0) >= expect["min_components"]
        )
    return found
