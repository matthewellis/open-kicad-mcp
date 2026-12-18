# SPDX-License-Identifier: Apache-2.0
"""Compares a rebuilt design with its original, using kicad-cli as the oracle."""

from __future__ import annotations

import json
import math
import re
import subprocess
import xml.etree.ElementTree as ET
from collections import Counter
from pathlib import Path
from typing import Any

from open_kicad_mcp.kicad.discovery import private_env

from .source import Board, read_board

KICAD_CLI = Path("/Applications/KiCad/KiCad.app/Contents/MacOS/kicad-cli")
TIMEOUT = 600


class Cli:
    """Runs kicad-cli one call at a time, with a private home and a timeout."""

    def __init__(self, scratch: Path, binary: Path = KICAD_CLI) -> None:
        self.binary = binary
        self.env = private_env(scratch / "cli-env")

    def run(self, *args: str) -> tuple[int, str]:
        try:
            done = subprocess.run(
                [str(self.binary), *args],
                env=self.env,
                capture_output=True,
                text=True,
                timeout=TIMEOUT,
            )
        except subprocess.TimeoutExpired:
            return -1, "timeout"
        return done.returncode, (done.stdout + done.stderr)[-2000:]


# Schematic


def netlist(cli: Cli, root: Path, out: Path) -> dict[str, Any] | None:
    code, text = cli.run(
        "sch", "export", "netlist", "--format", "kicadxml", "-o", str(out), str(root)
    )
    if not out.exists():
        return {"error": f"netlist export failed ({code}): {text}"}
    tree = ET.parse(out).getroot()
    components = {}
    for comp in tree.iter("comp"):
        lib = comp.find("libsource")
        components[comp.get("ref")] = {
            "value": comp.findtext("value") or "",
            "footprint": comp.findtext("footprint") or "",
            "lib_id": f"{lib.get('lib')}:{lib.get('part')}" if lib is not None else "",
        }
    nets = {}
    for net in tree.iter("net"):
        nodes = frozenset((n.get("ref") or "", n.get("pin") or "") for n in net.iter("node"))
        nets[nodes] = net.get("name") or ""
    return {"components": components, "nets": nets}


def renamed_netlist(netlist: dict[str, Any], refmap: dict[str, str]) -> dict[str, Any]:
    """The netlist with designators renamed, to compare a rebuild whose numbering differs."""
    if not refmap or "error" in netlist:
        return netlist
    return {
        "components": {refmap.get(r, r): c for r, c in netlist["components"].items()},
        "nets": {
            frozenset((refmap.get(r, r), p) for r, p in nodes): name
            for nodes, name in netlist["nets"].items()
        },
    }


def compare_netlists(original: dict[str, Any], rebuilt: dict[str, Any]) -> dict[str, Any]:
    if "error" in original or "error" in rebuilt:
        return {"error": original.get("error") or rebuilt.get("error")}
    a, b = original["components"], rebuilt["components"]
    missing = sorted(set(a) - set(b))
    extra = sorted(set(b) - set(a))
    differing = {
        ref: {
            k: (a[ref][k], b[ref][k])
            for k in ("value", "footprint", "lib_id")
            if a[ref][k] != b[ref][k]
        }
        for ref in sorted(set(a) & set(b))
    }
    differing = {k: v for k, v in differing.items() if v}
    na, nb = original["nets"], rebuilt["nets"]
    same = set(na) & set(nb)
    renamed = sum(1 for nodes in same if na[nodes] != nb[nodes])
    only_a = [sorted(n) for n in na if n not in nb]
    only_b = [sorted(n) for n in nb if n not in na]
    return {
        "components": {
            "original": len(a),
            "rebuilt": len(b),
            "missing": missing[:20],
            "extra": extra[:20],
            "missing_count": len(missing),
            "extra_count": len(extra),
        },
        "component_fields_differ": dict(list(differing.items())[:20]),
        "component_fields_differ_count": len(differing),
        "nets": {
            "original": len(na),
            "rebuilt": len(nb),
            "equal_by_pins": len(same),
            "renamed": renamed,
            "only_original": len(only_a),
            "only_rebuilt": len(only_b),
            "examples_only_original": [[f"{r}.{p}" for r, p in n][:8] for n in only_a[:5]],
            "examples_only_rebuilt": [[f"{r}.{p}" for r, p in n][:8] for n in only_b[:5]],
        },
        "equivalent": not missing and not extra and not only_a and not only_b,
    }


