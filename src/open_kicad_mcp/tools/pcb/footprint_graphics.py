# SPDX-License-Identifier: Apache-2.0
"""The graphics and 3D models of placed footprints."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Sequence
from pathlib import Path
from typing import Annotated, Any, Literal

from pydantic import Field, field_validator

from open_kicad_mcp.errors import ErrorKind, OkmError
from open_kicad_mcp.kicad.board import item_id, read_board, refuse_locked
from open_kicad_mcp.kicad.board.exchange import model_facts, same_library_part
from open_kicad_mcp.kicad.board.footprint_model import reference_of
from open_kicad_mcp.kicad.board.items import is_locked, point_of
from open_kicad_mcp.kicad.board.placing import board_libraries
from open_kicad_mcp.kicad.board.schemas import (
    XY,
    BoardEditInput,
    BoardEditOutput,
    BoardReadInput,
    BoardReadOutput,
)
from open_kicad_mcp.kicad.footprint_items import Coord, Item
from open_kicad_mcp.kicad.libraries import natural_key
from open_kicad_mcp.kicad.sexpr import Node, build
from open_kicad_mcp.server import ToolContext
from open_kicad_mcp.settings import resolve_path
from open_kicad_mcp.toolsets import Record

from .footprint_common import Changes, Reference, Uuid, bad, edit_footprints, pick, pick_some

_KINDS = {
    "fp_line": "line",
    "fp_arc": "arc",
    "fp_circle": "circle",
    "fp_rect": "rect",
    "fp_poly": "poly",
    "fp_curve": "curve",
    "fp_text": "text",
    "fp_text_box": "textbox",
}


def _point(node: Node, head: str) -> XY | None:
    if node.find(head) is None:
        return None
    x, y = point_of(node, head)
    return XY(x=x, y=y)


def _outlines(node: Node) -> list[Node]:
    return list(node.find_all("pts"))


def _corners(pts: Node | None) -> list[XY]:
    """The corners of an outline. An arc in it counts as its start, middle and end."""
    found: list[XY] = []
    for child in pts.nodes() if pts is not None else ():
        if child.head == "xy":
            found.append(XY(x=child.get_float(0) or 0.0, y=child.get_float(1) or 0.0))
        elif child.head == "arc":
            found += [p for name in ("start", "mid", "end") if (p := _point(child, name))]
    return found


def editable(node: Node) -> bool:
    """A polygon of straight sides only, with one outline. Others are never flattened."""
    outlines = _outlines(node)
    return (
        node.head == "fp_poly"
        and len(outlines) == 1
        and all(c.head == "xy" for c in outlines[0].nodes())
    )


# list_placed_footprint_graphics -----------------------------------------------------------------


class ListPlacedFootprintGraphicsInput(BoardReadInput):
    reference: Reference = None
    uuid: Uuid = None
    layer: Annotated[str | None, Field(description="Only graphics on this layer.")] = None


class FootprintGraphic(Record):
    uuid: str
    kind: Literal["line", "arc", "circle", "rect", "poly", "curve", "text", "textbox"]
    layer: str
    width: float | None
    fill: bool
    points: list[XY]
    start: XY | None
    end: XY | None
    mid: XY | None
    center: XY | None
    outline_count: int
    hole_count: int
    editable: bool


class ListPlacedFootprintGraphicsOutput(BoardReadOutput):
    reference: str
    count: int
    graphics: list[FootprintGraphic]


def describe_graphic(node: Node) -> FootprintGraphic:
    """One graphic of a footprint, in the footprint's own frame."""
    stroke = node.find("stroke")
    width = stroke.find("width") if stroke is not None else node.find("width")
    fill = node.value_of("fill")
    outlines = _outlines(node)
    start, end = _point(node, "start"), _point(node, "end")
    if node.head == "fp_rect" and start is not None and end is not None:  # KiCad swaps corners
        start, end = (
            XY(x=min(start.x, end.x), y=min(start.y, end.y)),
            XY(x=max(start.x, end.x), y=max(start.y, end.y)),
        )
    return FootprintGraphic(
        uuid=item_id(node) or "",
        kind=_KINDS[node.head],  # pyright: ignore[reportArgumentType]
        layer=node.value_of("layer") or "",
        width=width.get_float(0) if width is not None else None,
        fill=fill in ("yes", "solid"),
        points=_corners(outlines[0] if outlines else None),
        start=start,
        end=end,
        mid=_point(node, "mid"),
        center=_point(node, "center") or _point(node, "at"),
        outline_count=len(outlines) if node.head == "fp_poly" else 0,
        hole_count=0,  # the file holds the outlines of a polygon only
        editable=editable(node),
    )


