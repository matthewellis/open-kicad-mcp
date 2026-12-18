# SPDX-License-Identifier: Apache-2.0
"""Fields of placed symbols, for the two tools that write them."""

from __future__ import annotations

from open_kicad_mcp.errors import ErrorKind, OkmError
from open_kicad_mcp.kicad.schematic import Hierarchy
from open_kicad_mcp.kicad.schematic.embedding import property_name
from open_kicad_mcp.kicad.sexpr import Node
from open_kicad_mcp.server import ToolContext


def properties_named(symbol: Node, name: str) -> list[Node]:
    return [p for p in symbol.find_all("property") if property_name(p) == name]


def property_text(node: Node) -> str:
    return node.get(_value_index(node)) or ""


def set_property_text(node: Node, text: str) -> None:
    node.set(_value_index(node), text)


def _value_index(node: Node) -> int:
    """After the name, which ``private`` can precede."""
    name = property_name(node)
    return next((i for i, a in enumerate(node.atoms()) if a.value == name), 0) + 1


def symbols_by_uuid(sheet: Node) -> dict[str, Node]:
    """The placed symbols. A UUID that two of them share names neither, so it is refused."""
    found: dict[str, Node] = {}
    for symbol in sheet.find_all("symbol"):
        uuid = symbol.value_of("uuid") or ""
        if uuid and uuid in found:
            raise OkmError(
                ErrorKind.STALE_TARGET,
                f"Two symbols have the UUID {uuid}. Nothing was written.",
                reason="duplicate_uuid",
                target=uuid,
            )
        found[uuid] = symbol
    return found


def warn_partial(hierarchy: Hierarchy, ctx: ToolContext) -> None:
    for problem in hierarchy.problems:
        ctx.warn("incomplete_design", problem.message)
