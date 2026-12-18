# SPDX-License-Identifier: Apache-2.0
"""Bringing a board in line with its schematic (A-PCB-17).

``plan_sync`` compares the schematic's netlist with a board and plans every change without
touching the board. ``SyncPlan.apply`` carries the plan out on the same ``BoardEdit``, so a dry
run and an apply plan alike. The schematic side comes from ``read_schematic_netlist``.
"""

from __future__ import annotations

import contextlib
import hashlib
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal
from xml.etree import ElementTree

from ...errors import ErrorKind, OkmError
from ...handles import plan_revision
from ...settings import resolve_path
from ..cli import CliRunner, Output
from ..libraries import Libraries
from ..netlist import Netlist, natural_key, parse_netlist
from ..sexpr import Node, build, parse_file
from .access import BoardEdit, edit_board
from .contact import PlacedPad, pads_of
from .exchange import Exchange, Routes, plan_exchange
from .footprint_messages import build_message, lost_by_api
from .footprint_model import field_node, read_footprint, reference_of
from .footprints import instantiate, write_footprint
from .geometry import Box
from .items import is_locked, item_id
from .measure import item_box
from .placed_pads import Joined, net_name
from .placing import board_libraries

if TYPE_CHECKING:
    from ...server import ToolContext

#: Where new footprints go: this far right of the board's content, this far apart (A-PCB-17).
STAGING_MM = 10.0
#: Fields every footprint has, which a sync never adds or removes.
_BUILT_IN = ("Reference", "Value", "Footprint", "Datasheet", "Description")
#: Diagnostics that do not stop an apply.
INFORMATIONAL = frozenset(
    {
        "footprint_id_changed",
        "unlinked_footprint_linked",
        "virtual_symbol_skipped",
        "excluded_from_board",
        "locked_item_kept",
        "missing_footprint_skipped",
    }
)
COUNTERS = (
    "footprints_added",
    "footprints_updated",
    "footprints_renamed",
    "footprints_replaced",
    "footprints_deleted",
    "pads_reassigned",
    "pads_cleared",
    "nets_added",
    "board_only_preserved",
    "skipped_by_flag",
    "unassigned_footprint",
    "skipped_missing_footprint",
    "conflicts",
)


# The schematic side -----------------------------------------------------------------------------


@dataclass(frozen=True)
class Component:
    """One symbol of the netlist, with what the board needs to know of it."""

    reference: str
    value: str
    footprint: str
    paths: tuple[str, ...]  # one per unit; the first is the one a new footprint gets
    sheetname: str
    sheetfile: str
    fields: dict[str, str]
    dnp: bool
    exclude_from_bom: bool
    exclude_from_board: bool
    pins: dict[str, str]  # pin number -> net name; "" for a pin on no net

    @property
    def path(self) -> str:
        return self.paths[0] if self.paths else ""


@dataclass(frozen=True)
class SchematicNetlist:
    components: tuple[Component, ...]
    nets: frozenset[str]
    files: tuple[str, ...]
    sha256: str


async def read_schematic_netlist(
    runner: CliRunner, root: Path, *, timeout_s: float | None = None
) -> SchematicNetlist:
    """KiCad's netlist of the saved root schematic. Without kicad-cli there is no sync."""
    output = Output("netlist.xml")
    result = await runner.run(
        ["sch", "export", "netlist", "--format", "kicadxml", "-o", output, root],
        timeout_s=timeout_s,
    )
    data = result.contents[output.name]
    return schematic_netlist(parse_netlist(data, warnings=result.warnings), data)


