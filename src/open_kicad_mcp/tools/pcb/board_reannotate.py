# SPDX-License-Identifier: Apache-2.0
"""reannotate_board: number footprints by where they are, on the board and in the schematic."""

from __future__ import annotations

from typing import Annotated, Any, Literal

from pydantic import ConfigDict, Field

from open_kicad_mcp.errors import ErrorKind, OkmError
from open_kicad_mcp.handles import plan_revision
from open_kicad_mcp.kicad.board import read_board
from open_kicad_mcp.kicad.board.planned import PlannedInput, PlannedOutput, check_plan_revision
from open_kicad_mcp.kicad.board.reannotate import Direction, Options, apply, plan_of
from open_kicad_mcp.kicad.schematic.hierarchy import find_hierarchy
from open_kicad_mcp.server import ToolContext
from open_kicad_mcp.settings import resolve_path
from open_kicad_mcp.toolsets import Record


class ReannotateBoardInput(PlannedInput):
    schematic: Annotated[
        str | None, Field(description="Root sheet. Default: the board's name with .kicad_sch.")
    ] = None
    board_only: Annotated[
        bool, Field(description="Change the board only; the schematic is then out of step.")
    ] = False
    direction: Direction = "top_to_bottom_left_to_right"
    scope: Literal["all", "front", "back", "references"] = "all"
    references: Annotated[list[str] | None, Field(min_length=1)] = None
    sort_by: Literal["footprint_position", "reference_text_position"] = "footprint_position"
    grid: Annotated[
        float, Field(ge=0, allow_inf_nan=False, description="Positions are rounded to it, mm.")
    ] = 1.27
    front_start: Annotated[int, Field(ge=1)] = 1
    back_start: Annotated[int, Field(ge=1)] = 1
    back_start_after_front: bool = False
    front_prefix: str = ""
    back_prefix: str = ""
    remove_prefixes: bool = False
    exclude_locked: bool = False
    exclude_prefixes: Annotated[list[str] | None, Field(description="Such as TP or MH.")] = None


class Rename(Record):
    model_config = ConfigDict(extra="forbid", serialize_by_alias=True)

    from_: Annotated[str, Field(alias="from")]
    to: str
    uuid: str
    side: Literal["front", "back"]
    x: float
    y: float


class SchematicChange(Record):
    model_config = ConfigDict(extra="forbid", serialize_by_alias=True)

    sheet: str
    symbol_path: str
    symbols: list[str]
    from_: Annotated[str, Field(alias="from")]
    to: str


class ReannotationPlan(Record):
    renames: list[Rename]
    unchanged: list[str]
    excluded: list[str]
    schematic_changes: list[SchematicChange]


class ReannotateBoardOutput(PlannedOutput):
    plan: ReannotationPlan
    updated_files: Annotated[
        list[str] | None, Field(description="Files written, the board aside when KiCad has it.")
    ]


def _bad(field: str, reason: str, message: str) -> OkmError:
    return OkmError(ErrorKind.INVALID_ARGUMENT, message, field=field, reason=reason)


async def reannotate_board(args: ReannotateBoardInput, ctx: ToolContext) -> ReannotateBoardOutput:
    if (args.scope == "references") != (args.references is not None):
        raise _bad("references", "wrong_arguments", "references go with scope: references.")
    options = Options(
        **args.model_dump(
            include={
                "direction",
                "scope",
                "sort_by",
                "grid",
                "front_start",
                "back_start",
                "back_start_after_front",
                "front_prefix",
                "back_prefix",
                "remove_prefixes",
                "exclude_locked",
                "board_only",
            }
        ),
        references=tuple(args.references or ()),
        exclude_prefixes=tuple(args.exclude_prefixes or ()),
    )
    read = await read_board(ctx, args.board, "auto")
    hierarchy = None
    if not args.board_only:
        raw = args.schematic or str(read.path.with_suffix(".kicad_sch"))
        schematic = resolve_path(raw, ctx.settings)
        if not schematic.is_file():
            raise OkmError(
                ErrorKind.NOT_FOUND,
                f"{schematic.name} does not exist.",
                field="schematic",
                hint="Pass schematic, or board_only: true to change the board only.",
                path=str(schematic),
            )
        hierarchy = find_hierarchy(schematic, allowed_roots=ctx.settings.allowed_roots)
    plan = plan_of(read.board, hierarchy, options)
    inputs = args.model_dump(
        mode="json", exclude={"dry_run", "expected_plan_revision", "expected_revision"}
    )
    revisions = {"board": read.board.revision, **(hierarchy.revisions if hierarchy else {})}
    revision = plan_revision("reannotate_board", inputs, revisions, plan.plain())
    fields: dict[str, Any] = {
        "source": "live" if read.live is not None else "file",
        "revision": read.board.revision,
        "changed": False,
    }
    updated: list[str] | None = None
    if not args.dry_run:
        check_plan_revision(args.expected_plan_revision, revision)
        if plan.renames:
            applied = await apply(ctx, read.path, plan, "reannotate_board", args.expected_revision)
            fields = applied.board.fields()
            board_file = [str(read.path)] if applied.board.source == "file" else []
            updated = [*applied.sheets, *board_file]
    if args.board_only and plan.renames:
        ctx.warn(
            "schematic_out_of_sync",
            "Only the board was renumbered. Run backannotate_footprints, or reannotate again "
            "with the schematic, to bring the schematic in step.",
        )
    return ReannotateBoardOutput(
        plan=ReannotationPlan.model_validate(plan.plain()),
        updated_files=updated,
        dry_run=args.dry_run,
        plan_revision=revision,
        **fields,
    )
