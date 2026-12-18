# SPDX-License-Identifier: Apache-2.0
"""Reads a reference design into plain data: what the rebuild must reproduce.

Only the original files are read here. Nothing in this module writes a design file.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from open_kicad_mcp.kicad.sexpr import Node, parse_file

Point = tuple[float, float]


def _xy(node: Node | None) -> Point:
    assert node is not None
    return (float(node.get(0) or 0), float(node.get(1) or 0))


def _at(node: Node) -> tuple[float, float, float]:
    found = node.find("at")
    assert found is not None, node.head
    return (float(found.get(0) or 0), float(found.get(1) or 0), float(found.get(2) or 0))


def _pts(node: Node) -> list[Point]:
    pts = node.find("pts")
    return [] if pts is None else [_xy(p) for p in pts.find_all("xy")]


def _properties(node: Node) -> dict[str, str]:
    return {p.get(0) or "": p.get(1) or "" for p in node.find_all("property")}


def _hidden(node: Node) -> bool:
    effects = node.find("effects")
    if effects is None:
        return False
    hide = effects.find("hide")
    return (
        hide is not None
        and hide.get(0, "yes") == "yes"
        or "hide" in [a.value for a in effects.atoms()]
    )


# Schematic


@dataclass
class Sheet:
    """One schematic file, with the items placed on it."""

    file: str
    paper: str = "A4"
    portrait: bool = False
    title_block: dict[str, str] = field(default_factory=dict)
    symbols: list[dict[str, Any]] = field(default_factory=list)
    wires: list[list[Point]] = field(default_factory=list)
    buses: list[list[Point]] = field(default_factory=list)
    bus_entries: list[tuple[Point, Point]] = field(default_factory=list)
    junctions: list[Point] = field(default_factory=list)
    no_connects: list[Point] = field(default_factory=list)
    labels: list[dict[str, Any]] = field(default_factory=list)
    texts: list[dict[str, Any]] = field(default_factory=list)
    polylines: list[list[Point]] = field(default_factory=list)
    rectangles: list[tuple[Point, Point]] = field(default_factory=list)
    sheets: list[dict[str, Any]] = field(default_factory=list)
    other: dict[str, int] = field(default_factory=dict)
    lib_symbols: dict[str, Node] = field(default_factory=dict)
    board_footprints: dict[str, str] = field(default_factory=dict)
    footprint_overrides: list[str] = field(default_factory=list)
    shared: bool = False


_LABELS = {
    "label": "net_label",
    "global_label": "global_label",
    "hierarchical_label": "hierarchical_label",
    "netclass_flag": "directive",
    "directive_label": "directive",
}
_KNOWN = {
    "version", "generator", "generator_version", "uuid", "paper", "title_block", "lib_symbols",
    "symbol", "wire", "bus", "bus_entry", "junction", "no_connect", "text", "polyline",
    "rectangle", "sheet", "sheet_instances", "symbol_instances", "embedded_fonts", *_LABELS,
}  # fmt: skip


def read_sheet(path: Path) -> Sheet:
    root = parse_file(path).root
    paper = root.find("paper")
    sheet = Sheet(file=path.name)
    if paper is not None:
        sheet.paper = paper.get(0) or "A4"
        sheet.portrait = "portrait" in [a.value for a in paper.atoms()]
    if (block := root.find("title_block")) is not None:
        for item in block.nodes():
            key = item.head if item.head != "comment" else f"comment{item.get(0)}"
            sheet.title_block[key] = (item.get(1) if item.head == "comment" else item.get(0)) or ""
    if (library := root.find("lib_symbols")) is not None:
        sheet.lib_symbols = {s.get(0) or "": s for s in library.find_all("symbol")}
    for node in root.nodes():
        head = node.head
        if head == "symbol":
            sheet.symbols.append(_symbol(node))
        elif head == "wire":
            sheet.wires.append(_pts(node))
        elif head == "bus":
            sheet.buses.append(_pts(node))
        elif head == "bus_entry":
            x, y, _ = _at(node)
            size = _xy(node.find("size"))
            sheet.bus_entries.append(((x, y), (x + size[0], y + size[1])))
        elif head == "junction":
            sheet.junctions.append(_at(node)[:2])
        elif head == "no_connect":
            sheet.no_connects.append(_at(node)[:2])
        elif head in _LABELS:
            x, y, angle = _at(node)
            sheet.labels.append(
                {
                    "net": node.get(0) or "",
                    "label_type": _LABELS[head],
                    "x": x,
                    "y": y,
                    "rotation": int(angle) % 360,
                    "shape": node.value_of("shape"),
                    "fields": {
                        k: v
                        for k, v in _properties(node).items()
                        if k not in ("Intersheetrefs", "Intersheet References")
                    },
                }
            )
        elif head == "text":
            x, y, angle = _at(node)
            sheet.texts.append(
                {"text": node.get(0) or "", "x": x, "y": y, "rotation": int(angle) % 360}
            )
        elif head == "polyline":
            sheet.polylines.append(_pts(node))
        elif head == "rectangle":
            sheet.rectangles.append((_xy(node.find("start")), _xy(node.find("end"))))
        elif head == "sheet":
            x, y, _ = _at(node)
            w, h = _xy(node.find("size"))
            props = _properties(node)
            pins = []
            for pin in node.find_all("pin"):
                px, py, pa = _at(pin)
                pins.append(
                    {
                        "name": pin.get(0) or "",
                        "type": pin.get(1) or "input",
                        "x": px,
                        "y": py,
                        "angle": pa,
                    }
                )
            sheet.sheets.append(
                {
                    "name": props.get("Sheetname") or props.get("Sheet name") or "",
                    "file": props.get("Sheetfile") or props.get("Sheet file") or "",
                    "x": x,
                    "y": y,
                    "width": w,
                    "height": h,
                    "pins": pins,
                    "uuid": node.value_of("uuid"),
                }
            )
        elif head not in _KNOWN:
            sheet.other[head] = sheet.other.get(head, 0) + 1
    return sheet


def _symbol(node: Node) -> dict[str, Any]:
    x, y, angle = _at(node)
    props = _properties(node)
    references = []
    if (instances := node.find("instances")) is not None:
        for project in instances.find_all("project"):
            for path in project.find_all("path"):
                references.append(
                    (
                        path.get(0) or "",
                        path.value_of("reference") or "",
                        int(path.value_of("unit") or 1),
                    )
                )
    return {
        "lib_id": node.value_of("lib_id") or "",
        "lib_name": node.value_of("lib_name"),
        "x": x,
        "y": y,
        "rotation": int(round(angle)) % 360,
        "mirror": node.value_of("mirror") or "none",
        "unit": int(node.value_of("unit") or 1),
        "body_style": int(node.value_of("convert") or node.value_of("body_style") or 1),
        "reference": props.get("Reference", ""),
        "value": props.get("Value", ""),
        "footprint": props.get("Footprint", ""),
        "fields": {
            k: v
            for k, v in props.items()
            if k not in ("Reference", "Value", "Footprint", "Datasheet", "Description") and v
        },
        "datasheet": props.get("Datasheet", ""),
        "instances": references,
        "in_bom": node.value_of("in_bom", "yes") == "yes",
        "on_board": node.value_of("on_board", "yes") == "yes",
        "dnp": node.value_of("dnp", "no") == "yes",
        "uuid": node.value_of("uuid"),
    }


@dataclass
class Design:
    name: str
    folder: Path
    project: Path
    sheets: dict[str, Sheet]
    board: Board | None
    pro: dict[str, Any]

    @property
    def root_sheet(self) -> Path:
        return self.project.with_suffix(".kicad_sch")

    def has_schematic(self) -> bool:
        return self.root_sheet.exists()


def read_design(name: str, folder: Path, stem: str) -> Design:
    project = folder / f"{stem}.kicad_pro"
    sheets: dict[str, Sheet] = {}
    root = project.with_suffix(".kicad_sch")
    queue = [root.name] if root.exists() else []
    while queue:
        file = queue.pop(0)
        if file in sheets:
            continue
        sheets[file] = read_sheet(folder / file)
        queue.extend(s["file"] for s in sheets[file].sheets)
    pcb = project.with_suffix(".kicad_pcb")
    pro = json.loads(project.read_text("utf-8")) if project.exists() else {}
    return Design(name, folder, project, sheets, read_board(pcb) if pcb.exists() else None, pro)


def designators(design: Design) -> dict[tuple[Any, ...], str]:
    """Each placed unit, keyed by the names of the sheets above it and its place, to its designator.

    Sheet UUIDs differ between an original and its rebuild; sheet names and positions do not, so
    this key matches the same part in both, even in a sheet that is used more than once.
    """
    names = {box["uuid"]: box["name"] for sheet in design.sheets.values() for box in sheet.sheets}
    found: dict[tuple[Any, ...], str] = {}
    for file, sheet in design.sheets.items():
        for symbol in sheet.symbols:
            if symbol["reference"].startswith("#"):
                continue
            for path, reference, unit in symbol["instances"]:
                chain = tuple(names.get(part, part) for part in path.strip("/").split("/")[1:])
                found[(chain, file, round(symbol["x"], 2), round(symbol["y"], 2), unit)] = reference
    return found


# Board


@dataclass
class Board:
    path: Path
    thickness: float
    copper: list[str]
    layers: list[tuple[str, str, str | None]]
    stackup: list[dict[str, Any]]
    nets: dict[str, str]
    footprints: list[dict[str, Any]]
    segments: list[dict[str, Any]]
    arcs: list[dict[str, Any]]
    vias: list[dict[str, Any]]
    zones: list[dict[str, Any]]
    graphics: list[dict[str, Any]]
    texts: list[dict[str, Any]]
    other: dict[str, int]
    origin: dict[str, Point]
    net_names: set[str] = field(default_factory=set)


def _net(node: Node, nets: dict[str, str]) -> str:
    found = node.find("net")
    if found is None:
        return ""
    if len(found.atoms()) >= 2:
        return found.get(1) or ""
    value = found.get(0) or ""
    return nets.get(value, value)


_BOARD_KNOWN = {
    "version", "generator", "generator_version", "general", "paper", "title_block", "layers",
    "setup", "net", "footprint", "segment", "arc", "via", "zone", "gr_line", "gr_arc",
    "gr_circle", "gr_rect", "gr_poly", "gr_curve", "gr_text", "embedded_fonts", "property",
}  # fmt: skip


def read_board(path: Path) -> Board:
    root = parse_file(path).root
    general = root.find("general")
    thickness = 1.6
    if general is not None:
        thickness = float(general.value_of("thickness", "1.6") or 1.6)
    layers_node = root.find("layers")
    layers = []
    for layer in layers_node.nodes() if layers_node is not None else []:
        atoms = layer.atoms()
        layers.append((atoms[0].value, atoms[1].value, atoms[2].value if len(atoms) > 2 else None))
    copper = [name for name, _, _ in layers if name.endswith(".Cu")]
    nets = {n.get(0) or "": n.get(1) or "" for n in root.find_all("net")}
    names = {n for n in nets.values() if n}
    for node in root.walk():
        if node.head == "net" and len(node.atoms()) == 1 and not (node.get(0) or "").isdigit():
            names.add(node.get(0) or "")
    names.discard("")
    stackup: list[dict[str, Any]] = []
    origin: dict[str, Point] = {}
    if (setup := root.find("setup")) is not None:
        if (stack := setup.find("stackup")) is not None:
            for layer in stack.find_all("layer"):
                stackup.append(
                    {
                        "name": layer.get(0),
                        "type": layer.value_of("type"),
                        "thickness": float(layer.value_of("thickness") or 0) or None,
                        "material": layer.value_of("material"),
                        "epsilon_r": float(layer.value_of("epsilon_r") or 0) or None,
                        "loss_tangent": float(layer.value_of("loss_tangent") or 0) or None,
                    }
                )
        for key in ("aux_axis_origin", "grid_origin"):
            if (node := setup.find(key)) is not None:
                origin[key] = _xy(node)
    footprints, segments, arcs, vias, zones, graphics, texts = [], [], [], [], [], [], []
    other: dict[str, int] = {}
    for node in root.nodes():
        head = node.head
        if head == "footprint":
            x, y, angle = _at(node)
            props = _properties(node)
            pads = {}
            for pad in node.find_all("pad"):
                pads.setdefault(pad.get(0) or "", _net(pad, nets))
            footprints.append(
                {
                    "lib_id": node.get(0) or "",
                    "layer": node.value_of("layer") or "F.Cu",
                    "x": x,
                    "y": y,
                    "rotation": angle,
                    "reference": props.get("Reference") or _fp_text(node, "reference"),
                    "value": props.get("Value") or _fp_text(node, "value"),
                    "locked": node.find("locked") is not None
                    or "locked" in [a.value for a in node.atoms()],
                    "pads": pads,
                    "fields": _fields(node),
                    "path": node.value_of("path"),
                    "uuid": node.value_of("uuid"),
                }
            )
        elif head == "segment":
            segments.append(
                {
                    "start": _xy(node.find("start")),
                    "end": _xy(node.find("end")),
                    "width": float(node.value_of("width") or 0),
                    "layer": node.value_of("layer") or "",
                    "net": _net(node, nets),
                    "locked": node.find("locked") is not None,
                }
            )
        elif head == "arc":
            arcs.append(
                {
                    "start": _xy(node.find("start")),
                    "mid": _xy(node.find("mid")),
                    "end": _xy(node.find("end")),
                    "width": float(node.value_of("width") or 0),
                    "layer": node.value_of("layer") or "",
                    "net": _net(node, nets),
                }
            )
        elif head == "via":
            span = node.find("layers")
            kind = (
                "micro"
                if node.find("micro") or "micro" in [a.value for a in node.atoms()]
                else (
                    "blind_buried"
                    if node.find("blind") or "blind" in [a.value for a in node.atoms()]
                    else "through"
                )
            )
            vias.append(
                {
                    "position": _xy(node.find("at")),
                    "diameter": float(node.value_of("size") or 0),
                    "drill": float(node.value_of("drill") or 0),
                    "layers": [a.value for a in span.atoms()]
                    if span is not None
                    else ["F.Cu", "B.Cu"],
                    "net": _net(node, nets),
                    "type": kind,
                    "free": node.find("free") is not None,
                }
            )
        elif head == "zone":
            zones.append(_zone(node, nets))
        elif head in ("gr_line", "gr_arc", "gr_circle", "gr_rect", "gr_poly", "gr_curve"):
            graphics.append(_graphic(node))
        elif head == "gr_text":
            x, y, angle = _at(node)
            font = node.find("effects")
            size = 1.0
            stroke = None
            if font is not None and (f := font.find("font")) is not None:
                size = _xy(f.find("size"))[0] if f.find("size") is not None else 1.0
                stroke = float(f.value_of("thickness") or 0) or None
            texts.append(
                {
                    "text": node.get(0) or "",
                    "x": x,
                    "y": y,
                    "rotation": angle,
                    "layer": node.value_of("layer") or "F.SilkS",
                    "size": size,
                    "thickness": stroke,
                    **_justify(font),
                }
            )
        elif head not in _BOARD_KNOWN:
            other[head] = other.get(head, 0) + 1
    return Board(
        path,
        thickness,
        copper,
        layers,
        stackup,
        nets,
        footprints,
        segments,
        arcs,
        vias,
        zones,
        graphics,
        texts,
        other,
        origin,
        names,
    )


def _fields(node: Node) -> dict[str, dict[str, Any]]:
    """Reference and Value texts: place relative to the footprint, absolute angle, layer, shown."""
    found = {}
    for text in [*node.find_all("property"), *node.find_all("fp_text")]:
        name = text.get(0) or ""
        if text.head == "fp_text":
            name = {"reference": "Reference", "value": "Value"}.get(name, "")
        if name not in ("Reference", "Value") or text.find("at") is None:
            continue
        x, y, angle = _at(text)
        found[name] = {
            "x": x,
            "y": y,
            "rotation": angle,
            "layer": text.value_of("layer") or "",
            "visible": not _hidden(text) and text.find("hide") is None,
        }
    return found


def _justify(effects: Node | None) -> dict[str, Any]:
    """Horizontal justification and mirroring of a board text, as add_board_text takes them."""
    justify = effects.find("justify") if effects is not None else None
    words = [a.value for a in justify.atoms()] if justify is not None else []
    side = next((w for w in words if w in ("left", "right")), "center")
    return {"justify": side, "mirror": "true" if "mirror" in words else "false"}


def _fp_text(node: Node, kind: str) -> str:
    for text in node.find_all("fp_text"):
        if text.get(0) == kind:
            return text.get(1) or ""
    return ""


def _graphic(node: Node) -> dict[str, Any]:
    stroke = node.find("stroke")
    width = (
        float(stroke.value_of("width") or 0)
        if stroke is not None
        else float(node.value_of("width") or 0)
    )
    fill_node = node.find("fill")
    fill = fill_node is not None and (fill_node.get(0) or "no") in ("yes", "solid")
    item: dict[str, Any] = {
        "kind": {
            "gr_line": "line",
            "gr_arc": "arc",
            "gr_circle": "circle",
            "gr_rect": "rectangle",
            "gr_poly": "polygon",
            "gr_curve": "bezier",
        }[node.head],
        "layer": node.value_of("layer") or "",
        "width": width,
        "fill": "solid" if fill else "none",
    }
    for key in ("start", "mid", "end", "center"):
        if (found := node.find(key)) is not None:
            item[key] = _xy(found)
    if node.head == "gr_circle":
        item["center"] = item.pop("start")
    if node.head in ("gr_poly", "gr_curve"):
        item["points"] = _pts(node)
    return item


def _zone(node: Node, nets: dict[str, str]) -> dict[str, Any]:
    many = node.find("layers")
    layers = [a.value for a in many.atoms()] if many is not None else [node.value_of("layer")]
    connect = node.find("connect_pads")
    fill = node.find("fill")
    outline = []
    for polygon in node.find_all("polygon"):
        outline = _pts(polygon)
        break
    keepout = node.find("keepout")
    mode = "thermal"
    if connect is not None:
        flag = connect.get(0)
        mode = {"yes": "solid", "no": "none", "thru_hole_only": "thermal_tht_only"}.get(
            flag or "", "thermal"
        )
    hatch_fill = fill is not None and fill.value_of("mode") == "hatch"
    return {
        "net": node.value_of("net_name") or _net(node, nets),
        "layers": [layer for layer in layers if layer],
        "name": node.value_of("name") or "",
        "priority": int(node.value_of("priority") or 0),
        "clearance": float(connect.value_of("clearance") or 0.5) if connect is not None else 0.5,
        "min_width": float(node.value_of("min_thickness") or 0.25),
        "pad_connection": mode,
        "thermal_gap": float(fill.value_of("thermal_gap") or 0.5) if fill is not None else 0.5,
        "spoke_width": float(fill.value_of("thermal_bridge_width") or 0.5)
        if fill is not None
        else 0.5,
        "island_removal": {"0": "always", "1": "never", "2": "below_area"}.get(
            (fill.value_of("island_removal_mode") if fill is not None else None) or "0", "always"
        ),
        "min_island_area": float(fill.value_of("island_area_min") or 0) if fill is not None else 0,
        "fill_mode": "hatch" if hatch_fill else "solid",
        "filled": fill is not None and fill.get(0) == "yes",
        "outline": outline,
        "keepout": None
        if keepout is None
        else {
            k: keepout.value_of(k) == "not_allowed"
            for k in ("tracks", "vias", "pads", "copperpour", "footprints")
        },
        "placement": _placement(node.find("placement")),
        "teardrop": (attr := node.find("attr")) is not None and attr.find("teardrop") is not None,
    }


def _placement(node: Node | None) -> dict[str, str] | None:
    """A placement rule area's source, in add_rule_area's terms."""
    if node is None or node.value_of("enabled") == "no":
        return None
    for head, kind in (
        ("sheetname", "sheet"),
        ("component_class", "component_class"),
        ("group", "group"),
    ):
        if (value := node.value_of(head)) is not None:
            return {"source_type": kind, "source": value}
    return None
