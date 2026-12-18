# SPDX-License-Identifier: Apache-2.0
"""Connectivity of a whole design, traced from its files (A-SCH-52)."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Hashable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, cast

from ..netlist import natural_key
from .connectivity import (
    GLOBAL_SOURCES,
    NAME_PRIORITY,
    DisjointSet,
    Group,
    NetName,
    Pin,
    SheetGraph,
)
from .hierarchy import Hierarchy, SheetInstance, load_project


@dataclass(frozen=True, eq=False)
class SheetPart:
    """The part of a net that is drawn in one use of a sheet."""

    sheet: SheetInstance
    group: Group


@dataclass(eq=False)
class TracedNet:
    parts: list[SheetPart] = field(default_factory=list[SheetPart])
    #: KiCad's full name, or one in its style when nothing names the net.
    name: str = ""
    named: bool = False

    @property
    def pins(self) -> list[tuple[SheetInstance, Pin]]:
        return [(p.sheet, pin) for p in self.parts for pin in p.group.component_pins]


def project_variables(hierarchy: Hierarchy) -> dict[str, str]:
    """The project's text variables, which names on the sheets may use."""
    variables: Any = load_project(hierarchy.project_file).get("text_variables")
    if not isinstance(variables, dict):
        return {}
    return {k: v for k, v in cast("dict[str, Any]", variables).items() if isinstance(v, str)}


class DesignTrace:
    """One graph per sheet file, joined across every use of every sheet.

    Connections made through a bus between sheets are not followed; ``untraced_buses`` is true
    when the design has any, and the result may then be missing connections.
    """

    def __init__(self, hierarchy: Hierarchy) -> None:
        self.hierarchy = hierarchy
        variables = project_variables(hierarchy)
        self.graphs: dict[Path, SheetGraph] = {
            path: SheetGraph(file.root, variables) for path, file in hierarchy.files.items()
        }
        self.nets: list[TracedNet] = self._join()
        self._net_of = {
            (part.sheet.uuid_path, id(part.group)): net for net in self.nets for part in net.parts
        }

    @property
    def untraced_buses(self) -> bool:
        return any(
            any(p.is_bus for p in g.sheet_pins)
            or any(label.is_bus and label.type != "local" for label in g.labels)
            for g in self.graphs.values()
        )

    def net_of(self, sheet: SheetInstance, group: Group) -> TracedNet:
        return self._net_of[(sheet.uuid_path, id(group))]

    def reference(self, sheet: SheetInstance, pin: Pin) -> str:
        return pin.symbol.reference(self.hierarchy.project_name, sheet.uuid_path)

    def _join(self) -> list[TracedNet]:
        parts = [
            SheetPart(sheet, group)
            for sheet in self.hierarchy.instances
            for group in self.graphs[sheet.path].groups
        ]
        # Parts that share a key are one net.
        keys: dict[Hashable, list[int]] = defaultdict(list)
        pins_named: dict[tuple[str, str], list[int]] = defaultdict(list)
        for i, (sheet, group) in enumerate((p.sheet, p.group) for p in parts):
            for name in group.names:
                if name.source in GLOBAL_SOURCES:
                    keys[name.text].append(i)
                elif name.source == "hierarchical_label":
                    keys[(sheet.uuid_path, name.text)].append(i)
            for pin in group.sheet_pins:
                keys[(f"{sheet.uuid_path}/{pin.box_uuid}", pin.name)].append(i)
                pins_named[(sheet.uuid_path, pin.name)].append(i)
        # KiCad also joins a sheet pin to a net on its sheet where the pin's name stands beside a
        # stronger one, but not when that name is the strongest anywhere on the sheet.
        for i, part in enumerate(parts):
            pieces = part.group.pieces
            for text in part.group.texts - {piece.name for piece in pieces}:
                key = (part.sheet.uuid_path, text)
                if key in pins_named:
                    keys[(*key, "second name")].extend([i, *pins_named[key]])
        joined = DisjointSet(len(parts))
        for members in keys.values():
            for other in members[1:]:
                joined.union(members[0], other)
        nets: list[TracedNet] = []
        for members in joined.classes():
            net = TracedNet([parts[i] for i in members])
            self._name(net)
            nets.append(net)
        return nets

    def _name(self, net: TracedNet) -> None:
        found = [(part.sheet, name) for part in net.parts for name in part.group.names]
        # A sheet pin names the net only when nothing else does.
        fallback = [
            part.sheet.sheet_path + pin.name for part in net.parts for pin in part.group.sheet_pins
        ]
        if found or fallback:
            net.named = True
            net.name = full_name(*min(found, key=_strength)) if found else min(fallback)
            return
        pins = [(self.reference(sheet, pin), pin.pin) for sheet, pin in net.pins]
        if not pins:
            return
        reference, pin = min(pins, key=lambda p: (natural_key(p[0]), natural_key(p[1].number)))
        kind = "Net" if len({(r, p.number) for r, p in pins}) > 1 else "unconnected"
        middle = f"{reference}-{pin.name}" if pin.name else reference
        net.name = f"{kind}-({middle}-Pad{pin.number})"


def full_name(sheet: SheetInstance, name: NetName) -> str:
    """Global names stand alone; the others start with the path of their sheet."""
    return name.text if name.source in GLOBAL_SOURCES else sheet.sheet_path + name.text


def _strength(named: tuple[SheetInstance, NetName]) -> tuple[Any, ...]:
    sheet, name = named
    # Between equals, the sheet nearest the root wins.
    depth = sheet.uuid_path.count("/")
    return (NAME_PRIORITY.index(name.source), depth, full_name(sheet, name))
