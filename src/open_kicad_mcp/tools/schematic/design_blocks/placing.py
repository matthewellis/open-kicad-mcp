# SPDX-License-Identifier: Apache-2.0
"""place_design_block (A-INV-SCH-15: place, linked placement and board layout)."""

from __future__ import annotations

import os
import tempfile
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Annotated, Literal

import anyio
from pydantic import Field

from open_kicad_mcp.errors import ErrorKind, OkmError
from open_kicad_mcp.handles import file_revision, plan_revision
from open_kicad_mcp.kicad.board.access import BoardEdit, route_board
from open_kicad_mcp.kicad.board.footprint_model import field_node, place, rotation_of
from open_kicad_mcp.kicad.board.geometry import Point as BoardPoint
from open_kicad_mcp.kicad.board.geometry import rotate
from open_kicad_mcp.kicad.board.model import BoardDoc
from open_kicad_mcp.kicad.board.sync import (
    Loader,
    SchematicNetlist,
    SyncOptions,
    library_loader,
    plan_sync,
    read_schematic_netlist,
    sync_file,
)
from open_kicad_mcp.kicad.documents import new_uuid
from open_kicad_mcp.kicad.formats import inspect
from open_kicad_mcp.kicad.libraries import natural_key
from open_kicad_mcp.kicad.schematic import design_blocks as blocks
from open_kicad_mcp.kicad.schematic.design_blocks import Block
from open_kicad_mcp.kicad.schematic.edit import DesignEdit, SheetEdit, edit_design, sheet_path
from open_kicad_mcp.kicad.schematic.embedding import find_property, new_property, relaid
from open_kicad_mcp.kicad.schematic.hierarchy import node_property
from open_kicad_mcp.kicad.schematic.instances import (
    Numbers,
    SheetUses,
    instance_data,
    is_annotated,
    references,
)
from open_kicad_mcp.kicad.schematic.placement import snap
from open_kicad_mcp.kicad.schematic.sheet_boxes import (
    Box,
    add_item,
    add_pin,
    new_box,
    next_pins,
)
from open_kicad_mcp.kicad.schematic.sheet_uses import Linker, file_property, on_disk
from open_kicad_mcp.kicad.schematic.symbols import mm
from open_kicad_mcp.kicad.sexpr import Document, Node, parse, read_bytes
from open_kicad_mcp.server import ToolContext
from open_kicad_mcp.toolsets import Record, ToolInput, ToolOutput

from ..analysis.common import expect_plan
from ..edit.copying import (
    COPYABLE,
    Annotation,
    Copied,
    CreatedItem,
    Namer,
    copy_into,
    new_namer,
    snapped_offset,
)
from ..hierarchy.common import box_size, child_path, uses_of
from .common import find_block, open_libraries, project_folder, require_ten

_PIN_SHAPES = {"input", "output", "bidirectional", "tri_state", "passive"}


class Repeat(Record):
    count: Annotated[int, Field(ge=1, le=100)] = 1
    dx: Annotated[float, Field(description="Step between placements, mm.")] = 0.0
    dy: float = 0.0


class PlaceBlockInput(ToolInput):
    block: Annotated[str, Field(description="Library:Block.")]
    schematic: Annotated[str, Field(description="The sheet to place the block on.")]
    mode: Annotated[
        Literal["inline", "sheet"],
        Field(
            description="inline: copy the items onto the sheet; sheet: copy the block's sheet "
            "to a new child file and add a sheet box for it."
        ),
    ] = "inline"
    x: Annotated[float, Field(description="Where the block's top-left corner goes, mm.")]
    y: float
    sheet_file: Annotated[
        str | None, Field(description="sheet mode: the new child file; default <block>.kicad_sch.")
    ] = None
    sheet_name: Annotated[str | None, Field(description="sheet mode; default the block name.")] = (
        None
    )
    repeat: Repeat | None = None
    annotation: Annotated[
        Annotation,
        Field(
            description="As copy_schematic_items. keep applies to the first placement; "
            "later ones take the next free numbers."
        ),
    ] = "reset"
    linked: Annotated[
        bool, Field(description="Put each placement in a group linked to the block (KiCad 10).")
    ] = False
    board: Annotated[str | None, Field(description="A .kicad_pcb to apply the layout to.")] = None
    board_mode: Annotated[
        Literal["place", "apply_layout"],
        Field(
            description="place: add the block's footprints and copper at board_x, board_y; "
            "apply_layout: arrange footprints of this placement that are on the board already."
        ),
    ] = "apply_layout"
    board_x: float | None = None
    board_y: float | None = None
    allow_net_merge: bool = False
    expected_revision: Annotated[
        str | None, Field(description="Refuse if the target sheet is not at this revision.")
    ] = None
    dry_run: bool = True
    expected_plan_revision: str | None = None


