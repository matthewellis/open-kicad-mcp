# SPDX-License-Identifier: Apache-2.0
"""Read-only board tools: summary, extents, layers, stackup and origins."""

from __future__ import annotations

from typing import Annotated, Any, Literal

from pydantic import Field

from open_kicad_mcp.kicad.board import BoardDoc, Box, Layer, item_box, read_board
from open_kicad_mcp.kicad.board.measure import UNMEASURED
from open_kicad_mcp.kicad.board.schemas import BoardReadInput, BoardReadOutput, xy
from open_kicad_mcp.kicad.board.stackup import (
    Tolerances,
    compare_stackup,
    general_thickness,
    missing_values,
    read_stackup,
    require_stackup,
    stackup_from_ipc,
)
from open_kicad_mcp.kicad.formats import inspect
from open_kicad_mcp.kicad.sexpr import Node
from open_kicad_mcp.server import ToolContext
from open_kicad_mcp.toolsets import Record, ToolInput

# get_board_info ---------------------------------------------------------------------------------


class GetBoardInfoInput(BoardReadInput):
    pass


class GetBoardInfoOutput(BoardReadOutput):
    file: str
    format_version: int | None
    generator_version: str | None
    title: str | None
    date: str | None
    revision_text: str | None
    company: str | None
    comments: Annotated[list[str | None], Field(description="Title-block comments 1 to 9.")]
    paper: str
    paper_size_mm: dict[str, float] | None
    portrait: bool
    layer_count: int
    copper_layer_count: int
    net_count: int
    footprint_count: int
    track_count: int
    via_count: int
    zone_count: int
    outline_bbox: dict[str, float] | None
    outline_shape: Literal["rectangular", "unproven", "missing"]
    board_thickness: float | None


def _title_block(root: Node) -> dict[str, Any]:
    block = root.find("title_block")
    if block is None:
        return {"title": None, "date": None, "revision_text": None, "company": None} | {
            "comments": [None] * 9
        }
    comments = {c.get(0): c.get(1) for c in block.find_all("comment")}
    return {
        "title": block.value_of("title"),
        "date": block.value_of("date"),
        "revision_text": block.value_of("rev"),
        "company": block.value_of("company"),
        "comments": [comments.get(str(n)) for n in range(1, 10)],
    }


async def get_board_info(args: GetBoardInfoInput, ctx: ToolContext) -> GetBoardInfoOutput:
    read = await read_board(ctx, args.board, args.board_source)
    board, root = read.board, read.board.root
    info = board.info
    if read.live is not None:  # KiCad writes snapshots in its own format
        info = inspect(read.path.read_bytes(), path=read.path)
        read.sources["format_version"] = read.sources["generator_version"] = "saved_file"
    paper = root.find("paper")
    name = (paper.get(0) if paper is not None else None) or "A4"
    size = None
    if paper is not None and name == "User":
        size = {"width": paper.get_float(1) or 0.0, "height": paper.get_float(2) or 0.0}
    heads = [n.head for n in board.items()]
    stackup, box = read_stackup(root), board.outline_box()
    thickness = general_thickness(root)
    return GetBoardInfoOutput(
        file=str(read.path),
        format_version=info.version,
        generator_version=info.generator_version,
        **_title_block(root),
        paper=name,
        paper_size_mm=size,
        portrait=paper is not None and any(a.raw == "portrait" for a in paper.atoms()),
        layer_count=len(list(board.layers)),
        copper_layer_count=len(board.layers.copper),
        net_count=len(board.net_names()),
        footprint_count=len(board.footprints()),
        track_count=heads.count("segment") + heads.count("arc"),
        via_count=heads.count("via"),
        zone_count=heads.count("zone"),
        outline_bbox=box.to_dict() if box else None,
        outline_shape=board.outline.shape,
        board_thickness=thickness if thickness is not None or not stackup else stackup.thickness,
        **read.fields(),
    )


# get_board_extents ------------------------------------------------------------------------------


class GetBoardExtentsInput(BoardReadInput):
    pass


class GetBoardExtentsOutput(BoardReadOutput):
    outline: dict[str, Any] | None
    content: dict[str, Any] | None
    empty: bool
    unmeasured: Annotated[list[str], Field(description="Kinds of items that were not measured.")]


def _extent(box: Box | None) -> dict[str, Any] | None:
    return {**box.to_dict(), "center": xy(box.center)} if box else None


async def get_board_extents(args: GetBoardExtentsInput, ctx: ToolContext) -> GetBoardExtentsOutput:
    read = await read_board(ctx, args.board, args.board_source)
    items = list(read.board.items())
    return GetBoardExtentsOutput(
        outline=_extent(read.board.outline_box()),
        content=_extent(Box.union(map(item_box, items))),
        empty=not items,
        unmeasured=sorted({n.head for n in items} & UNMEASURED),
        **read.fields(),
    )


# get_layer_list ---------------------------------------------------------------------------------


class GetLayerListInput(BoardReadInput):
    pass


class LayerRow(Record):
    name: str
    display_name: str
    user_name: str | None
    id: int
    type: str
    copper: bool