def schematic_netlist(netlist: Netlist, data: bytes | str) -> SchematicNetlist:
    """What a sync needs of a parsed netlist. The sheet names and files are read from ``data``."""
    root = ElementTree.fromstring(data)
    sheets: dict[str, tuple[str, str]] = {}
    for comp in root.iterfind("components/comp"):
        found = {p.get("name", ""): p.get("value", "") for p in comp.iterfind("property")}
        sheets[comp.get("ref", "")] = (found.get("Sheetname", ""), found.get("Sheetfile", ""))
    files = tuple(
        dict.fromkeys(s.findtext("title_block/source") or "" for s in root.iterfind("design/sheet"))
    )
    pins: dict[str, dict[str, str]] = {}
    for net in netlist.nets:
        for node in net.nodes:
            pins.setdefault(node.reference, {})[node.pin] = net.name
    components = []
    for c in netlist.components:
        name, file = sheets.get(c.reference, ("", ""))
        prefix = c.sheet_uuid_path.rstrip("/")
        own = {k: v for k, v in c.fields.items() if k not in ("Reference", "Value", "Footprint")}
        components.append(
            Component(
                reference=c.reference,
                value=c.value,
                footprint=c.footprint,
                paths=tuple(f"{prefix}/{uuid}" for uuid in c.uuids),
                sheetname=name or c.sheet_path,
                sheetfile=file,
                fields=own,
                dnp=c.dnp,
                exclude_from_bom=c.exclude_from_bom,
                exclude_from_board=c.exclude_from_board,
                pins={pin.number: "" for pin in c.pins} | pins.get(c.reference, {}),
            )
        )
    return SchematicNetlist(
        components=tuple(components),
        nets=frozenset(n.name for n in netlist.nets if n.name),
        files=tuple(f for f in files if f),
        sha256=netlist.sha256,
    )


# Options and the plan ---------------------------------------------------------------------------


@dataclass(frozen=True)
class SyncOptions:
    differing_footprints: Literal["keep", "replace"] = "keep"
    delete_unused_footprints: bool = False
    update_fields: bool = True
    remove_extra_fields: bool = False
    relink_by_reference: bool = True
    allow_routed_pad_changes: bool = False
    #: Skip a new part whose footprint cannot be loaded, as KiCad does, instead of a conflict.
    skip_missing_footprints: bool = False

    def dump(self) -> dict[str, Any]:
        return dict(self.__dict__)


#: A library footprint by id; raises ``OkmError`` (``not_found`` when no library has it).
Loader = Callable[[str], tuple[Node, str]]


@dataclass
class _Update:
    footprint: Node
    component: Component
    exchange: Exchange | None
    lib_id: str | None  # a new library id without an exchange
    library: Node | None = None  # the footprint of the exchange


@dataclass
class SyncPlan:
    """What a sync would do, and the means to do it."""

    changes: list[dict[str, Any]] = field(default_factory=list[dict[str, Any]])
    kept_footprints: list[dict[str, Any]] = field(default_factory=list[dict[str, Any]])
    unassigned_footprints: list[dict[str, Any]] = field(default_factory=list[dict[str, Any]])
    unmatched_pads: list[dict[str, Any]] = field(default_factory=list[dict[str, Any]])
    diagnostics: list[dict[str, Any]] = field(default_factory=list[dict[str, Any]])
    counters: dict[str, int] = field(default_factory=lambda: dict.fromkeys(COUNTERS, 0))
    revision: str = ""
    hashes: dict[str, str] = field(default_factory=dict[str, str])
    _adds: list[tuple[Component, Node, tuple[float, float]]] = field(
        default_factory=list[tuple[Component, Node, tuple[float, float]]]
    )
    _updates: list[_Update] = field(default_factory=list[_Update])
    _deletes: list[Node] = field(default_factory=list[Node])
    options: SyncOptions = field(default_factory=SyncOptions)

    @property
    def conflicts(self) -> list[dict[str, Any]]:
        return [d for d in self.diagnostics if d["code"] not in INFORMATIONAL]

    @property
    def status(self) -> Literal["ready", "noop", "conflict"]:
        return "conflict" if self.conflicts else "ready" if self.changes else "noop"

    def note(self, code: str, message: str, **fields: Any) -> None:
        self.diagnostics.append(
            {"code": code, "message": message, **{k: v for k, v in fields.items() if v}}
        )

    def apply(self, edit: BoardEdit, rebuild: Callable[..., None]) -> None:
        """Carry the plan out. ``rebuild`` is ``Changes.rebuild``, with its API checks."""
        board = edit.board
        for update in self._updates:

            def change(update: _Update = update) -> None:
                if update.exchange is not None:
                    update.exchange.apply()
                elif update.lib_id is not None:
                    update.footprint.set(0, update.lib_id)
                _match(update.footprint, update.component, self.options, board.net_node)

            rebuild(update.footprint, change, _same_sync)
        if self._deletes:
            edit.delete(self._deletes)
        for component, library, at in self._adds:
            footprint = _new_footprint(edit, component, library, at, self.options)
            live = edit.live
            edit.add(
                footprint,
                build_message(footprint, read_footprint(footprint), board) if live else None,
            )


