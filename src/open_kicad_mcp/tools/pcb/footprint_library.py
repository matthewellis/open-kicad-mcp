# SPDX-License-Identifier: Apache-2.0
"""Exchanging placed footprints for library footprints, and updating them from their library."""

from __future__ import annotations

from collections.abc import Callable
from typing import Annotated, Literal

from pydantic import Field

from open_kicad_mcp.errors import ErrorKind, OkmError
from open_kicad_mcp.handles import plan_revision
from open_kicad_mcp.kicad.board import board_path, facts_of, item_id, refuse_locked
from open_kicad_mcp.kicad.board.exchange import (
    Exchange,
    Routes,
    plan_exchange,
    same_library_part,
)
from open_kicad_mcp.kicad.board.footprint_messages import lost_by_api
from open_kicad_mcp.kicad.board.footprint_model import reference_of
from open_kicad_mcp.kicad.board.footprints import require_flip
from open_kicad_mcp.kicad.board.items import is_locked
from open_kicad_mcp.kicad.board.placed_pads import net_name
from open_kicad_mcp.kicad.board.placing import board_libraries
from open_kicad_mcp.kicad.board.schemas import BoardEditInput
from open_kicad_mcp.kicad.board.sync import library_footprint
from open_kicad_mcp.kicad.libraries import Libraries
from open_kicad_mcp.kicad.sexpr import Node
from open_kicad_mcp.server import ToolContext
from open_kicad_mcp.toolsets import Record

from .footprint_common import Changes, Name, PlanOutput, Reference, Uuid, bad, pick, plan_or_edit
from .footprint_place import LibraryFootprint, only_library

AllowRouted = Annotated[
    bool,
    Field(description="Change pads of routed nets too. Their tracks stay where they are."),
]


class PadIssue(Record):
    code: str
    reference: str
    pad: str
    net: str
    message: str


# replace_footprint ------------------------------------------------------------------------------


class ReplaceFootprintInput(BoardEditInput):
    reference: Reference = None
    uuid: Uuid = None
    footprint: LibraryFootprint
    value: Annotated[str | None, Field(description="New value. Default: unchanged.")] = None
    allow_routed_pad_changes: AllowRouted = False
    dry_run: bool = False


class MappedPad(Record):
    number: str
    net: str | None
    status: Literal["kept", "new_unconnected", "removed"]


class ReplaceFootprintOutput(PlanOutput):
    reference: str
    uuid: str
    uuid_changed: bool
    old_footprint: str
    footprint: str
    pad_map: list[MappedPad]
    routed_pad_issues: list[PadIssue]


def _resolve(libs: Libraries, raw: str, present: str) -> str:
    """A library id. A bare name is looked for in the footprint's present library first."""
    if ":" in raw:
        return raw
    nickname = present.rpartition(":")[0]
    if nickname:
        try:
            libs.footprint_file(f"{nickname}:{raw}")
            return f"{nickname}:{raw}"
        except OkmError:
            pass
    return only_library(libs, raw)


def read_library_footprint(libs: Libraries, lib_id: str) -> tuple[Node, str]:
    """A library footprint and the hash of its file."""
    return library_footprint(libs, lib_id)


def _check(changes: Changes) -> Callable[[Node, Node], bool]:
    copper = changes.board.layers.copper
    return lambda a, b: same_library_part(a, b, copper)


def _pad_map(change: Exchange) -> list[MappedPad]:
    old = {p.number: p for p in reversed(change.old_pads) if p.number}
    new = change.numbers(change.new_pads)
    found = [
        MappedPad(
            number=n,
            net=(net_name(old[n].node) or None) if n in old else None,
            status="kept" if n in old else "new_unconnected",
        )
        for n in new
    ]
    return found + [
        MappedPad(number=n, net=net_name(old[n].node) or None, status="removed")
        for n in change.removed
    ]


async def replace_footprint(
    args: ReplaceFootprintInput, ctx: ToolContext
) -> ReplaceFootprintOutput:
    libs = await board_libraries(ctx, board_path(ctx, args.board))

    def plan(changes: Changes) -> tuple[Node, str, Exchange, list[MappedPad]]:
        node = pick(changes.board, args.reference, args.uuid)
        old = node.get(0) or ""
        if is_locked(node):
            refuse_locked([node], "replaced")
        if changes.edit.live and facts_of(node)["layer"] == "B.Cu":
            require_flip(changes.edit.version)
        lib_id = _resolve(libs, args.footprint, old)
        library, _ = read_library_footprint(libs, lib_id)
        change = plan_exchange(changes.edit, node, library, lib_id)
        Routes(changes.board).check(change)
        pads = _pad_map(change)
        if change.issues and not args.allow_routed_pad_changes and not args.dry_run:
            raise _routed(change.issues, "replace_footprint")
        if change.changed:
            changes.rebuild(node, change.apply, _check(changes))
        if args.value is not None:
            text = facts_of(node)["fields"]["Value"]
            changes.update(node, {"fields": {"Value": {**text, "value": args.value}}})
        return node, old, change, pads

    (node, old, change, pads), fields, result = await plan_or_edit(
        ctx, args, plan, "replace_footprint", dry_run=args.dry_run
    )
    after = node if result is None else result.item(node)
    return ReplaceFootprintOutput(
        reference=reference_of(after),
        uuid=item_id(after) or "",
        uuid_changed=item_id(after) != item_id(node),
        old_footprint=old,
        footprint=after.get(0) or "",
        pad_map=pads,
        routed_pad_issues=[PadIssue(**i) for i in change.issues],
        dry_run=args.dry_run,
        **fields,
    )