def graphics_of(footprint: Node) -> list[Node]:
    return [n for n in footprint.nodes() if n.head in _KINDS]


async def list_placed_footprint_graphics(
    args: ListPlacedFootprintGraphicsInput, ctx: ToolContext
) -> ListPlacedFootprintGraphicsOutput:
    read = await read_board(ctx, args.board, args.board_source)
    footprint = pick(read.board, args.reference, args.uuid)
    layer = None if args.layer is None else read.board.layers.resolve(args.layer, field="layer")
    found = [
        describe_graphic(n)
        for n in graphics_of(footprint)
        if layer is None or n.value_of("layer") == layer
    ]
    return ListPlacedFootprintGraphicsOutput(
        reference=reference_of(footprint), count=len(found), graphics=found, **read.fields()
    )


# edit_placed_footprint_graphic ------------------------------------------------------------------


class Vertex(Item):
    x: Coord
    y: Coord


class EditPlacedFootprintGraphicInput(BoardEditInput):
    reference: Reference = None
    uuid: Uuid = None
    graphic_uuid: Annotated[
        str, Field(min_length=1, description="From list_placed_footprint_graphics.")
    ]
    points: Annotated[
        list[Vertex], Field(min_length=3, description="The new corners, in the footprint's frame.")
    ]


class EditPlacedFootprintGraphicOutput(BoardEditOutput):
    graphic_uuid: str
    kind: str
    points: list[XY]


def _graphic(footprint: Node, uuid: str) -> Node:
    found = next((n for n in graphics_of(footprint) if item_id(n) == uuid), None)
    if found is None:
        raise OkmError(
            ErrorKind.NOT_FOUND,
            f"{reference_of(footprint)} has no graphic {uuid}.",
            what="graphic",
            name=uuid,
            field="graphic_uuid",
        )
    return found


async def edit_placed_footprint_graphic(
    args: EditPlacedFootprintGraphicInput, ctx: ToolContext
) -> EditPlacedFootprintGraphicOutput:
    def plan(changes: Changes) -> tuple[Node, int]:
        footprint = pick(changes.board, args.reference, args.uuid)
        graphic = _graphic(footprint, args.graphic_uuid)
        if not editable(graphic):
            kind = _KINDS[graphic.head]
            raise OkmError(
                ErrorKind.PLAN_BLOCKED,
                f"The {kind} {args.graphic_uuid} is not a polygon of one outline with straight "
                "sides, and it is never flattened. Nothing was changed.",
                reason="not_editable_polygon",
                field="graphic_uuid",
            )
        if is_locked(footprint) or is_locked(graphic):
            refuse_locked([footprint], "changed")
        copper = changes.board.layers.copper

        def change() -> None:
            outline = build("pts", *(build("xy", p.x, p.y) for p in args.points))
            graphic.replace(_outlines(graphic)[0], outline)

        changes.rebuild(footprint, change, lambda a, b: same_library_part(a, b, copper))
        return footprint, graphics_of(footprint).index(graphic)

    result = await edit_footprints(ctx, args, plan, "edit_placed_footprint_graphic")
    planned, index = result.value
    footprint = result.item(planned)
    graphics = graphics_of(footprint)
    found = next((n for n in graphics if item_id(n) == args.graphic_uuid), graphics[index])
    return EditPlacedFootprintGraphicOutput(
        graphic_uuid=item_id(found) or args.graphic_uuid,
        kind=_KINDS[found.head],
        points=_corners(_outlines(found)[0]),
        **result.fields(),
    )


# set_placed_footprint_models --------------------------------------------------------------------


class Vector(Item):
    x: float = 0
    y: float = 0
    z: float = 0


class Scale(Item):
    x: float = 1
    y: float = 1
    z: float = 1

    @field_validator("x", "y", "z")
    @classmethod
    def _not_zero(cls, value: float) -> float:
        if value == 0:
            raise ValueError("a scale of 0 hides the model; leave it out or use visible: false")
        return value


