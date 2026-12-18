# SPDX-License-Identifier: Apache-2.0
"""Rebuilds the board of a reference design with our tools only."""

from __future__ import annotations

import math
from pathlib import Path
from typing import Any

from .caller import Caller
from .source import Board, Design, read_board

_RULES = (
    "min_clearance", "min_track_width", "min_via_diameter", "min_via_annular_width",
    "min_through_hole_diameter", "min_hole_to_hole", "min_hole_clearance",
    "min_copper_edge_clearance", "min_microvia_diameter", "min_microvia_drill",
    "min_silk_clearance", "min_text_height", "min_text_thickness", "min_connection",
    "min_groove_width", "solder_mask_to_copper_clearance", "min_resolved_spokes",
)  # fmt: skip
_CLASS_KEYS = (
    "clearance", "track_width", "via_diameter", "via_drill", "microvia_diameter", "microvia_drill",
    "diff_pair_width", "diff_pair_gap", "diff_pair_via_gap", "priority",
)  # fmt: skip
_DEFAULT_LAYERS = {
    "F.Adhes", "B.Adhes", "F.Paste", "B.Paste", "F.SilkS", "B.SilkS", "F.Mask", "B.Mask",
    "Dwgs.User", "Cmts.User", "Eco1.User", "Eco2.User", "Edge.Cuts", "Margin", "F.CrtYd",
    "B.CrtYd", "F.Fab", "B.Fab",
}  # fmt: skip


STOCK_FOOTPRINTS = Path("/Applications/KiCad/KiCad.app/Contents/SharedSupport/footprints")


def _original_library(design: Design, nick: str) -> Path | None:
    """The .pretty folder the original project's table names, else KiCad's stock library."""
    table = design.folder / "fp-lib-table"
    if table.exists():
        for line in table.read_text("utf-8").splitlines():
            if f'(name "{nick}")' in line or f"(name {nick})" in line:
                uri = line.split("(uri ", 1)[1].split(")", 1)[0].strip('"')
                path = Path(uri.replace("${KIPRJMOD}", str(design.folder)))
                if path.exists():
                    return path
    stock = STOCK_FOOTPRINTS / f"{nick}.pretty"
    return stock if stock.exists() else None


def _absolute(fp: dict[str, Any], x: float, y: float) -> tuple[float, float]:
    """A footprint-relative position on the board; KiCad turns anticlockwise with y down."""
    angle = math.radians(fp["rotation"])
    return (
        fp["x"] + x * math.cos(angle) + y * math.sin(angle),
        fp["y"] - x * math.sin(angle) + y * math.cos(angle),
    )


def _net_names(original: Board, rebuilt: Board) -> dict[str, str]:
    """Original net name -> rebuilt name, matched through the pads of same-named footprints."""
    pads = {
        (fp["reference"], pad): name
        for fp in rebuilt.footprints
        for pad, name in fp["pads"].items()
    }
    renamed: dict[str, str] = {}
    for fp in original.footprints:
        for pad, name in fp["pads"].items():
            new = pads.get((fp["reference"], pad))
            if name and new and new != name:
                renamed.setdefault(name, new)
    return renamed


def _xy(point: tuple[float, float]) -> dict[str, float]:
    return {"x": point[0], "y": point[1]}