def _routed(issues: list[dict[str, str]], operation: str) -> OkmError:
    return OkmError(
        ErrorKind.PLAN_BLOCKED,
        f"{issues[0]['message']} Nothing was changed.",
        reason=issues[0]["code"],
        hint="Pass allow_routed_pad_changes to go ahead and repair the tracks afterwards.",
        operation=operation,
        reasons=issues[:50],
    )


# update_footprints_from_library -----------------------------------------------------------------


class UpdateFootprintsFromLibraryInput(BoardEditInput):
    references: Annotated[
        list[Name] | None, Field(min_length=1, description="Only these. Default: all.")
    ] = None
    library_ids: Annotated[
        list[Name] | None, Field(min_length=1, description="Only these Library:Footprint ids.")
    ] = None
    dry_run: Annotated[
        bool, Field(description="Plan only. Apply with false and the plan_revision.")
    ] = True
    expected_plan_revision: Annotated[
        str | None, Field(description="The plan_revision of the dry run. Required to apply.")
    ] = None
    allow_routed_pad_changes: AllowRouted = False


class Count(Record):
    planned: int
    applied: int


class Coverage(Record):
    transport: Literal["live", "file"]
    atomicity: Literal["single_commit", "single_write"]
    selected: Count
    changed: Count
    unchanged: Count
    skipped_unlinked: Count
    conflicts: Count


class LibraryChange(Record):
    reference: str
    uuid: str
    library_id: str
    changed_domains: list[str]
    pads_added: list[str]
    pads_removed: list[str]
    nets_dropped: list[str]


class Diagnostic(Record):
    code: str
    message: str
    reference: str | None = None
    library_id: str | None = None


class UpdateFootprintsFromLibraryOutput(PlanOutput):
    status: Literal["ready", "noop", "conflict", "applied"]
    plan_revision: str
    coverage: Coverage
    changes: list[LibraryChange]
    diagnostics: list[Diagnostic]


class _Plan:
    def __init__(self) -> None:
        self.changes: list[LibraryChange] = []
        self.diagnostics: list[Diagnostic] = []
        self.hashes: dict[str, str] = {}
        self.selected = self.unchanged = self.unlinked = 0
        self.conflicts: set[str] = set()
        self.revision = ""
        self.live = False

    def note(self, code: str, message: str, reference: str, library_id: str = "") -> None:
        self.diagnostics.append(
            Diagnostic(
                code=code, message=message, reference=reference, library_id=library_id or None
            )
        )
        if code != "unlinked_footprint":
            self.conflicts.add(reference or library_id)

    @property
    def status(self) -> Literal["ready", "noop", "conflict"]:
        return "conflict" if self.conflicts else "ready" if self.changes else "noop"


def _select(changes: Changes, args: UpdateFootprintsFromLibraryInput, plan: _Plan) -> list[Node]:
    everything = changes.board.footprints()
    by_name: dict[str, list[Node]] = {}
    for node in everything:
        by_name.setdefault(reference_of(node), []).append(node)
    chosen = everything
    if args.references is not None:
        chosen = list[Node]()
        for name in dict.fromkeys(args.references):
            found = by_name.get(name, [])
            if not found:
                plan.note("reference_not_found", f"{name} is not on the board.", name)
            elif len(found) > 1:
                message = f"{len(found)} footprints are called {name}."
                plan.note("duplicate_reference", message, name)
            else:
                chosen += found
    if args.library_ids is not None:
        for lib_id in args.library_ids:
            if lib_id.count(":") != 1 or not all(lib_id.split(":")):
                message = f"{lib_id} is not of the form Library:Footprint."
                plan.note("invalid_library_id", message, "", lib_id)
        chosen = [n for n in chosen if n.get(0) in args.library_ids]
    return chosen


