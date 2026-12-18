# SPDX-License-Identifier: Apache-2.0
"""A Specctra DSN of a board, and the manifest that maps it back (A-RTE-15, A-RTE-16).

Only boards inside a narrow profile are exported, and anything outside it is refused with one
reason per rule, never approximated.

Every footprint is written as its own image that is already turned and mirrored as it lies on
the board, and is placed on the front at 0°. So the router only ever moves an image, and no
convention for turning or mirroring can put a pin in the wrong place.
"""

from __future__ import annotations

import fnmatch
import math
from collections import Counter
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

from ..errors import ErrorKind, OkmError
from .board import BoardDoc, is_locked, item_id
from .board.contact import PlacedPad, Shape, Stroke, gap, pads_of, reference_of
from .board.geometry import Point, polygon_area
from .board.items import point_of, points_of
from .board.zones import board_loops
from .netclasses import NetClasses
from .sexpr import Node
from .specctra import Out, name, number, parse_specctra, write_specctra

SCHEMA_VERSION = 1
RESOLUTION = 10  # per µm
#: KiCad keeps coordinates in nm in 32 bits.
COORDINATE_LIMIT_MM = 2147.483
SHAPES = ("circle", "rect", "roundrect", "oval")
FOUR_LAYERS = ["F.Cu", "In1.Cu", "In2.Cu", "B.Cu"]
_RULES = ("track_width", "clearance", "via_diameter", "via_drill")

Json = dict[str, Any]


@dataclass(frozen=True)
class ExportOptions:
    route_nets: Sequence[str] = ()
    exclude_nets: Sequence[str] = ()
    zone_policy: Literal["refuse", "ignore"] = "refuse"
    custom_rules_policy: Literal["refuse", "ignore"] = "refuse"


@dataclass
class Export:
    dsn: str
    manifest: Json
    summary: Json
    warnings: list[tuple[str, str]] = field(default_factory=list[tuple[str, str]])


def um(mm: float) -> str:
    return number(mm * 1000)


def xy(point: Point) -> list[str]:
    """A board point in DSN coordinates: µm, with y pointing up."""
    return [um(point[0]), um(-point[1])]


def selected(nets: Iterable[str], route: Sequence[str], exclude: Sequence[str]) -> set[str]:
    chosen = {n for n in nets if not route or any(fnmatch.fnmatchcase(n, p) for p in route)}
    return {n for n in chosen if not any(fnmatch.fnmatchcase(n, p) for p in exclude)}


def edge_clearance(project: Json | None) -> float | None:
    rules = ((project or {}).get("board") or {}).get("design_settings", {}).get("rules") or {}
    value = rules.get("min_copper_edge_clearance")
    return float(value) if isinstance(value, int | float) and not isinstance(value, bool) else None


class _Refusals:
    def __init__(self) -> None:
        self.rows: list[Json] = []

    def add(self, reason: str, message: str, **detail: Any) -> None:
        self.rows.append({"reason": reason, "message": message, **detail})

    def raise_any(self) -> None:
        if self.rows:
            reasons = list(dict.fromkeys(r["reason"] for r in self.rows))
            raise OkmError(
                ErrorKind.PLAN_BLOCKED,
                "The board is outside what the DSN exporter supports: "
                + "; ".join(r["message"] for r in self.rows),
                reason="unsupported_profile",
                reasons=reasons,
                details=self.rows,
            )


def _zone_layers(zone: Node, copper: list[str]) -> list[str]:
    row = zone.find("layers")
    names = [a.value for a in row.atoms()] if row is not None else [zone.value_of("layer") or ""]
    out: list[str] = []
    for n in names:
        if n in ("*.Cu", "F&B.Cu"):
            out += copper if n == "*.Cu" else ["F.Cu", "B.Cu"]
        elif n in copper:
            out.append(n)
    return sorted(set(out), key=copper.index)


def _keepout_kind(zone: Node) -> str | None:
    rules = zone.find("keepout")
    if rules is None:
        return None
    tracks = rules.value_of("tracks") == "not_allowed"
    vias = rules.value_of("vias") == "not_allowed"
    if tracks and vias:
        return "keepout"
    return "wire_keepout" if tracks else "via_keepout" if vias else ""


