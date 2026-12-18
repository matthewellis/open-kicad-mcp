# SPDX-License-Identifier: Apache-2.0
"""Find, select and replace text across a sheet or a design (A-INV-SCH-10)."""

from __future__ import annotations

import re
from collections import defaultdict
from collections.abc import Iterable, Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Annotated, Literal

import anyio.to_thread
from pydantic import Field

from open_kicad_mcp.errors import ErrorKind, OkmError
from open_kicad_mcp.handles import plan_revision
from open_kicad_mcp.kicad.libraries import Box
from open_kicad_mcp.kicad.schematic.checks import refuse
from open_kicad_mcp.kicad.schematic.connectivity import GLOBAL_SOURCES, SheetGraph
from open_kicad_mcp.kicad.schematic.edit import DesignEdit, SheetEdit, edit_design, sheet_path
from open_kicad_mcp.kicad.schematic.finding import Source, Spot, node_text, pattern, spots
from open_kicad_mcp.kicad.schematic.hierarchy import Hierarchy, find_hierarchy, node_property
from open_kicad_mcp.kicad.schematic.items import (
    anchor_of,
    item_box,
    items_of,
    kind_of,
    lies_in,
    symbols_by_uuid,
)
from open_kicad_mcp.kicad.schematic.symbols import PlacedSymbol, read_symbols
from open_kicad_mcp.kicad.sexpr import Node
from open_kicad_mcp.server import ToolContext
from open_kicad_mcp.toolsets import Record, ToolInput, ToolOutput

from ..analysis.common import load_nets
from ..common import XY, Schematic
from .library import check_plan
from .restyle import Region
from .styles import invalid

Scope = Literal["sheet", "hierarchy"]
Replaceable = Literal["values", "fields", "hidden_fields", "labels", "text", "references"]
_FOUND_BY_DEFAULT = frozenset(
    {"references", "values", "fields", "labels", "text", "nets", "sheet_names"}
)
_REPLACED_BY_DEFAULT: list[Replaceable] = ["values", "fields", "text"]


class Pattern(ToolInput):
    schematic: Schematic
    scope: Annotated[Scope, Field(description="This sheet, or every sheet of its design.")] = (
        "sheet"
    )
    regex: Annotated[bool, Field(description="query is a Python regular expression.")] = False
    match_case: bool = False
    whole_word: bool = False

    def compiled(self, query: str) -> re.Pattern[str]:
        return pattern(
            query, regex=self.regex, match_case=self.match_case, whole_word=self.whole_word
        )


class SearchInput(Pattern):
    query: str | None = None
    in_: Annotated[
        list[Source] | None,
        Field(
            alias="in",
            min_length=1,
            description="Where to look. All but hidden_fields and pins by default.",
        ),
    ] = None
    uuids: Annotated[list[str] | None, Field(min_length=1, description="Select by id.")] = None
    region: Annotated[
        Region | None, Field(description="Select items that lie inside. Sheet scope only.")
    ] = None
    include_text: Annotated[
        bool, Field(description="Add each item as file text, as KiCad's Copy as Text gives it.")
    ] = False
    limit: Annotated[int, Field(ge=1, le=10_000)] = 500


class Bbox(Record):
    x1: float
    y1: float
    x2: float
    y2: float

    @classmethod
    def of(cls, box: Box) -> Bbox:
        return cls(x1=box.x_min, y1=box.y_min, x2=box.x_max, y2=box.y_max)


class Match(Record):
    schematic: str
    sheet_instance_path: str | None
    uuid: str
    kind: str
    reference: str | None = None
    field: str | None = None
    text: str
    at: XY | None = None
    bbox: Bbox | None = None
    sexpr: str | None = None


class SearchOutput(ToolOutput):
    matches: list[Match]
    total: int
    truncated: bool


@dataclass(frozen=True)
class _Use:
    """One sheet file in one use, or in none when it belongs to no design."""

    path: Path
    root: Node
    uuid_path: str | None
    sheet_path: str | None