def layer_row(layer: Layer) -> LayerRow:
    return LayerRow(
        name=layer.name,
        display_name=layer.display_name,
        user_name=layer.user_name,
        id=layer.id,
        type=layer.type,
        copper=layer.copper,
    )


class GetLayerListOutput(BoardReadOutput):
    count: int
    copper_layer_count: int
    layers: list[LayerRow]


async def get_layer_list(args: GetLayerListInput, ctx: ToolContext) -> GetLayerListOutput:
    read = await read_board(ctx, args.board, args.board_source)
    table = read.board.layers
    layers = [layer_row(layer) for layer in table]
    return GetLayerListOutput(
        count=len(layers),
        copper_layer_count=len(table.copper),
        layers=layers,
        **read.fields(),
    )


# get_board_stackup ------------------------------------------------------------------------------

Tolerance = Annotated[float, Field(ge=0, allow_inf_nan=False)]


class ExpectedRow(ToolInput):
    index: Annotated[int | None, Field(ge=0)] = None
    layer: Annotated[
        str | None, Field(description="Canonical or user name, or a label such as dielectric 1.")
    ] = None
    type: Literal["copper", "dielectric", "soldermask", "solderpaste", "silkscreen"] | None = None
    thickness: Annotated[float | None, Field(ge=0)] = None
    material: str | None = None
    epsilon_r: Annotated[float | None, Field(ge=0)] = None
    loss_tangent: Annotated[float | None, Field(ge=0)] = None


class ExpectedStackup(ToolInput):
    board_thickness: Annotated[float | None, Field(gt=0)] = None
    copper_layer_count: Annotated[int | None, Field(ge=1)] = None
    finish: str | None = None
    impedance_controlled: bool | None = None
    layers: list[ExpectedRow] = Field(default_factory=list[ExpectedRow])


class GetBoardStackupInput(BoardReadInput):
    expected: Annotated[
        ExpectedStackup | None,
        Field(description="A fabricator's stackup. Only the given fields are compared."),
    ] = None
    thickness_tolerance: Tolerance = 0.001
    epsilon_tolerance: Tolerance = 0.01
    loss_tangent_tolerance: Tolerance = 0.0001


class StackupRow(Record):
    index: int
    name: str
    user_name: str | None
    type: str
    dielectric_type: Annotated[
        str | None, Field(description="core or prepreg, for a dielectric that says which.")
    ] = None
    enabled: bool
    thickness: float | None
    thickness_locked: bool
    material: str | None
    epsilon_r: float | None
    loss_tangent: float | None
    sublayers: list[dict[str, Any]] | None


class GetBoardStackupOutput(BoardReadOutput):
    copper_layer_count: int
    board_thickness: float | None
    general_thickness: float | None
    finish: str | None
    impedance_controlled: bool | None
    edge_connector: str | None
    edge_plating: bool | None
    layers: list[StackupRow]
    findings: list[dict[str, Any]]
    finding_count: int
    ok: bool
    hint: str


async def get_board_stackup(args: GetBoardStackupInput, ctx: ToolContext) -> GetBoardStackupOutput:
    read = await read_board(ctx, args.board, args.board_source)
    if read.live is None:
        stackup = require_stackup(read.board.root)
    elif (stackup := read_stackup(read.board.root)) is None:
        # KiCad keeps a default stackup for boards that store none.
        answer = await read.live.query(lambda b: b.get_stackup(), capability="ipc_board_stackup")
        stackup = stackup_from_ipc(answer.proto)
    findings = missing_values(stackup)
    if args.expected is not None:
        expected = args.expected.model_dump()
        findings += compare_stackup(
            stackup,
            expected,
            expected["layers"],
            Tolerances(
                args.thickness_tolerance, args.epsilon_tolerance, args.loss_tangent_tolerance
            ),
        )
    return GetBoardStackupOutput(
        copper_layer_count=stackup.copper_count,
        board_thickness=stackup.thickness,
        general_thickness=general_thickness(read.board.root),
        finish=stackup.finish,
        impedance_controlled=stackup.impedance_controlled,
        edge_connector=stackup.edge_connector,
        edge_plating=stackup.edge_plating,
        layers=[StackupRow(**row.to_dict()) for row in stackup.rows],
        findings=findings,
        finding_count=len(findings),
        ok=not any(f["kind"] in ("mismatch", "not_found") for f in findings),
        hint="Change the stackup with set_stackup_layer while the board is closed, or in KiCad's "
        "Board Setup.",
        **read.fields(),
    )


# get_board_origin -------------------------------------------------------------------------------


class GetBoardOriginInput(BoardReadInput):
    pass


def origins(board: BoardDoc) -> dict[str, dict[str, float]]:
    return {"drill_origin": xy(board.origin("drill")), "grid_origin": xy(board.origin("grid"))}


class GetBoardOriginOutput(BoardReadOutput):
    drill_origin: dict[str, float]
    grid_origin: dict[str, float]


async def get_board_origin(args: GetBoardOriginInput, ctx: ToolContext) -> GetBoardOriginOutput:
    read = await read_board(ctx, args.board, args.board_source)
    return GetBoardOriginOutput(**origins(read.board), **read.fields())