def _zone_ring(zone: Node) -> list[Point]:
    outline = zone.find("polygon")
    return points_of(outline) if outline is not None else []


def _shape_out(stroke: Stroke, layer: str, origin: Point) -> Out:
    points = [(x - origin[0], y - origin[1]) for x, y in stroke.points]
    words = [w for p in points for w in xy(p)]
    if len(points) == 1:
        return Out("circle", [layer, um(2 * stroke.radius), *words])
    if not stroke.filled:
        return Out("path", [layer, um(2 * stroke.radius), *words])
    return Out("polygon", [layer, um(2 * stroke.radius), *words])


def _text(out: Out) -> str:
    return write_specctra(out).strip()


def _inset(ring: list[Point], by: float) -> list[Point] | None:
    """A convex ring moved inwards by ``by``; None when the ring is not convex."""
    n = len(ring)
    turn = 1 if polygon_area(ring) > 0 else -1
    crosses = []
    for i in range(n):
        (ax, ay), (bx, by_), (cx, cy) = ring[i - 1], ring[i], ring[(i + 1) % n]
        crosses.append((bx - ax) * (cy - by_) - (by_ - ay) * (cx - bx))
    if any(c * turn < -1e-9 for c in crosses):
        return None
    lines = []
    for i in range(n):
        (ax, ay), (bx, by_) = ring[i], ring[(i + 1) % n]
        length = math.dist(ring[i], ring[(i + 1) % n])
        if length < 1e-9:
            continue
        # The inside is on the left of each side for a positive turn.
        nx, ny = -(by_ - ay) / length * turn, (bx - ax) / length * turn
        lines.append(((ax + nx * by, ay + ny * by), (bx + nx * by, by_ + ny * by)))
    out: list[Point] = []
    for (p1, p2), (q1, q2) in zip([lines[-1], *lines[:-1]], lines, strict=True):
        d1, d2 = (p2[0] - p1[0], p2[1] - p1[1]), (q2[0] - q1[0], q2[1] - q1[1])
        det = d1[0] * d2[1] - d1[1] * d2[0]
        if abs(det) < 1e-12:
            continue
        t = ((q1[0] - p1[0]) * d2[1] - (q1[1] - p1[1]) * d2[0]) / det
        out.append((p1[0] + t * d1[0], p1[1] + t * d1[1]))
    return out if len(out) >= 3 and polygon_area(out) * turn > 0 else None


def loops_shape(outer: list[Point], cutouts: list[list[Point]]) -> Shape:
    """The outline and its cut-outs as lines, for distances to them."""
    return tuple(Stroke((*ring, ring[0]), 0.0) for ring in [outer, *cutouts])


