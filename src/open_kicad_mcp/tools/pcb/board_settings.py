# SPDX-License-Identifier: Apache-2.0
"""Reading and changing the sections of Board Setup."""

from __future__ import annotations

import copy
from pathlib import Path
from typing import Annotated, Any, Literal

from kipy.board import Board
from pydantic import Field, ValidatorFunctionWrapHandler, field_validator

from open_kicad_mcp.errors import ErrorKind, OkmError
from open_kicad_mcp.handles import file_revision
from open_kicad_mcp.kicad.board import (
    BoardDoc,
    BoardEdit,
    board_path,
    edit_board,
    read_board,
    route_board,
)
from open_kicad_mcp.kicad.board.schemas import (
    BoardEditInput,
    BoardEditOutput,
    BoardReadInput,
    BoardReadOutput,
)
from open_kicad_mcp.kicad.board.setup import (
    MASK_TO_COPPER,
    SECTIONS,
    ArcApproximation,
    DimensionDefaults,
    Finish,
    MaskPaste,
    Offset,
    Page,
    PlotSettings,
    TeardropDefaults,
    TextDefaults,
    TitleBlock,
    Values,
    ViaTenting,
    check_values,
    read_board_section,
    read_project_section,
    send_title_block,
    unknown_tokens,
    write_board_section,
    write_project_section,
)
from open_kicad_mcp.kicad.json_file import dump_json, parse_json, read_json
from open_kicad_mcp.kicad.safety import check_not_open_in_kicad, write_document
from open_kicad_mcp.kicad.sexpr import read_bytes
from open_kicad_mcp.server import ToolContext
from open_kicad_mcp.toolsets import Record

Section = Literal[
    "mask_paste",
    "via_tenting",
    "zone_hatch_offsets",
    "text_defaults",
    "dimension_defaults",
    "finish",
    "arc_approximation",
    "teardrop_defaults",
    "page",
    "title_block",
    "plot_settings",
]
SectionValues = (
    MaskPaste
    | ViaTenting
    | dict[str, Offset]
    | TextDefaults
    | DimensionDefaults
    | Finish
    | ArcApproximation
    | TeardropDefaults
    | Page
    | TitleBlock
    | PlotSettings
)


# get_board_setup --------------------------------------------------------------------------------


class GetBoardSetupInput(BoardReadInput):
    sections: Annotated[
        list[Section] | None, Field(min_length=1, description="Default: all of them.")
    ] = None


class Unavailable(Record):
    section: str
    required_version: str


class GetBoardSetupOutput(BoardReadOutput):
    sections: Annotated[
        dict[str, dict[str, Any]],
        Field(description="As the values of set_board_setup. Lengths in mm."),
    ]
    stored_in: dict[str, Literal["board_setup", "board_header", "project_file"]]
    unavailable: Annotated[
        list[Unavailable], Field(description="Sections that this file version cannot hold.")
    ]
    unrecognised: Annotated[
        list[str], Field(description="Tokens of the setup block that this server does not know.")
    ]
    project_revision: Annotated[
        str | None, Field(description="expected_revision for the sections in project_file.")
    ]


async def get_board_setup(args: GetBoardSetupInput, ctx: ToolContext) -> GetBoardSetupOutput:
    read = await read_board(ctx, args.board, args.board_source)
    path = read.path.with_suffix(".kicad_pro")
    data = read_bytes(path) if path.is_file() else None
    project = parse_json(data, path) if data is not None else {}
    found: dict[str, Values] = {}
    unavailable: list[Unavailable] = []
    for section in dict.fromkeys(args.sections or SECTIONS):
        if section == "zone_hatch_offsets" and not read.board.info.supports(
            "fmt_zone_hatch_offsets"
        ):
            unavailable.append(Unavailable(section=section, required_version="10.0"))
            continue
        found[section] = _read_section(read.board, project, section)
        if section == "mask_paste" or SECTIONS[section][0] == "project_file":
            name = f"mask_paste.{MASK_TO_COPPER}" if section == "mask_paste" else section
            read.sources[name] = "project_file" if data is not None else "kicad_default"
    return GetBoardSetupOutput(
        sections=found,
        stored_in={section: SECTIONS[section][0] for section in found},
        unavailable=unavailable,
        unrecognised=unknown_tokens(read.board),
        project_revision=None if data is None else file_revision(data),
        **read.fields(),
    )


def _read_section(board: BoardDoc, project: dict[str, Any], section: str) -> Values:
    if SECTIONS[section][0] == "project_file":
        return read_project_section(project, section)
    values = read_board_section(board, section)
    return values | read_project_section(project, section) if section == "mask_paste" else values


# set_board_setup --------------------------------------------------------------------------------


class SetBoardSetupInput(BoardEditInput):
    section: Section
    values: Annotated[
        SectionValues, Field(description="Of this section only. Keys left out stay as they are.")
    ]

    @field_validator("values", mode="wrap")
    @classmethod
    def _by_section(cls, value: Any, handler: ValidatorFunctionWrapHandler) -> Any:
        """Keep the plain object: the handler checks it against its own section."""
        return value if isinstance(value, dict) else handler(value)


