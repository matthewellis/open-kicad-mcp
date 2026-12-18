# SPDX-License-Identifier: Apache-2.0
"""copy_schematic_items, and the copying that design blocks share (A-INV-SCH-11)."""

from __future__ import annotations

from collections.abc import Iterator, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Annotated, Literal

from pydantic import Field

from open_kicad_mcp.errors import ErrorKind, OkmError
from open_kicad_mcp.handles import file_revision
from open_kicad_mcp.kicad.documents import new_uuid
from open_kicad_mcp.kicad.formats import FormatInfo, inspect
from open_kicad_mcp.kicad.schematic import tables
from open_kicad_mcp.kicad.schematic.edit import DesignEdit, SheetEdit, edit_design, sheet_path
from open_kicad_mcp.kicad.schematic.embedding import (
    cache,
    embedded,
    find_property,
    relaid,
    to_format,
)
from open_kicad_mcp.kicad.schematic.hierarchy import node_property
from open_kicad_mcp.kicad.schematic.instances import (
    Numbers,
    SheetUses,
    check_instances,
    instance_data,
    is_annotated,
    references,
    split_reference,
)
from open_kicad_mcp.kicad.schematic.placement import place_symbol_node
from open_kicad_mcp.kicad.schematic.sheet_boxes import Box, escape_name
from open_kicad_mcp.kicad.schematic.sheet_uses import (
    Linker,
    child_tree,
    file_property,
    on_disk,
    same_file,
)
from open_kicad_mcp.kicad.schematic.symbols import mm
from open_kicad_mcp.kicad.sexpr import Document, Node, parse, read_bytes
from open_kicad_mcp.server import ToolContext
from open_kicad_mcp.toolsets import Record

from ..analysis.common import Region
from ..common import SheetEditInput, SheetOutput

Annotation = Literal["keep", "reset", "increment"]

GRID_MM = 1.27

#: Top-level items of a sheet that can be copied.
COPYABLE = frozenset(
    {"symbol", "wire", "bus", "bus_entry", "junction", "no_connect", "text", "text_box"}
    | {"label", "global_label", "hierarchical_label", "directive_label", "netclass_flag"}
    | {"rectangle", "polyline", "arc", "circle", "bezier", "image", "table", "rule_area"}
    | {"sheet", "group"}
)
_POINTS = frozenset({"at", "start", "end", "mid", "center", "xy"})
#: Lists whose positions belong to something else, or that are not positions at all.
_NOT_MOVED = frozenset({"lib_symbols", "instances"})


def item_id(node: Node) -> str:
    return tables.table_id(node) if node.head == "table" else node.value_of("uuid") or ""


@dataclass(frozen=True)
class Created:
    source_uuid: str
    uuid: str
    kind: str
    reference: str | None = None


@dataclass
class Copied:
    created: list[Created] = field(default_factory=list[Created])
    uuid_map: dict[str, str] = field(default_factory=dict[str, str])
    offset: tuple[float, float] = (0.0, 0.0)
    sheets: list[str] = field(default_factory=list[str])


# Selecting -------------------------------------------------------------------------------------


def _points(node: Node) -> Iterator[tuple[float, float]]:
    """Every position in an item, its fields left out, and the far corner of boxes."""
    stack = [node]
    while stack:
        item = stack.pop()
        for child in item.nodes():
            if child.head in ("property", *_NOT_MOVED):
                continue
            if child.head in _POINTS:
                x, y = child.get_float(0, 0.0) or 0.0, child.get_float(1, 0.0) or 0.0
                yield x, y
                size = item.find("size") if child.head == "at" else None
                if size is not None and item.head in {"sheet", "text_box", "table_cell", "image"}:
                    yield x + (size.get_float(0, 0.0) or 0.0), y + (size.get_float(1, 0.0) or 0.0)
            stack.append(child)