# Matching a footprint to its component ----------------------------------------------------------


def _wanted_fields(footprint: Node, component: Component, options: SyncOptions) -> dict[str, Any]:
    """The field changes that make a footprint say what its symbol says."""
    facts = read_footprint(footprint)
    have = facts["fields"]
    wanted: dict[str, Any] = {}

    def put(name: str, text: str) -> None:
        if name in have:
            if have[name]["value"] != text:
                wanted[name] = {**have[name], "value": text}
        elif text or name not in ("Datasheet", "Description"):
            back = facts["layer"] == "B.Cu"
            wanted[name] = {
                "value": text,
                "visible": False,
                "position": facts["position"],
                "rotation": 0.0,
                "layer": "B.Fab" if back else "F.Fab",
                "size": 1.0,
                "thickness": 0.15,
                "mirrored": back,
                "justify": ["center", "center"],
            }

    put("Reference", component.reference)
    put("Value", component.value)
    if options.update_fields:
        for name, text in component.fields.items():
            put(name, text)
        if options.remove_extra_fields:
            for name in have:
                if name not in _BUILT_IN and name not in component.fields:
                    wanted[name] = None
    return wanted


def _wanted_nets(footprint: Node, component: Component) -> dict[int, str]:
    """Pad index -> net, for each pad whose net changes."""
    found: dict[int, str] = {}
    for i, pad in enumerate(footprint.find_all("pad")):
        number = pad.get(0) or ""
        if not number or pad.get(1) == "np_thru_hole":
            continue
        net = component.pins.get(number, "")
        if (net_name(pad) or "") != net:
            found[i] = net
    return found


def _link(component: Component) -> list[str]:
    return [component.path, component.sheetname, component.sheetfile]


def _match(
    footprint: Node, component: Component, options: SyncOptions, net: Callable[..., Node]
) -> None:
    """Make a footprint say what its component says."""
    facts = read_footprint(footprint)
    attributes = {
        **facts["attributes"],
        "dnp": component.dnp,
        "exclude_from_bom": component.exclude_from_bom,
    }
    write_footprint(
        footprint,
        {"fields": _wanted_fields(footprint, component, options), "attributes": attributes},
    )
    for head, text in zip(("path", "sheetname", "sheetfile"), _link(component), strict=True):
        if text:
            _set_link(footprint, head, text)
    pads = list(footprint.find_all("pad"))
    for i, name in _wanted_nets(footprint, component).items():
        pad = pads[i]
        old = pad.find("net")
        if old is not None:
            pad.remove(old)
        if name:
            fresh = net(name, pad=True)
            anchor = pad.find("pinfunction") or pad.find("pintype") or pad.find("uuid")
            pad.insert_before(anchor, fresh) if anchor is not None else pad.append(fresh)


def _set_link(footprint: Node, head: str, text: str) -> None:
    node = footprint.find(head)
    if node is not None:
        node.set(0, text)
        return
    after = footprint.find("sheetname") if head == "sheetfile" else footprint.find("path")
    anchor = after or footprint.find("attr") or field_node(footprint, "Value")
    fresh = build(head, text)
    if anchor is not None and anchor is after:
        footprint.insert_after(anchor, fresh)
    elif anchor is not None:
        footprint.insert_before(anchor, fresh)
    else:
        footprint.append(fresh)


def _sync_facts(footprint: Node) -> list[Any]:
    facts = read_footprint(footprint)
    return [
        facts["footprint"],
        {name: f["value"] for name, f in facts["fields"].items()},
        facts["attributes"],
        facts["symbol_link"],
        [(p.get(0), net_name(p)) for p in footprint.find_all("pad")],
    ]


def _same_sync(a: Node, b: Node) -> bool:
    mine, theirs = _sync_facts(a), _sync_facts(b)
    # KiCad gives every footprint it opens empty Datasheet and Description fields.
    for fields in (mine[1], theirs[1]):
        for name in ("Datasheet", "Description"):
            if not fields.get(name):
                fields.pop(name, None)
    return mine == theirs


def _new_footprint(
    edit: BoardEdit,
    component: Component,
    library: Node,
    at: tuple[float, float],
    options: SyncOptions,
) -> Node:
    footprint, _ = instantiate(
        library,
        edit,
        lib_id=component.footprint,
        reference=component.reference,
        value=component.value,
        at=at,
        message=False,
    )
    _match(footprint, component, options, edit.board.net_node)
    return footprint


