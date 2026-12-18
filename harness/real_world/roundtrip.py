# SPDX-License-Identifier: Apache-2.0
"""S-expression round trip on one real-world file: parse, write, compare, time.

Files are read one at a time and dropped before the next, so memory stays at one file.
"""

from __future__ import annotations

import gc
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from open_kicad_mcp.errors import OkmError
from open_kicad_mcp.kicad.sexpr import parse

#: Files above this are counted as ``too_big`` and not loaded.
MAX_BYTES = 50 * 1024 * 1024
#: A round trip is ``slow`` when it takes longer than this many seconds per MB, plus
#: ``SLOW_FLOOR_S``: about three times the corpus median (decision log).
SLOW_S_PER_MB = 1.5
SLOW_FLOOR_S = 0.5

Outcome = Literal[
    "identical", "malformed", "parse_error", "byte_difference", "slow", "too_big", "unreadable"
]
#: Parse errors for files that are not KiCad files at all, which kicad-cli 10 refuses too:
#: empty, cut short, or not an S-expression. They count as ``malformed``, not as failures.
_MALFORMED = ("the file is empty.", "')' is missing.", "expected '('.")


@dataclass(frozen=True)
class Result:
    path: Path
    size: int
    outcome: Outcome
    seconds: float = 0.0
    #: Where it went wrong: the parse message, or the first differing byte offset.
    detail: str = ""


def round_trip(path: Path) -> Result:
    try:
        size = path.stat().st_size
    except OSError as exc:
        return Result(path, 0, "unreadable", detail=exc.strerror or "")
    if size > MAX_BYTES:
        return Result(path, size, "too_big")
    try:
        data = path.read_bytes()
    except OSError as exc:
        return Result(path, size, "unreadable", detail=exc.strerror or "")
    gc.collect()  # the last file's tree goes now, not during this file's timing
    start = time.perf_counter()
    try:
        written = parse(data).to_bytes()
    except OkmError as exc:
        outcome: Outcome = "malformed" if exc.message.endswith(_MALFORMED) else "parse_error"
        return Result(path, size, outcome, time.perf_counter() - start, exc.message)
    except RecursionError:
        return Result(path, size, "parse_error", time.perf_counter() - start, "recursion")
    seconds = time.perf_counter() - start
    if written != data:
        offset = next(
            (i for i, (a, b) in enumerate(zip(written, data, strict=False)) if a != b),
            min(len(written), len(data)),
        )
        detail = f"first difference at byte {offset}; {len(data)} in, {len(written)} out"
        return Result(path, size, "byte_difference", seconds, detail)
    del data, written
    if seconds > SLOW_FLOOR_S + SLOW_S_PER_MB * size / 1e6:
        return Result(path, size, "slow", seconds, f"{seconds:.2f} s for {size / 1e6:.1f} MB")
    return Result(path, size, "identical", seconds)
