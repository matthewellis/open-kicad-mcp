# SPDX-License-Identifier: Apache-2.0
"""Lengths and delays of copper along the stackup (A-INV-RTE-05)."""

from __future__ import annotations

import math
from collections.abc import Sequence
from dataclasses import dataclass

from open_kicad_mcp.kicad.board.stackup import Row, Stackup
from open_kicad_mcp.tools.calculators.line_models import microstrip

#: The speed of light in mm per ns.
C_MM_PER_NS = 299.792458


@dataclass
class Layers:
    """The copper and dielectric rows of a stackup, top to bottom."""

    rows: list[Row]

    @classmethod
    def of(cls, stackup: Stackup | None) -> Layers | None:
        if stackup is None:
            return None
        rows = [r for r in stackup.rows if r.type in ("copper", "dielectric")]
        return cls(rows) if any(r.type == "copper" for r in rows) else None

    def _index(self, layer: str) -> int | None:
        return next((i for i, r in enumerate(self.rows) if r.name == layer), None)

    def span(self, a: str, b: str) -> float | None:
        """The distance from copper layer ``a`` to ``b``, both copper layers included, in mm."""
        ends = [self._index(a), self._index(b)]
        if None in ends:
            return None
        first, last = sorted(i for i in ends if i is not None)
        thickness = [r.thickness for r in self.rows[first : last + 1]]
        return None if None in thickness else round(sum(t or 0 for t in thickness), 6)

    def epsilon(self, a: str, b: str) -> float | None:
        """The mean permittivity of the dielectrics between two copper layers."""
        ends = [self._index(a), self._index(b)]
        if None in ends:
            return None
        first, last = sorted(i for i in ends if i is not None)
        found = [_er(r) for r in self.rows[first : last + 1] if r.type == "dielectric"]
        known = [e for e in found if e is not None]
        return sum(known) / len(known) if known and len(known) == len(found) else None

    def delay_per_mm(self, layer: str, width: float) -> float | None:
        """ps/mm of a track of ``width`` on ``layer``: microstrip outside, stripline inside."""
        index = self._index(layer)
        if index is None:
            return None
        copper = self.rows[index].thickness or 0.035
        near = [self.rows[i] for i in (index - 1, index + 1) if 0 <= i < len(self.rows)]
        dielectrics = [r for r in near if r.type == "dielectric"]
        if not dielectrics or any(_er(r) is None or not r.thickness for r in dielectrics):
            return None
        if len(dielectrics) == 1:  # an outer layer
            (below,) = dielectrics
            er = _er(below) or 1.0
            er_eff = microstrip(width, below.thickness or 1.0, copper, er).er_eff
        else:  # a stripline is wholly in its dielectric
            er_eff = sum(_er(r) or 1.0 for r in dielectrics) / 2
        return delay(er_eff)


def delay(er_eff: float) -> float:
    """ps per mm in a medium of this effective permittivity."""
    return math.sqrt(er_eff) / C_MM_PER_NS * 1000


def _er(row: Row) -> float | None:
    values = [p.epsilon_r for p in row.plies]
    return None if None in values else sum(v or 0 for v in values) / len(values)


def outermost(layers: Sequence[str], order: Sequence[str]) -> tuple[str, str] | None:
    """The first and last of ``layers`` in ``order``."""
    used = [name for name in order if name in layers]
    return (used[0], used[-1]) if len(used) >= 2 else None
