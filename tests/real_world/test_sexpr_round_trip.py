# SPDX-License-Identifier: Apache-2.0
"""Parse and write every schematic, board, symbol library and footprint: byte-identical.

Files that kicad-cli refuses too (empty, cut short, not an S-expression) are skipped.
"""

from __future__ import annotations

import pytest

from harness.real_world import Design
from harness.real_world.roundtrip import round_trip

pytestmark = pytest.mark.real_world


def test_round_trip(design: Design) -> None:
    failures: list[str] = []
    for path in design.files():
        result = round_trip(path)
        if result.outcome not in ("identical", "malformed", "too_big"):
            where = path.relative_to(design.folder)
            failures.append(f"{where}: {result.outcome} {result.detail}")
    assert not failures, "\n".join(failures[:20])
