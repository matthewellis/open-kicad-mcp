# SPDX-License-Identifier: Apache-2.0
"""Arguments and results shared by the schematic toolsets (schematic.md, C.1 to C.13)."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Annotated, Literal, TypeAlias

from pydantic import Field

from open_kicad_mcp.errors import ErrorKind, OkmError
from open_kicad_mcp.kicad.schematic.symbols import Point, mm
from open_kicad_mcp.toolsets import Record, ToolInput, ToolOutput

Schematic = Annotated[str, Field(description="Path of the .kicad_sch file.")]
ExpectedRevision = Annotated[
    str | None, Field(description="Refuse if the file is not at this revision.")
]
ProjectArg = Annotated[
    str | None, Field(description="The .kicad_pro or its directory; found by itself if omitted.")
]
Rotation: TypeAlias = Literal[0, 90, 180, 270]


class SheetInput(ToolInput):
    schematic: Schematic


class SheetEditInput(SheetInput):
    expected_revision: ExpectedRevision = None


class SheetOutput(ToolOutput):
    """What every writer returns. ``SheetResult.fields()`` fills these in."""

    schematic: str
    revision: str
    changed: bool


class XY(Record):
    x: float
    y: float

    @classmethod
    def of(cls, point: Point) -> XY:
        return cls(x=mm(point[0]), y=mm(point[1]))


class FailedItem(Record):
    index: int
    kind: str
    message: str
    available_pins: list[dict[str, str]] | None = None


class Retry(Record):
    safe: bool
    scope: str
    instruction: str


class Outcome(Record):
    """How a batch ended (C.13)."""

    status: Literal["complete", "partial", "failed", "uncertain"]
    requested: int
    completed: int
    failed_items: list[FailedItem] = Field(default_factory=list[FailedItem])
    source: Literal["saved_file_readback", "dry_run_plan"] = "saved_file_readback"
    retry: Retry | None = None

    @classmethod
    def of(cls, requested: int, failed: Sequence[FailedItem] = ()) -> Outcome:
        return cls(
            status="partial" if failed else "complete",
            requested=requested,
            completed=requested - len(failed),
            failed_items=list(failed),
            retry=Retry(
                safe=True,
                scope="failed_items",
                instruction="Correct the failed items and send only those again.",
            )
            if failed
            else None,
        )


def failed_item(index: int, error: OkmError) -> FailedItem:
    return FailedItem(
        index=index,
        kind=error.kind.value,
        message=error.message,
        available_pins=error.fields.get("available_pins"),
    )


def refuse_batch(requested: int, failed: Sequence[FailedItem], first: OkmError) -> OkmError:
    """The error of an atomic batch. It keeps the kind and details of the first failure."""
    outcome = {
        "status": "failed",
        "requested": requested,
        "completed": 0,
        "failed_items": [f.model_dump(exclude_none=True) for f in failed],
    }
    fields = {**first.fields, "outcome": outcome, "failed_items": outcome["failed_items"]}
    text = f"{len(failed)} of {requested} items failed, so nothing was written. "
    return OkmError(
        ErrorKind(first.kind),
        f"{text}Item {failed[0].index}: {first.message}",
        reason=first.reason,
        hint=first.hint,
        **fields,
    )
