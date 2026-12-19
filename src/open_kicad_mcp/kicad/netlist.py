# SPDX-License-Identifier: Apache-2.0
"""Design-wide netlist of a saved schematic, exported by kicad-cli (A-EXP-07).

The kicadxml format is used because KiCad's own netlist format leaves out parts that are
excluded from the board.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Mapping
from dataclasses import asdict, dataclass, field
from functools import cached_property
from pathlib import Path
from typing import Any
from xml.etree import ElementTree

from ..errors import ErrorKind, OkmError
from .cli import CliProbe, CliResult, CliRunner, Output
from .export import explain_newer_format

# KiCad adds "_1" and so on when two nets would get the same name.
_GENERATED = re.compile(r"(Net|unconnected)-\(.*\)(_\d+)?", re.DOTALL)
_NO_CONNECT = "+no_connect"


@dataclass(frozen=True)
class NetNode:
    """One pin on a net. ``no_connect`` means a no-connect flag sits on the pin."""

    reference: str
    pin: str
    name: str
    type: str
    no_connect: bool = False


@dataclass(frozen=True)
class Net:
    """``code`` changes between exports, so never use it to identify a net."""

    code: str
    name: str
    nodes: tuple[NetNode, ...]

    @property
    def named(self) -> bool:
        """False when KiCad made the name up because no label or power symbol gives one."""
        return _GENERATED.fullmatch(self.name) is None

    @property
    def unconnected(self) -> bool:
        """True for the net KiCad makes for a pin that is joined to nothing."""
        return not self.named and self.name.startswith("unconnected-")


@dataclass(frozen=True)
class LibraryPin:
    number: str
    name: str
    type: str


@dataclass(frozen=True)
class NetlistComponent:
    """One part. A multi-unit part appears once, with one UUID per placed unit."""

    reference: str
    value: str
    footprint: str
    lib_id: str
    #: Sheet names, ``/`` for the root and ``/Power/Filter/`` for a sub-sheet.
    sheet_path: str
    #: UUIDs of the sheet boxes below the root, ``""`` for the root and ``/<box>/<box>`` below it.
    sheet_uuid_path: str
    uuids: tuple[str, ...]
    dnp: bool = False
    exclude_from_bom: bool = False
    exclude_from_board: bool = False
    fields: Mapping[str, str] = field(default_factory=dict[str, str])
    #: Every pin of the library symbol, including those of units that are not placed.
    pins: tuple[LibraryPin, ...] = ()


@dataclass(frozen=True)
class Netlist:
    """Components in natural reference order, nets by name, nodes by reference and pin.

    Power symbols are not components, and a net that reaches no component pin is not listed.
    """

    components: tuple[NetlistComponent, ...]
    nets: tuple[Net, ...]
    tool: str = ""
    warnings: tuple[dict[str, Any], ...] = ()

    @cached_property
    def by_reference(self) -> dict[str, NetlistComponent]:
        return {c.reference: c for c in self.components}

    @cached_property
    def by_name(self) -> dict[str, Net]:
        return {n.name: n for n in self.nets}

    @cached_property
    def _by_pin(self) -> dict[tuple[str, str], list[Net]]:
        found: dict[tuple[str, str], list[Net]] = {}
        for net in self.nets:
            for node in net.nodes:
                found.setdefault((node.reference, node.pin), []).append(net)
        return found

    def nets_of(self, reference: str, pin: str) -> list[Net]:
        """Normally one net. A pin shared by several placed units can be on one net per unit."""
        return list(self._by_pin.get((reference, pin), ()))

    def net_of(self, reference: str, pin: str) -> Net | None:
        nets = self._by_pin.get((reference, pin))
        return nets[0] if nets else None

    @cached_property
    def sha256(self) -> str:
        """Hash of the components and nets. Net codes do not count."""
        body = {
            "components": [asdict(c) for c in self.components],
            "nets": [[n.name, [asdict(node) for node in n.nodes]] for n in self.nets],
        }
        text = json.dumps(body, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
        return hashlib.sha256(text.encode("utf-8", "surrogatepass")).hexdigest()


def natural_key(text: str) -> tuple[tuple[int, int, str], ...]:
    """Sort key that puts R2 before R10."""
    return tuple(
        (0, int(part), "") if part.isascii() and part.isdigit() else (1, 0, part)
        for part in re.split(r"([0-9]+)", text)
        if part
    )


async def export_netlist(
    runner: CliRunner, root_schematic: Path, *, timeout_s: float | None = None
) -> Netlist:
    """Export and parse the netlist of a root schematic. Nothing is written beside it."""
    result = await run_netlist_export(runner, root_schematic, timeout_s=timeout_s)
    return parse_netlist(result.contents[NETLIST_OUTPUT], warnings=result.warnings)


NETLIST_OUTPUT = "netlist.xml"


async def run_netlist_export(
    runner: CliRunner, root_schematic: Path, *, timeout_s: float | None = None
) -> CliResult:
    """kicad-cli's XML netlist of a root schematic, as ``NETLIST_OUTPUT``."""
    try:
        return await runner.run(
            [
                "sch", "export", "netlist", "--format", "kicadxml",
                "-o", Output(NETLIST_OUTPUT), root_schematic,
            ],
            timeout_s=timeout_s,
        )  # fmt: skip
    except OkmError as exc:
        # A schematic from a later KiCad only gives "Failed to load schematic".
        await explain_newer_format(exc, root_schematic, CliProbe(runner.path))
        raise