async def rebuild_board(
    design: Design, caller: Caller, project: Path, libraries: Path, notes: list[str]
) -> dict[str, str]:
    """Rebuild the board; return the original net names that the rebuilt board names otherwise."""
    board = design.board
    assert board is not None
    pcb = str(project.with_suffix(".kicad_pcb"))
    await _layers(caller, pcb, board, notes)
    await _rules(caller, pcb, project, design.pro, notes)
    for item in board.graphics:
        if item["layer"] == "Edge.Cuts":
            await _graphic(caller, pcb, item)
    for key, point in board.origin.items():
        await caller.call(
            "set_board_origin",
            board=pcb,
            type="drill" if key == "aux_axis_origin" else "grid",
            x=point[0],
            y=point[1],
        )
    await _footprints(design, caller, pcb, project, libraries, notes)
    renamed = _net_names(board, read_board(Path(pcb)))
    if renamed:
        notes.append(
            f"{len(renamed)} nets have other names on the rebuilt board, from its schematic: "
            f"{list(renamed.items())[:4]}"
        )

    def net(name: str) -> str:
        return renamed.get(name, name)

    await _classes(caller, project, design.pro, notes)
    for seg in board.segments:
        args: dict[str, Any] = {
            "board": pcb,
            "net": net(seg["net"]),
            "layer": seg["layer"],
            "start": _xy(seg["start"]),
            "end": _xy(seg["end"]),
            "width": seg["width"],
        }
        if seg["locked"]:
            args["locked"] = True
        await caller.call("route_trace", **args)
    for arc in board.arcs:
        await caller.call(
            "route_arc_trace",
            board=pcb,
            net=net(arc["net"]),
            layer=arc["layer"],
            start=_xy(arc["start"]),
            mid=_xy(arc["mid"]),
            end=_xy(arc["end"]),
            width=arc["width"],
        )
    for via in board.vias:
        args = {
            "board": pcb,
            "net": net(via["net"]),
            "position": _xy(via["position"]),
            "diameter": via["diameter"],
            "drill": via["drill"],
            "via_type": via["type"],
        }
        if via["type"] != "through":
            args["layer_pair"] = {"start": via["layers"][0], "end": via["layers"][-1]}
        if via["free"]:
            args["free"] = True
        await caller.call("add_via", **args)
    teardrops = [z for z in board.zones if z["teardrop"]]
    if teardrops:  # KiCad makes these from the pads' teardrop settings when it fills zones
        notes.append(f"{len(teardrops)} teardrop zones left to KiCad's refill, not drawn")
    for zone in board.zones:
        if zone["teardrop"]:
            continue
        await _zone(caller, pcb, zone | {"net": net(zone["net"])})
    for item in board.graphics:
        if item["layer"] != "Edge.Cuts":
            await _graphic(caller, pcb, item)
    for text in board.texts:
        args = {
            k: text[k] for k in ("text", "x", "y", "rotation", "layer", "size", "justify", "mirror")
        }
        if text["thickness"]:
            args["thickness"] = text["thickness"]
        await caller.call("add_board_text", board=pcb, **args)
    if any(z["filled"] for z in board.zones) or teardrops:
        await caller.call("refill_zones", board=pcb, timeout_seconds=600)
    return renamed


async def _layers(caller: Caller, pcb: str, board: Board, notes: list[str]) -> None:
    enable = [
        name
        for name, kind, _ in board.layers
        if not name.endswith(".Cu") and name not in _DEFAULT_LAYERS
    ]
    rename = {name: user for name, _, user in board.layers if user and user != name}
    types = {
        name: kind
        for name, kind, _ in board.layers
        if name.endswith(".Cu") and kind in ("power", "mixed", "jumper")
    }
    arguments: dict[str, Any] = {"board": pcb, "copper_count": len(board.copper)}
    if enable:
        arguments["enable"] = enable
    if rename:
        arguments["rename"] = rename
    if types:
        arguments["types"] = types
    plan = await caller.ok("set_board_layers", dry_run=True, **arguments)
    if plan is not None:
        await caller.call(
            "set_board_layers",
            dry_run=False,
            expected_plan_revision=plan.get("plan_revision"),
            **arguments,
        )
    if board.stackup:
        await caller.call("set_stackup_layer", board=pcb, create_stackup=True)
    for index, row in enumerate(board.stackup):
        if row["thickness"] is None and row["material"] is None:
            continue
        args: dict[str, Any] = {"board": pcb, "layer": row["name"]}
        if row["thickness"]:
            args["thickness"] = row["thickness"]
        if row["type"] in ("core", "prepreg"):
            for key in ("material", "epsilon_r", "loss_tangent"):
                if row[key]:
                    args[key] = row[key]
        if len(args) > 2:
            good, _ = await caller.call("set_stackup_layer", **args)
            if not good:
                notes.append(f"stackup row {index} ({row['name']}) not set")


async def _rules(
    caller: Caller, pcb: str, project: Path, pro: dict[str, Any], notes: list[str]
) -> None:
    rules = pro.get("board", {}).get("design_settings", {}).get("rules", {})
    values = {k: rules[k] for k in _RULES if isinstance(rules.get(k), int | float)}
    if values:
        await caller.call("set_design_rules", project=str(project), **values)