# Planning ---------------------------------------------------------------------------------------


def plan_sync(
    edit: BoardEdit,
    schematic: SchematicNetlist,
    load: Loader,
    options: SyncOptions,
    *,
    tool: str = "update_pcb_from_schematic/1",
) -> SyncPlan:
    """Plan a sync of the board of ``edit`` without changing it."""
    plan = SyncPlan(options=options)
    board = edit.board
    copper = board.layers.copper
    footprints = board.footprints()
    components: list[Component] = []
    for c in schematic.components:
        if c.reference.startswith("#"):
            plan.note("virtual_symbol_skipped", f"{c.reference} is virtual.", reference=c.reference)
        else:
            components.append(c)
    _duplicates(plan, components, footprints)

    by_path: dict[str, Component] = {p: c for c in components for p in c.paths}
    by_uuid: dict[str, Component] = {p.rsplit("/", 1)[-1]: c for c in components for p in c.paths}
    matched: dict[int, Component] = {}
    taken: set[str] = set()
    for node in footprints:
        path = node.value_of("path") or ""
        component = by_path.get(path) if path else None
        if component is not None and component.reference not in taken:
            matched[id(node)] = component
            taken.add(component.reference)
    # A footprint whose symbol moved to another sheet keeps its symbol id (A-PCB-17).
    for node in footprints:
        path = node.value_of("path") or ""
        if id(node) in matched or not path:
            continue
        component = by_uuid.get(path.rsplit("/", 1)[-1])
        if component is not None and component.reference not in taken:
            matched[id(node)] = component
            taken.add(component.reference)
    if options.relink_by_reference:
        free = {c.reference: c for c in components if c.reference not in taken}
        unlinked: dict[str, list[Node]] = {}
        for node in footprints:
            if id(node) not in matched and not node.value_of("path"):
                unlinked.setdefault(reference_of(node), []).append(node)
        for reference, nodes in unlinked.items():
            component = free.get(reference)
            if component is None:
                continue
            if len(nodes) > 1:
                plan.note(
                    "reference_only_match_ambiguous",
                    f"{len(nodes)} unlinked footprints are called {reference}.",
                    reference=reference,
                )
                continue
            matched[id(nodes[0])] = component
            taken.add(reference)
            plan.note(
                "unlinked_footprint_linked",
                f"{reference} is now linked to its symbol.",
                reference=reference,
            )

    joined = Joined(board)
    routes: Routes | None = None
    renamed = {
        reference_of(n): matched[id(n)].reference
        for n in footprints
        if id(n) in matched and reference_of(n) != matched[id(n)].reference
    }
    held = {reference_of(n) for n in footprints} - set(renamed)
    loaded: dict[str, Node | OkmError] = {}

    def library(lib_id: str, reference: str, *, adding: bool = False) -> Node | None:
        if lib_id not in loaded:
            try:
                loaded[lib_id], plan.hashes[lib_id] = load(lib_id)
            except OkmError as exc:
                loaded[lib_id] = exc
        found = loaded[lib_id]
        if isinstance(found, OkmError):
            if adding and options.skip_missing_footprints:
                plan.counters["skipped_missing_footprint"] += 1
                plan.note(
                    "missing_footprint_skipped",
                    f"{reference} was not added: {found.message}",
                    reference=reference,
                    footprint_id=lib_id,
                )
                return None
            code = "resolution" if found.kind == ErrorKind.NOT_FOUND else "read"
            plan.note(
                f"footprint_library_{code}_failed",
                found.message,
                reference=reference,
                footprint_id=lib_id,
            )
            return None
        return found

    for node in footprints:
        component = matched.get(id(node))
        reference = reference_of(node)
        if component is None:
            continue
        if component.exclude_from_board:
            plan.note(
                "on_board_exclusion_conflict",
                f"{component.reference} is excluded from the board, but {reference} is on it.",
                reference=component.reference,
            )
            continue
        update = _Update(node, component, None, None)
        old_id, new_id = node.get(0) or "", component.footprint
        entry: dict[str, Any] = {}
        if new_id and new_id != old_id:
            if ":" not in old_id and new_id.partition(":")[2] == old_id:
                update.lib_id = new_id  # only the library was missing: adopt it
            elif options.differing_footprints == "keep":
                plan.kept_footprints.append(
                    {"reference": component.reference, "board": old_id, "schematic": new_id}
                )
                plan.note(
                    "footprint_id_changed",
                    f"{component.reference} is {old_id} on the board and {new_id} in the "
                    "schematic; it was kept.",
                    reference=component.reference,
                    footprint_id=new_id,
                )
            elif (found := library(new_id, component.reference)) is not None:
                update.library = found
                try:
                    update.exchange = plan_exchange(edit, node, found, new_id)
                except OkmError as exc:
                    plan.note(
                        "unsupported_library_footprint",
                        exc.message,
                        reference=component.reference,
                        footprint_id=new_id,
                    )
                else:
                    routes = routes or Routes(board)
                    routes.check(update.exchange)
                    if not options.allow_routed_pad_changes:
                        for issue in update.exchange.issues:
                            plan.note(
                                issue["code"], issue["message"], reference=component.reference
                            )
                    if is_locked(node):
                        plan.note(
                            "locked_item",
                            f"{reference} is locked, so it cannot be replaced.",
                            reference=reference,
                        )
                    entry["replace"] = {"from": old_id, "to": new_id}
        _plan_update(plan, edit, update, entry, joined, held, copper)
    for change in plan.changes:
        if change["kind"] == "rename" and change["to"] in held:
            plan.note(
                "reference_rename_collision",
                f"{change['from']} would become {change['to']}, which another footprint is called.",
                reference=change["from"],
                references=[change["from"], change["to"]],
            )

    _plan_adds(plan, edit, components, taken, library)
    _plan_deletes(plan, footprints, matched, by_uuid, joined, copper, options)
    nets = {name for c in components if not c.exclude_from_board for name in c.pins.values()}
    plan.counters["nets_added"] = len({n for n in nets if n} - board.net_names())
    plan.counters["conflicts"] = len(plan.conflicts)
    plan.revision = plan_revision(
        tool,
        options.dump(),
        {"board": board.revision, "netlist": schematic.sha256, **plan.hashes},
        [plan.changes, plan.diagnostics, plan.kept_footprints, plan.unmatched_pads],
    )
    return plan