def export_dsn(
    board: BoardDoc,
    project: Json | None,
    *,
    path: Path,
    source_sha256: str,
    has_rules_file: bool,
    options: ExportOptions,
) -> Export:
    """The DSN text and its manifest, or ``plan_blocked`` with every reason."""
    refuse = _Refusals()
    warnings: list[tuple[str, str]] = []
    copper = board.layers.copper
    if copper not in (["F.Cu", "B.Cu"], FOUR_LAYERS):
        refuse.add("layer_count", f"{len(copper)} copper layers; only 2 or 4 are supported")
    plane_layers = [
        n for n in copper[1:-1] if (layer := board.layers.get(n)) and layer.type == "power"
    ]

    # Rules
    if has_rules_file:
        if options.custom_rules_policy == "refuse":
            refuse.add(
                "custom_rules_present",
                "the board has a .kicad_dru, whose rules a DSN cannot carry",
            )
        else:
            warnings.append(("custom_rules_ignored", "The .kicad_dru rules are not in the DSN."))
    edge = edge_clearance(project)
    if edge is None:
        refuse.add(
            "missing_copper_edge_clearance",
            "the project sets no min_copper_edge_clearance",
        )
    classes = NetClasses(project or {})

    # Footprints and pads
    footprints = board.footprints()
    if not footprints:
        refuse.add("no_footprints", "the board has no footprints")
    references = Counter(reference_of(f) for f in footprints)
    if twice := sorted(r for r, n in references.items() if n > 1):
        refuse.add("duplicate_references", f"references used twice: {', '.join(twice)}")
    placed: list[tuple[Node, list[PlacedPad]]] = []
    for part in footprints:
        ref = reference_of(part)
        pads = pads_of(part, copper)
        if not pads:
            refuse.add("footprint_without_pads", f"{ref} has no pads", reference=ref)
        if part.value_of("clearance") is not None or any(
            p.node.value_of("clearance") is not None for p in pads
        ):
            refuse.add("local_clearance", f"{ref} sets a clearance of its own", reference=ref)
        if not ref or name(ref) != ref or "-" in ref:
            refuse.add("unsupported_name", f"reference {ref!r} cannot be a Specctra pin name")
        for pad in pads:
            kind = pad.node.get(2) or ""
            chamfered = float(pad.node.value_of("chamfer_ratio") or 0) > 0
            if kind not in SHAPES or chamfered or pad.node.find("padstack") is not None:
                refuse.add(
                    "pad_shape",
                    f"pad {ref}.{pad.number} is {kind}{' chamfered' if chamfered else ''}",
                    reference=ref,
                    pad=pad.number,
                )
            if pad.number and (name(pad.number) != pad.number or "-" in pad.number):
                refuse.add("unsupported_name", f"pad number {pad.number!r} of {ref}")
            if not pad.through and (len(pad.layers) != 1 or not pad.layers <= {"F.Cu", "B.Cu"}):
                refuse.add(
                    "pad_layers",
                    f"SMD pad {ref}.{pad.number} is not on exactly one outer layer",
                )
        placed.append((part, pads))
    pad_nets = {n for _, pads in placed for p in pads if (n := board.net_of(p.node))}
    if footprints and not pad_nets:
        refuse.add("no_nets", "no pad is on a net")

    # Outline
    outer: list[Point] = []
    cutouts: list[list[Point]] = []
    try:
        outer, cutouts = board_loops(board)
    except OkmError as exc:
        refuse.add("outline_not_closed", f"the board outline {exc.message.lower()}")

    # Zones and rule areas
    plane_nets: dict[str, tuple[str, list[Point]]] = {}
    keepouts: list[tuple[str, str, list[Point]]] = []
    ignored_zones = 0
    on_plane: dict[str, list[Node]] = {n: [] for n in plane_layers}
    for zone in board.root.find_all("zone"):
        layers = _zone_layers(zone, copper)
        kind = _keepout_kind(zone)
        ring = _zone_ring(zone)
        if kind is not None:
            keepouts.extend((kind, layer, ring) for layer in (layers if kind else ()))
            continue
        if layers and all(n in on_plane for n in layers) and len(layers) == 1:
            on_plane[layers[0]].append(zone)
        elif layers:
            if options.zone_policy == "refuse":
                refuse.add("zone_present", f"a copper zone on {', '.join(layers)}")
            else:
                ignored_zones += 1
    for layer, zones in on_plane.items():
        if len(zones) != 1:
            refuse.add(
                "plane_zone", f"plane layer {layer} needs exactly one zone, not {len(zones)}"
            )
        else:
            net = board.net_of(zones[0]) or ""
            plane_nets[layer] = (net, _zone_ring(zones[0]))
    if ignored_zones:
        warnings.append(("zones_ignored", f"{ignored_zones} copper zones are not in the DSN."))

    # Routing that is there already
    locked_tracks: list[Node] = []
    locked_vias: list[Node] = []
    unlocked = 0
    for node in board.root.nodes():
        if node.head == "arc":
            refuse.add("routed_arc", f"arc track {item_id(node)}")
        elif node.head in ("segment", "via") and not is_locked(node):
            unlocked += 1
        elif node.head == "segment":
            layer = node.value_of("layer") or ""
            length = math.dist(point_of(node, "start"), point_of(node, "end"))
            if layer not in copper or length <= 0 or not board.net_of(node):
                refuse.add("locked_track", f"locked track {item_id(node)} cannot be fixed wiring")
            locked_tracks.append(node)
        elif node.head == "via":
            words = {a.value for a in node.atoms()}
            size, drill = float(node.value_of("size") or 0), float(node.value_of("drill") or 0)
            if words & {"micro", "blind", "buried"} or not 0 < drill < size:
                refuse.add("locked_via", f"locked via {item_id(node)} is not a plain through via")
            locked_vias.append(node)
    if unlocked:
        refuse.add("unlocked_routing", f"{unlocked} tracks or vias are not locked")

    # Nets and their rules
    chosen = selected(pad_nets, options.route_nets, options.exclude_nets)
    left_out = sorted(pad_nets - chosen)
    rule_of: dict[str, tuple[float, float, float, float]] = {}
    for net in sorted(chosen):
        sizes = [classes.setting(net, r) for r in _RULES]
        if any(s.source == "fallback" for s in sizes):
            refuse.add(
                "missing_netclass_rules",
                f"net {net} has no net class value for "
                + ", ".join(
                    r for r, s in zip(_RULES, sizes, strict=True) if s.source == "fallback"
                ),
                net=net,
            )
            continue
        width, clearance, diameter, drill = (s.value for s in sizes)
        if not drill < diameter:
            refuse.add("via_size", f"net {net}: via drill {drill} is not below {diameter}")
        rule_of[net] = (width, clearance, diameter, drill)

    # Copper too close to the edge
    if edge is not None and outer:
        edges = loops_shape(outer, cutouts)
        for _, pads in placed:
            for pad in pads:
                for layer in sorted(pad.layers):
                    if gap(pad.shape(layer), edges) < edge - 1e-6:
                        refuse.add(
                            "pad_too_close_to_edge",
                            f"pad {pad.reference}.{pad.number} is closer than {edge} mm "
                            "to the board edge",
                        )
                        break

    everything = [p for ring in [outer, *cutouts] for p in ring] + [
        p.position for _, pads in placed for p in pads
    ]
    if any(not math.isfinite(v) or abs(v) > COORDINATE_LIMIT_MM for p in everything for v in p):
        refuse.add("coordinates", "coordinates outside KiCad's range")
    refuse.raise_any()
    assert edge is not None

    # Lowering --------------------------------------------------------------------------------
    default_clearance = max((r[1] for r in rule_of.values()), default=0.2)
    default_width = min((r[0] for r in rule_of.values()), default=0.25)
    boundary = outer
    boundary_method = "outline"
    if edge > default_clearance + 1e-9:
        moved = _inset(outer, edge - default_clearance)
        if moved is None:
            raise OkmError(
                ErrorKind.PLAN_BLOCKED,
                "The edge clearance is larger than the net clearance, and the outline is not "
                "convex, so the DSN cannot keep copper far enough from the edge.",
                reason="unsupported_profile",
                reasons=["edge_clearance_not_representable"],
            )
        boundary, boundary_method = moved, "inset"

    # Padstacks
    padstacks: dict[str, Json] = {}

    pin_rows: list[tuple[Node, PlacedPad, str, str]] = []  # footprint, pad, pin name, key
    for part, pads in placed:
        numbers = Counter(p.number for p in pads)
        seen: Counter[str] = Counter()
        for pad in pads:
            seen[pad.number] += 1
            pin = (
                pad.number
                if numbers[pad.number] == 1 and pad.number
                else (f"{pad.number}@{seen[pad.number]}")
            )
            shapes = [
                Out("shape", [_shape_out(s, layer, pad.position)])
                for layer in copper
                if layer in pad.layers
                for s in pad.shape(layer)
            ]
            key = "pad\n" + "\n".join(_text(s) for s in shapes)
            pin_rows.append((part, pad, pin, key))
            padstacks.setdefault(key, {"purpose": "pad", "shapes": shapes})

    via_keys: dict[tuple[float, float], str] = {}

    def via_stack(diameter: float, drill: float) -> str:
        if (diameter, drill) not in via_keys:
            shapes = [Out("shape", [Out("circle", [n, um(diameter)])]) for n in copper]
            key = "via\n" + "\n".join(_text(s) for s in shapes)
            via_keys[(diameter, drill)] = key
            padstacks[key] = {
                "purpose": "via",
                "shapes": shapes,
                "diameter": diameter,
                "drill": drill,
                "name": f"via_{um(diameter)}x{um(drill)}",
            }
        return via_keys[(diameter, drill)]

    tuples = sorted(set(rule_of.values()))
    class_names = {t: f"okm_class_{i + 1}" for i, t in enumerate(tuples)}
    for t in tuples:
        via_stack(t[2], t[3])
    for node in locked_vias:
        via_stack(float(node.value_of("size") or 0), float(node.value_of("drill") or 0))

    pad_keys = sorted(k for k, v in padstacks.items() if v["purpose"] == "pad")
    for i, key in enumerate(pad_keys):
        padstacks[key]["name"] = f"pad_{i + 1}"
    by_key = {k: v["name"] for k, v in padstacks.items()}

    # Structure
    structure = Out("structure")
    for n in copper:
        kind = "power" if n in plane_nets else "signal"
        structure.add(Out("layer", [n, Out("type", [kind])]))
    structure.add(
        Out(
            "boundary",
            [Out("path", ["pcb", "0", *[w for p in [*boundary, boundary[0]] for w in xy(p)]])],
        )
    )
    for ring in cutouts:
        for n in copper:
            structure.add(
                Out("keepout", ['""', Out("polygon", [n, "0", *[w for p in ring for w in xy(p)]])])
            )
    for kind, layer, ring in sorted(keepouts, key=lambda k: (k[0], k[1], k[2])):
        structure.add(
            Out(kind, ['""', Out("polygon", [layer, "0", *[w for p in ring for w in xy(p)]])])
        )
    for layer in copper:
        if layer in plane_nets:
            net, ring = plane_nets[layer]
            structure.add(
                Out(
                    "plane",
                    [name(net), Out("polygon", [layer, "0", *[w for p in ring for w in xy(p)]])],
                )
            )
    if tuples:
        structure.add(Out("via", [name(by_key[via_keys[(tuples[0][2], tuples[0][3])]])]))
    structure.add(
        Out("rule", [Out("width", [um(default_width)]), Out("clearance", [um(default_clearance)])])
    )

    # Placement and images
    placement = Out("placement")
    library = Out("library")
    components: list[Json] = []
    pins_by_part: dict[str, list[tuple[PlacedPad, str, str]]] = {}
    for part, pad, pin, key in pin_rows:
        pins_by_part.setdefault(reference_of(part), []).append((pad, pin, key))
    for part, _ in sorted(placed, key=lambda row: reference_of(row[0])):
        ref = reference_of(part)
        at = point_of(part, "at")
        image = f"{ref}_image"
        rows = pins_by_part.get(ref, [])
        out_image = Out("image", [name(image)])
        pins: list[Json] = []
        for pad, pin, key in sorted(rows, key=lambda r: r[1]):
            offset = (pad.position[0] - at[0], pad.position[1] - at[1])
            out_image.add(Out("pin", [name(by_key[key]), pin, *xy(offset)]))
            pins.append(
                {
                    "pad": pad.number,
                    "pin": pin,
                    "net": board.net_of(pad.node),
                    "padstack": by_key[key],
                    "uuid": item_id(pad.node),
                }
            )
        library.add(out_image)
        placement.add(Out("component", [name(image), Out("place", [ref, *xy(at), "front", "0"])]))
        turn = part.find("at")
        components.append(
            {
                "reference": ref,
                "uuid": item_id(part),
                "image": image,
                "position": {"x": at[0], "y": at[1]},
                "rotation": (turn.get_float(2) if turn is not None else None) or 0.0,
                "side": "back" if (part.value_of("layer") or "").startswith("B.") else "front",
                "dsn_place": {"x": um(at[0]), "y": um(-at[1]), "side": "front", "rotation": "0"},
                "pins": pins,
            }
        )
    for key in sorted(padstacks, key=lambda k: padstacks[k]["name"]):
        stack = padstacks[key]
        library.add(
            Out("padstack", [name(stack["name"]), *stack["shapes"], Out("attach", ["off"])])
        )

    # Network
    network = Out("network")
    nets: list[Json] = []
    members: dict[str, list[str]] = {}
    for part, pad, pin, _ in pin_rows:
        net = board.net_of(pad.node)
        if net in rule_of:
            members.setdefault(net, []).append(f"{reference_of(part)}-{pin}")
    for net in sorted(rule_of):
        refs = sorted(members.get(net, []))
        network.add(Out("net", [name(net), Out("pins", refs)]))
        nets.append({"name": net, "dsn": net, "pins": refs, "class": class_names[rule_of[net]]})
    class_rows: list[Json] = []
    for t in tuples:
        names = sorted(n for n, r in rule_of.items() if r == t)
        via = by_key[via_keys[(t[2], t[3])]]
        network.add(
            Out(
                "class",
                [
                    class_names[t],
                    *map(name, names),
                    Out("circuit", [Out("use_via", [name(via)])]),
                    Out("rule", [Out("width", [um(t[0])]), Out("clearance", [um(t[1])])]),
                ],
            )
        )
        class_rows.append(
            {
                "name": class_names[t],
                "nets": names,
                "width": t[0],
                "clearance": t[1],
                "via_padstack": via,
                "via_diameter": t[2],
                "via_drill": t[3],
            }
        )

    # Fixed wiring
    wiring = Out("wiring")
    for node in sorted(locked_tracks, key=lambda n: item_id(n) or ""):
        path_words = [
            node.value_of("layer") or "",
            um(float(node.value_of("width") or 0)),
            *xy(point_of(node, "start")),
            *xy(point_of(node, "end")),
        ]
        wiring.add(
            Out(
                "wire",
                [
                    Out("path", path_words),
                    Out("net", [name(board.net_of(node) or "")]),
                    Out("type", ["protect"]),
                ],
            )
        )
    for node in sorted(locked_vias, key=lambda n: item_id(n) or ""):
        key = via_stack(float(node.value_of("size") or 0), float(node.value_of("drill") or 0))
        wiring.add(
            Out(
                "via",
                [
                    name(by_key[key]),
                    *xy(point_of(node, "at")),
                    Out("net", [name(board.net_of(node) or "")]),
                    Out("type", ["protect"]),
                ],
            )
        )

    parser = Out(
        "parser",
        [
            Out("string_quote", ['"']),
            Out("space_in_quoted_tokens", ["on"]),
            Out("host_cad", ['"open-kicad-mcp"']),
            Out("host_version", ["1"]),
        ],
    )
    root = Out(
        "pcb",
        [
            name(path.stem),
            parser,
            Out("resolution", ["um", str(RESOLUTION)]),
            Out("unit", ["um"]),
            structure,
            placement,
            library,
            network,
            wiring,
        ],
    )
    dsn = write_specctra(root)
    parse_specctra(dsn)  # never write what we could not read back

    padstack_rows = [
        {
            "name": stack["name"],
            "purpose": stack["purpose"],
            "shapes": [_text(s) for s in stack["shapes"]],
            **(
                {"diameter": stack["diameter"], "drill": stack["drill"]} if "drill" in stack else {}
            ),
        }
        for stack in sorted(padstacks.values(), key=lambda s: s["name"])
    ]
    pad_kinds = sorted({p.node.get(2) or "" for _, pads in placed for p in pads})
    manifest: Json = {
        "schema_version": SCHEMA_VERSION,
        "board": str(path),
        "source_sha256": source_sha256,
        "board_revision": board.revision,
        "coordinate_unit": "um",
        "resolution": RESOLUTION,
        "profile": {
            "copper_layer_count": len(copper),
            "plane_layers": sorted(plane_nets),
            "pad_shapes": pad_kinds,
            "locked_tracks": sorted(item_id(n) or "" for n in locked_tracks),
            "locked_vias": sorted(item_id(n) or "" for n in locked_vias),
            "zone_policy": options.zone_policy,
            "custom_rules_policy": options.custom_rules_policy,
            "outline": {
                "corners": len(outer),
                "cutouts": len(cutouts),
                "boundary": boundary_method,
            },
            "edge_clearance": {"value": edge, "source": "project:min_copper_edge_clearance"},
        },
        "layers": [{"kicad": n, "dsn": n} for n in copper],
        "components": components,
        "nets": nets,
        "classes": class_rows,
        "padstacks": padstack_rows,
        "nets_left_out": left_out,
    }
    summary: Json = {
        "component_count": len(components),
        "pad_count": len(pin_rows),
        "net_count": len(pad_nets),
        "routed_net_count": len(rule_of),
        "nets_left_out": left_out,
        "routing_class_count": len(tuples),
        "copper_layers": copper,
        "plane_layers": sorted(plane_nets),
        "fixed_wiring": {"tracks": len(locked_tracks), "vias": len(locked_vias)},
        "keepouts_added": len(keepouts) + len(cutouts) * len(copper),
        "copper_edge_clearance": {"value": edge, "source": "project:min_copper_edge_clearance"},
    }
    return Export(dsn, manifest, summary, warnings)