class PlannedItem(Record):
    placement: int
    kind: str
    reference: str | None = None
    lib_id: str | None = None


class SheetPlaced(Record):
    file: str
    names: list[str]
    uuids: list[str]


class BoardChange(Record):
    reference: str
    from_: Annotated[dict[str, float] | None, Field(alias="from")] = None
    to: dict[str, float]


class PlaceBlockOutput(ToolOutput):
    schematic: str
    changed: bool
    dry_run: bool
    plan: list[PlannedItem]
    plan_revision: str
    schematic_created: list[CreatedItem]
    sheet: SheetPlaced | None = None
    group: list[str] | None = None
    board_changes: list[BoardChange] = Field(default_factory=list[BoardChange])
    tracks_added: int = 0
    vias_added: int = 0
    zones_added: int = 0
    footprints_added: int = 0
    revisions: dict[str, str]


# Placing on the schematic ----------------------------------------------------------------------


@dataclass
class Placed:
    """What the schematic part of a placement did."""

    created: list[CreatedItem] = field(default_factory=list[CreatedItem])
    plan: list[PlannedItem] = field(default_factory=list[PlannedItem])
    #: For each placement: block symbol UUID to the new symbol's UUID.
    symbols: list[dict[str, str]] = field(default_factory=list[dict[str, str]])
    #: New symbol UUID to its designator.
    names: dict[str, str] = field(default_factory=dict[str, str])
    groups: list[str] = field(default_factory=list[str])
    sheet: SheetPlaced | None = None
    revision: str = ""


def origin(items: list[Node]) -> tuple[float, float]:
    """The top-left corner of everything the block draws, fields and definitions aside."""
    xs: list[float] = []
    ys: list[float] = []
    for item in items:
        stack = [item]
        while stack:
            node = stack.pop()
            for child in node.nodes():
                if child.head in ("property", "lib_symbols", "instances"):
                    continue
                if child.head in ("at", "start", "end", "xy", "center", "mid"):
                    xs.append(child.get_float(0, 0.0) or 0.0)
                    ys.append(child.get_float(1, 0.0) or 0.0)
                stack.append(child)
    return (min(xs), min(ys)) if xs else (0.0, 0.0)


def _group(target: SheetEdit, block: Block, copied: Copied) -> str:
    """Wrap the placed items in a group that names the library block."""
    groups = {c.uuid for c in copied.created if c.kind == "group"}
    inner: set[str] = set()
    for node in target.root.find_all("group"):
        if node.value_of("uuid") in groups and (members := node.find("members")) is not None:
            inner.update(a.value for a in members.atoms())
    members = [c.uuid for c in copied.created if c.uuid not in inner]
    group = blocks.make_group(block.name, block.id, members)
    target.place(group)
    return group.value_of("uuid") or ""


def _inline(
    design: DesignEdit, target: SheetEdit, block: Block, root: Node, args: PlaceBlockInput
) -> Placed:
    items = [n for n in root.nodes() if n.head in COPYABLE and n.head != "sheet"]
    if not items:
        raise OkmError(
            ErrorKind.INVALID_ARGUMENT,
            f"The block {block.id} has nothing to place.",
            field="block",
            reason="empty_block",
        )
    left, top = origin(items)
    repeat = args.repeat or Repeat()
    placed = Placed()
    namer: Namer | None = None
    wanted = (args.x - left, args.y - top)
    first = snapped_offset(items, *wanted)
    step = (mm(snap(repeat.dx)), mm(snap(repeat.dy)))
    for k in range(repeat.count):
        offset = (round(first[0] + k * step[0], 4), round(first[1] + k * step[1], 4))
        if k == 0 and (offset != wanted or step != (repeat.dx, repeat.dy)):
            target.ctx.warn(
                "offset_snapped",
                "The block was moved slightly so that its symbols stay on the grid.",
            )
        if namer is None and any(i.head == "symbol" for i in items):
            namer = new_namer(target, args.annotation)
        elif namer is not None:
            namer.given = {}
            if namer.annotation == "keep":
                namer.annotation = "increment"
        copied = copy_into(
            design,
            target,
            source=root,
            source_path=block.schematic,
            items=items,
            offset=offset,
            annotation=args.annotation,
            namer=namer,
        )
        placed.symbols.append({c.source_uuid: c.uuid for c in copied.created if c.kind == "symbol"})
        for c in copied.created:
            placed.created.append(CreatedItem(**c.__dict__))
            source = next((i for i in items if i.value_of("uuid") == c.source_uuid), None)
            lib_id = source.value_of("lib_id") if source is not None else None
            placed.plan.append(
                PlannedItem(placement=k, kind=c.kind, reference=c.reference, lib_id=lib_id)
            )
            if c.reference is not None:
                placed.names[c.uuid] = c.reference
        if args.linked:
            placed.groups.append(_group(target, block, copied))
    return placed


