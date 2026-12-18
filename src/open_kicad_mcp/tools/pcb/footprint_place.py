# SPDX-License-Identifier: Apache-2.0
"""Adding footprints: from a library, as an array, and as copies."""

from __future__ import annotations

import math
import re
from collections.abc import Sequence
from typing import Annotated, Literal

import anyio.to_thread
from pydantic import Field

from open_kicad_mcp.errors import ErrorKind, OkmError
from open_kicad_mcp.kicad.board import BoardDoc, Point, board_path, facts_of
from open_kicad_mcp.kicad.board.footprint_model import normal_angle, reference_of
from open_kicad_mcp.kicad.board.footprints import duplicate, instantiate, require_flip
from open_kicad_mcp.kicad.board.placing import board_libraries, new_reference
from open_kicad_mcp.kicad.board.schemas import (
    XY,
    BoardEditInput,
    BoardEditOutput,
    Millimetres,
    PositiveMm,
)
from open_kicad_mcp.kicad.libraries import (
    Kind,
    Libraries,
    footprint_names,
    nearest,
)
from open_kicad_mcp.kicad.sexpr import Node, parse_file
from open_kicad_mcp.server import ToolContext
from open_kicad_mcp.toolsets import Record

from .footprint_common import (
    Changes,
    Degrees,
    Name,
    Placement,
    Reference,
    Side,
    Uuid,
    bad,
    edit_footprints,
    pick,
    placement,
    summary,
)

MAX_ARRAY = 2000
LibraryFootprint = Annotated[
    Name,
    Field(description="Library:Footprint, or a bare name that only one library has."),
]


async def load_footprint(ctx: ToolContext, board: str, raw: str) -> tuple[str, Node]:
    """A library footprint by id or bare name, from the board's project or the global table."""
    libs = await board_libraries(ctx, board_path(ctx, board))

    def work() -> tuple[str, Node]:
        lib_id = raw if ":" in raw else only_library(libs, raw)
        path = libs.footprint_file(lib_id)
        root = parse_file(path).root
        if root.head not in ("footprint", "module"):
            raise bad("footprint", "wrong_file_type", f"{path.name} is not a footprint.")
        return lib_id, root

    return await anyio.to_thread.run_sync(work)


def only_library(libs: Libraries, name: str) -> str:
    """The library id of a footprint that exactly one library has."""
    found: list[str] = []
    everything: list[str] = []
    for library in libs.effective(Kind.FOOTPRINT):
        path = library.row.path
        if path is None or not library.row.is_kicad or not path.is_dir():
            continue
        names = footprint_names(path)
        everything += [f"{library.nickname}:{n}" for n in names]
        found += [f"{library.nickname}:{name}"] if name in names else []
    if len(found) == 1:
        return found[0]
    if found:
        raise OkmError(
            ErrorKind.AMBIGUOUS_TARGET,
            f"{len(found)} libraries have a footprint called {name}.",
            hint="Give the library too, as Library:Footprint.",
            candidates=found,
        )
    similar = [n for n in everything if name.lower() in n.lower()][:5]
    bare = {n.partition(":")[2]: n for n in everything}
    raise OkmError(
        ErrorKind.NOT_FOUND,
        f"No library has a footprint called {name}.",
        what="footprint",
        name=name,
        suggestions=similar or [bare[n] for n in nearest(name, bare)],
    )


# place_footprint --------------------------------------------------------------------------------


class PlaceFootprintInput(BoardEditInput):
    footprint: LibraryFootprint
    reference: Annotated[Name, Field(description="Must not be on the board yet.")]
    value: Annotated[str | None, Field(description="Default: the library's value.")] = None
    x: Millimetres
    y: Millimetres
    rotation: Degrees = 0
    layer: Annotated[
        Side, Field(description="B.Cu: placed on the front, then flipped, which negates rotation.")
    ] = "F.Cu"
    locked: bool = False
    allow_duplicate_reference: Annotated[
        bool,
        Field(
            description="Place it even if the board has a footprint with this reference, as "
            "KiCad allows for board-only parts such as several POLY shapes. Tools then need its "
            "uuid to address it."
        ),
    ] = False


class PlaceFootprintOutput(BoardEditOutput):
    reference: str
    uuid: str
    footprint: str
    value: str
    x: float
    y: float
    rotation: float
    layer: str
    pad_count: int


def _place(
    changes: Changes,
    library: tuple[str, Node],
    reference: str,
    value: str | None,
    at: Point,
    rotation: float,
    side: str,
    locked: bool = False,
) -> Node:
    """Add a footprint. On the back it is flipped after it was turned, which negates the angle."""
    edit = changes.edit
    if side == "B.Cu" and edit.live:
        require_flip(edit.version)
    lib_id, root = library
    made = instantiate(
        root,
        edit,
        lib_id=lib_id,
        reference=reference,
        value=value,
        at=at,
        rotation=normal_angle(rotation),
        side=side,
        locked=locked,
    )
    return edit.add(*made)