def select(
    root: Node,
    *,
    uuids: Sequence[str] | None = None,
    references_: Sequence[str] | None = None,
    region: Region | None = None,
    pins: dict[str, list[tuple[float, float]]] | None = None,
) -> list[Node]:
    """The items picked by UUID, designator or a region they lie in completely."""
    items = [n for n in root.nodes() if n.head in COPYABLE]
    chosen: list[Node] = []
    if uuids:
        known = {item_id(n): n for n in items}
        missing = [u for u in uuids if u not in known]
        if missing:
            raise OkmError(
                ErrorKind.NOT_FOUND,
                f"The sheet has no item {missing[0]}.",
                what="item",
                name=missing[0],
                missing=missing,
            )
        chosen += [known[u] for u in uuids]
    if references_:
        symbols = [n for n in items if n.head == "symbol"]
        for reference in references_:
            found = [s for s in symbols if node_property(s, "Reference") == reference]
            if not found:
                raise OkmError(
                    ErrorKind.NOT_FOUND,
                    f"No symbol on the sheet is {reference}.",
                    what="symbol",
                    name=reference,
                )
            chosen += found
    if region is not None:
        (left, right), (top, bottom) = (
            sorted((region.x1, region.x2)),
            sorted((region.y1, region.y2)),
        )

        def inside(point: tuple[float, float]) -> bool:
            x, y = point
            return left - 1e-6 <= x <= right + 1e-6 and top - 1e-6 <= y <= bottom + 1e-6

        for item in items:
            points = list(_points(item))
            if item.head == "symbol" and pins is not None:
                points += pins.get(item.value_of("uuid") or "", [])
            if points and all(inside(p) for p in points):
                chosen.append(item)
    return list(dict.fromkeys(chosen))


# Copying ---------------------------------------------------------------------------------------


def snapped_offset(items: Sequence[Node], dx: float, dy: float) -> tuple[float, float]:
    """An offset that puts the first symbol on the grid; the rest keep their places around it."""
    first = next((i for i in items if i.head in {"symbol", "sheet"}), None)
    at = first.find("at") if first is not None else None
    if at is None:
        return dx, dy
    x, y = at.get_float(0, 0.0) or 0.0, at.get_float(1, 0.0) or 0.0
    to_x = round(round((x + dx) / GRID_MM) * GRID_MM, 4)
    to_y = round(round((y + dy) / GRID_MM) * GRID_MM, 4)
    return round(to_x - x, 4), round(to_y - y, 4)


def _translate(node: Node, dx: float, dy: float) -> None:
    stack = [node]
    while stack:
        item = stack.pop()
        for child in item.nodes():
            if child.head in _NOT_MOVED:
                continue
            if child.head in _POINTS and len(child.atoms()) >= 2:
                child.set(0, round((child.get_float(0, 0.0) or 0.0) + dx, 4))
                child.set(1, round((child.get_float(1, 0.0) or 0.0) + dy, 4))
            stack.append(child)


def _renew_uuids(node: Node, uuid_map: dict[str, str]) -> None:
    for child in node.walk():
        if child.head == "uuid" and (old := child.get(0)):
            new = uuid_map.setdefault(old, new_uuid())
            child.set(0, new)


def _canonical(node: Node) -> tuple[object, ...]:
    return tuple(_canonical(c) if isinstance(c, Node) else c.value for c in node.children)


def merge_definitions(
    target: SheetEdit, source: Node, lib_ids: Sequence[str], source_info: FormatInfo
) -> None:
    """Copy the definitions that the target sheet lacks; refuse ones it has differently."""
    for lib_id in dict.fromkeys(lib_ids):
        new = embedded(source, lib_id)
        if new is None:
            raise OkmError(
                ErrorKind.NOT_FOUND,
                f"The source has no definition of {lib_id}.",
                what="symbol",
                name=lib_id,
            )
        new = relaid(new)
        if source_info.major != target.info.major:
            to_format(new, target.info)
        old = embedded(target.root, lib_id)
        if old is None:
            cache(target.root).append(new)
        elif _canonical(old) != _canonical(new):
            raise OkmError(
                ErrorKind.CONFLICT,
                f"{target.path.name} has another definition of {lib_id} than the source.",
                reason="lib_symbol_conflict",
                hint="Update the symbol from the library on one side first.",
                lib_id=lib_id,
            )


@dataclass
class Namer:
    """Designators for the copied symbols, in every use of the target sheet."""

    uses: SheetUses
    numbers: Numbers
    annotation: Annotation
    taken: frozenset[str]
    #: Source designator to the new ones, so units of one part stay together.
    given: dict[str, list[str]] = field(default_factory=dict[str, list[str]])

    def names(self, symbol: Node) -> list[str]:
        reference = node_property(symbol, "Reference")
        if reference in self.given:
            return self.given[reference]
        prefix, digits = split_reference(reference)
        power = reference.startswith("#")
        width = len(digits) if digits.startswith("0") else 0
        count = len(self.uses.paths)
        if self.annotation == "keep" and not (power and reference in self.taken):
            if is_annotated(reference) and reference in self.taken:
                raise OkmError(
                    ErrorKind.CONFLICT,
                    f"{reference} is in use in the target's design already.",
                    reason="reference_in_use",
                    hint='Use annotation "increment" or "reset".',
                    references=[reference],
                )
            self.numbers.reserve(reference)
            names = [reference] + [
                self.numbers.next(prefix, width=width) if is_annotated(reference) else reference
                for _ in range(count - 1)
            ]
        elif self.annotation == "reset" and not power:
            names = [f"{prefix}?"] * count
        else:
            names = [self.numbers.next(prefix, width=width) for _ in range(count)]
        self.given[reference] = names
        return names