class ModelEntry(Item):
    path: Annotated[
        str,
        Field(
            min_length=1,
            pattern=r"^\s*\S",
            description="Stored as given; may use ${VARIABLES}, such as ${KICAD9_3DMODEL_DIR}.",
        ),
    ]
    offset: Annotated[Vector, Field(description="Millimetres.")] = Vector()
    rotation: Annotated[Vector, Field(description="Degrees.")] = Vector()
    scale: Scale = Scale()
    visible: bool = True
    opacity: Annotated[float, Field(ge=0, le=1)] = 1


class SetPlacedFootprintModelsInput(BoardEditInput):
    reference: Reference = None
    uuid: Uuid = None
    references: Annotated[
        list[str] | None, Field(min_length=1, description='Several designators; ["*"] for all.')
    ] = None
    mode: Literal["inspect", "append", "replace", "remove", "upsert"]
    model_index: Annotated[int | None, Field(ge=0, description="For replace and remove.")] = None
    expected_models_revision: Annotated[
        str | None,
        Field(description="From inspect. Needed for replace, remove and append on one footprint."),
    ] = None
    model: Annotated[ModelEntry | None, Field(description="For append, replace and upsert.")] = None


class ModelState(Record):
    index: int
    path: str
    offset: Vector
    rotation: Vector
    scale: Vector
    visible: bool
    opacity: float


class ModelsOfFootprint(Record):
    reference: str
    uuid: str
    models_revision: str
    model_count: int
    models: list[ModelState]
    result: Literal["inspected", "added", "replaced", "removed", "unchanged"]


class SetPlacedFootprintModelsOutput(BoardEditOutput):
    mode: str
    items: list[ModelsOfFootprint]


def models_revision(footprint: Node) -> str:
    facts = [model_facts(n) for n in footprint.find_all("model")]
    digest = hashlib.sha256(json.dumps(facts, sort_keys=True).encode()).hexdigest()
    return f"m1:{digest[:16]}"


def _state(index: int, node: Node) -> ModelState:
    facts = model_facts(node)
    return ModelState(
        index=index,
        path=facts["path"],
        offset=Vector(**dict(zip("xyz", facts["offset"], strict=True))),
        rotation=Vector(**dict(zip("xyz", facts["rotate"], strict=True))),
        scale=Vector(**dict(zip("xyz", facts["scale"], strict=True))),
        visible=not facts["hidden"],
        opacity=facts["opacity"],
    )


def _items(footprints: Sequence[Node], results: dict[str, str]) -> list[ModelsOfFootprint]:
    return [
        ModelsOfFootprint(
            reference=reference_of(f),
            uuid=item_id(f) or "",
            models_revision=models_revision(f),
            model_count=len(models := list(f.find_all("model"))),
            models=[_state(i, n) for i, n in enumerate(models)],
            result=results.get(item_id(f) or "", "inspected"),  # pyright: ignore[reportArgumentType]
        )
        for f in sorted(footprints, key=lambda f: natural_key(reference_of(f)))
    ]


def _model_node(model: ModelEntry) -> Node:
    def xyz(head: str, v: Vector | Scale) -> Node:
        return build(head, build("xyz", v.x, v.y, v.z))

    return build(
        "model",
        model.path,
        None if model.visible else build("hide", True),
        build("opacity", model.opacity) if model.opacity != 1 else None,
        xyz("offset", model.offset),
        xyz("scale", model.scale),
        xyz("rotate", model.rotation),
    )


def _file_name(path: str) -> str:
    return path.replace("\\", "/").rsplit("/", 1)[-1].casefold()


def _targets(args: SetPlacedFootprintModelsInput, changes_board: Any) -> list[Node]:
    if args.references == ["*"]:
        return changes_board.footprints()
    return pick_some(changes_board, args.reference, args.uuid, args.references, optional=False)


def _check(args: SetPlacedFootprintModelsInput) -> None:
    mode = args.mode
    single = args.references is None or (len(args.references) == 1 and args.references != ["*"])
    if mode in ("replace", "remove") and not single:
        raise bad("references", "one_footprint", f"The mode {mode} works on one footprint.")
    if mode in ("replace", "remove") and args.model_index is None:
        raise bad("model_index", "missing", f"The mode {mode} needs model_index.")
    if mode in ("append", "replace", "upsert") and args.model is None:
        raise bad("model", "missing", f"The mode {mode} needs a model.")
    if mode in ("inspect", "remove") and args.model is not None:
        raise bad("model", "not_used", f"The mode {mode} takes no model.")
    guarded = mode in ("replace", "remove") or (mode == "append" and single)
    if guarded and args.expected_models_revision is None:
        raise bad(
            "expected_models_revision",
            "missing",
            f"The mode {mode} on one footprint needs the models_revision of inspect.",
        )


