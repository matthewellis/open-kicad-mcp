# SPDX-License-Identifier: Apache-2.0
"""Input fields and output models shared by every board tool (pcb.md P6 and P14)."""

from __future__ import annotations

from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from ...toolsets import Record, ToolInput, ToolOutput
from .access import BoardSource
from .geometry import Point

BoardPath = Annotated[str, Field(description="Path of the .kicad_pcb file.")]
ReadSource = Annotated[
    BoardSource,
    Field(
        description="auto: from KiCad when it has the board open, otherwise from the file. "
        "live: only from KiCad. saved: only from the file."
    ),
]
ExpectedRevision = Annotated[
    str | None,
    Field(description="Refuse when the board's revision is not this one, as a read returned it."),
]
Millimetres = Annotated[float, Field(allow_inf_nan=False)]
PositiveMm = Annotated[float, Field(gt=0, allow_inf_nan=False)]


class XY(BaseModel):
    """A position in mm; y points down."""

    model_config = ConfigDict(extra="forbid", strict=True)

    x: Millimetres
    y: Millimetres

    @property
    def point(self) -> Point:
        return self.x, self.y


def xy(point: Point) -> dict[str, float]:
    return {"x": round(point[0], 6), "y": round(point[1], 6)}


class BoardReadInput(ToolInput):
    board: BoardPath
    board_source: ReadSource = "auto"


class BoardEditInput(ToolInput):
    board: BoardPath
    expected_revision: ExpectedRevision = None


class SourceEvidence(Record):
    board_state: Literal["live", "saved_file"]
    excludes_unsaved_editor_state: bool
    reason: str
    detail: str


class BoardReadOutput(ToolOutput):
    """Fill with ``**read.fields()``."""

    source: Literal["live", "saved_file"]
    source_evidence: SourceEvidence
    sources: dict[str, str]
    revision: str


class BoardEditOutput(ToolOutput):
    """Fill with ``**result.fields()``."""

    source: Literal["live", "file"]
    fallback_reason: dict[str, str] | None = None
    revision: str
    changed: bool
    undo: dict[str, Any] | None = None
    saved: bool | None = None
