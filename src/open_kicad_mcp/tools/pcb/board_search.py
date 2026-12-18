# SPDX-License-Identifier: Apache-2.0
"""Finding board items, and counting them as KiCad's Board Statistics does."""

from __future__ import annotations

import re
from types import SimpleNamespace
from typing import Annotated, Any, Literal

from kipy.board import Board
from kipy.errors import ApiError
from kipy.geometry import Vector2
from kipy.proto.common.types import KIID
from pydantic import Field

from open_kicad_mcp.errors import ErrorKind, OkmError
from open_kicad_mcp.kicad.board import read_board
from open_kicad_mcp.kicad.board.geometry import to_nm
from open_kicad_mcp.kicad.board.schemas import BoardReadInput, BoardReadOutput, Millimetres
from open_kicad_mcp.kicad.board.search import FIELDS, Hit, find_text, hit_test, text_matcher
from open_kicad_mcp.kicad.board.statistics import Counted, kicad_cli_stats
from open_kicad_mcp.server import ToolContext
from open_kicad_mcp.toolsets import Record, ToolInput

Field_ = Literal[
    "references",
    "values",
    "fields",
    "text",
    "net_names",
    "pad_numbers",
    "group_names",
    "zone_names",
]
FoundKind = Literal[
    "footprint",
    "pad",
    "track",
    "arc",
    "via",
    "zone",
    "rule_area",
    "graphic",
    "text",
    "dimension",
    "group",
]


def _bad(field: str, reason: str, message: str) -> OkmError:
    return OkmError(ErrorKind.INVALID_ARGUMENT, message, field=field, reason=reason)


class At(ToolInput):
    x: Millimetres
    y: Millimetres
    layer: Annotated[str | None, Field(description="Only shapes on this layer.")] = None
    radius: Annotated[
        float, Field(ge=0, allow_inf_nan=False, description="Also what is this near, in mm.")
    ] = 0


class SearchBoardInput(BoardReadInput):
    query: Annotated[str | None, Field(min_length=1, description="Text to find.")] = None
    regex: bool = False
    match_case: bool = False
    in_: Annotated[
        list[Field_] | None,
        Field(alias="in", min_length=1, description="Where to look. Default: everywhere."),
    ] = None
    at: Annotated[At | None, Field(description="Find what is at this point instead.")] = None
    kinds: Annotated[list[FoundKind] | None, Field(min_length=1)] = None
    limit: Annotated[int, Field(ge=1, le=5000)] = 200


class Match(Record):
    uuid: str
    kind: str
    reference: str | None
    matched_field: str | None
    text: str | None
    net: str | None
    layers: list[str]
    bbox: dict[str, float] | None
    distance: Annotated[float | None, Field(description="From the point, in mm.")]


class SearchBoardOutput(BoardReadOutput):
    matches: list[Match]
    total: int
    truncated: bool


async def search_board(args: SearchBoardInput, ctx: ToolContext) -> SearchBoardOutput:
    if (args.query is None) == (args.at is None):
        raise _bad("query", "query_or_at", "Give either query or at.")
    if args.at is not None and (args.in_ or args.regex or args.match_case):
        raise _bad("in", "property_not_applicable", "in, regex and match_case go with query.")
    read = await read_board(ctx, args.board, args.board_source)
    board = read.board
    if args.query is not None:
        try:
            matcher = text_matcher(args.query, regex=args.regex, match_case=args.match_case)
        except re.error as exc:
            raise _bad("query", "bad_regex", f"The regular expression is wrong: {exc}.") from exc
        found = list(find_text(board, matcher, set(args.in_ or FIELDS)))
    else:
        at = args.at
        assert at is not None
        layer = None if at.layer is None else board.layers.resolve(at.layer)
        point = (at.x, at.y)
        found = hit_test(board, point, layer, at.radius)
        if read.live is not None:
            found = await _confirmed(read.live, found, point, at.radius)
            read.sources["distance"] = "okm_geometry"
    found = [hit for hit in found if args.kinds is None or hit.kind in args.kinds]
    shown = found[: args.limit]
    return SearchBoardOutput(
        matches=[_match(hit) for hit in shown],
        total=len(found),
        truncated=len(found) > len(shown),
        **read.fields(),
    )


def _match(hit: Hit) -> Match:
    box = hit.box.to_dict() if hit.box else None
    return Match(
        uuid=hit.uuid,
        kind=hit.kind,
        reference=hit.reference,
        matched_field=hit.matched_field,
        text=hit.text,
        net=hit.net,
        layers=hit.layers,
        bbox=box,
        distance=hit.distance,
    )