def new_namer(target: SheetEdit, annotation: Annotation) -> Namer:
    """Designators for symbols added to ``target``, numbered against the saved design."""
    uses = check_instances(target)
    used = [r for r in references(target.hierarchy) if is_annotated(r)]
    return Namer(uses, Numbers(used), annotation, frozenset(used))


def copy_into(
    design: DesignEdit,
    target: SheetEdit,
    *,
    source: Node,
    source_path: Path,
    items: Sequence[Node],
    offset: tuple[float, float],
    annotation: Annotation,
    linker: Linker | None = None,
    namer: Namer | None = None,
) -> Copied:
    """Add copies of ``items`` of ``source`` to ``target``, moved by ``offset``."""
    source_info = inspect(Document(source))
    if (source_info.major or 0) > (target.info.major or 0):
        raise OkmError(
            ErrorKind.UNSUPPORTED_CAPABILITY,
            f"The items come from a KiCad {source_info.major} sheet and {target.path.name} is in "
            f"the KiCad {target.info.major} format, which may not hold them.",
            capability="fmt_schematic_version",
            required_version=f"{source_info.major}.0",
        )
    symbols = [i for i in items if i.head == "symbol"]
    result = Copied(offset=offset)
    if symbols:
        namer = namer or new_namer(target, annotation)
        merge_definitions(
            target, source, [s.value_of("lib_id") or "" for s in symbols], source_info
        )
    groups = [i for i in items if i.head == "group"]
    for item in items:
        if item.head == "group":
            continue
        copy = relaid(item)
        _translate(copy, *offset)
        _renew_uuids(copy, result.uuid_map)
        reference = None
        if copy.head == "symbol":
            assert namer is not None
            for data in list(copy.find_all("instances")):
                copy.remove(data)
            names = namer.names(item)
            reference = names[0]
            field_node = find_property(copy, "Reference")
            if field_node is not None:
                field_node.set(1, reference)
            unit = int(copy.value_of("unit") or "1")
            copy.append(instance_data(namer.uses, names, unit))
            place_symbol_node(target.root, copy)
        elif copy.head == "sheet":
            _copy_box(design, target, copy, source_path, linker)
            result.sheets.append(copy.value_of("uuid") or "")
        else:
            target.place(copy)
        result.created.append(Created(item_id(item), item_id(copy), copy.head, reference))
    for group in groups:
        if (target.info.major or 0) < 10:
            raise OkmError(
                ErrorKind.UNSUPPORTED_CAPABILITY,
                f"{target.path.name} is in a format without schematic groups.",
                capability="fmt_groups_sch",
                required_version="10.0",
            )
        copy = relaid(group)
        members = copy.find("members")
        if members is not None:
            for atom in list(members.atoms()):
                if atom.value in result.uuid_map:
                    members.set(members.atoms().index(atom), result.uuid_map[atom.value])
                else:
                    members.remove(atom)
        _renew_uuids(copy, result.uuid_map)
        target.place(copy)
        result.created.append(Created(item_id(group), item_id(copy), "group"))
    return result


def _copy_box(
    design: DesignEdit, target: SheetEdit, box_node: Node, source_path: Path, linker: Linker | None
) -> None:
    """A copied sheet box shows the same child file: one more use of it (C.6)."""
    box = Box(box_node)
    child = on_disk((source_path.parent / box.file.replace("\\", "/")).resolve())
    if same_file(child, target.path):
        raise _recursive(child, target.path)
    try:
        tree = child_tree(target.path, child, design.ctx.settings.allowed_roots)
    except OkmError as exc:
        if exc.reason == "hierarchy_cycle":
            raise _recursive(child, target.path) from exc
        raise
    for data in list(box_node.find_all("instances")):
        box_node.remove(data)
    for name in ("Sheetfile", "Sheet file"):
        prop = find_property(box_node, name)
        if prop is not None:
            prop.set(1, file_property(target.path, child))
    names = {Box(n).name for n in target.root.find_all("sheet")}
    name, number = box.name, 1
    while name in names:
        name, number = f"{box.name}_{number}", number + 1
    if name != box.name:
        for key in ("Sheetname", "Sheet name"):
            prop = find_property(box_node, key)
            if prop is not None:
                prop.set(1, escape_name(name))
    target.place(box_node)
    owner = target.hierarchy
    uses = [use.uuid_path for use in owner.uses(target.path)]
    linker = linker or Linker(design, owner)
    linker.number_pages(box_node, uses)
    known = owner.uses(child)
    linker.link(
        tree, uses, box_node.value_of("uuid") or "", model=known[0].uuid_path if known else None
    )


