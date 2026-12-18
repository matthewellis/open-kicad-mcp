# SPDX-License-Identifier: Apache-2.0
"""undo_last_edit."""

from __future__ import annotations

from typing import Annotated, Any

from pydantic import Field

from open_kicad_mcp.kicad.edits import apply_undo, plan_undo
from open_kicad_mcp.projects import resolve_project
from open_kicad_mcp.server import ToolContext
from open_kicad_mcp.toolsets import ToolInput, ToolOutput

from .common import DryRun, ProjectPath, invalid, refuse_open


class UndoInput(ToolInput):
    project: ProjectPath
    steps: Annotated[
        int, Field(ge=1, le=50, description="How many of the newest edits to revert.")
    ] = 1
    dry_run: DryRun = True
    journal_id: Annotated[
        str | None,
        Field(description="Instead of steps: revert this edit and every newer one."),
    ] = None


class UndoOutput(ToolOutput):
    reverted: list[dict[str, Any]]
    restored_files: list[dict[str, str | None]]
    remaining_undo_depth: Annotated[
        int, Field(description="Recorded edits that are older than the reverted ones.")
    ]
    dry_run: bool


async def undo_last_edit(args: UndoInput, ctx: ToolContext) -> UndoOutput:
    if args.journal_id is not None and "steps" in args.model_fields_set:
        raise invalid("journal_id", "Give either steps or journal_id.", "mutually_exclusive")
    files = resolve_project(args.project, ctx.settings)
    policy, roots = ctx.settings.backup_policy, ctx.settings.allowed_roots
    plan = plan_undo(
        files.directory,
        steps=args.steps,
        edit_id=args.journal_id,
        policy=policy,
        allowed_roots=roots,
    )
    if args.journal_id is None and len(plan.edits) < args.steps:
        ctx.warn("fewer_edits_than_steps", f"Only {len(plan.edits)} edits are recorded.")
    await refuse_open(ctx, [r.change.path for r in plan.restores])
    if not args.dry_run:
        apply_undo(plan, lock_dir=ctx.settings.lock_dir, policy=policy, allowed_roots=roots)
    return UndoOutput(
        reverted=[
            {
                "journal_id": edit.id,
                "tool": edit.tool,
                "timestamp": edit.timestamp,
                "files": [f.path for f in edit.files],
            }
            for edit in plan.edits
        ],
        restored_files=[
            {
                "path": str(r.change.path),
                "from_backup": str(r.backup) if r.backup else None,
                "sha256_before": r.before,
                "sha256_after": r.after,
            }
            for r in plan.restores
        ],
        remaining_undo_depth=plan.older_edits,
        dry_run=args.dry_run,
    )