async def _classes(caller: Caller, project: Path, pro: dict[str, Any], notes: list[str]) -> None:
    settings = pro.get("net_settings", {})
    for item in settings.get("classes", []):
        args = {
            k: item[k] for k in _CLASS_KEYS if isinstance(item.get(k), int | float) and item[k] > 0
        }
        if "priority" in item and isinstance(item["priority"], int) and item["priority"] >= 0:
            args["priority"] = item["priority"]
        if args.get("priority") is not None and item.get("name") == "Default":
            args.pop("priority")
        await caller.call("create_netclass", project=str(project), name=item["name"], **args)
    patterns = settings.get("netclass_patterns") or []
    for entry in patterns:
        await caller.call(
            "assign_net_to_class",
            project=str(project),
            netclass=entry["netclass"],
            pattern=entry["pattern"],
            pattern_kind="wildcard",
        )
    assignments = settings.get("netclass_assignments") or {}
    by_class: dict[str, list[str]] = {}
    for net, classes in assignments.items():
        for name in classes if isinstance(classes, list) else [classes]:
            by_class.setdefault(name, []).append(net)
    for name, nets in by_class.items():
        await caller.call(
            "assign_net_to_class",
            project=str(project),
            netclass=name,
            nets=nets,
            allow_absent_net=True,
        )


def _nickname(fp: dict[str, Any]) -> str:
    """The library a board footprint is exported to: its own, or rebuild_fp for none."""
    return fp["lib_id"].partition(":")[0] if ":" in fp["lib_id"] else "rebuild_fp"


async def _footprints(
    design: Design, caller: Caller, pcb: str, project: Path, libraries: Path, notes: list[str]
) -> None:
    board = design.board
    assert board is not None
    by_library: dict[str, list[str]] = {}
    for fp in board.footprints:
        nick = _nickname(fp)
        if fp["reference"]:
            by_library.setdefault(nick, []).append(fp["reference"])
    for nick, refs in sorted(by_library.items()):
        target = libraries / f"{nick}.pretty"
        good, body = await caller.call(
            "export_footprints_to_library",
            board=str(board.path),
            board_source="saved",
            references=sorted(set(refs)),
            library=str(target),
            overwrite=True,
            duplicate_names="suffix",
        )
        if good:
            # Footprints that share a name are saved as <name>_2, <name>_3 ... Match each
            # file to its board footprint by uuid where the server gives one, else in order.
            written = body.get("written", [])
            by_uuid = {e["uuid"]: e["name"] for e in written if e.get("uuid")}
            queues: dict[str, list[str]] = {}
            for entry in written:
                queues.setdefault(entry["reference"], []).append(entry["name"])
            for fp in board.footprints:
                if _nickname(fp) != nick:
                    continue
                if fp.get("uuid") in by_uuid:
                    fp["export_name"] = by_uuid[fp["uuid"]]
                elif queues.get(fp["reference"]):
                    fp["export_name"] = queues[fp["reference"]].pop(0)
            await caller.call(
                "register_footprint_library",
                library_path=str(target),
                nickname=nick,
                project=str(project),
                replace_existing=True,
            )
        elif source := _original_library(design, nick):
            notes.append(
                f"footprints of {nick} taken from the original's library, as the export failed"
            )
            await caller.call(
                "register_footprint_library",
                library_path=str(source),
                nickname=nick,
                project=str(project),
                replace_existing=True,
            )
    placed: set[str] = set()
    if design.has_schematic() and any(s.symbols for s in design.sheets.values()):
        root = str(project.with_suffix(".kicad_sch"))
        plan = await caller.ok(
            "update_pcb_from_schematic",
            schematic=root,
            board=pcb,
            dry_run=True,
            skip_missing_footprints=True,
        )
        if plan is not None:
            done = await caller.ok(
                "update_pcb_from_schematic",
                schematic=root,
                board=pcb,
                dry_run=False,
                expected_plan_revision=plan.get("plan_revision"),
                skip_missing_footprints=True,
            )
            if done is not None:
                listed = await caller.ok("list_footprints", board=pcb, board_source="saved")
                placed = {f.get("reference") for f in (listed or {}).get("footprints", [])} - {None}
    items = []
    for fp in board.footprints:
        if fp["reference"] in placed:
            items.append(
                {
                    "reference": fp["reference"],
                    "x": fp["x"],
                    "y": fp["y"],
                    "rotation": fp["rotation"],
                    "layer": fp["layer"],
                }
            )
            placed.discard(fp["reference"])  # a repeated designator is placed once; the rest below
            continue
        nick = _nickname(fp)
        lib_id = f"{nick}:{fp.get('export_name') or fp['lib_id'].rpartition(':')[2]}"
        good, body = await caller.call(
            "place_footprint",
            board=pcb,
            footprint=lib_id,
            reference=fp["reference"] or "REF**",
            value=fp["value"] or None,
            x=fp["x"],
            y=fp["y"],
            rotation=fp["rotation"],
            layer=fp["layer"],
            locked=fp["locked"],
            allow_duplicate_reference=True,
        )
        if good:
            fp["placed_uuid"] = body["uuid"]
    for start in range(0, len(items), 200):
        await caller.call("set_footprint_placements", board=pcb, items=items[start : start + 200])
    seen: set[str] = set()
    for fp in board.footprints:
        target = (
            {"uuid": fp["placed_uuid"]} if fp.get("placed_uuid") else {"reference": fp["reference"]}
        )
        if "reference" in target and (not fp["reference"] or fp["reference"] in seen):
            continue
        seen.add(fp["reference"])
        for name, text in fp["fields"].items():
            x, y = _absolute(fp, text["x"], text["y"])
            await caller.call(
                "set_footprint_field_position",
                board=pcb,
                **target,
                field=name,
                x=x,
                y=y,
                rotation=text["rotation"],
                layer=text["layer"],
                visible=text["visible"],
            )
    if placed:
        notes.append(
            f"{len(placed)} footprints from the schematic are not on the original board: "
            f"{sorted(placed)[:10]}"
        )