async def _confirmed(live: Any, found: list[Hit], point: tuple[float, float], radius: float):
    """The hits that KiCad's own hit test confirms. Items it does not know stay."""
    where = Vector2.from_xy(to_nm(point[0]), to_nm(point[1]))

    def ask(board: Board) -> list[bool]:
        answers: list[bool] = []
        for hit in found:
            item = SimpleNamespace(id=KIID(value=hit.uuid))
            try:
                answers.append(board.hit_test(item, where, to_nm(radius)))  # pyright: ignore[reportArgumentType]
            except ApiError:
                answers.append(True)
        return answers

    answers = await live.query(ask, capability="ipc_hit_test")
    return [hit for hit, yes in zip(found, answers, strict=True) if yes]


# get_board_statistics -----------------------------------------------------------------------------


class GetBoardStatisticsInput(BoardReadInput):
    exclude_footprints_without_pads: bool = False
    subtract_holes_from_board: bool = False
    subtract_holes_from_copper: bool = False
    engine: Annotated[
        Literal["auto", "kicad_cli", "okm"],
        Field(description="auto: kicad-cli when it has `pcb export stats` (KiCad 10), else OKM."),
    ] = "auto"


class DrillRow(Record):
    diameter: float
    length: Annotated[float | None, Field(description="A slot's length; null for a round hole.")]
    shape: Literal["round", "slot"]
    plated: bool
    count: int
    layers: list[str]


class GetBoardStatisticsOutput(BoardReadOutput):
    footprints: dict[str, int]
    pads: dict[str, int]
    vias: dict[str, int]
    board: Annotated[dict[str, float] | None, Field(description="width, height (mm), area (mm²).")]
    copper_area: Annotated[dict[str, float], Field(description="mm² by copper layer.")]
    min_track_width: float | None
    min_via_diameter: float | None
    min_drill: float | None
    drill_table: list[DrillRow]
    engine: Literal["kicad_cli", "okm"]
    kicad_cli_version: str | None


async def get_board_statistics(
    args: GetBoardStatisticsInput, ctx: ToolContext
) -> GetBoardStatisticsOutput:
    read = await read_board(ctx, args.board, args.board_source)
    counted = Counted(
        read.board, exclude_footprints_without_pads=args.exclude_footprints_without_pads
    )
    box = read.board.outline_box()
    area = counted.board_area(subtract_holes=args.subtract_holes_from_board)
    found: dict[str, Any] = {
        "footprints": counted.footprint_counts(),
        "pads": counted.pad_counts(),
        "vias": counted.via_counts(),
        "board": None
        if box is None or area is None
        else {"width": round(box.width, 4), "height": round(box.height, 4), "area": round(area, 3)},
        "copper_area": counted.copper_area(subtract_holes=args.subtract_holes_from_copper),
        **counted.minima(),
        "drill_table": counted.drill_table(),
    }
    engine, version = "okm", None
    if args.engine != "okm":
        flags = [
            f"--{name.replace('_', '-')}"
            for name in (
                "exclude_footprints_without_pads",
                "subtract_holes_from_board",
                "subtract_holes_from_copper",
            )
            if getattr(args, name)
        ]
        try:
            runner = ctx.kicad.cli_runner()
            snapshot = read.board if read.live is not None else None
            report, version = await kicad_cli_stats(runner, read.path, snapshot, flags)
        except OkmError as exc:
            if args.engine == "kicad_cli":
                raise
            ctx.warn(
                "kicad_cli_stats_unavailable",
                f"{exc.message}. Everything was counted from the board file instead; copper areas "
                "are OKM's approximation of KiCad's, and the board thickness and densities that "
                "KiCad 10 also reports are not given.",
            )
        else:
            engine = "kicad_cli"
            derived = {f"copper_area.{name}" for name in found["copper_area"]} - {
                f"copper_area.{name}" for name in report["copper_area"]
            }
            found = {
                **found,
                **report,
                "copper_area": {**found["copper_area"], **report["copper_area"]},
            }
            read.sources.update(dict.fromkeys(sorted(derived | {"min_via_diameter"}), "derived"))
    if counted.unfilled_zones():
        ctx.warn(
            "zone_fills_may_be_stale",
            f"{counted.unfilled_zones()} copper zones have no saved fill, so their copper is not "
            "counted. Fill the zones and save to count it.",
        )
    return GetBoardStatisticsOutput(
        **found, engine=engine, kicad_cli_version=version, **read.fields()
    )
