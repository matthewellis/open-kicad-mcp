# SPDX-License-Identifier: Apache-2.0
"""The nets of a design, from kicad-cli's netlist or from our own trace (A-SCH-53).

Membership and net names come from one source. Labels and pin positions always come from the
files, because the netlist has neither.
"""

from __future__ import annotations

from collections import Counter, OrderedDict, defaultdict
from collections.abc import Iterator
from dataclasses import dataclass, field
from functools import cached_property
from typing import Literal, TypeAlias

from ...errors import ErrorKind, OkmError
from ..cli import CliRunner
from ..libraries import nearest
from ..netlist import Netlist, NetNode, export_netlist, natural_key
from ..safety import current_revision
from .connectivity import Group, Label, NetName, Pin
from .design import DesignTrace, SheetPart, TracedNet
from .hierarchy import Hierarchy, SheetInstance
from .symbols import stacked_numbers

Source: TypeAlias = Literal["netlist", "file_trace"]
_CACHE_SIZE = 8


@dataclass(frozen=True)
class NetPin:
    """A component pin on a net. ``sheet`` and ``pin`` are None when the files do not show it."""

    reference: str
    number: str
    name: str
    type: str
    sheet: SheetInstance | None
    pin: Pin | None

    @property
    def unit(self) -> int | None:
        return self.pin.symbol.unit if self.pin else None


@dataclass(eq=False)
class NetView:
    name: str
    #: False when KiCad makes the name up because nothing names the net.
    named: bool
    #: False for a lone pin without a name, which is on no net as far as a reader is concerned.
    connected: bool
    pins: list[NetPin] = field(default_factory=list[NetPin])
    #: What is drawn of the net, per use of a sheet.
    parts: list[SheetPart] = field(default_factory=list[SheetPart])

    @property
    def tags(self) -> list[tuple[SheetInstance, NetName]]:
        """The labels and power symbols that name the net, with their sheets."""
        return [(p.sheet, name) for p in self.parts for name in p.group.names if is_tag(name)]

    @cached_property
    def texts(self) -> list[str]:
        return sorted({name.text for _, name in self.tags})


def is_tag(name: NetName) -> bool:
    """False for the name that an invisible power pin of a component gives its net."""
    return isinstance(name.item, Label) or name.item.symbol.is_power