async def place_footprint(args: PlaceFootprintInput, ctx: ToolContext) -> PlaceFootprintOutput:
    library = await load_footprint(ctx, args.board, args.footprint)

    def plan(changes: Changes) -> Node:
        try:
            new_reference(changes.board, args.reference, "")
        except OkmError as exc:
            if not args.allow_duplicate_reference or exc.reason != "reference_exists":
                raise
            ctx.warn(
                "duplicate_reference",
                f"The board already has a footprint {args.reference}; address each by uuid.",
            )
        at = (args.x, args.y)
        return _place(
            changes, library, args.reference, args.value, at, args.rotation, args.layer, args.locked
        )

    result = await edit_footprints(ctx, args, plan, "place_footprint")
    node = result.item(result.value)
    info = summary(node)
    del info["locked"]
    return PlaceFootprintOutput(**info, pad_count=len(facts_of(node)["pads"]), **result.fields())


# place_footprint_array --------------------------------------------------------------------------


class PlaceFootprintArrayInput(BoardEditInput):
    footprint: LibraryFootprint
    pattern: Literal["grid", "circular"] = "grid"
    x: Annotated[Millimetres, Field(description="First element of a grid; centre of a circle.")]
    y: Millimetres
    columns: Annotated[int | None, Field(ge=1, description="Grid.")] = None
    rows: Annotated[int | None, Field(ge=1, description="Grid. Default: 1.")] = None
    column_spacing: Annotated[Millimetres | None, Field(description="Grid.")] = None
    row_spacing: Annotated[Millimetres | None, Field(description="Grid. Default: 0.")] = None
    count: Annotated[int | None, Field(ge=1, description="Circular.")] = None
    radius: Annotated[PositiveMm | None, Field(description="Circular.")] = None
    start_angle: Annotated[
        Degrees | None, Field(description="Circular. Counter-clockwise from the right.")
    ] = None
    angle_step: Annotated[Degrees | None, Field(description="Circular. Default: 360/count.")] = None
    rotate_with_angle: Annotated[
        bool | None, Field(description="Circular: turn each element with its angle. Default: true.")
    ] = None
    rotation: Degrees = 0
    layer: Side = "F.Cu"
    reference_prefix: Name = "U"
    reference_start: Annotated[
        int | None, Field(ge=0, description="Default: the lowest start without a clash.")
    ] = None
    value: str | None = None


class ArrayElement(Record):
    reference: str
    uuid: str
    x: float
    y: float
    rotation: float


class PlaceFootprintArrayOutput(BoardEditOutput):
    placed_count: int
    footprints: list[ArrayElement]


_GRID = ("columns", "rows", "column_spacing", "row_spacing")
_CIRCLE = ("count", "radius", "start_angle", "angle_step", "rotate_with_angle")


def array_places(args: PlaceFootprintArrayInput) -> list[tuple[Point, float]]:
    """The position and rotation of every element (A-PCB-21)."""
    circular = args.pattern == "circular"
    for name in _GRID if circular else _CIRCLE:
        if getattr(args, name) is not None:
            message = f"A {args.pattern} array has no {name}."
            raise bad(name, "property_not_applicable", message)

    def needed(name: str) -> float:
        value = getattr(args, name)
        if value is None:
            raise bad(name, "missing", f"A {args.pattern} array needs {name}.")
        return value

    total = args.count if circular else (args.columns or 0) * (args.rows or 1)
    if (total or 0) > MAX_ARRAY:
        field = "count" if circular else "columns"
        raise bad(field, "too_many", f"An array has at most {MAX_ARRAY} elements.")
    if circular:
        count, radius = int(needed("count")), needed("radius")
        step = 360 / count if args.angle_step is None else args.angle_step
        if count > 1 and not step % 360:
            raise bad("angle_step", "zero_step", "The elements would be on top of each other.")
        places: list[tuple[Point, float]] = []
        for i in range(count):
            angle = (args.start_angle or 0) + i * step
            turn = args.rotation + (0 if args.rotate_with_angle is False else angle)
            x = args.x + radius * math.cos(math.radians(angle))
            places.append(((x, args.y - radius * math.sin(math.radians(angle))), turn))
        return places
    columns, rows = int(needed("columns")), args.rows or 1
    dx = needed("column_spacing") if columns > 1 else 0.0
    dy = args.row_spacing or 0.0
    for name, steps, pitch in (("column_spacing", columns, dx), ("row_spacing", rows, dy)):
        if steps > 1 and not pitch:
            raise bad(name, "zero_step", "The elements would be on top of each other.")
    return [
        ((args.x + c * dx, args.y + r * dy), args.rotation)
        for r in range(rows)
        for c in range(columns)
    ]


