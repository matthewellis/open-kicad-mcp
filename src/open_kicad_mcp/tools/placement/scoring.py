# SPDX-License-Identifier: Apache-2.0
"""score_placement."""

from __future__ import annotations

from pydantic import Field

from open_kicad_mcp.kicad.board.schemas import BoardReadInput, BoardReadOutput
from open_kicad_mcp.kicad.placement.score import score_layout
from open_kicad_mcp.server import ToolContext

from .common import DrcInfo, DrcMode, ScoreFields, drc_evidence, read_layout, score_fields


class ScorePlacementInput(BoardReadInput):
    drc_evidence: DrcMode = Field(
        "auto",
        description="Confirm courtyard and edge findings with kicad-cli DRC. auto: when the boxes "
        "leave a question and kicad-cli works. require: fail without it. off: boxes only.",
    )


class ScorePlacementOutput(ScoreFields, BoardReadOutput):
    drc: DrcInfo


async def score_placement(args: ScorePlacementInput, ctx: ToolContext) -> ScorePlacementOutput:
    read, layout = await read_layout(ctx, args.board, args.board_source)
    evidence, info = await drc_evidence(ctx, read, layout, args.drc_evidence)
    score = score_layout(layout, evidence)
    return ScorePlacementOutput(drc=info, **score_fields(score, layout), **read.fields())