def _edit_models(args: SetPlacedFootprintModelsInput, footprint: Node) -> str | None:
    """Change the models of one footprint in memory; returns its result, or None for no change."""
    if args.expected_models_revision is not None:
        found = models_revision(footprint)
        if found != args.expected_models_revision:
            raise OkmError(
                ErrorKind.STALE_TARGET,
                f"The models of {reference_of(footprint)} changed since inspect. Nothing was "
                "changed.",
                expected=args.expected_models_revision,
                actual=found,
                field="expected_models_revision",
            )
    models = list(footprint.find_all("model"))
    if args.model_index is not None and args.model_index >= len(models):
        raise bad(
            "model_index",
            "out_of_range",
            f"{reference_of(footprint)} has {len(models)} models; index {args.model_index} "
            "is not one of them.",
        )
    if args.mode == "remove":
        footprint.remove(models[args.model_index or 0])
        return "removed"
    assert args.model is not None
    node = _model_node(args.model)
    if args.mode == "replace":
        footprint.replace(models[args.model_index or 0], node)
        return "replaced"
    same = [n for n in models if _file_name(n.get(0) or "") == _file_name(args.model.path)]
    if args.mode == "upsert" and same:
        if model_facts(same[0]) == model_facts(node) and len(same) == 1:
            return None
        footprint.replace(same[0], node)
        for extra in same[1:]:
            footprint.remove(extra)
        return "replaced"
    if models:
        footprint.insert_after(models[-1], node)
    else:
        footprint.append(node)
    return "added"


async def _warn_missing(ctx: ToolContext, board: Path, raw: str) -> None:
    """Warn when a model file that can be found does not exist. KiCad shows no model then."""
    if raw.startswith("kicad-embed:"):
        return
    libs = await board_libraries(ctx, board)
    project = {"KIPRJMOD": str(libs.project_dir or board.parent)}
    text, unresolved = libs.paths.expand(raw, project)
    if unresolved:
        return
    try:
        path = resolve_path(text, ctx.settings, base=libs.project_dir or board.parent)
    except OkmError:
        return
    if not Path(path).is_file():
        ctx.warn("model_file_not_found", f"{raw}: there is no file {path}.")


async def set_placed_footprint_models(
    args: SetPlacedFootprintModelsInput, ctx: ToolContext
) -> SetPlacedFootprintModelsOutput:
    _check(args)
    if args.mode == "inspect":
        read = await read_board(ctx, args.board, "auto")
        footprints = _targets(args, read.board)
        return SetPlacedFootprintModelsOutput(
            mode="inspect",
            items=_items(footprints, {}),
            source="live" if read.source == "live" else "file",
            revision=read.board.revision,
            changed=False,
        )

    def plan(changes: Changes) -> tuple[list[Node], dict[str, str]]:
        footprints = _targets(args, changes.board)
        results: dict[str, str] = {}
        for footprint in footprints:
            outcome: list[str | None] = []

            def change(footprint: Node = footprint, outcome: list[str | None] = outcome) -> None:
                outcome.append(_edit_models(args, footprint))

            probe = footprint.copy()
            if _edit_models(args, probe) is None:
                results[item_id(footprint) or ""] = "unchanged"
                continue
            changes.rebuild(footprint, change, _same_models)
            results[item_id(footprint) or ""] = outcome[0] or "unchanged"
        return footprints, results

    result = await edit_footprints(ctx, args, plan, "set_placed_footprint_models")
    planned, results = result.value
    if args.model is not None and result.changed:
        await _warn_missing(ctx, Path(args.board), args.model.path)
    return SetPlacedFootprintModelsOutput(
        mode=args.mode,
        items=_items([result.item(f) for f in planned], results),
        **result.fields(),
    )


def _same_models(a: Node, b: Node) -> bool:
    return [model_facts(n) for n in a.find_all("model")] == [
        model_facts(n) for n in b.find_all("model")
    ]
