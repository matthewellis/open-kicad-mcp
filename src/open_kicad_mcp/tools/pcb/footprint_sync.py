# SPDX-License-Identifier: Apache-2.0
"""Board and schematic in step: update_pcb_from_schematic and backannotate_footprints."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import Annotated, Any, Literal

import anyio.to_thread
from pydantic import Field

from open_kicad_mcp.errors import ErrorKind, OkmError
from open_kicad_mcp.handles import file_revision, plan_revision
from open_kicad_mcp.kicad.board import BoardDoc, BoardEdit, read_board
from open_kicad_mcp.kicad.board.footprint_model import reference_of
from open_kicad_mcp.kicad.board.schemas import BoardEditInput, BoardReadInput, BoardReadOutput
from open_kicad_mcp.kicad.board.sync import (
    COUNTERS,
    SyncOptions,
    SyncPlan,
    library_loader,
    plan_sync,
    schematic_side,
    sync_file,
)
from open_kicad_mcp.kicad.documents import blank_board
from open_kicad_mcp.kicad.safety import write_document
from open_kicad_mcp.kicad.schematic.edit import DesignEdit, edit_design
from open_kicad_mcp.kicad.schematic.embedding import find_property, new_property
from open_kicad_mcp.kicad.schematic.hierarchy import find_hierarchy
from open_kicad_mcp.kicad.sexpr import Node
from open_kicad_mcp.server import ToolContext
from open_kicad_mcp.toolsets import Record, ToolInput

from .footprint_common import Changes, Name, PlanOutput, bad, plan_or_edit

_STALE = "The board, the schematic, a library or the request changed since the dry run."


def _stale(current: str) -> OkmError:
    return OkmError(
        ErrorKind.STALE_TARGET,
        f"{_STALE} Nothing was changed.",
        reason="stale_plan_revision",
        target="plan_revision",
        hint="Run the dry run again and check its plan.",
        current_plan_revision=current,
    )


# update_pcb_from_schematic ----------------------------------------------------------------------


SKIPPED = "missing_footprint_skipped"


class UpdatePcbFromSchematicInput(ToolInput):
    schematic: Annotated[str, Field(description="The root .kicad_sch; its saved state is used.")]
    board: Annotated[str, Field(description="The .kicad_pcb.")]
    dry_run: bool = True
    expected_plan_revision: Annotated[
        str | None, Field(description="From the dry run; needed to apply.")
    ] = None
    create_board: Annotated[
        bool,
        Field(description="Create an empty KiCad 10 board when there is none, on apply only."),
    ] = False
    differing_footprints: Annotated[
        Literal["keep", "replace"],
        Field(description="When the board has another footprint than the schematic says."),
    ] = "keep"
    delete_unused_footprints: bool = False
    update_fields: bool = True
    remove_extra_fields: bool = False
    relink_by_reference: bool = True
    allow_routed_pad_changes: bool = False
    skip_missing_footprints: Annotated[
        bool,
        Field(
            description="Skip new parts whose footprint no library has, with a warning, as "
            "KiCad does. Default: such a part is a conflict."
        ),
    ] = False

    def options(self) -> SyncOptions:
        return SyncOptions(
            differing_footprints=self.differing_footprints,
            delete_unused_footprints=self.delete_unused_footprints,
            update_fields=self.update_fields,
            remove_extra_fields=self.remove_extra_fields,
            relink_by_reference=self.relink_by_reference,
            allow_routed_pad_changes=self.allow_routed_pad_changes,
            skip_missing_footprints=self.skip_missing_footprints,
        )


class Count(Record):
    planned: int
    applied: int


class SyncCoverage(Record):
    netlist_source: Literal["kicad_cli"]
    hierarchy_files: list[str]
    transport: Literal["live", "file"]
    atomicity: Literal["single_commit", "single_write"]
    footprints_added: Count
    footprints_updated: Count
    footprints_renamed: Count
    footprints_replaced: Count
    footprints_deleted: Count
    pads_reassigned: Count
    pads_cleared: Count
    nets_added: Count
    board_only_preserved: Count
    skipped_by_flag: Count
    unassigned_footprint: Count
    skipped_missing_footprint: Count
    conflicts: Count


class UpdatePcbFromSchematicOutput(PlanOutput):
    status: Literal["ready", "noop", "conflict", "applied"]
    plan_revision: str
    coverage: SyncCoverage
    changes: list[dict[str, Any]]
    kept_footprints: list[dict[str, Any]]
    unassigned_footprints: list[dict[str, Any]]
    unmatched_pads: list[dict[str, Any]]
    diagnostics: list[dict[str, Any]]
    board_created: bool


def _blocked(plan: SyncPlan) -> OkmError:
    first = plan.conflicts[0]
    return OkmError(
        ErrorKind.PLAN_BLOCKED,
        f"{first['message']} Nothing was changed.",
        reason=first["code"],
        operation="update_pcb_from_schematic",
        reasons=plan.conflicts[:50],
    )


async def update_pcb_from_schematic(
    args: UpdatePcbFromSchematicInput, ctx: ToolContext
) -> UpdatePcbFromSchematicOutput:
    if not args.dry_run and args.expected_plan_revision is None:
        raise bad(
            "expected_plan_revision", "missing", "Applying needs the plan_revision of a dry run."
        )
    netlist = await schematic_side(ctx, args.schematic)
    path = sync_file(ctx, args.board, ".kicad_pcb", "board", must_exist=not args.create_board)
    load = await library_loader(ctx, path)
    options = args.options()

    def run(changes: Changes) -> SyncPlan:
        plan = plan_sync(changes.edit, netlist, load, options)
        if args.dry_run:
            return plan
        if args.expected_plan_revision != plan.revision:
            raise _stale(plan.revision)
        if plan.conflicts:
            raise _blocked(plan)
        plan.apply(changes.edit, changes.rebuild)
        return plan

    created = not path.exists()
    if created:
        plan, fields, done = await anyio.to_thread.run_sync(
            lambda: _into_new_board(ctx, path, run, args.dry_run)
        )
    else:
        plan, fields, result = await plan_or_edit(
            ctx, BoardEditInput(board=args.board), run, "update_pcb_from_schematic",
            dry_run=args.dry_run,
        )  # fmt: skip
        done = result is not None
    live = fields["source"] == "live"
    if skipped := [d["reference"] for d in plan.diagnostics if d["code"] == SKIPPED]:
        ctx.warn(
            "missing_footprint_skipped",
            f"No library has the footprint of {', '.join(skipped)}, so they were left out.",
        )

    def count(name: str) -> Count:
        number = plan.counters[name]
        return Count(planned=number, applied=number if done and name != "conflicts" else 0)

    return UpdatePcbFromSchematicOutput(
        status="applied" if done and plan.changes else plan.status,
        plan_revision=plan.revision,
        coverage=SyncCoverage(
            netlist_source="kicad_cli",
            hierarchy_files=list(netlist.files),
            transport="live" if live else "file",
            atomicity="single_commit" if live else "single_write",
            **{name: count(name) for name in COUNTERS},
        ),
        changes=plan.changes,
        kept_footprints=plan.kept_footprints,
        unassigned_footprints=plan.unassigned_footprints,
        unmatched_pads=plan.unmatched_pads,
        diagnostics=plan.diagnostics,
        board_created=created and done,
        dry_run=args.dry_run,
        **fields,
    )


def _into_new_board(
    ctx: ToolContext, path: Path, run: Callable[[Changes], SyncPlan], dry_run: bool
) -> tuple[SyncPlan, dict[str, Any], bool]:
    """Sync into an empty KiCad 10 board. It is written only on apply, and only if still absent."""
    data = blank_board(major=10).to_bytes()
    board = BoardDoc.parse(data, file_revision, path=str(path))
    plan = run(Changes(BoardEdit(board, live=False)))
    fields: dict[str, Any] = {"source": "file", "revision": board.revision}
    if dry_run:
        return plan, fields, False
    data = board.document.to_bytes()
    revision = write_document(
        path,
        data,
        lock_dir=ctx.settings.lock_dir,
        must_not_exist=True,
        backup=ctx.settings.backup_policy,
    )
    return plan, {**fields, "revision": revision, "changed": True, "saved": None}, True


# backannotate_footprints ------------------------------------------------------------------------


class BackannotateFootprintsInput(BoardReadInput):
    schematic: Annotated[
        str | None, Field(description="The root sheet. Default: <board stem>.kicad_sch beside it.")
    ] = None
    references: Annotated[list[Name] | None, Field(min_length=1)] = None
    add_missing: Annotated[
        bool, Field(description="Add a hidden Footprint field where a symbol has none.")
    ] = True
    dry_run: bool = True
    expected_plan_revision: str | None = None


class AnnotationChange(Record):
    sheet: str
    reference: str
    references: list[str]
    from_: Annotated[str | None, Field(alias="from")]
    to: str
    action: Literal["added", "updated"]


class Skipped(Record):
    reference: str
    reason: Literal["virtual", "unannotated", "not_on_board", "no_field"]
    sheet: str


class AnnotationConflict(Record):
    references: list[str]
    footprints: list[str]
    reason: Literal["duplicate_board_reference", "shared_symbol_differs"]
    sheet: str


class BackannotateFootprintsOutput(BoardReadOutput):
    status: Literal["ready", "noop", "conflict", "applied"]
    plan_revision: str
    dry_run: bool
    board_footprint_count: int
    sheets_scanned: int
    changes: list[AnnotationChange]
    skipped: list[Skipped]
    conflicts: list[AnnotationConflict]
    not_in_schematic: list[str]
    updated_files: list[str]
    file_revisions: dict[str, str]


def _designators(symbol: Node) -> list[str]:
    """The references of every instance of a placed symbol, in file order."""
    found = [
        reference.get(0) or ""
        for instances in symbol.find_all("instances")
        for project in instances.find_all("project")
        for path in project.find_all("path")
        for reference in path.find_all("reference")
    ]
    if not found:
        field = find_property(symbol, "Reference")
        found = [(field.get(1) or "") if field is not None else ""]
    return list(dict.fromkeys(r for r in found if r))


class _Annotation:
    def __init__(self) -> None:
        self.changes: list[AnnotationChange] = []
        self.skipped: list[Skipped] = []
        self.conflicts: list[AnnotationConflict] = []
        self.carried: set[str] = set()

    @property
    def status(self) -> Literal["ready", "noop", "conflict"]:
        return "conflict" if self.conflicts else "ready" if self.changes else "noop"


async def backannotate_footprints(
    args: BackannotateFootprintsInput, ctx: ToolContext
) -> BackannotateFootprintsOutput:
    if not args.dry_run and args.expected_plan_revision is None:
        raise bad(
            "expected_plan_revision", "missing", "Applying needs the plan_revision of a dry run."
        )
    read = await read_board(ctx, args.board, args.board_source)
    owners: dict[str, list[str]] = {}
    for node in read.board.footprints():
        owners.setdefault(reference_of(node), []).append(node.get(0) or "")
    if not owners:
        raise bad("board", "no_footprints", "The board has no footprints to take ids from.")
    raw = args.schematic or str(read.path.with_suffix(".kicad_sch"))
    root = sync_file(ctx, raw, ".kicad_sch", "schematic")
    wanted = None if args.references is None else set(args.references)
    found: list[_Annotation] = []

    def plan(design: DesignEdit) -> tuple[str, int]:
        hierarchy = find_hierarchy(root, allowed_roots=ctx.settings.allowed_roots)
        note = _Annotation()
        found.append(note)
        for path in hierarchy.files:
            sheet = design.sheet(path)
            for symbol in list(sheet.root.find_all("symbol")):
                _annotate(note, symbol, sheet.info, path.name, owners, wanted, args.add_missing)
        revisions = {str(p): f.revision for p, f in hierarchy.files.items()}
        revision = plan_revision(
            "backannotate_footprints/1",
            {"references": args.references, "add_missing": args.add_missing},
            {"board": read.board.revision, **revisions},
            [
                [c.model_dump(by_alias=True) for c in note.changes],
                [c.model_dump() for c in note.conflicts],
            ],
        )
        if not args.dry_run and revision != args.expected_plan_revision:
            raise _stale(revision)
        return revision, len(hierarchy.files)

    result = await edit_design(ctx, plan, dry_run=args.dry_run)
    revision, scanned = result.value
    note = found[-1]
    applied = not args.dry_run and bool(result.changed)
    missing = [r for r in owners if r and r not in note.carried and (wanted is None or r in wanted)]
    return BackannotateFootprintsOutput(
        status="applied" if applied else note.status,
        plan_revision=revision,
        dry_run=args.dry_run,
        board_footprint_count=sum(len(v) for v in owners.values()),
        sheets_scanned=scanned,
        changes=note.changes,
        skipped=note.skipped,
        conflicts=note.conflicts,
        not_in_schematic=sorted(missing),
        updated_files=[str(p) for p in result.changed] if applied else [],
        file_revisions={str(p): f.revision for p, f in result.changed.items()} if applied else {},
        **read.fields(),
    )


def _annotate(
    note: _Annotation,
    symbol: Node,
    info: Any,
    sheet: str,
    owners: dict[str, list[str]],
    wanted: set[str] | None,
    add_missing: bool,
) -> None:
    """Plan, and make in memory, the change of one placed symbol (A-PCB-18 step 3)."""
    designators = _designators(symbol)
    if wanted is not None and not set(designators) & wanted:
        return
    placed: list[str] = []
    for reference in designators:
        note.carried.add(reference)
        if reference.startswith("#"):
            note.skipped.append(Skipped(reference=reference, reason="virtual", sheet=sheet))
        elif reference.endswith("?"):
            note.skipped.append(Skipped(reference=reference, reason="unannotated", sheet=sheet))
        elif reference not in owners:
            note.skipped.append(Skipped(reference=reference, reason="not_on_board", sheet=sheet))
        elif len(owners[reference]) > 1:
            note.conflicts.append(
                AnnotationConflict(
                    references=[reference],
                    footprints=owners[reference],
                    reason="duplicate_board_reference",
                    sheet=sheet,
                )
            )
        else:
            placed.append(reference)
    footprints = list(dict.fromkeys(owners[r][0] for r in placed))
    if not placed:
        return
    if len(footprints) > 1:
        note.conflicts.append(
            AnnotationConflict(
                references=placed,
                footprints=footprints,
                reason="shared_symbol_differs",
                sheet=sheet,
            )
        )
        return
    target = footprints[0]
    field = find_property(symbol, "Footprint")
    if field is not None:
        old = field.get(1) or ""
        if old == target:
            return
        field.set(1, target)
        action: Literal["added", "updated"] = "updated"
    elif add_missing:
        old = None
        anchor = find_property(symbol, "Value") or find_property(symbol, "Reference")
        at = anchor.find("at") if anchor is not None else symbol.find("at")
        x, y = (at.get_float(0) or 0.0, at.get_float(1) or 0.0) if at is not None else (0.0, 0.0)
        fresh = new_property("Footprint", target, (x, y, 0), info, hidden=True)
        last = list(symbol.find_all("property"))
        symbol.insert_after(last[-1], fresh) if last else symbol.append(fresh)
        action = "added"
    else:
        note.skipped.append(Skipped(reference=placed[0], reason="no_field", sheet=sheet))
        return
    note.changes.append(
        AnnotationChange.model_validate(
            {
                "sheet": sheet,
                "reference": placed[0],
                "references": placed,
                "from": old,
                "to": target,
                "action": action,
            }
        )
    )