def _unique(taken: set[str], base: str) -> str:
    name, number = base, 1
    while name in taken:
        name, number = f"{base}_{number}", number + 1
    taken.add(name)
    return name


def _as_sheet(
    design: DesignEdit,
    target: SheetEdit,
    block: Block,
    root: Node,
    meta: blocks.Meta,
    args: PlaceBlockInput,
) -> Placed:
    ctx = design.ctx
    child = child_path(ctx, target.path, args.sheet_file or f"{block.name}.kicad_sch")
    if os.path.lexists(child) or child in design.sheets:
        raise OkmError(
            ErrorKind.CONFLICT,
            f"{child.name} already exists.",
            reason="target_exists",
            hint="Name another sheet_file.",
            paths=[str(child)],
        )
    repeat = args.repeat or Repeat()
    labels: dict[str, str] = {}
    for label in root.find_all("hierarchical_label"):
        shape = label.value_of("shape") or "passive"
        labels.setdefault(label.get(0) or "", shape if shape in _PIN_SHAPES else "passive")
    name_base = args.sheet_name or block.name
    width = max(25.4, round(len(name_base) * 1.27 + 7.62, 2))
    height = max(12.7, (len(labels) + 1) * 2.54)
    size = box_size(width, height)
    uses = uses_of(target)
    linker = Linker(design, target.hierarchy)
    taken = {Box(n).name for n in target.root.find_all("sheet")}
    file = file_property(target.path, child)
    placed = Placed()
    made: list[Box] = []
    for k in range(repeat.count):
        at = (snap(args.x + k * repeat.dx), snap(args.y + k * repeat.dy))
        box = new_box(_unique(taken, name_base), file, at, size, target.info)
        if labels:
            for name, point in zip(labels, next_pins(box, "right", len(labels)), strict=True):
                add_pin(box, name, labels[name], "right", point)
        for i, (key, value) in enumerate(meta.fields.items()):
            where = (mm(at[0]), mm(at[1] + size[1]) + 2.54 * (i + 1), 0)
            add_item(box, new_property(key, value, where, target.info, hidden=True))
        target.place(box.node)
        linker.number_pages(box.node, uses)
        made.append(box)
        placed.created.append(CreatedItem(source_uuid="", uuid=box.uuid, kind="sheet"))
        placed.plan.append(PlannedItem(placement=k, kind="sheet", reference=None))
    # The child: the block's sheet with new UUIDs, one designator set for each box and use.
    document = Document(relaid(root))
    sheet = document.root
    blocks.fresh_root(document)
    for node in list(sheet.find_all("sheet_instances")):
        sheet.remove(node)
    paths = tuple(f"{use}/{box.uuid}" for box in made for use in uses)
    used = [r for r in references(target.hierarchy) if is_annotated(r)]
    namer = Namer(
        SheetUses(target.hierarchy.project_name, paths),
        Numbers(used),
        args.annotation,
        frozenset(used),
    )
    mapping: dict[str, str] = {}
    for item in [n for n in sheet.nodes() if n.head in COPYABLE]:
        old = item.value_of("uuid") or ""
        for node in item.walk():
            if node.head == "uuid" and node.get(0):
                node.set(0, mapping.setdefault(node.get(0) or "", new_uuid()))
        if item.head == "symbol":
            source = next(s for s in root.find_all("symbol") if s.value_of("uuid") == old)
            names = namer.names(source)
            for data in list(item.find_all("instances")):
                item.remove(data)
            prop = find_property(item, "Reference")
            if prop is not None:
                prop.set(1, names[0])
            item.append(instance_data(namer.uses, names, int(item.value_of("unit") or "1")))
            placed.names[mapping[old]] = names[0]
            placed.plan.append(
                PlannedItem(
                    placement=0, kind="symbol", reference=names[0], lib_id=item.value_of("lib_id")
                )
            )
    for group in sheet.find_all("group"):
        members = group.find("members")
        for i, atom in enumerate(list(members.atoms()) if members is not None else ()):
            assert members is not None
            members.set(i, mapping.get(atom.value, atom.value))
    placed.symbols.append(dict(mapping.items()))
    design.create(child, document)
    placed.sheet = SheetPlaced(
        file=str(child), names=[b.name for b in made], uuids=[b.uuid for b in made]
    )
    if args.linked:
        for box in made:
            group = blocks.make_group(block.name, block.id, [box.uuid])
            target.place(group)
            placed.groups.append(group.value_of("uuid") or "")
    return placed