def _recursive(child: Path, target: Path) -> OkmError:
    return OkmError(
        ErrorKind.INVALID_ARGUMENT,
        f"{target.name} is {child.name} or lies below it, so the copy would contain itself.",
        field="target",
        reason="recursive_sheet",
    )


# The tool --------------------------------------------------------------------------------------


class CopyInput(SheetEditInput):
    uuids: Annotated[list[str] | None, Field(description="Items to copy, by UUID.")] = None
    references: Annotated[
        list[str] | None, Field(description="Symbols to copy, every unit, by designator.")
    ] = None
    region: Annotated[
        Region | None, Field(description="Copy everything that lies completely inside (mm).")
    ] = None
    target: Annotated[
        str | None, Field(description="Sheet to copy to, in the same project; default: the same.")
    ] = None
    dx: Annotated[float, Field(description="Offset in mm; symbol origins end on the grid.")]
    dy: float
    annotation: Annotated[
        Annotation,
        Field(
            description="keep the designators (refused if taken), reset them to R? and the "
            "like, or increment to the next free numbers."
        ),
    ] = "reset"
    include_sheets: Annotated[
        bool, Field(description="Copy sheet boxes too; a copy shows the same child file.")
    ] = True
    allow_net_merge: bool = False
    dry_run: bool = False


class CreatedItem(Record):
    source_uuid: str
    uuid: str
    kind: str
    reference: str | None = None


class CopyOutput(SheetOutput):
    created: list[CreatedItem]
    uuid_map: dict[str, str]
    offset: dict[str, float]
    junctions_added: int
    wires_split: int
    revisions: dict[str, str]


async def copy_schematic_items(args: CopyInput, ctx: ToolContext) -> CopyOutput:
    if not (args.uuids or args.references or args.region):
        raise OkmError(
            ErrorKind.INVALID_ARGUMENT,
            "Name the items by uuids, references or region.",
            field="uuids",
            reason="empty_selection",
        )
    source_path = on_disk(sheet_path(ctx, args.schematic))
    target_path = on_disk(sheet_path(ctx, args.target)) if args.target else source_path

    def plan(design: DesignEdit) -> tuple[Copied, int, int, Path]:
        target = design.sheet(target_path, args.expected_revision)
        target.allow_net_merge = args.allow_net_merge
        source = target if same_file(source_path, target_path) else design.sheet(source_path)
        if target.hierarchy.root.path != source.hierarchy.root.path:
            raise OkmError(
                ErrorKind.INVALID_ARGUMENT,
                f"{target_path.name} is not in the same design as {source_path.name}.",
                field="target",
                reason="other_project",
            )
        graph = source.graph()
        pins: dict[str, list[tuple[float, float]]] = {}
        for pin in graph.pins:
            pins.setdefault(pin.symbol.uuid, []).append(_mm(pin.at))
        snapshot = parse(source.document.to_bytes()).root
        items = select(
            snapshot, uuids=args.uuids, references_=args.references, region=args.region, pins=pins
        )
        if not args.include_sheets:
            items = [i for i in items if i.head != "sheet"]
        if not items:
            raise OkmError(
                ErrorKind.INVALID_ARGUMENT,
                "Nothing lies in the selection.",
                field="region",
                reason="empty_selection",
            )
        offset = snapped_offset(items, args.dx, args.dy)
        if offset != (args.dx, args.dy):
            ctx.warn(
                "offset_snapped",
                f"The offset became ({offset[0]}, {offset[1]}) so that symbols stay on the grid.",
            )
        copied = copy_into(
            design,
            target,
            source=snapshot,
            source_path=source_path,
            items=items,
            offset=offset,
            annotation=args.annotation,
        )
        settled = target.settle()
        return copied, len(settled.junctions_added), settled.wires_split, target.path

    result = await edit_design(ctx, plan, dry_run=args.dry_run)
    copied, junctions, split, path = result.value
    written = result.changed.get(path)
    return CopyOutput(
        schematic=str(path),
        revision=written.revision if written is not None else _revision(path),
        changed=bool(result.changed) and not args.dry_run,
        created=[CreatedItem(**c.__dict__) for c in copied.created],
        uuid_map=copied.uuid_map,
        offset={"dx": copied.offset[0], "dy": copied.offset[1]},
        junctions_added=junctions,
        wires_split=split,
        revisions={str(p): f.revision for p, f in result.changed.items()},
    )


def _mm(point: tuple[int, int]) -> tuple[float, float]:
    return mm(point[0]), mm(point[1])


def _revision(path: Path) -> str:
    return file_revision(read_bytes(path))
