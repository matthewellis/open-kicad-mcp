# SPDX-License-Identifier: Apache-2.0
"""Numbering the designators of a sheet or a whole design."""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Annotated, Any, Literal

from pydantic import Field

from open_kicad_mcp.errors import ErrorKind, OkmError
from open_kicad_mcp.kicad.json_file import get_at
from open_kicad_mcp.kicad.schematic import Hierarchy
from open_kicad_mcp.kicad.schematic.annotation import (
    Annotation,
    Options,
    Shared,
    annotate,
    read_design,
)
from open_kicad_mcp.kicad.schematic.edit import DesignEdit, edit_design, sheet_path
from open_kicad_mcp.kicad.schematic.hierarchy import load_project
from open_kicad_mcp.kicad.schematic.instances import owning_uses
from open_kicad_mcp.projects import resolve_project
from open_kicad_mcp.server import ToolContext
from open_kicad_mcp.toolsets import Record

from ..common import Outcome, ProjectArg, Retry, SheetEditInput, SheetOutput
from ..readback import FromTo


class AnnotateInput(SheetEditInput):
    scope: Annotated[
        Literal["sheet", "hierarchy"],
        Field(description="sheet: this file. hierarchy: every sheet of the design."),
    ] = "sheet"
    project: ProjectArg = None
    dry_run: Annotated[bool, Field(description="Report the numbers without writing.")] = False
    action: Annotated[
        Literal["annotate", "clear"],
        Field(description="clear sets designators back to R? and the like."),
    ] = "annotate"
    include_power: Annotated[bool, Field(description="With clear: also clear power symbols.")] = (
        False
    )
    resolve_duplicates: Annotated[
        bool, Field(description="Give different parts that share a designator their own.")
    ] = False
    reannotate: Annotated[
        dict[str, str] | None,
        Field(description="Parts to renumber, with their new prefix, such as {'RX1': 'R'}."),
    ] = None
    order: Annotated[
        Literal["x", "y"],
        Field(description="x numbers left to right, y from top to bottom."),
    ] = "x"
    numbering: Annotated[
        Literal["first_free", "sheet_x100", "sheet_x1000"],
        Field(description="sheet_x100 starts at 101 on page 1, at 201 on page 2 and so on."),
    ] = "first_free"
    start_number: Annotated[
        int, Field(ge=0, description="The lowest number, with numbering first_free.")
    ] = 1
    only_unannotated: Annotated[
        bool, Field(description="Set to false to renumber every part in the scope.")
    ] = True
    allow_reuse: Annotated[
        bool | None,
        Field(
            description="Give out numbers that this call frees by renumbering. "
            "Omitted: as the project is set, or else no."
        ),
    ] = None

    def options(self, project: dict[str, Any]) -> Options:
        reuse = self.allow_reuse
        if reuse is None:
            reuse = get_at(project, ("schematic", "reuse_designators")) is True
        blocks = {"first_free": 0, "sheet_x100": 100, "sheet_x1000": 1000}
        return Options(
            clear=self.action == "clear",
            include_power=self.include_power,
            order=self.order,
            page_block=blocks[self.numbering],
            start=self.start_number,
            only_unannotated=self.only_unannotated,
            allow_reuse=reuse,
            resolve_duplicates=self.resolve_duplicates,
            reannotate=self.reannotate or {},
        )


class Assigned(FromTo):
    from_: str = Field(alias="from")
    to: str
    uuid: str
    unit: int
    path: str
    schematic: str


class SharedReference(Record):
    reference: str
    uuids: list[str]
    paths: list[str]


class Unresolved(SharedReference):
    reason: str


class UnreadableSheet(Record):
    file: str
    sheet_name: str
    reason: str
    message: str


class AnnotateOutput(SheetOutput):
    assigned: list[Assigned]
    unannotated_before: int
    remaining_unannotated: int
    duplicates_before: list[SharedReference]
    unresolved: list[Unresolved]
    reannotate_count: int
    sheets_consulted: list[str]
    sheets_unreadable: list[UnreadableSheet]
    dry_run: bool
    written: bool
    revisions: dict[str, str]
    outcome: Outcome