# Placing on the board --------------------------------------------------------------------------


def _footprint_path(uuid_path: str, symbol: str) -> str:
    """A footprint's ``path``: the sheet's UUID path without the root, then the symbol."""
    inner = uuid_path.strip("/").split("/")[1:]
    return "/" + "/".join([*inner, symbol])


def planned_netlist(design: DesignEdit, target: SheetEdit) -> SchematicNetlist:
    """KiCad's netlist of the design as this edit leaves it, before anything is written.

    The project's sheets, with the edited ones as planned, are copied to a private folder and
    kicad-cli reads them there.
    """
    hierarchy = target.hierarchy
    root = hierarchy.root.path
    folder = root.parent
    files: dict[Path, bytes] = {path: read_bytes(path) for path in hierarchy.files}
    files |= {path: edit.document.to_bytes() for path, edit in design.sheets.items()}
    if hierarchy.project_file is not None:
        files[hierarchy.project_file] = read_bytes(hierarchy.project_file)
    runner = design.ctx.kicad.cli_runner()
    with tempfile.TemporaryDirectory(prefix="okm-block-") as scratch:
        for path, data in files.items():
            try:
                inside = path.relative_to(folder)
            except ValueError:
                raise OkmError(
                    ErrorKind.UNSUPPORTED_CAPABILITY,
                    f"{path.name} lies outside the project folder, so the board cannot be "
                    "planned from the edited design.",
                    capability="sheets_outside_project",
                ) from None
            copy = Path(scratch) / inside
            copy.parent.mkdir(parents=True, exist_ok=True)
            copy.write_bytes(data)
        return anyio.from_thread.run(read_schematic_netlist, runner, Path(scratch) / root.name)


def _loader(load: Loader, block_board: BoardDoc) -> Loader:
    """Library footprints, and those of the block's own board when no library has them."""

    def find(lib_id: str) -> tuple[Node, str]:
        try:
            return load(lib_id)
        except OkmError as exc:
            for footprint in block_board.footprints():
                if footprint.get(0) == lib_id:
                    copy = relaid(footprint)
                    for part in [
                        n for n in copy.nodes() if n.head in ("path", "sheetname", "sheetfile")
                    ]:
                        copy.remove(part)
                    return copy, block_board.revision
            raise exc

    return find


@dataclass
class BoardPlan:
    changes: list[BoardChange] = field(default_factory=list[BoardChange])
    counts: dict[str, int] = field(default_factory=lambda: {"tracks": 0, "vias": 0, "zones": 0})
    footprints_added: int = 0


def _points(node: Node, move: Callable[[BoardPoint], BoardPoint]) -> None:
    for child in node.walk():
        if child.head in ("start", "end", "mid", "center", "at", "xy") and len(child.atoms()) >= 2:
            x, y = move((child.get_float(0, 0.0) or 0.0, child.get_float(1, 0.0) or 0.0))
            child.set(0, round(x, 6))
            child.set(1, round(y, 6))


