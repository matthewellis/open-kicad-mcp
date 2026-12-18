# SPDX-License-Identifier: Apache-2.0
"""Semantic difference of two versions of a KiCad file (A-INV-PRJ-07).

Both sides are reduced to objects with a stable identity and a flat map of normalised fields:
UUIDs, timestamps and generator stamps are dropped, numbers are rounded to the tolerance, and
repeated items are sorted, so that neither UUID churn nor reordering counts as a change.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections import defaultdict
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from typing import Any, Literal

from ..errors import ErrorKind, OkmError
from .sexpr import Atom, Node, parse

Kind = Literal["sch", "pcb", "sym", "fp", "pro"]
Flat = dict[str, str]

ROOTS: dict[str, Kind] = {
    "kicad_sch": "sch",
    "kicad_pcb": "pcb",
    "kicad_symbol_lib": "sym",
    "footprint": "fp",
    "module": "fp",
}
SUFFIXES: dict[str, Kind] = {
    ".kicad_sch": "sch",
    ".kicad_pcb": "pcb",
    ".kicad_sym": "sym",
    ".kicad_mod": "fp",
    ".kicad_pro": "pro",
}
#: Tokens that change on every save or are identities, not content.
_DROPPED = frozenset({"uuid", "tstamp", "generator", "generator_version", "version"})
#: Derived data that KiCad recomputes: zone fills.
_DERIVED = frozenset({"filled_polygon", "fill_segments", "filled_areas_thickness"})
_UUID = re.compile(
    r"(/?[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12})+/?\Z"
)
_NUMBER = re.compile(r"-?\d+(\.\d*)?([eE][-+]?\d+)?\Z")
_GRAPHICS = frozenset(
    {
        "text",
        "text_box",
        "rectangle",
        "polyline",
        "circle",
        "arc",
        "bezier",
        "image",
        "table",
        "rule_area",
        "bus_entry",
        "netclass_flag",
        "directive_label",
        "gr_line",
        "gr_rect",
        "gr_circle",
        "gr_arc",
        "gr_poly",
        "gr_curve",
        "gr_text",
        "gr_text_box",
        "gr_bbox",
        "dimension",
        "target",
        "fp_line",
        "fp_rect",
        "fp_circle",
        "fp_arc",
        "fp_poly",
        "fp_curve",
        "fp_text",
        "fp_text_box",
    }
)
_UUID_KEY = "@uuid"
_LABELS = frozenset({"label", "global_label", "hierarchical_label"})


@dataclass(frozen=True)
class Side:
    kind: Kind
    format_version: str | None
    objects: list[tuple[str, str, Flat]]


@dataclass
class Diff:
    summary: dict[str, dict[str, int]] = field(default_factory=dict[str, dict[str, int]])
    changes: list[dict[str, Any]] = field(default_factory=list[dict[str, Any]])
    warnings: list[str] = field(default_factory=list[str])


def detect_kind(data: bytes, name: str) -> Kind:
    """The kind of a file, from its root token, else from its name."""
    head = re.match(rb"\s*\(\s*([a-z_]+)", data[:200])
    if head and head.group(1).decode() in ROOTS:
        return ROOTS[head.group(1).decode()]
    if data.lstrip()[:1] == b"{":
        return "pro"
    for suffix, kind in SUFFIXES.items():
        if name.endswith(suffix):
            return kind
    raise OkmError(
        ErrorKind.INVALID_ARGUMENT,
        f"{name} is not a KiCad schematic, board, library or project file.",
        reason="unknown_kind",
        field="kind",
    )


def read_side(data: bytes, name: str, kind: Kind, tolerance: float) -> Side:
    """Parse one version and reduce it to identified objects."""
    if kind == "pro":
        try:
            value = json.loads(data.decode("utf-8-sig"))
        except (UnicodeDecodeError, ValueError) as exc:
            raise OkmError(
                ErrorKind.INVALID_ARGUMENT,
                f"{name} is not valid JSON.",
                reason="parse_failed",
                path=name,
            ) from exc
        flat: Flat = {}
        _flatten_json(value, "", flat, tolerance)
        meta = value.get("meta", {}) if isinstance(value, dict) else {}
        version = meta.get("version") if isinstance(meta, dict) else None  # pyright: ignore[reportUnknownMemberType, reportUnknownVariableType]
        objects = [("settings", key, {"value": v}) for key, v in flat.items()]
        return Side(kind, None if version is None else str(version), objects)  # pyright: ignore[reportUnknownArgumentType]
    root = parse(data, path=name).root
    found = ROOTS.get(root.head)
    if found != kind:
        raise OkmError(
            ErrorKind.INVALID_ARGUMENT,
            f"{name} is a {found or root.head or 'unknown'} file, not {kind}.",
            reason="kind_mismatch",
            field="kind",
        )
    reducer = _Reducer(tolerance, _net_names(root) if kind == "pcb" else {})
    objects = list(_EXTRACTORS[kind](root, reducer))
    return Side(kind, root.value_of("version"), objects)


def compare(a: Side, b: Side) -> Diff:
    """Changes from ``a`` to ``b``. A field only one side has counts as a format change when the
    two versions differ."""
    diff = Diff()
    left, right = _index(a.objects, diff), _index(b.objects, diff)
    upgrade = a.format_version != b.format_version
    format_fields: list[dict[str, Any]] = []
    if upgrade:
        format_fields.append({"name": "version", "a": a.format_version, "b": b.format_version})
    # An item whose identity changed (a track that moved) is the same item when its UUID is.
    by_uuid = {
        (key[0], flat[_UUID_KEY]): key
        for key, flat in right.items()
        if key not in left and _UUID_KEY in flat
    }
    moved: dict[tuple[str, str], tuple[str, str]] = {}
    for key, flat in left.items():
        if key not in right and (found := by_uuid.get((key[0], flat.get(_UUID_KEY, "")))):
            moved[key] = found
    paired = set(moved.values())
    for key in [*left, *(k for k in right if k not in left and k not in paired)]:
        kind, identity = key
        before, after = left.get(key), right.get(moved.get(key, key))
        if before is None or after is None:
            _record(diff, kind, identity, "added" if before is None else "removed", [])
            continue
        fields: list[dict[str, Any]] = []
        for name in sorted(before.keys() | after.keys()):
            old, new = before.get(name), after.get(name)
            if old == new or name == _UUID_KEY:
                continue
            item = {"name": name, "a": old, "b": new}
            if upgrade and (old is None or new is None):
                format_fields.append({**item, "object": f"{kind} {identity}"})
            else:
                fields.append(item)
        if fields:
            _record(diff, kind, identity, "changed", fields)
    if upgrade:
        diff.changes.insert(
            0,
            {
                "type": "format_upgrade",
                "identity": "version",
                "change": "changed",
                "fields": format_fields,
            },
        )
        diff.summary["format_upgrade"] = {"added": 0, "removed": 0, "changed": 1}
    return diff


def _record(
    diff: Diff, kind: str, identity: str, change: str, fields: list[dict[str, Any]]
) -> None:
    counts = diff.summary.setdefault(kind, {"added": 0, "removed": 0, "changed": 0})
    counts[change] += 1
    diff.changes.append({"type": kind, "identity": identity, "change": change, "fields": fields})


def _index(objects: list[tuple[str, str, Flat]], diff: Diff) -> dict[tuple[str, str], Flat]:
    """Objects by (type, identity). Equal identities are told apart by their content order."""
    groups: dict[tuple[str, str], list[Flat]] = defaultdict(list)
    for kind, identity, flat in objects:
        groups[kind, identity].append(flat)
    index: dict[tuple[str, str], Flat] = {}
    ambiguous: set[str] = set()
    for (kind, identity), flats in groups.items():
        if len(flats) == 1:
            index[kind, identity] = flats[0]
            continue
        ambiguous.add(kind)
        for i, flat in enumerate(sorted(flats, key=lambda f: sorted(f.items())), 1):
            index[kind, f"{identity} #{i}"] = flat
    for kind in sorted(ambiguous - {w.split(":")[0] for w in diff.warnings}):
        diff.warnings.append(f"{kind}: several items share an identity; they are paired by order")
    return index


# Normalisation


class _Reducer:
    def __init__(self, tolerance: float, nets: dict[str, str]) -> None:
        self.tolerance = tolerance
        self.nets = nets

    def value(self, atom: Atom) -> str:
        text = atom.value
        if not atom.quoted and _NUMBER.match(text):
            steps = round(float(text) / self.tolerance)
            rounded = steps * self.tolerance
            return format(rounded, f".{_places(self.tolerance)}f").rstrip("0").rstrip(".") or "0"
        return "<uuid>" if _UUID.match(text) else text

    def flat(self, node: Node, skip: frozenset[str] = frozenset()) -> Flat:
        out: Flat = {}
        self._into(node, "", out, skip)
        uuid = node.value_of("uuid") or node.value_of("tstamp")
        if uuid:
            out[_UUID_KEY] = uuid  # not compared; pairs an item that moved
        return out

    def _into(
        self, node: Node, path: str, out: Flat, skip: frozenset[str], named: bool = False
    ) -> None:
        if node.head == "net":  # numbers are renumbered freely; the name is what counts
            values = [a.value for a in node.atoms()]
            name = values[-1] if len(values) > 1 or not values else self.nets.get(values[0])
            out[path or "net"] = name if name is not None else " ".join(values)
            return
        atoms = [self.value(a) for a in node.atoms()[1 if named else 0 :]]
        if atoms:
            out[path or "value"] = " ".join(atoms)
        groups: dict[str, list[Node]] = defaultdict(list)
        for child in node.nodes():
            if child.head not in _DROPPED and child.head not in _DERIVED and child.head not in skip:
                groups[child.head].append(child)
        prefix = f"{path}/" if path else ""
        for head, found in groups.items():
            children = found
            if head in ("property", "field"):
                for child in children:
                    self._into(child, f"{prefix}{head}[{child.get(0, '')}]", out, skip, True)
                continue
            if len(children) == 1:
                self._into(children[0], prefix + head, out, skip)
                continue
            if head != "xy":  # point order is geometry; other repeats are a set
                children = sorted(children, key=lambda c: self.digest(c, skip))
            for i, child in enumerate(children):
                self._into(child, f"{prefix}{head}[{i}]", out, skip)

    def digest(self, node: Node, skip: frozenset[str] = frozenset()) -> str:
        flat = self.flat(node, skip)
        text = json.dumps(sorted((k, v) for k, v in flat.items() if k != _UUID_KEY))
        return hashlib.sha256(text.encode()).hexdigest()[:12]

    def point(self, node: Node | None, head: str = "") -> str:
        target = node.find(head) if node is not None and head else node
        return " ".join(self.value(a) for a in target.atoms()[:2]) if target else "?"


def _places(tolerance: float) -> int:
    text = f"{tolerance:.10f}".rstrip("0")
    return max(0, len(text.split(".")[1]) if "." in text else 0)


def _net_names(root: Node) -> dict[str, str]:
    return {n.get(0) or "": n.get(1) or "" for n in root.find_all("net") if len(n.atoms()) > 1}


def _flatten_json(value: Any, pointer: str, out: Flat, tolerance: float) -> None:
    if isinstance(value, dict):
        if not value:
            out[pointer or "/"] = "{}"
        for key, item in value.items():  # pyright: ignore[reportUnknownVariableType]
            escaped = str(key).replace("~", "~0").replace("/", "~1")  # pyright: ignore[reportUnknownArgumentType]
            _flatten_json(item, f"{pointer}/{escaped}", out, tolerance)
    elif isinstance(value, list):
        if not value:
            out[pointer or "/"] = "[]"
        for i, item in enumerate(value):  # pyright: ignore[reportUnknownVariableType, reportUnknownArgumentType]
            _flatten_json(item, f"{pointer}/{i}", out, tolerance)
    elif isinstance(value, float):
        out[pointer] = json.dumps(round(round(value / tolerance) * tolerance, _places(tolerance)))
    else:
        out[pointer] = json.dumps(value)


# Objects per file kind

Extractor = Callable[[Node, _Reducer], Iterator[tuple[str, str, Flat]]]


def _property(node: Node, *names: str) -> str | None:
    for child in node.find_all("property"):
        if child.get(0) in names:
            return child.get(1)
    return None


def _settings(node: Node, r: _Reducer) -> tuple[str, str, Flat]:
    return "settings", node.head, r.flat(node)


def _graphic(node: Node, r: _Reducer) -> tuple[str, str, Flat]:
    layer = node.value_of("layer")
    where = f" on {layer}" if layer else ""
    return "graphics", f"{node.head}{where} {r.digest(node)}", r.flat(node)


def _schematic(root: Node, r: _Reducer) -> Iterator[tuple[str, str, Flat]]:
    for node in root.nodes():
        head = node.head
        if head in _DROPPED or head in ("sheet_instances", "symbol_instances", "embedded_fonts"):
            continue
        if head == "symbol":
            yield "symbols", _placed_symbol(node), r.flat(node, frozenset({"pin"}))
        elif head in ("wire", "bus"):
            ends = sorted(r.point(xy) for xy in (node.find("pts") or Node()).find_all("xy"))
            yield f"{head}s", " to ".join(ends), r.flat(node)
        elif head in _LABELS:
            yield "labels", f"{head} {node.get(0)} at {r.point(node, 'at')}", r.flat(node)
        elif head == "junction":
            yield "junctions", r.point(node, "at"), r.flat(node)
        elif head == "no_connect":
            yield "no_connects", r.point(node, "at"), r.flat(node)
        elif head == "sheet":
            file = _property(node, "Sheetfile", "Sheet file")
            name = _property(node, "Sheetname", "Sheet name")
            yield "sheets", f"{file} {name}", r.flat(node, frozenset({"pin"}))
            for pin in node.find_all("pin"):
                yield "sheet_pins", f"{name} {pin.get(0)}", r.flat(pin)
        elif head == "lib_symbols":
            for definition in node.find_all("symbol"):
                yield from _library_symbol(definition, r, "symbol_definitions")
        elif head in _GRAPHICS:
            yield _graphic(node, r)
        else:
            yield _settings(node, r)


def _placed_symbol(node: Node) -> str:
    reference = _property(node, "Reference") or "?"
    unit = node.value_of("unit") or "1"
    # Each use of a shared sheet has its own designator; the first names the symbol.
    for path in (p for inst in node.find_all("instances") for p in inst.walk()):
        if path.head == "path" and path.value_of("reference"):
            reference = path.value_of("reference") or reference
            unit = path.value_of("unit") or unit
            break
    return reference if unit == "1" else f"{reference} unit {unit}"


def _library_symbol(node: Node, r: _Reducer, kind: str) -> Iterator[tuple[str, str, Flat]]:
    name = node.get(0) or "?"
    yield kind, name, r.flat(node, frozenset({"pin"}) if kind == "symbols" else frozenset())
    if kind == "symbols":
        pins = [p for unit in node.find_all("symbol") for p in unit.find_all("pin")]
        for pin in pins:
            yield "pins", f"{name} pin {pin.value_of('number')}", r.flat(pin)


def _symbol_library(root: Node, r: _Reducer) -> Iterator[tuple[str, str, Flat]]:
    for node in root.nodes():
        if node.head == "symbol":
            yield from _library_symbol(node, r, "symbols")
        elif node.head not in _DROPPED:
            yield _settings(node, r)


def _footprint_parts(node: Node, owner: str, r: _Reducer) -> Iterator[tuple[str, str, Flat]]:
    for pad in node.find_all("pad"):
        yield "pads", f"{owner} pad {pad.get(0) or '-'}", r.flat(pad)


def _board(root: Node, r: _Reducer) -> Iterator[tuple[str, str, Flat]]:
    for node in root.nodes():
        head = node.head
        if head in _DROPPED or head in ("net", "embedded_fonts"):
            continue
        if head in ("footprint", "module"):
            reference = _property(node, "Reference") or next(
                (t.get(1) for t in node.find_all("fp_text") if t.get(0) == "reference"), None
            )
            owner = reference or f"{node.get(0)} at {r.point(node, 'at')}"
            yield "footprints", owner, r.flat(node, frozenset({"pad"}))
            yield from _footprint_parts(node, owner, r)
        elif head in ("segment", "arc"):
            ends = sorted([r.point(node, "start"), r.point(node, "end")])
            middle = f" via {r.point(node, 'mid')}" if head == "arc" else ""
            layer = node.value_of("layer")
            yield "tracks", f"{' to '.join(ends)}{middle} on {layer}", r.flat(node)
        elif head == "via":
            layers = " ".join(a.value for a in (node.find("layers") or Node()).atoms())
            yield "vias", f"{r.point(node, 'at')} {layers}".strip(), r.flat(node)
        elif head == "zone":
            name = node.value_of("name")
            layers = node.value_of("layer") or " ".join(
                a.value for a in (node.find("layers") or Node()).atoms()
            )
            outline = r.digest(node.find("polygon") or Node())
            net = r.flat(node).get("net", "")
            yield "zones", name or f"{net} on {layers} {outline}", r.flat(node)
        elif head == "group":
            yield "groups", node.get(0) or r.digest(node), r.flat(node)
        elif head in _GRAPHICS:
            yield _graphic(node, r)
        else:
            yield _settings(node, r)


def _footprint_file(root: Node, r: _Reducer) -> Iterator[tuple[str, str, Flat]]:
    name = root.get(0) or "footprint"
    yield "footprints", name, r.flat(root, frozenset({"pad", *_GRAPHICS}))
    yield from _footprint_parts(root, name, r)
    for node in root.nodes():
        if node.head in _GRAPHICS:
            yield _graphic(node, r)


_EXTRACTORS: dict[Kind, Extractor] = {
    "sch": _schematic,
    "pcb": _board,
    "sym": _symbol_library,
    "fp": _footprint_file,
}


def netlist_delta(
    a: dict[str, set[tuple[str, str]]], b: dict[str, set[tuple[str, str]]]
) -> dict[str, Any]:
    """Nets as sets of (reference, pin): which appeared, which went, and whose members moved."""
    changes = [
        {
            "net": name,
            "added_pins": [f"{ref}.{pin}" for ref, pin in sorted(b[name] - a[name])],
            "removed_pins": [f"{ref}.{pin}" for ref, pin in sorted(a[name] - b[name])],
        }
        for name in sorted(a.keys() & b.keys())
        if a[name] != b[name]
    ]
    return {
        "nets_added": sorted(b.keys() - a.keys()),
        "nets_removed": sorted(a.keys() - b.keys()),
        "connection_changes": changes,
    }
