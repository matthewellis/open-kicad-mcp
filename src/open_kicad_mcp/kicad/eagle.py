# SPDX-License-Identifier: Apache-2.0
"""Eagle XML schematics to KiCad sheets and a symbol library (A-PRJ-10, schematic half).

Imported files are data: the XML is read with entity declarations refused and a size bound,
nothing is fetched, and every value is checked before it is used.
"""

from __future__ import annotations

import math
import re
import xml.etree.ElementTree as ET
from collections import defaultdict
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from pathlib import Path

from ..errors import ErrorKind, OkmError
from . import formats
from .documents import blank_schematic, blank_symbol_library, new_uuid
from .libraries import Pin
from .library_edit import pin_node, property_node
from .schematic.embedding import new_property
from .schematic.labels import label_node, stored_name
from .schematic.sheet_boxes import new_box
from .schematic.symbols import UNITS_PER_MM, mm
from .schematic.wiring import junction_node, wire_node
from .sexpr import Document, Node, build, sym

Point = tuple[int, int]

MAX_BYTES = 64 * 1024 * 1024
MAX_ITEMS = 200_000
GRID = 12_700  # 1.27 mm in sheet units
HALF_GRID = GRID // 2
MARGIN_MM = 15
#: Landscape ISO sizes, smallest first (A-PRJ-10 step 7).
PAGES = (("A4", 297, 210), ("A3", 420, 297), ("A2", 594, 420), ("A1", 841, 594), ("A0", 1189, 841))
DIRECTIONS = {
    "in": "input",
    "out": "output",
    "io": "bidirectional",
    "oc": "open_collector",
    "pas": "passive",
    "pwr": "power_in",
    "sup": "power_in",  # a supply symbol's pin; KiCad power symbols have a power_in pin
    "nc": "no_connect",
    "hiz": "tri_state",
}
LENGTHS = {"point": 0.0, "short": 2.54, "middle": 5.08, "long": 7.62}
STYLES = {"dot": "inverted", "clk": "clock", "dotclk": "inverted_clock"}
LIBRARY = "eagle_import"


def _invalid(message: str, field_name: str, reason: str) -> OkmError:
    return OkmError(ErrorKind.INVALID_ARGUMENT, message, field=field_name, reason=reason)


def looks_like_xml(path: Path, field_name: str) -> None:
    """Refuse a file that is not XML at all, such as a binary board from before Eagle 6."""
    with path.open("rb") as stream:
        head = stream.read(512).lstrip(b"\xef\xbb\xbf \t\r\n")
    if not head.startswith(b"<"):
        raise _invalid(
            f"{path.name} is not an Eagle XML file (Eagle 6 or later).", field_name, "not_eagle_xml"
        )


def read_xml(path: Path, field_name: str) -> ET.Element:
    """Parse an Eagle file as data: bounded, no entity declarations, root ``eagle``."""
    size = path.stat().st_size
    if size > MAX_BYTES:
        raise _invalid(
            f"{path.name} is larger than {MAX_BYTES // (1024 * 1024)} MiB.", field_name, "too_large"
        )
    looks_like_xml(path, field_name)
    data = path.read_bytes()
    if b"<!ENTITY" in data:
        raise _invalid(f"{path.name} declares XML entities.", field_name, "entities_refused")
    try:
        root = ET.fromstring(data)
    except ET.ParseError as exc:
        raise _invalid(
            f"{path.name} is not well-formed XML: {exc}", field_name, "malformed"
        ) from exc
    if root.tag != "eagle":
        raise _invalid(f"{path.name} is not an Eagle file.", field_name, "not_eagle_xml")
    if sum(1 for _ in root.iter()) > MAX_ITEMS:
        raise _invalid(f"{path.name} has too many items.", field_name, "too_large")
    return root


def _number(element: ET.Element, name: str, default: float = 0.0) -> float:
    text = element.get(name)
    if text is None:
        return default
    try:
        value = float(text)
    except ValueError as exc:
        raise OkmError(
            ErrorKind.INVALID_ARGUMENT,
            f"<{element.tag}> has an unreadable {name}: {text!r}.",
            reason="malformed",
        ) from exc
    if not math.isfinite(value) or abs(value) > 10_000:
        raise OkmError(
            ErrorKind.INVALID_ARGUMENT,
            f"<{element.tag}> has an out-of-range {name}: {text!r}.",
            reason="malformed",
        )
    return value