def _board_plan(
    edit: BoardEdit,
    block_board: BoardDoc,
    paths: dict[str, str],
    names: dict[str, str],
    netlist: SchematicNetlist,
    load: Loader,
    args: PlaceBlockInput,
    ctx: ToolContext,
) -> BoardPlan:
    """``paths``: block symbol UUID to the new footprint path; ``names``: to the designator."""
    require_ten(edit.board.info.major, "fmt_design_block_pcb", "A design block's layout")
    board = edit.board
    plan = BoardPlan()
    table = block_board.net_table if block_board.info.supports("net_table") else {}
    sources = sorted(
        (f for f in block_board.footprints() if blocks.symbol_of(f) in paths),
        key=lambda f: natural_key(node_property(f, "Reference")),
    )
    if not sources:
        ctx.warn("board_nothing_matched", "No footprint of the block belongs to its symbols.")
        return plan
    wanted = set(paths.values())
    components = [c for c in netlist.components if wanted & set(c.paths)]
    nets = {
        (path, pin): net
        for c in components
        for path in c.paths
        for pin, net in c.pins.items()
        if net
    }
    # Block net to design net, through the pads of the matched footprints.
    net_map: dict[str, str] = {}
    for footprint in sources:
        path = paths[blocks.symbol_of(footprint)]
        for pad in footprint.find_all("pad"):
            old = blocks.net_name(pad, table)
            new = nets.get((path, pad.get(0) or ""))
            if old is not None and new is not None:
                net_map.setdefault(old, new)

    def board_net(pad: bool) -> Callable[[str], Node]:
        return lambda name: board.net_node(name, pad=pad)

    ref = sources[0]
    ref_at = ref.find("at")
    bx = (ref_at.get_float(0, 0.0) or 0.0) if ref_at else 0.0
    by = (ref_at.get_float(1, 0.0) or 0.0) if ref_at else 0.0
    if args.board_mode == "place":
        if args.board_x is None or args.board_y is None:
            raise OkmError(
                ErrorKind.INVALID_ARGUMENT,
                'board_mode "place" needs board_x and board_y.',
                field="board_x",
                reason="missing_argument",
            )
        delta, pivot_to = 0.0, (args.board_x, args.board_y)
        for footprint in sources:
            symbol = blocks.symbol_of(footprint)
            copy = relaid(footprint)
            blocks.renew_uuids(copy)
            copy.set_child("path", paths[symbol])
            if (node := field_node(copy, "Reference")) is not None:
                node.set(1, names.get(symbol, node.get(1) or ""))
            at = footprint.find("at")
            x = (at.get_float(0, 0.0) or 0.0) if at else 0.0
            y = (at.get_float(1, 0.0) or 0.0) if at else 0.0
            to = (round(pivot_to[0] + x - bx, 6), round(pivot_to[1] + y - by, 6))
            place(copy, to)
            for pad in copy.find_all("pad"):
                old = blocks.net_name(pad, table)
                blocks.set_net(pad, net_map.get(old) if old else None, board_net(True))
            edit.add(copy)
            plan.changes.append(
                BoardChange(reference=names.get(symbol, ""), to={"x": to[0], "y": to[1]})
            )
    else:
        # The placement's footprints come onto the board as update_pcb_from_schematic would
        # bring them; only this placement's parts take part.
        part = SchematicNetlist(
            components=tuple(components),
            nets=frozenset(n for c in components for n in c.pins.values() if n),
            files=netlist.files,
            sha256=netlist.sha256,
        )
        sync = plan_sync(
            edit, part, load, SyncOptions(relink_by_reference=False), tool="place_design_block/1"
        )
        if sync.conflicts:
            raise OkmError(
                ErrorKind.PLAN_BLOCKED,
                "The board cannot take this placement's footprints. Nothing was written.",
                reason="board_sync_conflict",
                reasons=sync.conflicts[:20],
                hint='Annotate the placement (annotation "increment") and check its Footprint '
                "fields.",
            )
        sync.apply(edit, edit.rebuild)
        plan.footprints_added = sync.counters.get("footprints_added", 0)
        placed = {
            blocks.symbol_of(f): f
            for f in board.footprints()
            if f.value_of("path") in set(paths.values())
        }
        matched = [
            (s, placed_fp)
            for s in sources
            if (placed_fp := placed.get(paths[blocks.symbol_of(s)].rpartition("/")[2])) is not None
        ]
        if not matched:
            ctx.warn(
                "board_not_synced",
                "The board has no footprints of this placement yet. Update the board from the "
                'schematic, then lay them out with board_mode "place" or by hand.',
            )
            return plan
        first_block, first_board = matched[0]
        fb_at = first_block.find("at")
        bx = (fb_at.get_float(0, 0.0) or 0.0) if fb_at else 0.0
        by = (fb_at.get_float(1, 0.0) or 0.0) if fb_at else 0.0
        pb = first_board.find("at")
        pivot_to = (
            (pb.get_float(0, 0.0) or 0.0) if pb else 0.0,
            (pb.get_float(1, 0.0) or 0.0) if pb else 0.0,
        )
        if args.board_x is not None and args.board_y is not None:
            pivot_to = (args.board_x, args.board_y)
        delta = rotation_of(first_board) - rotation_of(first_block)
        for source, target_fp in matched:
            at = source.find("at")
            x = (at.get_float(0, 0.0) or 0.0) if at else 0.0
            y = (at.get_float(1, 0.0) or 0.0) if at else 0.0
            rx, ry = rotate((x - bx, y - by), delta)
            to = (round(pivot_to[0] + rx, 6), round(pivot_to[1] + ry, 6))
            was = target_fp.find("at")
            before = {
                "x": (was.get_float(0, 0.0) or 0.0) if was else 0.0,
                "y": (was.get_float(1, 0.0) or 0.0) if was else 0.0,
            }
            place(target_fp, to, rotation_of(source) + delta)
            reference = field_node(target_fp, "Reference")
            plan.changes.append(
                BoardChange.model_validate(
                    {
                        "reference": reference.get(1) if reference is not None else "",
                        "from": before,
                        "to": {"x": to[0], "y": to[1]},
                    }
                )
            )

    def move(p: BoardPoint) -> BoardPoint:
        rx, ry = rotate((p[0] - bx, p[1] - by), delta)
        return pivot_to[0] + rx, pivot_to[1] + ry

    for item in block_board.root.nodes():
        key = next((k for k, heads in blocks.COPPER_ITEMS.items() if item.head in heads), None)
        if key is None:
            continue
        old = blocks.net_name(item, table)
        if old is None or old not in net_map:
            continue
        copy = relaid(item)
        blocks.renew_uuids(copy)
        _points(copy, move)
        blocks.set_net(copy, net_map[old], board_net(False))
        edit.add(copy)
        plan.counts[key] += 1
    return plan


