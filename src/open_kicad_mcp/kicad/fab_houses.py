# SPDX-License-Identifier: Apache-2.0
"""Fab house names and what they can make (A-EXP-09)."""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any, Literal, TypeAlias, cast

from ..errors import ErrorKind, OkmError

FabHouse: TypeAlias = Literal["jlcpcb", "pcbway", "oshpark", "generic"]
DEFAULT: FabHouse = "jlcpcb"


@dataclass(frozen=True)
class Capability:
    """Minimums for design checks, not guarantees of the fab house."""

    min_track_width_mm: float
    assembly: bool


#: Capability table, version 1.
CAPABILITIES: dict[FabHouse, Capability] = {
    "jlcpcb": Capability(0.127, True),
    "pcbway": Capability(0.10, True),
    "oshpark": Capability(0.152, False),
    "generic": Capability(0.15, True),
}


def choose(candidates: Iterable[tuple[str, Any]]) -> tuple[FabHouse, str]:
    """The first value that is set, with its source. ``candidates`` is (source, value) in order.

    An unknown name is refused, whichever source it comes from.
    """
    for source, value in candidates:
        if value is None:
            continue
        name = str(value).strip().lower()
        if name not in CAPABILITIES:
            raise OkmError(
                ErrorKind.INVALID_ARGUMENT,
                f"The fab house {value!r} ({source.replace('_', ' ')}) is not known.",
                field="fab_house",
                reason="unknown_fab_house",
                source=source,
                candidates=list(CAPABILITIES),
            )
        return cast(FabHouse, name), source
    return DEFAULT, "default"