def erc(cli: Cli, root: Path, out: Path) -> dict[str, Any]:
    code, text = cli.run(
        "sch", "erc", "--format", "json", "--severity-all", "-o", str(out), str(root)
    )
    if not out.exists():
        return {"error": f"erc failed ({code}): {text}"}
    return _violations(json.loads(out.read_text("utf-8")))


def _violations(report: dict[str, Any]) -> dict[str, Any]:
    kinds: Counter[str] = Counter()
    for group in report.get("sheets", []) or [report]:
        for item in group.get("violations", []):
            kinds[f"{item.get('severity')}:{item.get('type')}"] += 1
    for key in ("unconnected_items", "schematic_parity"):
        for item in report.get(key, []):
            kinds[f"{item.get('severity')}:{item.get('type')}"] += 1
    return {"total": sum(kinds.values()), "by_type": dict(sorted(kinds.items()))}


# Board


def drc(cli: Cli, board: Path, out: Path) -> dict[str, Any]:
    code, text = cli.run(
        "pcb", "drc", "--format", "json", "--severity-all", "-o", str(out), str(board)
    )
    if not out.exists():
        return {"error": f"drc failed ({code}): {text}"}
    return _violations(json.loads(out.read_text("utf-8")))


def counts(board: Board) -> dict[str, int]:
    graphics = Counter(f"gr_{g['kind']}" for g in board.graphics)
    result = {
        "footprints": len(board.footprints),
        "segments": len(board.segments),
        "arcs": len(board.arcs),
        "vias": len(board.vias),
        "zones": sum(1 for z in board.zones if z["keepout"] is None),
        "rule_areas": sum(1 for z in board.zones if z["keepout"] is not None),
        "texts": len(board.texts),
        "copper_layers": len(board.copper),
        "nets": len(board.net_names),
        **graphics,
    }
    return {k: v for k, v in result.items()}


def _r(value: float, step: float = 0.001) -> float:
    return round(value / step) * step


def _seg_key(s: dict[str, Any]) -> tuple[Any, ...]:
    a, b = sorted([(_r(s["start"][0]), _r(s["start"][1])), (_r(s["end"][0]), _r(s["end"][1]))])
    return (s["layer"], a, b, _r(s["width"]), s["net"])


def _same_footprint(original: str, rebuilt: str) -> bool:
    """Same library id, allowing the numbered names that duplicate_names: suffix gives."""
    if original == rebuilt:
        return True
    a, b = original.rpartition(":")[2], rebuilt.rpartition(":")[2]
    return a == b or re.fullmatch(re.escape(a) + r"_\d+", b) is not None