async def search_schematic(args: SearchInput, ctx: ToolContext) -> SearchOutput:
    if args.query is None and args.uuids is None and args.region is None:
        raise invalid("query", "Give a query, uuids or a region.", "missing_argument")
    if args.region is not None and args.scope == "hierarchy":
        raise invalid("region", "A region is on one sheet: use scope sheet.", "not_applicable")
    path = sheet_path(ctx, args.schematic)
    sources = set(args.in_ or _FOUND_BY_DEFAULT)
    found = await anyio.to_thread.run_sync(_search, ctx, path, args, sources)
    if args.query is not None and "nets" in sources and args.uuids is None and not args.region:
        found += await _nets(ctx, path, args, args.compiled(args.query))
    total = len(found)
    return SearchOutput(matches=found[: args.limit], total=total, truncated=total > args.limit)


def _design(ctx: ToolContext, path: Path) -> Hierarchy:
    return find_hierarchy(path, allowed_roots=ctx.settings.allowed_roots)


def _uses(design: Hierarchy, path: Path, scope: Scope) -> list[_Use]:
    instances = design.instances if scope == "hierarchy" else design.uses(path)
    if not instances:
        root = design.files[path].root if path in design.files else design.root.root
        return [_Use(path, root, None, None)]
    return [_Use(i.path, i.root, i.uuid_path, i.sheet_path) for i in instances]


def _search(ctx: ToolContext, path: Path, args: SearchInput, sources: set[str]) -> list[Match]:
    design = _design(ctx, path)
    wanted = args.compiled(args.query) if args.query is not None else None
    project = design.project_name
    found: list[Match] = []
    seen: set[tuple[object, ...]] = set()
    for use in _uses(design, path, args.scope):
        symbols = symbols_by_uuid(read_symbols(use.root))
        chosen = _chosen(use.root, args, symbols)
        if chosen is not None:
            for uuid, node in items_of(use.root).items():
                text = _text_of(node, symbols.get(uuid), project, use.uuid_path)
                key = (use.path, uuid, text)
                if uuid in chosen and (wanted is None or wanted.search(text)):
                    if args.scope == "sheet" and key in seen:
                        continue
                    seen.add(key)
                    found.append(_picked(use, uuid, node, text, symbols, args.include_text))
            continue
        for spot in spots(use.root, project, use.uuid_path):
            if spot.source not in sources:
                continue
            if wanted is not None and not wanted.search(spot.text):
                continue
            # A sheet that is used twice has one file: in sheet scope, report each text once.
            key = (use.path, spot.uuid, spot.source, spot.field, spot.text)
            if args.scope == "sheet" and key in seen:
                continue
            seen.add(key)
            found.append(_match(use, spot, symbols, args.include_text))
    return found


def _chosen(root: Node, args: SearchInput, symbols: dict[str, PlacedSymbol]) -> set[str] | None:
    """The items that uuids and region pick, or None when they pick nothing."""
    if args.uuids is None and args.region is None:
        return None
    items = items_of(root)
    chosen = {u for u in args.uuids or () if u in items}
    if args.region is not None:
        region = args.region.box()
        chosen |= {u for u, n in items.items() if lies_in(item_box(root, n, symbols), region)}
    return chosen


def _text_of(node: Node, symbol: PlacedSymbol | None, project: str, path: str | None) -> str:
    """What an item says: the designator of a symbol, the name of a sheet, else its text."""
    if symbol is not None:
        return symbol.reference(project, path) if path else symbol.stored_reference
    if node.head == "sheet":
        return node_property(node, "Sheetname", "Sheet name")
    atoms = node.atoms()
    return atoms[0].value if atoms and atoms[0].quoted else ""


def _picked(
    use: _Use,
    uuid: str,
    node: Node,
    text: str,
    symbols: dict[str, PlacedSymbol],
    include: bool,
) -> Match:
    return Match(
        schematic=str(use.path),
        sheet_instance_path=use.sheet_path,
        uuid=uuid,
        kind=kind_of(node) or node.head,
        reference=text if uuid in symbols else None,
        text=text,
        at=XY.of(anchor_of(node)),
        bbox=Bbox.of(item_box(use.root, node, symbols)),
        sexpr=node_text(node) if include else None,
    )