def _board_in_plan(
    design: DesignEdit,
    target: SheetEdit,
    placed: Placed,
    args: PlaceBlockInput,
    block: Block,
    board_path: Path,
    load: Loader,
) -> BoardPlan:
    """Plan the board half and hand the new board to ``design``: one transaction, one undo."""
    if not block.board.is_file():
        raise OkmError(
            ErrorKind.NOT_FOUND,
            f"The block {block.id} has no board.",
            what="design_block_board",
            name=block.id,
        )
    block_board = BoardDoc.parse(read_bytes(block.board), file_revision, path=str(block.board))
    data = read_bytes(board_path)
    board = BoardDoc.parse(data, file_revision, path=str(board_path))
    board.info.require_writable()
    uses = target.hierarchy.uses(target.path)
    uuid_path = uses[0].uuid_path if uses else ""
    if placed.sheet is not None:
        uuid_path = f"{uuid_path}/{placed.sheet.uuids[0]}"
    mapping = placed.symbols[0]
    paths = {old: _footprint_path(uuid_path, new) for old, new in mapping.items()}
    names = {old: placed.names.get(new, "") for old, new in mapping.items()}
    netlist = planned_netlist(design, target)
    edit = BoardEdit(board, live=False)
    plan = _board_plan(
        edit, block_board, paths, names, netlist, _loader(load, block_board), args, design.ctx
    )
    new = board.document.to_bytes()
    BoardDoc.parse(new, file_revision, path=str(board_path))  # it must read back
    if new != data:
        # The board joins the schematic's transaction, which writes it only if its bytes are
        # still those read here.
        design.file(board_path, file_revision(data), new)
    return plan


# The tool --------------------------------------------------------------------------------------


