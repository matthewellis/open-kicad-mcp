# SPDX-License-Identifier: Apache-2.0
"""Reading and changing boards. Start with ``read_board`` and ``edit_board``.

A tool describes its change once, in terms of items and facts::

    def plan(edit: BoardEdit) -> Node:
        layer = edit.board.layers.resolve(args.layer)
        return edit.create("line", {"start": (0, 0), "end": (5, 0), "width": 0.1, "layer": layer})

    result = await edit_board(ctx, args.board, plan, operation="add_line")
    facts_of(result.item(result.value))     # as read back
    Output(..., **result.fields())

``schemas`` holds the shared input and output models. It is not imported here, because it needs
the tool contract and this package is also used below it.
"""

from . import annotations as _annotations  # noqa: F401 - dimensions, barcodes and points
from . import footprints as _footprints  # noqa: F401 - registers the footprint kind
from . import groups as _groups  # noqa: F401 - registers the group kind
from . import images as _images  # noqa: F401 - registers the reference image kind
from . import routing as _routing  # noqa: F401 - registers the track, via and zone kinds
from .access import (
    BoardEdit,
    BoardRead,
    BoardResult,
    BoardRoute,
    LiveBoard,
    board_path,
    edit_board,
    open_live_board,
    prepare_board_file,
    read_board,
    refuse_locked,
    route_board,
)
from .geometry import Box, Point
from .items import (
    GRAPHIC_TYPES,
    Facts,
    ItemKind,
    facts_of,
    is_locked,
    item_id,
    kind_of,
    register_kind,
)
from .layers import LAYER_IDS, LAYER_ORDER, Layer, LayerTable, is_back, is_copper
from .measure import UNMEASURED, footprint_box, item_box
from .model import ORIGINS, BoardDoc
from .outline import Outline, classify_outline

__all__ = [
    "GRAPHIC_TYPES",
    "LAYER_IDS",
    "LAYER_ORDER",
    "ORIGINS",
    "UNMEASURED",
    "BoardDoc",
    "BoardEdit",
    "BoardRead",
    "BoardResult",
    "BoardRoute",
    "Box",
    "Facts",
    "ItemKind",
    "Layer",
    "LayerTable",
    "LiveBoard",
    "Outline",
    "Point",
    "board_path",
    "classify_outline",
    "edit_board",
    "facts_of",
    "footprint_box",
    "is_back",
    "is_copper",
    "is_locked",
    "item_box",
    "item_id",
    "kind_of",
    "open_live_board",
    "prepare_board_file",
    "read_board",
    "refuse_locked",
    "register_kind",
    "route_board",
]