def _match(use: _Use, spot: Spot, symbols: dict[str, PlacedSymbol], text: bool) -> Match:
    holder = spot.holder if spot.kind == "field" else spot.node
    return Match(
        schematic=str(use.path),
        sheet_instance_path=use.sheet_path,
        uuid=spot.uuid,
        kind=spot.kind,
        reference=spot.reference,
        field=spot.field,
        text=spot.text,
        at=XY.of(anchor_of(holder)),
        bbox=Bbox.of(item_box(use.root, spot.node, symbols)) if kind_of(spot.node) else None,
        sexpr=node_text(spot.node) if text else None,
    )


async def _nets(
    ctx: ToolContext, path: Path, args: SearchInput, wanted: re.Pattern[str]
) -> list[Match]:
    _, nets = await load_nets(str(path), "auto", ctx)
    return [
        Match(schematic=str(path), sheet_instance_path=None, uuid="", kind="net", text=net.name)
        for net in nets.nets
        if net.named
        and wanted.search(net.name)
        and (args.scope == "hierarchy" or any(p.sheet.path == path for p in net.parts))
    ]


# Replacing --------------------------------------------------------------------------------------


class ReplaceInput(Pattern):
    query: str
    in_: Annotated[
        list[Replaceable],
        Field(alias="in", min_length=1, description="Where to replace."),
    ] = Field(default_factory=lambda: list(_REPLACED_BY_DEFAULT), alias="in")
    replacement: Annotated[str, Field(description=r"With regex, \1 is the first group.")]
    dry_run: Annotated[
        bool, Field(description="Plan only. Apply with false and the plan_revision.")
    ] = True
    expected_plan_revision: str | None = None


class Replacement(Record):
    schematic: str
    uuid: str
    kind: str
    reference: str | None = None
    field: str | None = None
    sheet_instance_path: str | None = None
    before: str
    after: str


class ReplaceOutput(ToolOutput):
    plan: list[Replacement]
    plan_revision: str
    dry_run: bool
    applied: int
    revisions: dict[str, str]
    changed: bool


@dataclass
class _Plan:
    entries: list[Replacement] = field(default_factory=list[Replacement])
    revision: str = ""


async def replace_schematic_text(args: ReplaceInput, ctx: ToolContext) -> ReplaceOutput:
    path = sheet_path(ctx, args.schematic)
    wanted = args.compiled(args.query)

    def swap(match: re.Match[str]) -> str:
        return match.expand(args.replacement) if args.regex else args.replacement

    def plan(design_edit: DesignEdit) -> _Plan:
        design = _design(ctx, path)
        files = list(design.files) if args.scope == "hierarchy" else [path]
        if path not in design.files:
            files = [path]
        done = _Plan()
        edits: dict[Path, SheetEdit] = {}
        applied: set[tuple[int, int]] = set()
        renamed: list[tuple[str, str, str]] = []
        for file in files:
            edit = edits[file] = design_edit.sheet(file)
            for use in _uses(design, file, "sheet"):
                for spot in spots(edit.root, design.project_name, use.uuid_path):
                    if spot.source not in args.in_ or spot.index < 0:
                        continue
                    after = wanted.sub(swap, spot.text)
                    if after == spot.text or (id(spot.holder), spot.index) in applied:
                        continue
                    if not after and spot.source in ("labels", "references"):
                        raise invalid("replacement", f"{spot.text} would be empty.", "empty_text")
                    applied.add((id(spot.holder), spot.index))
                    _apply(spot, after)
                    if spot.kind in ("global_label", "hierarchical_label", "sheet_pin"):
                        renamed.append((spot.kind, spot.text, after))
                    done.entries.append(
                        Replacement(
                            schematic=str(file),
                            uuid=spot.uuid,
                            kind=spot.kind,
                            reference=spot.reference if spot.source == "references" else None,
                            field=spot.field,
                            sheet_instance_path=use.sheet_path
                            if spot.source == "references"
                            else None,
                            before=spot.text,
                            after=after,
                        )
                    )
        _check_globals(design, renamed)
        _warn_hierarchical(ctx, renamed)
        if any(e.kind == "symbol" for e in done.entries):
            _check_references(design, edits)
        revisions = {str(p): e.revision for p, e in edits.items()}
        inputs = args.model_dump(exclude={"dry_run", "expected_plan_revision"})
        entries = [e.model_dump() for e in done.entries]
        done.revision = plan_revision("replace_schematic_text", inputs, revisions, entries)
        if not args.dry_run:
            check_plan(args.expected_plan_revision, done.revision)
        return done

    result = await edit_design(ctx, plan, dry_run=args.dry_run)
    done = result.value
    return ReplaceOutput(
        plan=done.entries,
        plan_revision=done.revision,
        dry_run=args.dry_run,
        applied=0 if args.dry_run else len(done.entries),
        revisions={} if args.dry_run else {str(p): f.revision for p, f in result.changed.items()},
        changed=bool(result.changed) and not args.dry_run,
    )


