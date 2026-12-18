# SPDX-License-Identifier: Apache-2.0
"""What the exports of a saved board share: layers, variants and the check for unfilled zones."""

from __future__ import annotations

from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from open_kicad_mcp.errors import ErrorKind, OkmError
from open_kicad_mcp.kicad.board.layers import LayerTable, is_copper
from open_kicad_mcp.kicad.cli import CliProbe
from open_kicad_mcp.kicad.export import Options, input_path
from open_kicad_mcp.kicad.sexpr import Node, parse, read_bytes
from open_kicad_mcp.server import ToolContext

from .variants import require_registered


def invalid(field: str, message: str, reason: str, **fields: Any) -> OkmError:
    return OkmError(ErrorKind.INVALID_ARGUMENT, message, field=field, reason=reason, **fields)


@dataclass(frozen=True)
class SavedBoard:
    path: Path
    root: Node

    @property
    def layers(self) -> LayerTable:
        return LayerTable(self.root)

    def in_order(self, names: Sequence[str]) -> list[str]:
        """The given layers without repeats, in the order of the board's layer table."""
        return [layer.name for layer in self.layers if layer.name in names]

    def require_layers(self, names: Sequence[str], field: str = "layers") -> list[str]:
        """E5: every name must be an enabled layer. kicad-cli ignores the ones it does not know."""
        enabled = [layer.name for layer in self.layers]
        if unknown := [name for name in names if name not in enabled]:
            raise invalid(
                field,
                f"The board has no layer {', '.join(unknown)}.",
                "unknown_layer",
                unknown=unknown,
                enabled=enabled,
            )
        return self.in_order(names)


def open_board(raw: str, ctx: ToolContext) -> SavedBoard:
    path = input_path(raw, "board", ".kicad_pcb", ctx.settings)
    root = parse(read_bytes(path), path=path).root
    if root.head != "kicad_pcb":
        raise invalid("board", f"{path.name} is not a KiCad board.", "wrong_file_type")
    return SavedBoard(path, root)


async def use_variant(
    name: str | None, command: str, board: SavedBoard, options: Options, ctx: ToolContext
) -> None:
    if name is None:
        return
    await CliProbe(ctx.kicad.cli_runner().path).require(command, "--variant")
    require_registered(name, board.path.with_suffix(".kicad_pro"))
    options.value("--variant", name, field="variant")


def destination(output: str, variant: str | None) -> str:
    return output.replace("${VARIANT}", variant or "${VARIANT}")


def warn_unfilled_zones(
    board: SavedBoard, layers: Sequence[str], ctx: ToolContext, *, checked: bool
) -> None:
    """KiCad plots a zone that was never filled as bare board, without a word."""
    if checked:
        return
    copper = [name for name in layers if is_copper(name)]
    missing: Counter[tuple[str, str]] = Counter()
    for zone in board.root.find_all("zone"):
        if zone.find("keepout") is not None:
            continue
        filled = {poly.value_of("layer") for poly in zone.find_all("filled_polygon")}
        names = {a.value for n in zone.nodes() if n.head in ("layer", "layers") for a in n.atoms()}
        for layer in copper:
            on_layer = layer in names or "*.Cu" in names
            on_layer |= "F&B.Cu" in names and layer in ("F.Cu", "B.Cu")
            if on_layer and layer not in filled:
                missing[_net(zone), layer] += 1
    if not missing:
        return
    lines = [
        f"{net} on {layer}" + (f" ({count} zones)" if count > 1 else "")
        for (net, layer), count in missing.items()
    ]
    if len(lines) > 10:
        lines = [*lines[:10], f"{len(lines) - 10} more"]
    ctx.warn(
        "zones_not_filled",
        f"These copper zones are not filled in the saved board, so they were exported without "
        f"copper: {', '.join(lines)}. Fill all zones in KiCad and save, then export again. With "
        "KiCad 10, check_zones fills them for the tools that have that option.",
    )


def _net(zone: Node) -> str:
    name = zone.value_of("net_name") or zone.value_of("net") or ""
    return "a zone without a net" if name in ("", "0") else name