def _by_reference(footprints: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """Footprints by designator; a repeated designator gets #2, #3 ... in board order."""
    found: dict[str, dict[str, Any]] = {}
    for fp in footprints:
        key, n = fp["reference"], 1
        while key in found:
            n += 1
            key = f"{fp['reference']}#{n}"
        found[key] = fp
    return found


def _renamed(board: Board, renamed: dict[str, str]) -> Board:
    if not renamed:
        return board
    from dataclasses import replace

    def fix(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
        return [item | {"net": renamed.get(item["net"], item["net"])} for item in items]

    footprints = [
        fp | {"pads": {p: renamed.get(n, n) for p, n in fp["pads"].items()}}
        for fp in board.footprints
    ]
    return replace(
        board,
        segments=fix(board.segments),
        arcs=fix(board.arcs),
        vias=fix(board.vias),
        zones=fix(board.zones),
        footprints=footprints,
    )


def compare_boards(original: Board, rebuilt_path: Path, renamed: dict[str, str]) -> dict[str, Any]:
    """Compare item by item. ``renamed`` maps original net names to the rebuilt board's names."""
    rebuilt = read_board(rebuilt_path)
    original = _renamed(original, renamed)
    ca, cb = counts(original), counts(rebuilt)
    keys = sorted(set(ca) | set(cb))
    result: dict[str, Any] = {
        "counts": {k: [ca.get(k, 0), cb.get(k, 0)] for k in keys},
        "counts_equal": all(ca.get(k, 0) == cb.get(k, 0) for k in keys),
    }
    # Footprints: same reference, place, side and rotation, and the same nets on their pads
    fa, fb = _by_reference(original.footprints), _by_reference(rebuilt.footprints)
    moved, flipped, turned, pad_nets, wrong_fp, texts = [], [], [], [], [], []
    for ref in sorted(set(fa) & set(fb)):
        a, b = fa[ref], fb[ref]
        if math.dist((a["x"], a["y"]), (b["x"], b["y"])) > 0.001:
            moved.append(ref)
        if a["layer"] != b["layer"]:
            flipped.append(ref)
        if abs(((a["rotation"] - b["rotation"]) + 180) % 360 - 180) > 0.01:
            turned.append(ref)
        if not _same_footprint(a["lib_id"], b["lib_id"]):
            wrong_fp.append(ref)
        if any(a["pads"].get(p) != b["pads"].get(p) for p in a["pads"]):
            pad_nets.append(ref)
        for name, fa_ in a["fields"].items():
            fb_ = b["fields"].get(name)
            if (
                fb_ is None
                or math.dist((fa_["x"], fa_["y"]), (fb_["x"], fb_["y"])) > 0.01
                or (fa_["layer"], fa_["visible"], round(fa_["rotation"] % 360, 2))
                != (fb_["layer"], fb_["visible"], round(fb_["rotation"] % 360, 2))
            ):
                texts.append(f"{ref}.{name}")
    result["footprints"] = {
        "missing": sorted(set(fa) - set(fb))[:20],
        "extra": sorted(set(fb) - set(fa))[:20],
        "moved": moved[:20],
        "moved_count": len(moved),
        "side_differs": flipped[:20],
        "rotation_differs": turned[:20],
        "rotation_differs_count": len(turned),
        "footprint_differs": wrong_fp[:20],
        "pad_nets_differ": pad_nets[:20],
        "pad_nets_differ_count": len(pad_nets),
        "field_text_differs": texts[:20],
        "field_text_differs_count": len(texts),
    }
    # Copper geometry, within 1 micron
    sa, sb = Counter(map(_seg_key, original.segments)), Counter(map(_seg_key, rebuilt.segments))
    va = Counter(
        (
            _r(v["position"][0]),
            _r(v["position"][1]),
            _r(v["diameter"]),
            _r(v["drill"]),
            v["net"],
            tuple(v["layers"]),
        )
        for v in original.vias
    )
    vb = Counter(
        (
            _r(v["position"][0]),
            _r(v["position"][1]),
            _r(v["diameter"]),
            _r(v["drill"]),
            v["net"],
            tuple(v["layers"]),
        )
        for v in rebuilt.vias
    )
    aa = Counter(
        (
            a["layer"],
            _r(a["start"][0]),
            _r(a["start"][1]),
            _r(a["mid"][0]),
            _r(a["mid"][1]),
            _r(a["end"][0]),
            _r(a["end"][1]),
            _r(a["width"]),
            a["net"],
        )
        for a in original.arcs
    )
    ab = Counter(
        (
            a["layer"],
            _r(a["start"][0]),
            _r(a["start"][1]),
            _r(a["mid"][0]),
            _r(a["mid"][1]),
            _r(a["end"][0]),
            _r(a["end"][1]),
            _r(a["width"]),
            a["net"],
        )
        for a in rebuilt.arcs
    )
    za = Counter(
        (tuple(z["layers"]), z["net"], tuple((_r(x, 0.01), _r(y, 0.01)) for x, y in z["outline"]))
        for z in original.zones
    )
    zb = Counter(
        (tuple(z["layers"]), z["net"], tuple((_r(x, 0.01), _r(y, 0.01)) for x, y in z["outline"]))
        for z in rebuilt.zones
    )
    result["copper"] = {
        "segments_matched": sum((sa & sb).values()),
        "segments_only_original": sum((sa - sb).values()),
        "segments_only_rebuilt": sum((sb - sa).values()),
        "segment_examples_only_original": [list(map(str, k)) for k in list(sa - sb)[:3]],
        "segment_examples_only_rebuilt": [list(map(str, k)) for k in list(sb - sa)[:3]],
        "arcs_matched": sum((aa & ab).values()),
        "arcs_only_original": sum((aa - ab).values()),
        "vias_matched": sum((va & vb).values()),
        "vias_only_original": sum((va - vb).values()),
        "via_examples_only_original": [list(map(str, k)) for k in list(va - vb)[:3]],
        "via_examples_only_rebuilt": [list(map(str, k)) for k in list(vb - va)[:3]],
        "zones_matched": sum((za & zb).values()),
        "zones_only_original": sum((za - zb).values()),
        "zones_filled": [
            sum(1 for z in original.zones if z["filled"]),
            sum(1 for z in rebuilt.zones if z["filled"]),
        ],
    }
    result["stackup"] = {
        "copper_layers": [original.copper, rebuilt.copper],
        "thickness": [original.thickness, rebuilt.thickness],
    }
    return result