class SetBoardSetupOutput(BoardEditOutput):
    section: str
    values: Annotated[dict[str, Any], Field(description="The whole section, as read back.")]
    stored_in: Literal["board_setup", "board_header", "project_file"]


async def set_board_setup(args: SetBoardSetupInput, ctx: ToolContext) -> SetBoardSetupOutput:
    section: str = args.section
    raw: Any = args.values
    values, place = check_values(section, raw), SECTIONS[section][0]
    if MASK_TO_COPPER in values:
        if len(values) > 1:
            raise OkmError(
                ErrorKind.INVALID_ARGUMENT,
                f"KiCad keeps {MASK_TO_COPPER} in the project file and the rest of mask_paste in "
                "the board.",
                hint="Set it in a call of its own.",
                field=f"values.{MASK_TO_COPPER}",
                reason="two_files",
            )
        place = "project_file"
    path = board_path(ctx, args.board)
    if place == "project_file":
        fields, project = await _set_in_project(ctx, args, path, section, values)
        after = read_project_section(project, section)
        if section == "mask_paste":
            board = (await read_board(ctx, args.board, "saved")).board
            after |= read_board_section(board, section)
    else:
        fields, board = await _set_in_board(ctx, args, section, values)
        file = path.with_suffix(".kicad_pro")
        project = read_json(file) if section == "mask_paste" and file.is_file() else {}
        after = _read_section(board, project, section)
    return SetBoardSetupOutput(section=section, values=after, stored_in=place, **fields)


async def _set_in_board(
    ctx: ToolContext, args: SetBoardSetupInput, section: str, values: Values
) -> tuple[dict[str, Any], BoardDoc]:
    live = section == "title_block"

    def plan(edit: BoardEdit) -> None:
        def send(board: Board) -> None:
            send_title_block(board, read_board_section(edit.board, section))

        if live:
            _need_title_block_api(edit)
        edit.set(
            lambda board: write_board_section(board, section, values),
            read=lambda board: read_board_section(board, section),
            send=send if live else None,
            capability="ipc_title_block",
        )

    result = await edit_board(
        ctx,
        args.board,
        plan,
        operation="set_board_setup",
        expected_revision=args.expected_revision,
        file_only=not live,
    )
    if section == "zone_hatch_offsets" or values.get("castellated_pads"):
        ten = (result.board.info.major or 0) >= 10
        if ten:
            ctx.warn(
                "dropped_by_kicad",
                f"KiCad 10.0.6 reads {'castellated_pads' if section == 'finish' else section} "
                "from the board file but leaves it out when it saves the board.",
            )
    return result.fields(), result.board


def _need_title_block_api(edit: BoardEdit) -> None:
    if edit.live and (edit.version is None or edit.version < (10,)):
        raise OkmError(
            ErrorKind.NOT_PERMITTED,
            "KiCad has the board open, and the API of this KiCad cannot change the title block.",
            reason="file_open_in_kicad",
            hint="Close the board in KiCad and retry, or use File > Page Settings in KiCad.",
            capability="ipc_title_block",
        )


async def _set_in_project(
    ctx: ToolContext, args: SetBoardSetupInput, board: Path, section: str, values: Values
) -> tuple[dict[str, Any], dict[str, Any]]:
    path = board.with_suffix(".kicad_pro")
    if not path.is_file():
        raise OkmError(
            ErrorKind.NOT_FOUND,
            f"{path.name} does not exist, and KiCad keeps {section} there.",
            what="project_file",
            name=path.name,
            path=str(path),
        )
    route = await route_board(ctx.kicad.ipc(), board)
    if route.refusal is not None:
        raise route.refusal
    if route.write == "live":  # KiCad writes the project file again when it saves the board
        raise OkmError(
            ErrorKind.NOT_PERMITTED,
            f"KiCad has {board.name} open, so {path.name} cannot be changed.",
            reason="file_open_in_kicad",
            hint=f"Close {board.name} in KiCad and retry, or use File > Board Setup in KiCad.",
            path=str(path),
        )
    for file in (path, board.with_suffix(".kicad_sch")):
        check_not_open_in_kicad(file)
    data = read_bytes(path)
    revision = file_revision(data)
    if args.expected_revision not in (None, revision):
        raise OkmError(
            ErrorKind.CONFLICT,
            f"{path.name} changed since it was read.",
            hint="Use the project_revision of get_board_setup for this section.",
            reason="revision_mismatch",
            paths=[str(path)],
            expected_revision=args.expected_revision,
            current_revision=revision,
        )
    before = parse_json(data, path)
    after = copy.deepcopy(before)
    write_project_section(after, section, values)
    if after != before:
        revision = write_document(
            path,
            dump_json(after, data),
            lock_dir=ctx.settings.lock_dir,
            expected_revision=revision,
            backup=ctx.settings.backup_policy,
        )
    fields = {"source": "file", "revision": revision, "changed": after != before}
    return fields | {"fallback_reason": route.fallback}, after
