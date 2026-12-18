# SPDX-License-Identifier: Apache-2.0
"""Board layers: canonical names, file ids and the layer checks of pcb.md P10 (A-PCB-06)."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from dataclasses import dataclass

from kipy.proto.board.board_types_pb2 import BoardLayer

from ...errors import ErrorKind, OkmError
from ..sexpr import Node

#: Canonical name -> number in the KiCad 9 and 10 formats, in the order KiCad lists layers.
LAYER_IDS: dict[str, int] = {
    "F.Cu": 0,
    **{f"In{n}.Cu": 2 * n + 2 for n in range(1, 31)},
    "B.Cu": 2,
    "F.Adhes": 9,
    "B.Adhes": 11,
    "F.Paste": 13,
    "B.Paste": 15,
    "F.SilkS": 5,
    "B.SilkS": 7,
    "F.Mask": 1,
    "B.Mask": 3,
    "Dwgs.User": 17,
    "Cmts.User": 19,
    "Eco1.User": 21,
    "Eco2.User": 23,
    "Edge.Cuts": 25,
    "Margin": 27,
    "F.CrtYd": 31,
    "B.CrtYd": 29,
    "F.Fab": 35,
    "B.Fab": 33,
    **{f"User.{n}": 37 + 2 * n for n in range(1, 46)},
}
#: Where KiCad lists each layer.
LAYER_ORDER = {name: i for i, name in enumerate([*LAYER_IDS, "Rescue"])}


def is_copper(layer: str) -> bool:
    return layer.endswith(".Cu")


def is_back(layer: str) -> bool:
    return layer.startswith("B.")


def layer_to_ipc(layer: str) -> BoardLayer.ValueType:
    return BoardLayer.Value("BL_" + layer.replace(".", "_"))


def layer_from_ipc(value: BoardLayer.ValueType) -> str:
    return BoardLayer.Name(value).removeprefix("BL_").replace("_", ".")


@dataclass(frozen=True)
class Layer:
    name: str
    id: int
    type: str
    user_name: str | None = None

    @property
    def display_name(self) -> str:
        return self.user_name or self.name

    @property
    def copper(self) -> bool:
        return is_copper(self.name)


class LayerTable:
    """The enabled layers of one board, in KiCad's order."""

    def __init__(self, root: Node) -> None:
        table = root.find("layers")
        self.layers = [
            Layer(row.get(0) or "", int(row.head), row.get(1) or "", row.get(2))
            for row in (table.nodes() if table is not None else ())
            if row.head.isdigit()
        ]
        self._by_name = {layer.name: layer for layer in self.layers}

    def __iter__(self) -> Iterator[Layer]:
        return iter(self.layers)

    def __contains__(self, name: str) -> bool:
        return name in self._by_name

    def get(self, name: str) -> Layer | None:
        return self._by_name.get(name)

    @property
    def copper(self) -> list[str]:
        return [layer.name for layer in self.layers if layer.copper]

    def resolve(
        self,
        raw: str,
        *,
        allowed: Callable[[str], bool] | None = None,
        field: str = "layer",
    ) -> str:
        """The canonical name of an enabled layer given by its canonical or user name.

        Call this on every layer argument before anything is sent to KiCad: some KiCad builds
        crash on a bad layer.
        """

        def refuse(reason: str, message: str) -> OkmError:
            return OkmError(
                ErrorKind.INVALID_ARGUMENT, message, reason=reason, field=field, value=raw
            )

        name = raw
        if raw not in LAYER_ORDER:
            named = [layer.name for layer in self.layers if layer.user_name == raw]
            if len(named) != 1:
                raise refuse("unknown_layer", f"There is no layer {raw!r}.")
            name = named[0]
        if name not in self._by_name:
            raise refuse("layer_not_enabled", f"Layer {raw} is not enabled on this board.")
        if allowed is not None and not allowed(name):
            raise refuse("layer_not_allowed", f"Layer {raw} cannot be used here.")
        return name
