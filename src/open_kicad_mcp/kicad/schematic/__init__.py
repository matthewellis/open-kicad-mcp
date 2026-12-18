# SPDX-License-Identifier: Apache-2.0
"""Saved schematics: the sheet tree, symbols and their pins, and connectivity.

- ``hierarchy``: the owning project's root and every use of every sheet.
- ``symbols``: placed symbols and the sheet position of their pins.
- ``connectivity``: what is joined on one sheet.
- ``design``: what is joined across the sheets of a design.
- ``checks``: loose ends, shorts, and what a change would join.
- ``edit``: how tools change a sheet. Imported from there, since it needs the server's context.
- ``embedding``, ``instances``, ``placement``: library definitions on a sheet, designators for
  each use of it, and new symbols. ``Placer(edit).place(NewSymbol(...))`` does all three.
- ``fields``, ``pins``, ``bodies``: the fields, pin options and body outline of placed symbols.
- ``moving``, ``swapping``, ``annotation``: symbols moved with their wiring, changed to another
  definition, and numbered.
- ``drawing``: texts, rectangles and the removal of any item.
"""

from .connectivity import SheetGraph
from .design import DesignTrace
from .hierarchy import (
    Hierarchy,
    SheetFile,
    SheetInstance,
    SheetProblem,
    find_hierarchy,
    walk_hierarchy,
)
from .symbols import PlacedPin, PlacedSymbol, mm, read_symbols, to_units, transform

__all__ = [
    "DesignTrace",
    "Hierarchy",
    "PlacedPin",
    "PlacedSymbol",
    "SheetFile",
    "SheetGraph",
    "SheetInstance",
    "SheetProblem",
    "find_hierarchy",
    "mm",
    "read_symbols",
    "to_units",
    "transform",
    "walk_hierarchy",
]