def _array_references(board: BoardDoc, prefix: str, start: int | None, count: int) -> list[str]:
    used = {reference_of(n) for n in board.footprints()}
    if start is None:
        start = 1
        while clashes := [i for i in range(start, start + count) if f"{prefix}{i}" in used]:
            start = clashes[-1] + 1
    wanted = [f"{prefix}{start + i}" for i in range(count)]
    if taken := [r for r in wanted if r in used]:
        raise OkmError(
            ErrorKind.CONFLICT,
            f"Already on the board: {', '.join(taken)}. Nothing was changed.",
            reason="reference_exists",
            details=taken,
        )
    return wanted


async def place_footprint_array(
    args: PlaceFootprintArrayInput, ctx: ToolContext
) -> PlaceFootprintArrayOutput:
    places = array_places(args)
    library = await load_footprint(ctx, args.board, args.footprint)

    def plan(changes: Changes) -> list[Node]:
        names = _array_references(
            changes.board, args.reference_prefix, args.reference_start, len(places)
        )
        return [
            _place(changes, library, name, args.value, at, turn, args.layer)
            for name, (at, turn) in zip(names, places, strict=True)
        ]

    result = await edit_footprints(ctx, args, plan, "place_footprint_array")
    made = [placement(result.item(n)) for n in result.value]
    return PlaceFootprintArrayOutput(
        placed_count=len(made),
        footprints=[
            ArrayElement(**{k: v for k, v in item.items() if k != "layer"}) for item in made
        ],
        **result.fields(),
    )


# duplicate_footprint ----------------------------------------------------------------------------


class DuplicateFootprintInput(BoardEditInput):
    reference: Reference = None
    uuid: Uuid = None
    count: Annotated[int, Field(ge=1, le=MAX_ARRAY)] = 1
    x: Annotated[Millimetres | None, Field(description="For one copy. Or give offset.")] = None
    y: Millimetres | None = None
    offset: Annotated[
        XY | None, Field(description="Distance from the source to copy 1, copy 1 to copy 2, ...")
    ] = None
    new_reference: Annotated[
        Name | None, Field(description="For the first copy. Default: the next free number.")
    ] = None
    rotation: Annotated[Degrees | None, Field(description="Default: as the source.")] = None


class DuplicateFootprintOutput(BoardEditOutput):
    source_footprint: str
    footprints: list[Placement]


def free_references(used: Sequence[str], like: str, count: int) -> list[str]:
    """The next free designators with the letters of ``like`` (A-PCB-21)."""
    match = re.match(r"\D*", like)
    prefix = (match[0] if match else "") or "U"
    taken, found, number = set(used), list[str](), 1
    while len(found) < count:
        if f"{prefix}{number}" not in taken:
            found.append(f"{prefix}{number}")
        number += 1
    return found


async def duplicate_footprint(
    args: DuplicateFootprintInput, ctx: ToolContext
) -> DuplicateFootprintOutput:
    absolute = args.x is not None or args.y is not None
    if absolute == (args.offset is not None):
        raise bad("x", "one_of", "Give either x and y, or offset.")
    if absolute and (args.x is None or args.y is None):
        raise bad("y" if args.y is None else "x", "missing", "Give both x and y.")
    if absolute and args.count > 1:
        raise bad("count", "needs_offset", "Several copies need offset instead of x and y.")

    def plan(changes: Changes) -> tuple[str, list[Node]]:
        board, edit = changes.board, changes.edit
        source = pick(board, args.reference, args.uuid)
        name = reference_of(source)
        if args.new_reference is not None:
            new_reference(board, args.new_reference, "")
        first = [args.new_reference] if args.new_reference is not None else []
        used = [reference_of(n) for n in board.footprints()] + first
        names = first + free_references(used, name, args.count - len(first))
        x, y = facts_of(source)["position"]
        copies: list[Node] = []
        for i, reference in enumerate(names, 1):
            if args.offset is None:
                assert args.x is not None
                assert args.y is not None
                at = (args.x, args.y)
            else:
                at = (x + i * args.offset.x, y + i * args.offset.y)
            made = duplicate(source, edit, reference=reference, at=at, rotation=args.rotation)
            copies.append(edit.add(*made))
        return name, copies

    result = await edit_footprints(ctx, args, plan, "duplicate_footprint")
    name, copies = result.value
    ctx.warn(
        "copies_not_in_schematic",
        "The copies are not in the schematic. Updating the board from it with "
        "delete_unused_footprints would remove them.",
    )
    return DuplicateFootprintOutput(
        source_footprint=name,
        footprints=[Placement(**placement(result.item(n))) for n in copies],
        **result.fields(),
    )