def _duplicates(plan: SyncPlan, components: list[Component], footprints: list[Node]) -> None:
    seen: dict[str, int] = {}
    for c in components:
        seen[c.reference] = seen.get(c.reference, 0) + 1
    for reference, count in seen.items():
        if count > 1:
            plan.note(
                "duplicate_reference_schematic",
                f"{count} symbols are called {reference}.",
                reference=reference,
            )
    paths: dict[str, int] = {}
    for c in components:
        for p in c.paths:
            paths[p] = paths.get(p, 0) + 1
    for path, count in paths.items():
        if count > 1:
            plan.note("duplicate_symbol_path", f"{count} symbols have the path {path}.")
    names: dict[str, int] = {}
    for node in footprints:
        names[reference_of(node)] = names.get(reference_of(node), 0) + 1
    for reference, count in names.items():
        if count > 1 and reference:
            plan.note(
                "duplicate_reference_board",
                f"{count} footprints are called {reference}.",
                reference=reference,
            )


def _routed(joined: Joined, pads: Sequence[PlacedPad], index: int) -> bool:
    return any(p for p in pads if _index(p) == index and joined.to(p))


def _index(pad: PlacedPad) -> int:
    return list(pad.footprint.find_all("pad")).index(pad.node)


def _plan_update(
    plan: SyncPlan,
    edit: BoardEdit,
    update: _Update,
    entry: dict[str, Any],
    joined: Joined,
    held: set[str],
    copper: Sequence[str],
) -> None:
    node, component, options = update.footprint, update.component, plan.options
    reference = reference_of(node)
    probe = node.copy()
    if update.exchange is not None and update.library is not None:
        plan_exchange(edit, probe, update.library, update.exchange.lib_id).apply()
    elif update.lib_id is not None:
        probe.set(0, update.lib_id)
    fields = _wanted_fields(probe, component, options)
    nets = _wanted_nets(probe, component)
    facts = read_footprint(node)
    flags = {
        name: getattr(component, name)
        for name in ("dnp", "exclude_from_bom")
        if facts["attributes"][name] != getattr(component, name)
    }
    link = [
        text if text else old
        for text, old in zip(_link(component), facts["symbol_link"], strict=True)
    ]
    relink = link != facts["symbol_link"]
    pads = pads_of(node, copper)
    pad_list = list(probe.find_all("pad"))
    for i, net in nets.items():
        number = pad_list[i].get(0) or ""
        old = net_name(pad_list[i]) or ""
        plan.counters["pads_reassigned" if net else "pads_cleared"] += 1
        routed = update.exchange is None and old and _routed(joined, pads, i)
        if routed and not options.allow_routed_pad_changes:
            plan.note(
                "routed_pad_net_change",
                f"Pad {number} of {reference} would change from {old} to {net or 'no net'}, "
                "and copper is connected to it.",
                reference=reference,
            )
    numbers = {p.get(0) for p in pad_list}
    for pin, net in component.pins.items():
        if net and pin not in numbers:
            plan.unmatched_pads.append({"reference": component.reference, "pin": pin, "net": net})
    if not (fields or nets or flags or relink or update.exchange or update.lib_id):
        return
    if edit.live:
        _match(probe, component, options, lambda name, pad=False: build("net", 0, name))
        if lost := lost_by_api(probe, edit.version):
            plan.note(
                "api_unrepresentable_footprint",
                f"KiCad's API would lose {lost} from {reference}. Close the board to sync it.",
                reference=reference,
            )
    plan._updates.append(update)
    uuid = item_id(node) or ""
    if reference != component.reference:
        plan.counters["footprints_renamed"] += 1
        plan.changes.append(
            {"kind": "rename", "uuid": uuid, "from": reference, "to": component.reference}
        )
    if "replace" in entry:
        plan.counters["footprints_replaced"] += 1
        plan.changes.append(
            {
                "kind": "replace",
                "uuid": uuid,
                "reference": component.reference,
                "old_footprint_id": entry["replace"]["from"],
                "new_footprint_id": entry["replace"]["to"],
            }
        )
    changed = sorted(n for n in fields if n != "Reference")
    if changed or nets or flags or relink or update.lib_id:
        plan.counters["footprints_updated"] += 1
        plan.changes.append(
            {
                "kind": "update",
                "uuid": uuid,
                "reference": component.reference,
                "fields": {n: (f or {}).get("value") for n, f in fields.items() if n in changed},
                "attributes": flags,
                "symbol_link": relink,
                "footprint_id": update.lib_id,
                "pad_nets": {pad_list[i].get(0) or "": net for i, net in nets.items()},
                "position": {"x": facts["position"][0], "y": facts["position"][1]},
                "rotation": facts["rotation"],
                "layer": facts["layer"],
                "locked": facts["locked"],
            }
        )