class DesignNets:
    """Every net of a design that has a pin or a name."""

    def __init__(self, trace: DesignTrace, netlist: Netlist | None = None) -> None:
        self.trace = trace
        self.netlist = netlist
        self.source: Source = "file_trace" if netlist is None else "netlist"
        #: True when the trace joins pins that KiCad keeps apart, so labels may be misplaced.
        self.differs = False
        self._view_of: dict[int, NetView] = {}
        self._on: dict[tuple[str, str], list[NetView]] = defaultdict(list)
        self.nets = self._from_trace() if netlist is None else self._from_netlist(netlist)
        for net in self.nets:
            for pin in net.pins:
                self._on[(pin.reference, pin.number)].append(net)

    def of_group(self, sheet: SheetInstance, group: Group | None) -> NetView | None:
        """The net of a group on one sheet, in one use of that sheet."""
        return None if group is None else self._view_of.get(id(self.trace.net_of(sheet, group)))

    def of_pin(self, reference: str, number: str) -> list[NetView]:
        """Normally one net. A pin that several units share can be on one net per unit."""
        return list(self._on.get((reference, number), ()))

    def resolve(self, text: str) -> NetView:
        """The net with this full name, else the only one that a label or last name part fits."""
        exact = [net for net in self.nets if net.name == text]
        found = exact or [
            net
            for net in self.nets
            if net.named and (text in net.texts or net.name.endswith(f"/{text}"))
        ]
        if len(found) == 1:
            return found[0]
        if found:
            raise OkmError(
                ErrorKind.AMBIGUOUS_TARGET,
                f"{len(found)} nets are called {text!r}. Give a full name.",
                what="net",
                candidates=sorted(net.name for net in found),
            )
        known = {net.name for net in self.nets if net.named} | {
            t for n in self.nets for t in n.texts
        }
        raise OkmError(
            ErrorKind.NOT_FOUND,
            f"No net is called {text!r}.",
            what="net",
            candidates=nearest(text, sorted(known)),
        )

    def _from_trace(self) -> list[NetView]:
        views: list[NetView] = []
        for net in self.trace.nets:
            pins: dict[tuple[str, str], NetPin] = {}
            for (reference, number), sheet, pin in self._traced_pins(net):
                entry = NetPin(reference, number, pin.pin.name, pin.pin.type, sheet, pin)
                pins.setdefault((reference, number), entry)
            if pins or net.named:
                view = NetView(net.name, net.named, net.named or len(pins) > 1)
                view.pins = sorted(pins.values(), key=_pin_order)
                view.parts = net.parts
                self._view_of[id(net)] = view
                views.append(view)
        return sorted(views, key=lambda v: v.name)

    def _from_netlist(self, netlist: Netlist) -> list[NetView]:
        views = {
            net.name: NetView(net.name, net.named, not net.unconnected) for net in netlist.nets
        }
        drawn: dict[tuple[str, str], list[tuple[NetView, SheetInstance, Pin]]] = defaultdict(list)
        for traced in self.trace.nets:
            pins = list(self._traced_pins(traced))
            found: Counter[str] = Counter()
            certain: set[str] = set()
            for key in {key for key, _, _ in pins}:
                names = [n.name for n in netlist.nets_of(*key)]
                found.update(names)
                certain.update(names if len(names) == 1 else ())
            self.differs = self.differs or len(certain) > 1
            if found:
                name = max(found, key=lambda n: (found[n], n == traced.name, n))
            elif traced.named:
                # Nothing but labels: either part of a net that a bus carries, or without pins.
                name = traced.name
            else:
                continue
            view = views.setdefault(name, NetView(name, True, True))
            view.parts.extend(traced.parts)
            self._view_of[id(traced)] = view
            for key, sheet, pin in pins:
                drawn[key].append((view, sheet, pin))
        sheets = {i.uuid_path: i for i in self.trace.hierarchy.instances}
        for net in netlist.nets:
            view = views[net.name]
            view.pins = [
                self._placed(node, view, drawn, netlist, sheets)
                for node in sorted(net.nodes, key=lambda n: (n.reference, n.pin))
            ]
            view.pins.sort(key=_pin_order)
        return sorted(views.values(), key=lambda v: v.name)

    def _placed(
        self,
        node: NetNode,
        view: NetView,
        drawn: dict[tuple[str, str], list[tuple[NetView, SheetInstance, Pin]]],
        netlist: Netlist,
        sheets: dict[str, SheetInstance],
    ) -> NetPin:
        places = drawn.get((node.reference, node.pin), [])
        place = next((p for p in places if p[0] is view), places[0] if places else None)
        sheet, pin = (place[1], place[2]) if place else (None, None)
        if sheet is None and (component := netlist.by_reference.get(node.reference)):
            root = self.trace.hierarchy.instances[0].uuid_path
            sheet = sheets.get(root + component.sheet_uuid_path)
        return NetPin(node.reference, node.pin, node.name, node.type, sheet, pin)

    def _traced_pins(self, net: TracedNet) -> Iterator[tuple[tuple[str, str], SheetInstance, Pin]]:
        for sheet, pin in net.pins:
            reference = self.trace.reference(sheet, pin)
            numbers = stacked_numbers(pin.pin.number)
            if self.netlist and self.netlist.net_of(reference, pin.pin.number):
                numbers = (pin.pin.number,)  # KiCad 9 does not expand stacked numbers
            for number in numbers:
                yield (reference, number), sheet, pin


def _pin_order(pin: NetPin) -> tuple[object, ...]:
    return natural_key(pin.reference), natural_key(pin.number)


_cache: OrderedDict[tuple[object, ...], Netlist] = OrderedDict()


async def read_netlist(runner: CliRunner, version: str | None, design: Hierarchy) -> Netlist:
    """KiCad's netlist of exactly the files in ``design``, kept while none of them changes.

    Raises ``conflict`` when a file changed since ``design`` was read.
    """
    project = design.project_file
    before = {**design.revisions}
    if project is not None:
        before[str(project)] = current_revision(project) or ""
    key = (runner.path, version, str(design.root.path), tuple(sorted(before.items())))
    if key in _cache:
        _cache.move_to_end(key)
        return _cache[key]
    netlist = await export_netlist(runner, design.root.path)
    files = [*design.files, *([project] if project else [])]
    changed = [str(p) for p in files if (current_revision(p) or "") != before[str(p)]]
    if changed:
        raise OkmError(
            ErrorKind.CONFLICT,
            "The schematic changed while it was read. Try again.",
            reason="revision_mismatch",
            paths=changed,
        )
    _cache[key] = netlist
    if len(_cache) > _CACHE_SIZE:
        _cache.popitem(last=False)
    return netlist