async def place_design_block(args: PlaceBlockInput, ctx: ToolContext) -> PlaceBlockOutput:
    target_path = on_disk(sheet_path(ctx, args.schematic))
    libs = await open_libraries(ctx, project_folder(ctx, str(target_path)))
    block, _ = await anyio.to_thread.run_sync(lambda: find_block(libs, args.block))
    if not block.schematic.is_file():
        raise OkmError(
            ErrorKind.NOT_FOUND,
            f"The block {block.id} has no schematic.",
            what="design_block_schematic",
            name=block.id,
        )
    data = read_bytes(block.schematic)
    meta, _ = blocks.read_meta(block.meta_file)
    if args.board is not None and (args.repeat or Repeat()).count > 1:
        raise OkmError(
            ErrorKind.INVALID_ARGUMENT,
            "A layout can be applied to one placement at a time.",
            field="board",
            reason="board_with_repeat",
        )
    inputs = args.model_dump(exclude={"dry_run", "expected_plan_revision"})
    board_path: Path | None = None
    loader: Loader | None = None
    boards: list[BoardPlan] = []
    if args.board is not None:
        board_path = sync_file(ctx, args.board, ".kicad_pcb", "board")
        route = await route_board(ctx.kicad.ipc(), board_path)
        if route.refusal is not None:
            raise route.refusal
        if route.write != "file":
            raise OkmError(
                ErrorKind.NOT_PERMITTED,
                f"KiCad has {board_path.name} open. The block's schematic and board are written "
                "as one change, which only works on the files.",
                reason="file_open_in_kicad",
                hint=f"Close {board_path.name} in KiCad and retry.",
                path=str(board_path),
            )
        if args.board_mode == "place" and (args.board_x is None or args.board_y is None):
            raise OkmError(
                ErrorKind.INVALID_ARGUMENT,
                'board_mode "place" needs board_x and board_y.',
                field="board_x",
                reason="missing_argument",
            )
        loader = await library_loader(ctx, board_path)
    block_revisions = {str(block.schematic): file_revision(data)}
    if block.board.is_file():
        block_revisions[str(block.board)] = file_revision(read_bytes(block.board))

    def plan(design: DesignEdit) -> Placed:
        target = design.sheet(target_path, args.expected_revision)
        target.allow_net_merge = args.allow_net_merge
        root = parse(data, path=block.schematic).root
        if (inspect(Document(root)).major or 0) > (target.info.major or 0):
            raise OkmError(
                ErrorKind.UNSUPPORTED_CAPABILITY,
                f"The block is in a newer format than {target.path.name}.",
                capability="fmt_schematic_version",
                required_version=f"{inspect(Document(root)).major}.0",
            )
        if args.linked:
            require_ten(target.info.major, "fmt_groups_sch", "A linked design block")
        if args.board is not None:
            require_ten(target.info.major, "fmt_design_block_pcb", "A design block's layout")
        if args.mode == "inline":
            placed = _inline(design, target, block, root, args)
        else:
            placed = _as_sheet(design, target, block, root, meta, args)
        target.settle()
        summary: list[object] = [p.model_dump() for p in placed.plan]
        revisions = {str(target.path): target.revision, **block_revisions}
        if board_path is not None and loader is not None:
            design.anchor = project_folder(ctx, str(target.path))
            boards.append(_board_in_plan(design, target, placed, args, block, board_path, loader))
            revisions[str(board_path)] = file_revision(read_bytes(board_path))
            summary.append([c.model_dump() for c in boards[0].changes])
        placed.revision = plan_revision("place_design_block", inputs, revisions, summary)
        if not args.dry_run and args.expected_plan_revision is not None:
            expect_plan(args.expected_plan_revision, placed.revision)
        return placed

    result = await edit_design(ctx, plan, dry_run=args.dry_run)
    placed = result.value
    board = boards[0] if boards else BoardPlan()
    revisions = {str(p): f.revision for p, f in result.changed.items()}
    if board_path is not None and not args.dry_run:
        revisions[str(board_path)] = file_revision(read_bytes(board_path))
    return PlaceBlockOutput(
        schematic=str(target_path),
        changed=bool(result.changed) and not args.dry_run,
        dry_run=args.dry_run,
        plan=placed.plan,
        plan_revision=placed.revision,
        schematic_created=placed.created,
        sheet=placed.sheet,
        group=placed.groups or None,
        board_changes=board.changes,
        tracks_added=board.counts["tracks"],
        vias_added=board.counts["vias"],
        zones_added=board.counts["zones"],
        footprints_added=board.footprints_added,
        revisions=revisions,
    )