async def _zone(caller: Caller, pcb: str, zone: dict[str, Any]) -> None:
    outline = [_xy(p) for p in zone["outline"]]
    if zone["keepout"] is not None:
        keep = zone["keepout"]
        extra: dict[str, Any] = {}
        if zone["placement"] is not None:
            extra["placement"] = zone["placement"]
        await caller.call(
            "add_rule_area",
            board=pcb,
            name=zone["name"] or "keepout",
            layers=zone["layers"],
            outline=outline,
            keep_out={
                "copper_fill": keep["copperpour"],
                "tracks": keep["tracks"],
                "vias": keep["vias"],
                "pads": keep["pads"],
                "footprints": keep["footprints"],
            },
            **extra,
        )
        return
    args: dict[str, Any] = {
        "board": pcb,
        "net": zone["net"],
        "outline": outline,
        "clearance": zone["clearance"],
        "min_width": zone["min_width"],
        "priority": zone["priority"],
        "name": zone["name"],
        "pad_connection": zone["pad_connection"],
        "thermal_gap": zone["thermal_gap"],
        "spoke_width": zone["spoke_width"],
        "island_removal": zone["island_removal"],
        "fill_mode": zone["fill_mode"],
    }
    if len(zone["layers"]) == 1:
        args["layer"] = zone["layers"][0]
    else:
        args["layers"] = zone["layers"]
    if zone["island_removal"] == "below_area" and zone["min_island_area"]:
        args["min_island_area"] = zone["min_island_area"]
    await caller.call("add_zone", **args)


async def _graphic(caller: Caller, pcb: str, item: dict[str, Any]) -> None:
    args: dict[str, Any] = {
        "board": pcb,
        "kind": item["kind"],
        "layer": item["layer"],
        "fill": item["fill"],
    }
    if item["width"] or item["fill"] == "solid":
        args["width"] = item["width"]
    if item["layer"] == "Edge.Cuts":
        args["allow_edge_cuts"] = True
    kind = item["kind"]
    if kind in ("line", "rectangle"):
        args.update(start=_xy(item["start"]), end=_xy(item["end"]))
    elif kind == "arc":
        args.update(start=_xy(item["start"]), mid=_xy(item["mid"]), end=_xy(item["end"]))
    elif kind == "circle":
        center, end = item["center"], item["end"]
        radius = ((end[0] - center[0]) ** 2 + (end[1] - center[1]) ** 2) ** 0.5
        args.update(center=_xy(center), radius=radius)
    elif kind in ("polygon", "bezier"):
        args["points"] = [_xy(p) for p in item["points"]]
    await caller.call("add_board_graphic", **args)