def parse_netlist(data: bytes | str, *, warnings: tuple[dict[str, Any], ...] = ()) -> Netlist:
    try:
        root = ElementTree.fromstring(data)
    except (ElementTree.ParseError, ValueError) as exc:
        raise _unreadable(str(exc)) from exc
    components, nets = root.find("components"), root.find("nets")
    if root.tag != "export" or components is None or nets is None:
        raise _unreadable("it has no components or nets section")
    parts = {
        (part.get("lib", ""), part.get("part", "")): tuple(
            LibraryPin(p.get("num", ""), _text(p.get("name", "")), p.get("type", ""))
            for p in part.iterfind("pins/pin")
        )
        for part in root.iterfind("libparts/libpart")
    }
    parsed = sorted(
        (_component(c, parts) for c in components.iterfind("comp")),
        key=lambda c: natural_key(c.reference),
    )
    names = {(c.reference, p.number): p.name for c in parsed for p in c.pins}
    # KiCad 10 writes pin names in nets as NAME_<number>, KiCad 9 as they are.
    plain = any(
        node.get("pinfunction", "") == names.get((node.get("ref", ""), node.get("pin", "")))
        for node in nets.iterfind("net/node")
        if node.get("pinfunction")
    )
    return Netlist(
        components=tuple(parsed),
        nets=tuple(sorted((_net(n, plain) for n in nets.iterfind("net")), key=lambda n: n.name)),
        tool=root.findtext("design/tool") or "",
        warnings=warnings,
    )


def _component(
    comp: ElementTree.Element, parts: dict[tuple[str, str], tuple[LibraryPin, ...]]
) -> NetlistComponent:
    source, sheet = comp.find("libsource"), comp.find("sheetpath")
    library = "" if source is None else source.get("lib", "")
    part = "" if source is None else source.get("part", "")
    flags = {p.get("name") for p in comp.iterfind("property")}
    return NetlistComponent(
        reference=comp.get("ref", ""),
        value=_text(comp.findtext("value")),
        footprint=_text(comp.findtext("footprint")),
        lib_id=f"{library}:{part}" if library else part,
        sheet_path="/" if sheet is None else sheet.get("names", "/"),
        sheet_uuid_path="" if sheet is None else sheet.get("tstamps", "").rstrip("/"),
        uuids=tuple((comp.findtext("tstamps") or "").split()),
        dnp="dnp" in flags,
        exclude_from_bom="exclude_from_bom" in flags,
        exclude_from_board="exclude_from_board" in flags,
        fields={f.get("name", ""): f.text or "" for f in comp.iterfind("fields/field")},
        pins=parts.get((library, part), ()),
    )


def _net(net: ElementTree.Element, plain_names: bool) -> Net:
    nodes: list[NetNode] = []
    for node in net.iterfind("node"):
        number = node.get("pin", "")
        kind = node.get("pintype", "")
        name = node.get("pinfunction", "")
        nodes.append(
            NetNode(
                reference=node.get("ref", ""),
                pin=number,
                name=_text(name if plain_names else name.removesuffix(f"_{number}")),
                type=kind.removesuffix(_NO_CONNECT),
                no_connect=kind.endswith(_NO_CONNECT),
            )
        )
    nodes.sort(key=lambda n: (natural_key(n.reference), natural_key(n.pin)))
    return Net(net.get("code", ""), net.get("name", ""), tuple(nodes))


def _text(value: str | None) -> str:
    # KiCad writes "~" for an empty value and for a pin without a name.
    return "" if value is None or value == "~" else value


def _unreadable(detail: str) -> OkmError:
    return OkmError(
        ErrorKind.EXTERNAL_TOOL_FAILED,
        f"The kicad-cli netlist is unusable: {detail}",
        reason="unrecognised_report",
        tool="kicad-cli",
    )