def _apply(spot: Spot, after: str) -> None:
    spot.holder.set(spot.index, after)
    if spot.source == "references":
        # The field shows the designator too; it follows the use it was taken from.
        for prop in spot.node.find_all("property"):
            if prop.get(0) == "Reference" and prop.get(1) == spot.text:
                prop.set(1, after)


def _check_globals(design: Hierarchy, renamed: list[tuple[str, str, str]]) -> None:
    """A global label that takes a global name that is in use joins that net, on any sheet."""
    taken = {
        n.text
        for file in design.files.values()
        for g in SheetGraph(file.root).groups
        for n in g.names
        if n.source in GLOBAL_SOURCES
    }
    clashes = sorted({(old, new) for kind, old, new in renamed if kind == "global_label"})
    refuse(
        [
            {
                "code": "net_merge",
                "message": f"Renaming {old} to {new} joins it with the global net {new}.",
                "nets": sorted({old, new}),
            }
            for old, new in clashes
            if new in taken
        ]
    )


def _warn_hierarchical(ctx: ToolContext, renamed: Iterable[tuple[str, str, str]]) -> None:
    kinds: dict[tuple[str, str], set[str]] = defaultdict(set)
    for kind, old, new in renamed:
        kinds[(old, new)].add(kind)
    for (old, new), seen in kinds.items():
        if "hierarchical_label" in seen and "sheet_pin" not in seen:
            ctx.warn(
                "sheet_pin_not_renamed",
                f"The hierarchical label {old} is now {new}, but no sheet pin was renamed; "
                "include labels in the hierarchy scope, or rename the pin.",
            )


def _roots(design: Hierarchy, edits: dict[Path, SheetEdit]) -> Iterator[tuple[Path, Node]]:
    for path, file in design.files.items():
        yield path, edits[path].root if path in edits else file.root
    for path, edit in edits.items():
        if path not in design.files:
            yield path, edit.root


def _check_references(design: Hierarchy, edits: dict[Path, SheetEdit]) -> None:
    """One designator per part in each use of each sheet."""
    roots = dict(_roots(design, edits))
    owners: dict[tuple[str, str], list[tuple[str, int]]] = defaultdict(list)
    for instance in design.instances:
        root = roots.get(instance.path, instance.root)
        for symbol in read_symbols(root):
            if symbol.is_power:
                continue
            reference = symbol.reference(design.project_name, instance.uuid_path)
            unit = symbol.instance_unit(design.project_name, instance.uuid_path)
            owners[(instance.uuid_path, reference)].append((symbol.lib_id, unit))
    for (where, reference), parts in owners.items():
        if reference.endswith("?"):
            continue
        if len({lib for lib, _ in parts}) > 1 or len({u for _, u in parts}) < len(parts):
            raise OkmError(
                ErrorKind.CONFLICT,
                f"{reference} would name two parts in the use {where} of a sheet.",
                reason="reference_in_use",
                reference=reference,
            )