def _plan_updates(
    changes: Changes, args: UpdateFootprintsFromLibraryInput, libs: Libraries
) -> tuple[_Plan, list[Exchange]]:
    plan, work = _Plan(), list[Exchange]()
    plan.live = changes.edit.live
    routes: Routes | None = None
    loaded: dict[str, Node | OkmError] = {}
    nodes = _select(changes, args, plan)
    plan.selected = len(nodes)
    for node in nodes:
        reference, lib_id = reference_of(node), node.get(0) or ""
        if ":" not in lib_id:
            plan.unlinked += 1
            message = f"{reference} has no library, so it is skipped."
            plan.note("unlinked_footprint", message, reference)
            continue
        if lib_id not in loaded:
            try:
                loaded[lib_id], plan.hashes[lib_id] = read_library_footprint(libs, lib_id)
            except OkmError as exc:
                loaded[lib_id] = exc
        library = loaded[lib_id]
        if isinstance(library, OkmError):
            found = library.kind == ErrorKind.NOT_FOUND
            code = f"footprint_library_{'resolution' if found else 'read'}_failed"
            plan.note(code, library.message, reference, lib_id)
            continue
        try:
            change = plan_exchange(changes.edit, node, library, lib_id)
        except OkmError as exc:
            plan.note("unsupported_library_footprint", exc.message, reference, lib_id)
            continue
        if not change.changed:
            plan.unchanged += 1
            continue
        routes = routes or Routes(changes.board)
        routes.check(change)
        _examine(changes, args, plan, change, reference)
        nets = {net_name(p.node) for p in change.old_pads}
        kept = {net_name(p.node) for p in change.new_pads}
        plan.changes.append(
            LibraryChange(
                reference=reference,
                uuid=item_id(node) or "",
                library_id=lib_id,
                changed_domains=change.domains,
                pads_added=change.added,
                pads_removed=change.removed,
                nets_dropped=sorted(nets - kept - {""}),
            )
        )
        work.append(change)
    plan.revision = plan_revision(
        "update_footprints_from_library/1",
        {
            "references": args.references,
            "library_ids": args.library_ids,
            "allow_routed_pad_changes": args.allow_routed_pad_changes,
        },
        {"board": changes.board.revision, **plan.hashes},
        [c.model_dump() for c in plan.changes] + [d.model_dump() for d in plan.diagnostics],
    )
    return plan, work


def _examine(
    changes: Changes,
    args: UpdateFootprintsFromLibraryInput,
    plan: _Plan,
    change: Exchange,
    reference: str,
) -> None:
    """Note what stands in the way of one change."""
    node, edit = change.footprint, changes.edit
    if not args.allow_routed_pad_changes:
        for issue in change.issues:
            plan.note(issue["code"], issue["message"], reference, change.lib_id)
    if is_locked(node) and change.moves_anything:
        message = f"{reference} is locked, and its {' and '.join(change.domains)} would change."
        plan.note("locked_item", message, reference, change.lib_id)
    if not edit.live:
        return
    if lost := lost_by_api(node, edit.version):
        message = f"KiCad's API would lose {lost} from {reference}. Close the board to update it."
        plan.note("api_unrepresentable_footprint", message, reference, change.lib_id)
    elif facts_of(node)["layer"] == "B.Cu":
        try:
            require_flip(edit.version)
        except OkmError as exc:
            plan.note("unsupported_library_footprint", exc.message, reference, change.lib_id)


async def update_footprints_from_library(
    args: UpdateFootprintsFromLibraryInput, ctx: ToolContext
) -> UpdateFootprintsFromLibraryOutput:
    if not args.dry_run and args.expected_plan_revision is None:
        message = "Applying needs the plan_revision of a dry run."
        raise bad("expected_plan_revision", "missing", message)
    libs = await board_libraries(ctx, board_path(ctx, args.board))

    def run(changes: Changes) -> _Plan:
        plan, work = _plan_updates(changes, args, libs)
        if args.dry_run:
            return plan
        if args.expected_plan_revision != plan.revision:
            raise OkmError(
                ErrorKind.STALE_TARGET,
                "The board, a library or the request changed since the dry run. Nothing was "
                "changed.",
                reason="stale_plan_revision",
                target="plan_revision",
                hint="Run the dry run again and check its plan.",
                current_plan_revision=plan.revision,
            )
        if plan.conflicts:
            blocking = [d for d in plan.diagnostics if d.code != "unlinked_footprint"]
            raise OkmError(
                ErrorKind.PLAN_BLOCKED,
                f"{blocking[0].message} Nothing was changed.",
                reason=blocking[0].code,
                operation="update_footprints_from_library",
                reasons=[d.model_dump(exclude_none=True) for d in blocking[:50]],
            )
        for change in work:
            changes.rebuild(change.footprint, change.apply, _check(changes))
        return plan

    plan, fields, result = await plan_or_edit(
        ctx, args, run, "update_footprints_from_library", dry_run=args.dry_run
    )
    done = result is not None

    def count(number: int, applied: bool = done) -> Count:
        return Count(planned=number, applied=number if applied else 0)

    return UpdateFootprintsFromLibraryOutput(
        status="applied" if done and plan.changes else plan.status,
        plan_revision=plan.revision,
        coverage=Coverage(
            transport="live" if plan.live else "file",
            atomicity="single_commit" if plan.live else "single_write",
            selected=count(plan.selected),
            changed=count(len(plan.changes)),
            unchanged=count(plan.unchanged),
            skipped_unlinked=count(plan.unlinked),
            conflicts=count(len(plan.conflicts), False),
        ),
        changes=plan.changes,
        diagnostics=plan.diagnostics,
        dry_run=args.dry_run,
        **fields,
    )
