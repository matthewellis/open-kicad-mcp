# SPDX-License-Identifier: Apache-2.0
"""The copper kinds in a running KiCad."""

from __future__ import annotations

from pathlib import Path

import pytest

from open_kicad_mcp.kicad.board import BoardEdit, edit_board, facts_of
from open_kicad_mcp.kicad.sexpr import Node
from tests.kicad.board_fakes import context
from tests.kicad.test_routing import ITEMS, PADSTACK, make, wanted


@pytest.mark.kicad
async def test_live_items(live_r2: Path) -> None:
    """KiCad 9 and 10 take and return every kind, and change it in place."""
    ctx = context(live_r2.parent)
    items = [(kind, {**facts, "net": facts["net"] and "GND"}) for kind, facts in ITEMS]
    made = await edit_board(ctx, str(live_r2), lambda e: make(e, items), operation="make")
    for (_, facts), node in zip(items, made.value, strict=True):
        assert wanted(facts, made.item(node)) == facts

    def change(edit: BoardEdit) -> Node:
        track = edit.board.item(made.value[0].value_of("uuid") or "")
        assert track is not None
        edit.update(track, {"width": 0.5, "layer": "F.Cu"})
        via = edit.board.item(made.value[3].value_of("uuid") or "")
        assert via is not None
        edit.update(via, {"position": (7.0, 7.0)})
        return via

    changed = await edit_board(ctx, str(live_r2), change, operation="change")
    facts = facts_of(changed.item(changed.value))
    assert (facts["position"], facts["padstack"]) == ((7.0, 7.0), PADSTACK)
