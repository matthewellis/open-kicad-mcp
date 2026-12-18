# SPDX-License-Identifier: Apache-2.0
"""What a routed Specctra session would add to a board, checked before anything changes (A-RTE-17).

Wrong structure is ``invalid_argument`` with the place of the first fault. A session that is well
formed but breaks a rule is ``plan_blocked`` with every reason. A board that changed since the
export is ``stale_target``.
"""

from __future__ import annotations

import hashlib
import itertools
import json
import math
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from ..errors import ErrorKind, OkmError
from .board import BoardDoc, is_locked, item_id
from .board.contact import Shape, Stroke, gap, inside
from .board.geometry import Point
from .board.zones import board_loops
from .dsn_export import COORDINATE_LIMIT_MM, RESOLUTION, SCHEMA_VERSION, edge_clearance, loops_shape
from .specctra import SNode, SpecctraError, bad_structure, parse_specctra

Json = dict[str, Any]
_SESSION = {"base_design", "placement", "was_is", "routes"}
_ROUTES = {"resolution", "parser", "library_out", "network_out"}
_WIRE_OPTIONS = {"net", "type", "clearance_class", "supply", "shield", "turret", "attr"}
_TOLERANCE_UM = 1.0


@dataclass
class Plan:
    session_id: str
    tracks: list[Json] = field(default_factory=list[Json])
    arcs: list[Json] = field(default_factory=list[Json])
    vias: list[Json] = field(default_factory=list[Json])
    preserved: Json = field(default_factory=dict[str, Any])
    width_rules_checked: int = 0
    edge: Json = field(default_factory=dict[str, Any])
    plane_layers: list[str] = field(default_factory=list[str])
    nets_routed: list[str] = field(default_factory=list[str])
    nets_unrouted: list[str] = field(default_factory=list[str])
    revision: str = ""

    def items(self) -> Json:
        return {"tracks": self.tracks, "arcs": self.arcs, "vias": self.vias}


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def manifest_problem(manifest: Any) -> str | None:
    if not isinstance(manifest, dict):
        return "the manifest is not a JSON object"
    for key, want in (
        ("schema_version", SCHEMA_VERSION),
        ("coordinate_unit", "um"),
        ("resolution", RESOLUTION),
    ):
        if manifest.get(key) != want:  # pyright: ignore[reportUnknownMemberType]
            return f"{key} is not {want!r}"
    for key in ("board", "source_sha256", "layers", "components", "nets", "classes", "padstacks"):
        if key not in manifest:
            return f"{key} is missing"
    data: Json = manifest  # pyright: ignore[reportUnknownVariableType]
    for key, inner in (("layers", "dsn"), ("nets", "dsn"), ("padstacks", "name")):
        names = [row.get(inner) for row in data[key]]
        if any(not isinstance(n, str) or not n for n in names) or len(set(names)) != len(names):
            return f"the names in {key} are empty or not unique"
    if any(not row.get("pins") for row in data["nets"]):
        return "a net has no pins"
    return None


def _bad_manifest(message: str) -> OkmError:
    return OkmError(
        ErrorKind.INVALID_ARGUMENT,
        f"The manifest is not usable: {message}.",
        field="manifest",
        reason="structure",
        rule=message,
    )


def _stale(message: str, **extra: Any) -> OkmError:
    return OkmError(
        ErrorKind.STALE_TARGET,
        message,
        reason="board_revision_changed",
        hint="Export the board again and route the new DSN.",
        **extra,
    )


class _Reader:
    """Numbers and names of the session, with the place of every fault."""

    def __init__(self, resolution: int) -> None:
        self.resolution = resolution

    def number(self, word: str, node: SNode) -> float:
        try:
            value = float(word)
        except ValueError:
            raise bad_structure(f"{word!r} is not a number", node, "ses") from None
        if not math.isfinite(value) or value != int(value):
            raise bad_structure(f"{word} is not a whole number of resolution units", node, "ses")
        mm = value / self.resolution / 1000
        if abs(mm) > COORDINATE_LIMIT_MM:
            raise bad_structure(f"{word} is outside KiCad's range", node, "ses")
        return mm

    def point(self, x: str, y: str, node: SNode) -> Point:
        return round(self.number(x, node), 6), round(-self.number(y, node), 6)


def _resolution(node: SNode | None, parent: SNode) -> int:
    if node is None:
        raise bad_structure("there is no resolution", parent, "ses")
    words = node.words()
    if len(words) != 2 or words[0].lower() != "um" or not words[1].isdigit() or not int(words[1]):
        raise bad_structure("the resolution must be 'um' and a positive whole number", node, "ses")
    return int(words[1])