def _rotation(text: str | None) -> tuple[int, bool]:
    """Eagle's ``rot``: an angle in degrees with M for mirrored (S for spin is ignored)."""
    text = text or "R0"
    match = re.fullmatch(r"S?(M?)S?R(\d+(?:\.\d+)?)", text)
    if match is None:
        return 0, False
    return round(float(match[2]) / 90) * 90 % 360, bool(match[1])


def _turn(x: float, y: float, angle: int, mirror: bool) -> tuple[float, float]:
    """Eagle's transform with +Y up: mirror X first, then turn counter-clockwise."""
    if mirror:
        x = -x
    for _ in range(angle // 90):
        x, y = -y, x
    return x, y


def _clean(text: str) -> str:
    return re.sub(r"[^A-Za-z0-9_.+-]", "_", text).strip("_") or "X"


def _pin_name(name: str) -> str:
    """Eagle numbers repeated pin names as NAME@1, NAME@2; KiCad keeps the name."""
    return name.split("@", 1)[0] if "@" in name and not name.startswith("@") else name


# Library symbols


@dataclass
class UnitPin:
    name: str
    numbers: list[str]
    x: float
    y: float
    angle: int
    length: float
    type: str
    style: str
    show_name: bool
    show_number: bool


@dataclass
class Definition:
    name: str
    prefix: str
    power: bool
    units: list[list[UnitPin]]
    graphics: list[list[Node]]
    name_at: tuple[float, float] | None
    value_at: tuple[float, float] | None
    gates: dict[str, int]  # gate name -> unit number
    node: Node | None = None


@dataclass
class Library:
    symbols: dict[str, ET.Element] = field(default_factory=dict[str, ET.Element])
    devicesets: dict[str, ET.Element] = field(default_factory=dict[str, ET.Element])


def _libraries(schematic: ET.Element) -> dict[str, Library]:
    found: dict[str, Library] = {}
    for library in schematic.iterfind("libraries/library"):
        entry = found.setdefault(library.get("name", ""), Library())
        for symbol in library.iterfind("symbols/symbol"):
            entry.symbols[symbol.get("name", "")] = symbol
        for deviceset in library.iterfind("devicesets/deviceset"):
            entry.devicesets[deviceset.get("name", "")] = deviceset
    return found


def _stroke(width: float) -> Node:
    return build("stroke", build("width", round(width, 4)), build("type", sym("default")))


def _fill(kind: str) -> Node:
    return build("fill", build("type", sym(kind)))


def _graphics(
    symbol: ET.Element,
) -> tuple[list[Node], tuple[float, float] | None, tuple[float, float] | None]:
    """Drawings of one Eagle symbol, in mm with +Y up, and where >NAME and >VALUE sit."""
    nodes: list[Node] = []
    name_at = value_at = None
    for item in symbol:
        if item.tag == "wire":
            points = [
                (_number(item, "x1"), _number(item, "y1")),
                (_number(item, "x2"), _number(item, "y2")),
            ]
            nodes.append(
                build(
                    "polyline",
                    build("pts", *(build("xy", round(x, 4), round(y, 4)) for x, y in points)),
                    _stroke(_number(item, "width", 0.254)),
                    _fill("none"),
                )
            )
        elif item.tag == "rectangle":
            nodes.append(
                build(
                    "rectangle",
                    build("start", _number(item, "x1"), _number(item, "y1")),
                    build("end", _number(item, "x2"), _number(item, "y2")),
                    _stroke(0),
                    _fill("outline"),
                )
            )
        elif item.tag == "circle":
            width = _number(item, "width")
            nodes.append(
                build(
                    "circle",
                    build("center", _number(item, "x"), _number(item, "y")),
                    build("radius", _number(item, "radius")),
                    _stroke(width),
                    _fill("none" if width > 0 else "outline"),
                )
            )
        elif item.tag == "polygon":
            points = [(_number(v, "x"), _number(v, "y")) for v in item.iterfind("vertex")]
            if len(points) >= 3:
                points.append(points[0])
                nodes.append(
                    build(
                        "polyline",
                        build("pts", *(build("xy", round(x, 4), round(y, 4)) for x, y in points)),
                        _stroke(_number(item, "width")),
                        _fill("outline"),
                    )
                )
        elif item.tag == "text":
            text = (item.text or "").strip()
            at = (_number(item, "x"), _number(item, "y"))
            if text.upper() == ">NAME":
                name_at = at
            elif text.upper() == ">VALUE":
                value_at = at
            elif text and not text.startswith(">"):
                size = max(0.5, _number(item, "size", 1.778))
                nodes.append(
                    build(
                        "text",
                        text,
                        build("at", round(at[0], 4), round(at[1], 4), 0),
                        build("effects", build("font", build("size", size, size))),
                    )
                )
    return nodes, name_at, value_at


def _pins(symbol: ET.Element, pads: dict[str, list[str]] | None) -> list[UnitPin]:
    pins = []
    for pin in symbol.iterfind("pin"):
        name = pin.get("name", "")
        angle, _ = _rotation(pin.get("rot"))
        visible = pin.get("visible", "both")
        numbers = pads.get(name) if pads is not None else None
        if pads is not None and not numbers:
            continue  # a pin without a pad is not on the part
        pins.append(
            UnitPin(
                name=_pin_name(name),
                numbers=numbers or [_pin_name(name)],
                x=_number(pin, "x"),
                y=_number(pin, "y"),
                angle=angle,
                length=LENGTHS.get(pin.get("length", "long"), 7.62),
                type=DIRECTIONS.get(pin.get("direction", "io"), "bidirectional"),
                style=STYLES.get(pin.get("function", ""), "line"),
                show_name=visible in ("both", "pin"),
                show_number=visible in ("both", "pad"),
            )
        )
    return pins


def _is_frame(library: Library, deviceset: ET.Element) -> bool:
    symbols = [library.symbols.get(g.get("symbol", "")) for g in deviceset.iterfind("gates/gate")]
    return any(s is not None and s.find("frame") is not None for s in symbols) and not any(
        s is not None and s.find("pin") is not None for s in symbols
    )


def _definition(
    library: Library, deviceset: ET.Element, device: ET.Element | None, name: str
) -> Definition:
    gates = list(deviceset.iterfind("gates/gate"))
    package = device.get("package") if device is not None else None
    connects: dict[str, dict[str, list[str]]] = defaultdict(dict)
    if device is not None:
        for connect in device.iterfind("connects/connect"):
            pads = connect.get("pad", "").split()
            connects[connect.get("gate", "")][connect.get("pin", "")] = pads
    units: list[list[UnitPin]] = []
    graphics: list[list[Node]] = []
    name_at = value_at = None
    for gate in gates:
        symbol = library.symbols.get(gate.get("symbol", ""))
        if symbol is None:
            raise OkmError(
                ErrorKind.INVALID_ARGUMENT,
                f"Device set {deviceset.get('name')} uses a missing symbol {gate.get('symbol')}.",
                reason="malformed",
            )
        pads = connects.get(gate.get("name", "")) if package else None
        units.append(_pins(symbol, pads))
        drawn, n_at, v_at = _graphics(symbol)
        graphics.append(drawn)
        name_at, value_at = name_at or n_at, value_at or v_at
    every = [p for unit in units for p in unit]
    power = package is None and bool(every) and all(p.type == "power_in" for p in every)
    power = power and all(
        pin.get("direction") in ("sup", "pwr")
        for gate in gates
        if (s := library.symbols.get(gate.get("symbol", ""))) is not None
        for pin in s.iterfind("pin")
    )
    prefix = "#PWR" if power else (deviceset.get("prefix") or "U")
    return Definition(
        name=name,
        prefix=prefix,
        power=power,
        units=units,
        graphics=graphics,
        name_at=name_at,
        value_at=value_at,
        gates={g.get("name", ""): i + 1 for i, g in enumerate(gates)},
    )


def _symbol_node(definition: Definition, info: formats.FormatInfo, value: str) -> Node:
    every = [p for unit in definition.units for p in unit]
    node = build(
        "symbol",
        definition.name,
        build("power", sym("global")) if definition.power else None,
        build("pin_numbers", build("hide", True))
        if definition.power or not any(p.show_number for p in every)
        else None,
        build("pin_names", build("offset", 0), build("hide", True))
        if definition.power or not any(p.show_name for p in every)
        else build("pin_names", build("offset", 0.254)),
        build("exclude_from_sim", False),
        build("in_bom", True),
        build("on_board", not definition.power),
    )
    name_at = definition.name_at or (0, 2.54)
    value_at = definition.value_at or (0, -2.54)
    for prop in (
        property_node(info, "Reference", definition.prefix, *name_at, hidden=definition.power),
        property_node(info, "Value", value, *value_at, hidden=False),
        property_node(info, "Footprint", "", 0, 0, hidden=True),
        property_node(info, "Datasheet", "", 0, 0, hidden=True),
        property_node(info, "Description", "", 0, 0, hidden=True),
    ):
        node.append(prop)
    for index, (pins, drawn) in enumerate(zip(definition.units, definition.graphics, strict=True)):
        unit = build("symbol", f"{definition.name}_{index + 1}_1", *drawn)
        for pin in pins:
            for number in pin.numbers:
                unit.append(
                    pin_node(
                        Pin(
                            number=number,
                            name=pin.name,
                            type=pin.type,
                            style=pin.style,
                            unit=index + 1,
                            body_style=1,
                            x=round(pin.x, 4),
                            y=round(pin.y, 4),
                            angle=pin.angle,
                            length=pin.length,
                            hidden=definition.power,
                        )
                    )
                )
        node.append(unit)
    return node


# Sheets


@dataclass
class Counts:
    symbols: int = 0
    placements: int = 0
    sheets: int = 0
    nets: int = 0
    labels: int = 0
    junctions: int = 0
    dangling_wires: int = 0


@dataclass
class Converted:
    """Everything the schematic half writes, as file name -> bytes."""

    root_uuid: str
    files: dict[str, bytes]
    library: bytes
    counts: Counts
    warnings: list[tuple[str, str]]


@dataclass
class _Placed:
    reference: str
    definition: Definition
    unit: int
    at: Point
    angle: int
    mirror: bool
    value: str
    pins: dict[str, Point]  # Eagle pin name -> sheet point


def _page(points: Sequence[tuple[float, float]]) -> tuple[str, int, int, float, float]:
    """The smallest page that fits, and the offset that centres the content (A-PRJ-10 step 7)."""
    xs = [p[0] for p in points] or [0.0]
    ys = [p[1] for p in points] or [0.0]
    width, height = max(xs) - min(xs), max(ys) - min(ys)
    chosen = PAGES[-1]
    for page in PAGES:
        if width + 2 * MARGIN_MM <= page[1] and height + 2 * MARGIN_MM <= page[2]:
            chosen = page
            break
    cx, cy = (max(xs) + min(xs)) / 2, (max(ys) + min(ys)) / 2
    return chosen[0], chosen[1], chosen[2], chosen[1] / 2 - cx, chosen[2] / 2 + cy


def _snap(value_mm: float) -> int:
    return round(value_mm * UNITS_PER_MM / GRID) * GRID


class _Sheet:
    def __init__(self, ox: float, oy: float) -> None:
        self.ox, self.oy = round(ox / 1.27) * 1.27, round(oy / 1.27) * 1.27

    def point(self, x: float, y: float) -> Point:
        return _snap(x + self.ox), _snap(self.oy - y)


def _on_segment(p: Point, a: Point, b: Point) -> bool:
    (x, y), (x1, y1), (x2, y2) = p, a, b
    if (x2 - x1) * (y - y1) != (y2 - y1) * (x - x1):
        return False
    return min(x1, x2) <= x <= max(x1, x2) and min(y1, y2) <= y <= max(y1, y2)


class Converter:
    def __init__(self, root: ET.Element, project: str) -> None:
        schematic = root.find("drawing/schematic")
        if schematic is None:
            raise _invalid("The file has no schematic.", "schematic_file", "not_eagle_xml")
        self.schematic = schematic
        self.project = project
        self.libraries = _libraries(schematic)
        self.info = formats.inspect(blank_schematic())
        self.definitions: dict[tuple[str, str, str], Definition] = {}
        self.names: set[str] = set()
        self.warnings: list[tuple[str, str]] = []
        self.counts = Counts()
        self.power_number = 0

    def _part_definition(self, part: ET.Element) -> Definition | None:
        library_name = part.get("library", "")
        set_name = part.get("deviceset", "")
        device_name = part.get("device", "")
        key = (library_name, set_name, device_name)
        if key in self.definitions:
            return self.definitions[key]
        library = self.libraries.get(library_name)
        deviceset = library.devicesets.get(set_name) if library else None
        if library is None or deviceset is None:
            self.warnings.append(
                (
                    "missing_library_item",
                    (
                        f"Part {part.get('name')} uses {library_name}:{set_name}, "
                        "which the file does not hold."
                    ),
                )
            )
            return None
        if _is_frame(library, deviceset):
            return None
        device = next(
            (d for d in deviceset.iterfind("devices/device") if d.get("name", "") == device_name),
            None,
        )
        base = _clean(f"{library_name}_{set_name}" + (f"_{device_name}" if device_name else ""))
        name, n = base, 1
        while name in self.names:
            n += 1
            name = f"{base}_{n}"
        self.names.add(name)
        definition = _definition(library, deviceset, device, name)
        self.definitions[key] = definition
        return definition

    def convert(self) -> Converted:
        parts = {p.get("name", ""): p for p in self.schematic.iterfind("parts/part")}
        sheets = list(self.schematic.iterfind("sheets/sheet"))
        if not sheets:
            raise _invalid("The schematic has no sheets.", "schematic_file", "malformed")
        uses: dict[str, set[int]] = defaultdict(set)
        for index, sheet in enumerate(sheets):
            for net in sheet.iterfind("nets/net"):
                uses[net.get("name", "")].add(index)
        self.counts.nets = len([n for n in uses if n and not n.startswith("N$")])
        self.counts.sheets = len(sheets)
        root_uuid = new_uuid()
        files: dict[str, bytes] = {}
        boxes: list[tuple[str, str, str]] = []  # (box uuid, sheet name, file)
        if len(sheets) == 1:
            document = self._sheet(sheets[0], parts, uses, 0, f"/{root_uuid}", root_uuid, page="1")
            files[f"{self.project}.kicad_sch"] = document.to_bytes()
        else:
            for index, sheet in enumerate(sheets):
                box_uuid = new_uuid()
                file = f"{self.project}_{index + 1}.kicad_sch"
                document = self._sheet(
                    sheet, parts, uses, index, f"/{root_uuid}/{box_uuid}", None, page=None
                )
                files[file] = document.to_bytes()
                boxes.append((box_uuid, f"Sheet{index + 1}", file))
            files[f"{self.project}.kicad_sch"] = self._root(root_uuid, boxes).to_bytes()
        library = blank_symbol_library()
        for definition in sorted(self.definitions.values(), key=lambda d: d.name):
            if definition.node is not None:
                library.root.append(definition.node.copy())
        self.counts.symbols = sum(1 for d in self.definitions.values() if d.node is not None)
        return Converted(root_uuid, files, library.to_bytes(), self.counts, self.warnings)

    def _root(self, root_uuid: str, boxes: Sequence[tuple[str, str, str]]) -> Document:
        document = blank_schematic(sheet_uuid=root_uuid)
        anchor = document.root.find("sheet_instances")
        for index, (box_uuid, name, file) in enumerate(boxes):
            at = (_snap(25.4 + (index % 5) * 50.8), _snap(25.4 + (index // 5) * 38.1))
            box = new_box(name, file, at, (_snap(38.1), _snap(25.4)), self.info)
            node = box.node
            uuid_node = node.find("uuid")
            if uuid_node is not None:
                uuid_node.set(0, box_uuid)
            node.append(
                build(
                    "instances",
                    build(
                        "project",
                        self.project,
                        build("path", f"/{root_uuid}", build("page", str(index + 2))),
                    ),
                )
            )
            if anchor is not None:
                document.root.insert_before(anchor, node)
            else:
                document.root.append(node)
        return document

    def _sheet(
        self,
        sheet: ET.Element,
        parts: dict[str, ET.Element],
        uses: dict[str, set[int]],
        index: int,
        path: str,
        sheet_uuid: str | None,
        page: str | None,
    ) -> Document:
        instances: list[tuple[ET.Element, Definition, int]] = []
        extent: list[tuple[float, float]] = []
        for instance in sheet.iterfind("instances/instance"):
            part = parts.get(instance.get("part", ""))
            if part is None:
                continue
            definition = self._part_definition(part)
            if definition is None:
                continue
            unit = definition.gates.get(instance.get("gate", ""), 1)
            instances.append((instance, definition, unit))
            x, y = _number(instance, "x"), _number(instance, "y")
            angle, mirror = _rotation(instance.get("rot"))
            extent.append((x, y))
            for pin in definition.units[unit - 1]:
                dx, dy = _turn(pin.x, pin.y, angle, mirror)
                extent.append((x + dx, y + dy))
        segments = [
            (net, segment)
            for net in sheet.iterfind("nets/net")
            for segment in net.iterfind("segment")
        ]
        for _, segment in segments:
            for wire in segment.iterfind("wire"):
                extent += [
                    (_number(wire, "x1"), _number(wire, "y1")),
                    (_number(wire, "x2"), _number(wire, "y2")),
                ]
        paper, _, _, ox, oy = _page(extent)
        frame = _Sheet(ox, oy)
        document = blank_schematic(paper=paper, sheet_uuid=sheet_uuid, page=page)
        root = document.root
        lib_symbols = root.find("lib_symbols")
        assert lib_symbols is not None
        anchor = root.find("sheet_instances") or root.find("embedded_fonts")

        def add(node: Node) -> None:
            if anchor is not None:
                root.insert_before(anchor, node)
            else:
                root.append(node)

        # Which net each supply pin is on, so that a power symbol carries the net's name.
        supply_net: dict[str, str] = {}
        for net, segment in segments:
            for ref in segment.iterfind("pinref"):
                supply_net.setdefault(ref.get("part", ""), net.get("name", ""))

        placed: dict[tuple[str, str], _Placed] = {}
        embedded: set[str] = set()
        wiring: list[Node] = []
        symbols: list[Node] = []
        for instance, definition, unit in instances:
            part = parts[instance.get("part", "")]
            name = part.get("name", "")
            angle, mirror = _rotation(instance.get("rot"))
            x, y = _number(instance, "x"), _number(instance, "y")
            at = frame.point(x, y)
            first_pin = definition.units[0][0].name if definition.units[0] else name
            if definition.power:
                value = supply_net.get(name) or first_pin
                self.power_number += 1
                reference = f"#PWR{self.power_number:02d}"
            else:
                value = part.get("value") or part.get("deviceset", "")
                reference = name
            if definition.node is None:
                default = first_pin if definition.power else (part.get("deviceset") or name)
                definition.node = _symbol_node(definition, self.info, default)
            if definition.name not in embedded:
                copy = definition.node.copy()
                copy.set(0, f"{LIBRARY}:{definition.name}")
                lib_symbols.append(copy)
                embedded.add(definition.name)
            pins: dict[str, Point] = {}
            for pin in definition.units[unit - 1]:
                dx, dy = _turn(pin.x, pin.y, angle, mirror)
                pins[pin.name] = frame.point(x + dx, y + dy)
            placed[(name, instance.get("gate", ""))] = _Placed(
                reference, definition, unit, at, angle, mirror, value, pins
            )
            symbols.append(
                self._placed_node(
                    definition, reference, unit, at, angle, mirror, value, path, x, y, frame
                )
            )
            self.counts.placements += 1

        all_pins = {point for item in placed.values() for point in item.pins.values()}
        wire_points: list[tuple[Point, Point]] = []
        labels: list[Point] = []
        junctions: list[Point] = []
        for net, segment in segments:
            name = net.get("name", "")
            own_pins = [
                item.pins[_pin_name(ref.get("pin", ""))]
                for ref in segment.iterfind("pinref")
                if (item := placed.get((ref.get("part", ""), ref.get("gate", "")))) is not None
                and _pin_name(ref.get("pin", "")) in item.pins
            ]
            supply = any(
                (item := placed.get((ref.get("part", ""), ref.get("gate", "")))) is not None
                and item.definition.power
                for ref in segment.iterfind("pinref")
            )
            ends: list[Point] = []
            for wire in segment.iterfind("wire"):
                a = self._snap_to(
                    frame.point(_number(wire, "x1"), _number(wire, "y1")), own_pins, all_pins
                )
                b = self._snap_to(
                    frame.point(_number(wire, "x2"), _number(wire, "y2")), own_pins, all_pins
                )
                if a == b:
                    continue
                wire_points.append((a, b))
                wiring.append(wire_node(a, b))
                ends += [a, b]
            for junction in segment.iterfind("junction"):
                point = frame.point(_number(junction, "x"), _number(junction, "y"))
                junctions.append(point)
                wiring.append(junction_node(point))
                self.counts.junctions += 1
            if not name or name.startswith("N$") or supply:
                continue
            spots = [
                frame.point(_number(lab, "x"), _number(lab, "y"))
                for lab in segment.iterfind("label")
            ]
            candidates = ends or own_pins
            if not candidates:
                continue
            chosen = [
                min(candidates, key=lambda c: (c[0] - s[0]) ** 2 + (c[1] - s[1]) ** 2)
                for s in spots
            ]
            free = [e for e in ends if e not in all_pins]
            for point in dict.fromkeys(chosen or [(free or candidates)[0]]):
                kind = "global_label" if len(uses[name]) > 1 else "net_label"
                wiring.append(
                    label_node(
                        kind,
                        stored_name(name),
                        point,
                        0,
                        self.info,
                        shape="passive" if kind == "global_label" else None,
                    )
                )
                labels.append(point)
                self.counts.labels += 1

        # Wire ends that touch nothing (A-PRJ-10 step 6): reported, not removed.
        touching = all_pins | set(labels) | set(junctions)
        for a, b in wire_points:
            for end in (a, b):
                if end in touching:
                    continue
                others = [w for w in wire_points if w != (a, b)]
                if any(end in w or _on_segment(end, *w) for w in others):
                    continue
                self.counts.dangling_wires += 1

        for node in wiring:
            add(node)
        for node in symbols:
            add(node)
        return document

    @staticmethod
    def _snap_to(point: Point, own: Iterable[Point], every: Iterable[Point]) -> Point:
        for group in (own, every):
            best = min(
                group,
                key=lambda p: abs(p[0] - point[0]) + abs(p[1] - point[1]),
                default=None,
            )
            if (
                best is not None
                and abs(best[0] - point[0]) <= HALF_GRID
                and abs(best[1] - point[1]) <= HALF_GRID
            ):
                return best
        return point

    def _placed_node(
        self,
        definition: Definition,
        reference: str,
        unit: int,
        at: Point,
        angle: int,
        mirror: bool,
        value: str,
        path: str,
        x: float,
        y: float,
        frame: _Sheet,
    ) -> Node:
        # KiCad turns first and mirrors after; Eagle mirrors first (A-PRJ-10 step 4).
        kicad_angle = (-angle) % 360 if mirror else angle
        node = build(
            "symbol",
            build("lib_id", f"{LIBRARY}:{definition.name}"),
            build("at", mm(at[0]), mm(at[1]), kicad_angle),
            build("mirror", sym("y")) if mirror else None,
            build("unit", unit),
            build("body_style", 1) if self.info.supports("property_show_name") else None,
            build("exclude_from_sim", False),
            build("in_bom", True),
            build("on_board", not definition.power),
            build("dnp", False),
            build("uuid", new_uuid()),
        )
        for name, text, given, hidden in (
            ("Reference", reference, definition.name_at, definition.power),
            ("Value", value, definition.value_at, False),
        ):
            spot = (0.0, 2.54 if name == "Reference" else -2.54) if given is None else given
            dx, dy = _turn(spot[0], spot[1], angle, mirror)
            px, py = frame.point(x + dx, y + dy)
            node.append(new_property(name, text, (mm(px), mm(py), 0), self.info, hidden=hidden))
        for name in ("Footprint", "Datasheet", "Description"):
            node.append(new_property(name, "", (mm(at[0]), mm(at[1]), 0), self.info, hidden=True))
        for pin in definition.units[unit - 1]:
            for number in pin.numbers:
                node.append(build("pin", number, build("uuid", new_uuid())))
        node.append(
            build(
                "instances",
                build(
                    "project",
                    self.project,
                    build("path", path, build("reference", reference), build("unit", unit)),
                ),
            )
        )
        return node


def convert(path: Path, project: str) -> Converted:
    """Read an Eagle schematic and build the KiCad files in memory."""
    return Converter(read_xml(path, "schematic_file"), project).convert()