def _plan_adds(
    plan: SyncPlan,
    edit: BoardEdit,
    components: list[Component],
    taken: set[str],
    library: Callable[..., Node | None],
) -> None:
    board = edit.board
    box = Box.union(item_box(n) for n in board.items())
    x, y = (box.x_max + STAGING_MM, box.y_min + STAGING_MM) if box else (10.0, 10.0)
    row = 0
    for component in sorted(components, key=lambda c: natural_key(c.reference)):
        if component.reference in taken:
            continue
        if component.exclude_from_board:
            plan.counters["skipped_by_flag"] += 1
            plan.note(
                "excluded_from_board",
                f"{component.reference} is excluded from the board.",
                reference=component.reference,
            )
            continue
        if not component.footprint:
            plan.counters["unassigned_footprint"] += 1
            plan.unassigned_footprints.append(
                {"reference": component.reference, "value": component.value}
            )
            continue
        found = library(component.footprint, component.reference, adding=True)
        if found is None:
            continue
        numbers = {p.get(0) for p in found.find_all("pad")}
        if missing := [pin for pin, net in component.pins.items() if net and pin not in numbers]:
            plan.note(
                "footprint_pad_missing",
                f"{component.footprint} has no pad {', '.join(missing)}, which "
                f"{component.reference} connects.",
                reference=component.reference,
                footprint_id=component.footprint,
            )
            continue
        at = (x, y + row * STAGING_MM)
        row += 1
        plan._adds.append((component, found, at))
        plan.counters["footprints_added"] += 1
        plan.changes.append(
            {
                "kind": "add",
                "reference": component.reference,
                "value": component.value,
                "footprint_id": component.footprint,
                "symbol_path": component.path,
                "dnp": component.dnp,
                "pad_nets": {pin: net for pin, net in component.pins.items() if net},
                "position": {"x": at[0], "y": at[1]},
            }
        )