def _only_once(node: SNode, allowed: set[str]) -> None:
    seen: set[str] = set()
    for child in node.lists():
        if child.head not in allowed:
            raise bad_structure(f"unknown section {child.head!r}", child, "ses")
        if child.head in seen:
            raise bad_structure(f"section {child.head!r} appears twice", child, "ses")
        seen.add(child.head)


def plan_session(
    ses: bytes,
    manifest: Json,
    manifest_bytes: bytes,
    board: BoardDoc,
    board_text: bytes,
    board_path: Path,
    project: Json | None,
    dsn_stem: str | None = None,
) -> Plan:
    """Check everything; then the items to create and the plan revision."""
    if problem := manifest_problem(manifest):
        raise _bad_manifest(problem)
    recorded = Path(str(manifest["board"]))
    if recorded.resolve() != board_path.resolve():
        raise _bad_manifest(f"it was made for {recorded}, not for {board_path}")
    if sha256(board_text) != manifest["source_sha256"]:
        raise _stale("The board changed since the DSN was exported.")
    profile = manifest.get("profile") or {}
    locked_tracks = sorted(item_id(n) or "" for n in board.root.find_all("segment") if is_locked(n))
    locked_vias = sorted(item_id(n) or "" for n in board.root.find_all("via") if is_locked(n))
    if locked_tracks != sorted(profile.get("locked_tracks", [])) or locked_vias != sorted(
        profile.get("locked_vias", [])
    ):
        raise _stale("The locked tracks or vias changed since the export.")
    if any(True for _ in board.root.find_all("arc")) or any(
        not is_locked(n) for n in (*board.root.find_all("segment"), *board.root.find_all("via"))
    ):
        raise _stale("The board has routing that was not there at the export.")

    try:
        root = parse_specctra(ses.decode("utf-8", "replace"))
    except SpecctraError as exc:
        raise OkmError(
            ErrorKind.INVALID_ARGUMENT,
            f"The session file cannot be read: {exc}.",
            field="ses",
            reason="structure",
            rule=exc.reason,
            line=exc.line,
            column=exc.column,
        ) from exc
    if root.head != "session":
        raise bad_structure(f"the root is {root.head!r}, not 'session'", root, "ses")
    _only_once(root, _SESSION)
    session_id = (root.words() or [""])[0]
    base = root.find("base_design")
    if base is None or not base.words():
        raise bad_structure("there is no base_design", root, "ses")
    stems = {Path(session_id).stem, *([dsn_stem] if dsn_stem else [])}
    if Path(base.words()[0].replace("\\", "/")).stem not in stems:
        raise bad_structure("the base design is not the exported DSN", base, "ses")

    blocked: list[Json] = []

    def block(reason: str, message: str, node: SNode | None = None, **extra: Any) -> None:
        where = {"line": node.line, "column": node.column} if node else {}
        blocked.append({"reason": reason, "message": message, **where, **extra})

    # Placement
    components = {c["reference"]: c for c in manifest["components"]}
    placement = root.find("placement")
    if placement is not None:
        reader = _Reader(_resolution(placement.find("resolution"), placement))
        seen: set[str] = set()
        for row in placement.find_all("component"):
            for place in row.find_all("place"):
                words = place.words()
                if len(words) < 5:
                    raise bad_structure(
                        "a place needs a reference, x, y, side and rotation", place, "ses"
                    )
                ref = words[0]
                if ref not in components:
                    block("placement_changed", f"unknown component {ref}", place)
                    continue
                if ref in seen:
                    raise bad_structure(f"{ref} is placed twice", place, "ses")
                seen.add(ref)
                want = components[ref]["dsn_place"]
                x, y = reader.number(words[1], place), reader.number(words[2], place)
                moved = (
                    abs(x * 1000 - float(want["x"])) > _TOLERANCE_UM
                    or abs(y * 1000 - float(want["y"])) > _TOLERANCE_UM
                    or words[3] != want["side"]
                    or float(words[4]) % 360 != float(want["rotation"]) % 360
                )
                if moved:
                    block("placement_changed", f"{ref} is not where it was exported", place)
        for row in placement.lists():
            if row.head != "component" and row.head != "resolution":
                raise bad_structure(f"unknown entry {row.head!r}", row, "ses")

    routes = root.find("routes")
    if routes is None:
        raise bad_structure("there is no routes section", root, "ses")
    _only_once(routes, _ROUTES)
    reader = _Reader(_resolution(routes.find("resolution"), routes))

    # Via padstacks
    copper = [row["dsn"] for row in manifest["layers"]]
    kicad_layer = {row["dsn"]: row["kicad"] for row in manifest["layers"]}
    known_vias = {
        p["name"]: (float(p["diameter"]), float(p["drill"]))
        for p in manifest["padstacks"]
        if p.get("purpose") == "via"
    }
    via_sizes: dict[str, tuple[float, float]] = {}
    library = routes.find("library_out")
    for stack in library.find_all("padstack") if library is not None else ():
        name = (stack.words() or [""])[0]
        circles: dict[str, float] = {}
        for shape in stack.find_all("shape"):
            circle = shape.find("circle")
            if circle is None:
                block("via_padstack", f"padstack {name} is not round", shape)
                break
            words = circle.words()
            if len(words) not in (2, 4) or (
                len(words) == 4 and (float(words[2]) or float(words[3]))
            ):
                block("via_padstack", f"padstack {name} is not a centred circle", circle)
                break
            if words[0] in circles:
                block("via_padstack", f"padstack {name} has layer {words[0]} twice", circle)
            circles[words[0]] = reader.number(words[1], circle)
        else:
            if sorted(circles) != sorted(copper) or len(set(circles.values())) != 1:
                block(
                    "via_padstack", f"padstack {name} does not go through every layer once", stack
                )
                continue
            diameter = next(iter(circles.values()))
            match = [d for d in known_vias.values() if abs(d[0] - diameter) * 1000 <= _TOLERANCE_UM]
            if not match:
                block("via_padstack", f"padstack {name} matches no via of the export", stack)
                continue
            via_sizes[name] = match[0]
    for name, size in known_vias.items():
        via_sizes.setdefault(name, size)

    # Wires and vias
    nets = {row["dsn"]: row for row in manifest["nets"]}
    widths = {
        net: next(c["width"] for c in manifest["classes"] if c["name"] == row["class"])
        for net, row in nets.items()
    }
    plan = Plan(session_id=session_id, plane_layers=list(profile.get("plane_layers", [])))
    preserved = {"tracks": 0, "vias": 0}
    seen_segments: set[tuple[Any, ...]] = set()
    routed: set[str] = set()
    network = routes.find("network_out")
    for net_node in network.find_all("net") if network is not None else ():
        dsn_name = (net_node.words() or [""])[0]
        if dsn_name not in nets:
            block("unknown_net", f"net {dsn_name!r} is not in the manifest", net_node, net=dsn_name)
            continue
        board_net = nets[dsn_name]["name"]
        for item in net_node.lists():
            if item.head == "wire":
                protected = any(
                    t.words()[:1] in (["protect"], ["fix"]) for t in item.find_all("type")
                )
                shapes = [c for c in item.lists() if c.head not in _WIRE_OPTIONS]
                if len(shapes) != 1 or shapes[0].head not in ("path", "qarc"):
                    raise bad_structure("a wire must hold one path or qarc", item, "ses")
                shape = shapes[0]
                words = shape.words()
                if len(words) < 2 or words[0] not in kicad_layer:
                    raise bad_structure("a wire is on an unknown layer", shape, "ses")
                layer = kicad_layer[words[0]]
                width = reader.number(words[1], shape)
                numbers = words[2:]
                if protected:
                    preserved["tracks"] += 1
                    continue
                if width <= 0:
                    raise bad_structure("a wire has no width", shape, "ses")
                plan.width_rules_checked += 1
                if width * 1000 < widths[dsn_name] * 1000 - _TOLERANCE_UM:
                    block(
                        "wire_below_netclass_width",
                        f"a wire of {board_net} is {width} mm wide, its class asks for "
                        f"{widths[dsn_name]} mm",
                        shape,
                        net=board_net,
                    )
                if shape.head == "qarc":
                    if len(numbers) != 6:
                        raise bad_structure("a qarc needs start, end and centre", shape, "ses")
                    start = reader.point(numbers[0], numbers[1], shape)
                    end = reader.point(numbers[2], numbers[3], shape)
                    centre = reader.point(numbers[4], numbers[5], shape)
                    radius = math.dist(start, centre)
                    if radius <= 0 or abs(math.dist(end, centre) - radius) > 0.001:
                        raise bad_structure("a qarc is not a circular arc", shape, "ses")
                    half = (
                        (start[0] + end[0]) / 2 - centre[0],
                        (start[1] + end[1]) / 2 - centre[1],
                    )
                    length = math.hypot(*half)
                    if length == 0:
                        raise bad_structure("a qarc turns by half a circle", shape, "ses")
                    mid = (
                        round(centre[0] + half[0] / length * radius, 6),
                        round(centre[1] + half[1] / length * radius, 6),
                    )
                    plan.arcs.append(
                        {
                            "start": start,
                            "mid": mid,
                            "end": end,
                            "width": width,
                            "layer": layer,
                            "net": board_net,
                        }
                    )
                    routed.add(board_net)
                    continue
                if len(numbers) < 4 or len(numbers) % 2:
                    raise bad_structure("a path needs pairs of coordinates", shape, "ses")
                points = [
                    reader.point(numbers[i], numbers[i + 1], shape)
                    for i in range(0, len(numbers), 2)
                ]
                for a, b in itertools.pairwise(points):
                    if a == b:
                        raise bad_structure("a wire has a segment of length zero", shape, "ses")
                    key = (layer, board_net, width, *sorted([a, b]))
                    if key in seen_segments:
                        raise bad_structure("a wire segment appears twice", shape, "ses")
                    seen_segments.add(key)
                    plan.tracks.append(
                        {"start": a, "end": b, "width": width, "layer": layer, "net": board_net}
                    )
                routed.add(board_net)
            elif item.head == "via":
                words = item.words()
                if len(words) < 3:
                    raise bad_structure("a via needs a padstack and a place", item, "ses")
                protected = any(
                    t.words()[:1] in (["protect"], ["fix"]) for t in item.find_all("type")
                )
                if protected:
                    preserved["vias"] += 1
                    continue
                if words[0] not in via_sizes:
                    block("via_padstack", f"via padstack {words[0]!r} is unknown", item)
                    continue
                diameter, drill = via_sizes[words[0]]
                plan.vias.append(
                    {
                        "position": reader.point(words[1], words[2], item),
                        "diameter": diameter,
                        "drill": drill,
                        "net": board_net,
                    }
                )
                routed.add(board_net)
            else:
                raise bad_structure(f"unknown entry {item.head!r} in a net", item, "ses")
    if preserved["tracks"] > len(profile.get("locked_tracks", [])) or preserved["vias"] > len(
        profile.get("locked_vias", [])
    ):
        block("fixed_wiring_changed", "the session has more protected wiring than the export")
    plan.preserved = {
        "tracks": len(profile.get("locked_tracks", [])),
        "vias": len(profile.get("locked_vias", [])),
    }

    # Copper and the board edge
    edge = edge_clearance(project)
    if edge is None:
        edge = float((profile.get("edge_clearance") or {}).get("value") or 0)
    outer, cutouts = board_loops(board)
    edges = loops_shape(outer, cutouts)
    least = math.inf
    for shape, what in _copper(plan):
        centre_out = any(
            not inside(p, outer) or any(inside(p, hole) for hole in cutouts)
            for s in shape
            for p in s.points
        )
        distance = gap(shape, edges)
        least = min(least, distance)
        if centre_out or distance < 0:
            block("copper_off_board", f"{what} is not on the board")
        elif distance < edge - 1e-6:
            block("copper_edge_clearance", f"{what} is {distance:.4f} mm from the board edge")
    plan.edge = {
        "clearance": edge,
        "min_found": None if least == math.inf else round(least, 6),
        "passed": not any(
            b["reason"] in ("copper_off_board", "copper_edge_clearance") for b in blocked
        ),
    }
    if not (plan.tracks or plan.arcs or plan.vias):
        block("no_route_primitives", "the session adds no tracks or vias")
    if blocked:
        reasons = list(dict.fromkeys(b["reason"] for b in blocked))
        raise OkmError(
            ErrorKind.PLAN_BLOCKED,
            f"The session cannot be imported: {blocked[0]['message']}"
            + (f" (and {len(blocked) - 1} more)" if len(blocked) > 1 else "")
            + ".",
            reason=reasons[0],
            reasons=reasons,
            details=blocked[:50],
        )
    plan.nets_routed = sorted(routed)
    plan.nets_unrouted = sorted(row["name"] for row in nets.values() if row["name"] not in routed)
    items = json.dumps(plan.items(), sort_keys=True).encode()
    parts = [manifest["source_sha256"], sha256(ses), sha256(manifest_bytes), sha256(items)]
    plan.revision = "p1:" + sha256("\n".join(parts).encode())[:32]
    return plan


def _copper(plan: Plan) -> list[tuple[Shape, str]]:
    found: list[tuple[Shape, str]] = [
        ((Stroke((t["start"], t["end"]), t["width"] / 2),), f"a wire of {t['net']}")
        for t in plan.tracks
    ]
    found += [
        ((Stroke((a["start"], a["mid"], a["end"]), a["width"] / 2),), f"an arc of {a['net']}")
        for a in plan.arcs
    ]
    found += [
        ((Stroke((v["position"],), v["diameter"] / 2),), f"a via of {v['net']}") for v in plan.vias
    ]
    return found


def as_rows(points: Sequence[Point]) -> list[Json]:
    return [{"x": p[0], "y": p[1]} for p in points]
