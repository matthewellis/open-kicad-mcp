# SPDX-License-Identifier: Apache-2.0
"""Checks a KiCad 10 design variant before an export uses it (E-EXT-V, A-SCH-71)."""

from __future__ import annotations

from pathlib import Path
from xml.etree import ElementTree

from open_kicad_mcp.errors import ErrorKind, OkmError
from open_kicad_mcp.kicad.schematic import Hierarchy
from open_kicad_mcp.kicad.schematic.hierarchy import load_project, node_property
from open_kicad_mcp.kicad.schematic.instances import instance_entries
from open_kicad_mcp.kicad.schematic.variants import clause_problems, registered, resolve


def require_registered(name: str, project_file: Path | None) -> None:
    """kicad-cli exports the base design for a name it does not know, so refuse it here."""
    names = [variant.name for variant in registered(load_project(project_file))]
    if name not in names:
        raise OkmError(
            ErrorKind.INVALID_ARGUMENT,
            f"The project has no variant named {name!r}.",
            field="variant",
            reason="unknown_variant",
            registered=names,
        )


def require_trustworthy(name: str, design: Hierarchy) -> None:
    """Refuse variant data that KiCad and a reader could understand differently."""
    reasons = [
        f"{node_property(item, 'Reference') or 'a sheet'} on {use.sheet_path} {problem}"
        for use in design.instances
        for item in (*use.root.find_all("symbol"), *use.root.find_all("sheet"))
        for path, entry in instance_entries(item, design.project_name)
        if path == use.uuid_path
        for problem in clause_problems(entry, name)
    ]
    if not reasons:
        _, found = resolve(design, name)
        reasons = [problem.message for problem in found]
    if reasons:
        raise OkmError(
            ErrorKind.PLAN_BLOCKED,
            f"The data of variant {name!r} cannot be trusted.",
            reason="variant_data",
            reasons=reasons,
        )


def apply_variant(netlist: bytes, name: str) -> bytes:
    """Merge a variant into the parts of a kicadxml netlist.

    KiCad 10 leaves the base values in place and lists what each variant changes beside them.
    """
    root = ElementTree.fromstring(netlist)
    for part in root.iterfind("components/comp"):
        for clause in part.iterfind("variants/variant"):
            if clause.get("name") != name:
                continue
            for change in clause.iterfind("property"):
                for old in part.findall("property"):
                    if old.get("name") == change.get("name"):
                        part.remove(old)
                if change.get("value") != "0":
                    part.append(change)
            for change in clause.iterfind("fields/field"):
                _set_field(part, change.get("name", ""), change.text)
    return ElementTree.tostring(root)


def _set_field(part: ElementTree.Element, name: str, text: str | None) -> None:
    if name in ("Value", "Footprint"):
        target = part.find(name.lower())
        if target is None:
            target = ElementTree.SubElement(part, name.lower())
        target.text = text
    for field in part.iterfind("fields/field"):
        if field.get("name") == name:
            field.text = text