def _plan_deletes(
    plan: SyncPlan,
    footprints: list[Node],
    matched: dict[int, Component],
    by_uuid: dict[str, Component],
    joined: Joined,
    copper: Sequence[str],
    options: SyncOptions,
) -> None:
    for node in footprints:
        if id(node) in matched:
            continue
        reference = reference_of(node)
        facts = read_footprint(node)
        if facts["attributes"]["board_only"] or not options.delete_unused_footprints:
            plan.counters["board_only_preserved"] += 1
            continue
        if is_locked(node):
            plan.counters["board_only_preserved"] += 1
            plan.note(
                "locked_item_kept",
                f"{reference} has no symbol but is locked, so it was kept.",
                reference=reference,
            )
            continue
        path = node.value_of("path") or ""
        if path and path.rsplit("/", 1)[-1] in by_uuid:
            plan.counters["board_only_preserved"] += 1
            continue
        routed = [p.number for p in pads_of(node, copper) if joined.to(p)]
        if routed and not options.allow_routed_pad_changes:
            plan.note(
                "routed_pad_removed",
                f"Deleting {reference} would leave copper on its pads {', '.join(routed)}.",
                reference=reference,
            )
        plan._deletes.append(node)
        plan.counters["footprints_deleted"] += 1
        plan.changes.append(
            {
                "kind": "delete",
                "uuid": item_id(node) or "",
                "reference": reference,
                "footprint_id": node.get(0) or "",
                "position": {"x": facts["position"][0], "y": facts["position"][1]},
                "layer": facts["layer"],
            }
        )


# For tools --------------------------------------------------------------------------------------


def sync_file(
    ctx: ToolContext, raw: str, suffix: str, field: str, *, must_exist: bool = True
) -> Path:
    """The canonical path of a schematic or board argument of a sync."""
    path = resolve_path(raw, ctx.settings)
    if path.suffix != suffix:
        raise OkmError(
            ErrorKind.INVALID_ARGUMENT,
            f"Expected a {suffix} file.",
            field=field,
            reason="unsupported_extension",
        )
    if must_exist and not path.is_file():
        raise OkmError(
            ErrorKind.NOT_FOUND,
            f"There is no file {path}.",
            what=field,
            name=str(path),
            field=field,
        )
    return path


def library_footprint(libs: Libraries, lib_id: str) -> tuple[Node, str]:
    """A library footprint and the hash of its file."""
    path = libs.footprint_file(lib_id)
    root = parse_file(path).root
    if root.head not in ("footprint", "module"):
        raise OkmError(
            ErrorKind.INVALID_ARGUMENT,
            f"{path.name} is not a footprint.",
            field="footprint",
            reason="wrong_file_type",
        )
    return root, hashlib.sha256(path.read_bytes()).hexdigest()


async def library_loader(ctx: ToolContext, board: Path) -> Loader:
    """Library footprints as the board's project sees them."""
    libs = await board_libraries(ctx, board)
    return lambda lib_id: library_footprint(libs, lib_id)


async def schematic_side(ctx: ToolContext, schematic: str) -> SchematicNetlist:
    """The netlist of the root schematic argument of a sync."""
    path = sync_file(ctx, schematic, ".kicad_sch", "schematic")
    return await read_schematic_netlist(ctx.kicad.cli_runner(), path)


class _DryRunError(Exception):
    """Leaves the board edit of a plan without changing anything."""


async def plan_board_sync(
    ctx: ToolContext, schematic: str, board: str, options: SyncOptions | None = None
) -> SyncPlan:
    """The dry run of update_pcb_from_schematic, for other tools such as check_pcb_readiness.

    The board is read where it is authoritative (live or file); nothing is changed. Raises as the
    tool does: ``not_found``, ``external_tool_failed`` and the board access errors.
    """
    netlist = await schematic_side(ctx, schematic)
    load = await library_loader(ctx, sync_file(ctx, board, ".kicad_pcb", "board"))
    found: list[SyncPlan] = []

    def run(edit: BoardEdit) -> None:
        found.append(plan_sync(edit, netlist, load, options or SyncOptions()))
        raise _DryRunError

    with contextlib.suppress(_DryRunError):
        await edit_board(ctx, board, run, operation="update_pcb_from_schematic")
    return found[0]