@dataclass
class _Plan:
    hierarchy: Hierarchy
    files: list[Path]
    revision: str
    annotation: Annotation


async def annotate_schematic(args: AnnotateInput, ctx: ToolContext) -> AnnotateOutput:
    if args.scope == "hierarchy" and args.expected_revision is not None:
        raise OkmError(
            ErrorKind.INVALID_ARGUMENT,
            "expected_revision names one file, so it needs scope sheet.",
            field="expected_revision",
            reason="conflicting_arguments",
        )
    path = sheet_path(ctx, args.schematic, project=args.project)
    owner = args.project and resolve_project(args.project, ctx.settings).project_file

    def plan(design: DesignEdit) -> _Plan:
        sheet = design.sheet(path, args.expected_revision, project=owner or None)
        owning_uses(sheet)
        hierarchy = sheet.hierarchy
        files = list(hierarchy.files) if args.scope == "hierarchy" else [path]
        annotation = annotate(
            design, hierarchy, files, args.options(load_project(hierarchy.project_file))
        )
        return _Plan(hierarchy, files, sheet.revision, annotation)

    result = await edit_design(ctx, plan, dry_run=args.dry_run)
    done = result.value
    annotation, changed = done.annotation, result.changed
    after = [p for p in read_design(done.hierarchy, changed, done.files) if p.in_scope]
    remaining = sum(p.open for p in after)
    return AnnotateOutput(
        schematic=str(path),
        revision=changed[path].revision if path in changed else done.revision,
        changed=bool(changed),
        assigned=[
            Assigned(
                **{"from": a.old, "to": a.new},
                uuid=a.placed.node.value_of("uuid") or "",
                unit=a.placed.unit,
                path=a.placed.path,
                schematic=str(a.placed.file),
            )
            for a in annotation.assigned
        ],
        unannotated_before=annotation.open_before,
        remaining_unannotated=remaining,
        duplicates_before=[SharedReference(**_shared(s)) for s in annotation.duplicates],
        unresolved=[Unresolved(**_shared(s), reason=s.reason) for s in annotation.unresolved],
        reannotate_count=annotation.renumbered,
        sheets_consulted=[str(p) for p in done.hierarchy.files],
        sheets_unreadable=[
            UnreadableSheet(file=p.file, sheet_name=p.sheet_name, reason=p.kind, message=p.message)
            for p in done.hierarchy.problems
        ],
        dry_run=args.dry_run,
        written=bool(changed) and not args.dry_run,
        revisions={str(p): f.revision for p, f in changed.items()},
        outcome=_outcome(args, annotation),
    )


def _shared(shared: Shared) -> dict[str, Any]:
    return {
        "reference": shared.reference,
        "uuids": _unique(p.node.value_of("uuid") or "" for p in shared.placed),
        "paths": _unique(p.path for p in shared.placed),
    }


def _unique(values: Iterable[str]) -> list[str]:
    return list(dict.fromkeys(values))


def _outcome(args: AnnotateInput, annotation: Annotation) -> Outcome:
    open_parts = len(annotation.unresolved)
    retry = None
    if any(s.reason == "duplicate_reference" for s in annotation.unresolved):
        retry = Retry(
            safe=True,
            scope="unresolved",
            instruction="Call again with resolve_duplicates: true to give the parts that share "
            "a designator their own.",
        )
    elif open_parts:
        retry = Retry(
            safe=True,
            scope="unresolved",
            instruction="Call again with another numbering for the parts that found no number.",
        )
    return Outcome(
        status="partial" if open_parts else "complete",
        requested=len(annotation.assigned) + open_parts,
        completed=len(annotation.assigned),
        source="dry_run_plan" if args.dry_run else "saved_file_readback",
        retry=retry,
    )
