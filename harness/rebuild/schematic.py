# SPDX-License-Identifier: Apache-2.0
"""Rebuilds the schematic of a reference design with our tools only."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from open_kicad_mcp.kicad.sexpr import Document, Node, build

from .caller import Caller
from .source import Design, Sheet

_PAPERS = {
    "A5",
    "A4",
    "A3",
    "A2",
    "A1",
    "A0",
    "A",
    "B",
    "C",
    "D",
    "E",
    "USLetter",
    "USLegal",
    "USLedger",
    "User",
}
_BATCH = 400


def write_symbol_libraries(design: Design, target: Path) -> dict[str, Path]:
    """Libraries made from the symbol copies the original sheets embed: the rebuild's inputs.

    The original's embedded copies are what its netlist was made from, so they are the faithful
    source of pins, even where KiCad's stock libraries have changed since.
    """
    by_library: dict[str, dict[str, Node]] = {}
    for sheet in design.sheets.values():
        for full, node in sheet.lib_symbols.items():
            library, _, name = full.partition(":")
            if not name:
                library, name = "rebuild_cache", full
            by_library.setdefault(library, {}).setdefault(name, node)
    target.mkdir(parents=True, exist_ok=True)
    written = {}
    for library, symbols in sorted(by_library.items()):
        # KiCad 10's library version: the embedded copies use KiCad 9.0+ syntax such as
        # (pin_names (hide yes)), which KiCad 10 reads differently under an older header.
        root = build(
            "kicad_symbol_lib", build("version", 20251024), build("generator", "okm_rebuild")
        )
        for name, node in symbols.items():
            copy = node.copy()
            copy.set(0, name)
            root.append(copy)
        path = target / f"{library}.kicad_sym"
        path.write_bytes(Document(root).to_bytes())
        written[library] = path
    return written


def _lib_id(symbol: dict[str, Any]) -> str:
    lib_name = symbol["lib_name"]
    if (
        lib_name
    ):  # a sheet-local edit of a library symbol; the cache library holds it under lib_name
        return lib_name if ":" in lib_name else f"rebuild_cache:{lib_name}"
    return symbol["lib_id"] if ":" in symbol["lib_id"] else f"rebuild_cache:{symbol['lib_id']}"


def _board_footprint(sheet: Sheet, symbol: dict[str, Any], reference: str) -> str | None:
    """The footprint the original board has for this part, where its schematic names another.

    Several demos were saved with a schematic that names footprints the board does not use (often
    ones that KiCad 10's libraries renamed). The board is what was built, so the rebuild follows it.
    """
    board = sheet.board_footprints.get(reference)
    if board and board != symbol["footprint"]:
        sheet.footprint_overrides.append(
            f"{reference}: {symbol['footprint'] or '(none)'} -> {board}"
        )
        return board
    return None


def _is_power(symbol: dict[str, Any], sheet: Sheet) -> bool:
    node = sheet.lib_symbols.get(symbol["lib_name"] or symbol["lib_id"])
    return node is not None and node.find("power") is not None


async def rebuild_schematic(
    design: Design, caller: Caller, project: Path, notes: list[str]
) -> None:
    folder = project.parent
    root_file = project.with_suffix(".kicad_sch")
    files = {next(iter(design.sheets)): root_file}
    uses: dict[str, int] = {}
    for sheet in design.sheets.values():
        for box in sheet.sheets:
            uses[box["file"]] = uses.get(box["file"], 0) + 1
    for file, sheet in design.sheets.items():
        sheet.shared = uses.get(file, 0) > 1
    if design.board is not None:
        footprints = {
            fp["reference"]: fp["lib_id"] for fp in design.board.footprints if fp["reference"]
        }
        for sheet in design.sheets.values():
            sheet.board_footprints = footprints
    for file, sheet in design.sheets.items():
        target = files.get(file)
        if target is None:
            notes.append(f"sheet {file} not reached from the root")
            continue
        await _page(caller, target, sheet)
        for box in sheet.sheets:
            child = folder / box["file"]
            first = box["file"] not in files
            files.setdefault(box["file"], child)
            await caller.call(
                "add_hierarchical_sheet",
                schematic=str(target),
                sheet_file=box["file"],
                child_mode="auto" if first else "link",
                sheet_name=box["name"],
                x=box["x"],
                y=box["y"],
                width=box["width"],
                height=box["height"],
            )
            for pin in box["pins"]:
                await caller.call(
                    "add_sheet_pin",
                    schematic=str(target),
                    sheet_name=box["name"],
                    pin_name=pin["name"],
                    pin_type=pin["type"],
                    x=pin["x"],
                    y=pin["y"],
                )
        await _symbols(caller, target, sheet, project, notes)
        await _wiring(caller, target, sheet)
        if sheet.footprint_overrides:
            notes.append(
                f"{file}: footprint taken from the original board for "
                f"{len(sheet.footprint_overrides)} symbols: {sheet.footprint_overrides[:4]}"
            )
    if any(sheet.shared for sheet in design.sheets.values()):
        # A sheet used more than once needs designators per use. KiCad's demos number them by
        # sheet (101, 201, ...), which annotate_schematic can redo.
        await caller.call(
            "annotate_schematic",
            schematic=str(root_file),
            scope="hierarchy",
            numbering="sheet_x100",
            project=str(project),
        )
        notes.append("designators of shared sheets made by annotate_schematic (sheet_x100)")


async def _page(caller: Caller, target: Path, sheet: Sheet) -> None:
    block = sheet.title_block
    title_block: dict[str, Any] = {}
    for key, name in (
        ("title", "title"),
        ("date", "date"),
        ("rev", "revision"),
        ("company", "company"),
    ):
        if key in block:
            title_block[name] = block[key]
    comments = {k[7:]: v for k, v in block.items() if k.startswith("comment")}
    if comments:
        title_block["comments"] = comments
    await caller.call(
        "set_schematic_page",
        schematic=str(target),
        paper=sheet.paper if sheet.paper in _PAPERS else None,
        portrait=sheet.portrait,
        title_block=title_block or None,
    )


async def _symbols(
    caller: Caller, target: Path, sheet: Sheet, project: Path, notes: list[str]
) -> None:
    items, power = [], []
    for symbol in sheet.symbols:
        reference = (
            sorted(symbol["instances"])[0][1] if symbol["instances"] else symbol["reference"]
        )
        if sheet.shared and not reference.startswith("#"):
            reference = None  # numbered per sheet instance by annotate_schematic afterwards
        if _is_power(symbol, sheet):
            power.append(
                {
                    "x": symbol["x"],
                    "y": symbol["y"],
                    "net": symbol["value"],
                    "rotation": symbol["rotation"],
                    "mirror": symbol["mirror"],
                    "lib_id": _lib_id(symbol),
                    "designator": reference,
                }
            )
            continue
        item: dict[str, Any] = {
            "lib_id": _lib_id(symbol),
            "x": symbol["x"],
            "y": symbol["y"],
            "value": symbol["value"],
            "rotation": symbol["rotation"],
            "mirror": symbol["mirror"],
            "unit": symbol["unit"],
            "body_style": symbol["body_style"],
        }
        if reference:
            item["reference"] = reference
        footprint = (
            _board_footprint(sheet, symbol, reference or symbol["reference"]) or symbol["footprint"]
        )
        if footprint:
            item["footprint"] = footprint
        if symbol["fields"]:
            item["fields"] = symbol["fields"]
        items.append(item)
    for start in range(0, len(items), _BATCH):
        good, body = await caller.call(
            "batch_add_schematic_components",
            schematic=str(target),
            items=items[start : start + _BATCH],
            atomic=False,
            project=str(project),
        )
        if not good:  # fall back to one call per symbol, so one bad symbol does not lose the rest
            for item in items[start : start + _BATCH]:
                await caller.call(
                    "add_schematic_component", schematic=str(target), project=str(project), **item
                )
        elif failed := [
            r
            for r in body.get("results", body.get("items", []))
            if isinstance(r, dict) and r.get("error")
        ]:
            notes.append(f"{target.name}: {len(failed)} symbols refused in batch")
    if power:
        await caller.call(
            "add_power_symbol",
            schematic=str(target),
            symbols=power,
            allow_net_merge=True,
            project=str(project),
        )
    datasheets = [
        s
        for s in sheet.symbols
        if s["datasheet"] and s["datasheet"] != "~" and not _is_power(s, sheet)
    ]
    if sheet.shared:  # the designators do not exist until annotation
        datasheets = []
    for symbol in datasheets:
        reference = (
            sorted(symbol["instances"])[0][1] if symbol["instances"] else symbol["reference"]
        )
        await caller.call(
            "edit_schematic_component",
            schematic=str(target),
            reference=reference,
            datasheet=symbol["datasheet"],
        )


async def _wiring(caller: Caller, target: Path, sheet: Sheet) -> None:
    schematic = str(target)
    if sheet.buses:
        await caller.call(
            "add_schematic_bus",
            schematic=schematic,
            buses=[{"points": [{"x": x, "y": y} for x, y in pts]} for pts in sheet.buses],
            diagonal="allow",
            allow_net_merge=True,
        )
    if sheet.wires:
        await caller.call(
            "add_schematic_wire",
            schematic=schematic,
            wires=[{"points": [{"x": x, "y": y} for x, y in pts]} for pts in sheet.wires],
            diagonal="allow",
            snap_to_pins=False,
            allow_net_merge=True,
        )
    bus_points = _bus_points(sheet)
    for a, b in sheet.bus_entries:
        wire_end, bus_end = (b, a) if a in bus_points or _on_bus(a, sheet) else (a, b)
        dx, dy = bus_end[0] - wire_end[0], bus_end[1] - wire_end[1]
        direction = ("down" if dy > 0 else "up") + ("_right" if dx > 0 else "_left")
        await caller.call(
            "add_bus_entry", schematic=schematic, x=wire_end[0], y=wire_end[1], direction=direction
        )
    if sheet.junctions:
        await caller.call(
            "add_junction",
            schematic=schematic,
            positions=[{"x": x, "y": y} for x, y in sheet.junctions],
            allow_net_merge=True,
        )
    if sheet.labels:
        labels = []
        for label in sheet.labels:
            entry: dict[str, Any] = {
                k: label[k] for k in ("x", "y", "net", "label_type", "rotation")
            }
            if label["shape"] and label["label_type"] != "net_label":
                entry["shape"] = label["shape"]
            if label["fields"]:
                entry["fields"] = label["fields"]
            labels.append(entry)
        for start in range(0, len(labels), _BATCH):
            await caller.call(
                "add_schematic_net_label",
                schematic=schematic,
                labels=labels[start : start + _BATCH],
                allow_net_merge=True,
            )
    if sheet.no_connects:
        await caller.call(
            "batch_add_no_connects",
            schematic=schematic,
            items=[{"x": x, "y": y} for x, y in sheet.no_connects],
        )
    for text in sheet.texts:
        if text["text"].strip():
            await caller.call("add_schematic_text", schematic=schematic, **text)
    for pts in sheet.polylines:
        if len(pts) >= 2:
            await caller.call(
                "set_schematic_shape",
                schematic=schematic,
                kind="polyline",
                points=[{"x": x, "y": y} for x, y in pts],
            )
    for start, end in sheet.rectangles:
        await caller.call(
            "set_schematic_rectangle",
            schematic=schematic,
            start={"x": start[0], "y": start[1]},
            end={"x": end[0], "y": end[1]},
        )


def _bus_points(sheet: Sheet) -> set[tuple[float, float]]:
    return {p for pts in sheet.buses for p in pts}


def _on_bus(point: tuple[float, float], sheet: Sheet) -> bool:
    x, y = point
    for pts in sheet.buses:
        for (x1, y1), (x2, y2) in zip(pts, pts[1:], strict=False):
            if (
                abs((x2 - x1) * (y - y1) - (y2 - y1) * (x - x1)) < 1e-6
                and min(x1, x2) - 1e-6 <= x <= max(x1, x2) + 1e-6
                and min(y1, y2) - 1e-6 <= y <= max(y1, y2) + 1e-6
            ):
                return True
    return False
