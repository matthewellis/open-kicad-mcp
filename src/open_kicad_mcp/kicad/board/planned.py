# SPDX-License-Identifier: Apache-2.0
"""Board edits that are planned first and applied when the plan is still the same (P5, P14)."""

from __future__ import annotations

import contextlib
from collections.abc import Callable
from dataclasses import dataclass
from typing import Annotated, Any

from pydantic import Field

from ...errors import ErrorKind, OkmError
from ...handles import plan_revision
from ...server import ToolContext
from .access import BoardEdit, BoardResult, edit_board
from .model import BoardDoc
from .schemas import BoardEditInput, BoardEditOutput

Plan = dict[str, Any]


class PlannedInput(BoardEditInput):
    dry_run: Annotated[bool, Field(description="Only plan; change nothing.")] = True
    expected_plan_revision: Annotated[
        str | None,
        Field(description="The plan_revision of the dry run. Needed when dry_run is false."),
    ] = None


class PlannedOutput(BoardEditOutput):
    dry_run: bool
    plan_revision: str


class _TriedError(Exception):
    """Ends the plan of a dry run. Nothing is written when a plan raises."""


@dataclass
class Outcome:
    #: The board as it is now. After a dry run it holds the planned changes.
    board: BoardDoc
    plan: Plan
    _fields: dict[str, Any]

    def fields(self) -> dict[str, Any]:
        """The fields of :class:`PlannedOutput`."""
        return self._fields


async def edit_planned(
    ctx: ToolContext,
    args: PlannedInput,
    plan: Callable[[BoardEdit], Plan],
    *,
    operation: str,
    file_only: bool = False,
) -> Outcome:
    """Run ``plan`` on the board, or only try it.

    ``plan`` makes the whole change and returns what it did as plain values. New UUIDs do not
    belong in there, because they differ on every run. A dry run passes the same checks as the
    edit, so it fails wherever the edit would.
    """
    inputs = args.model_dump(
        mode="json", exclude={"dry_run", "expected_plan_revision", "expected_revision"}
    )
    tried: list[tuple[BoardEdit, str, Plan, str]] = []

    def run(edit: BoardEdit) -> Plan:
        before = edit.board.revision
        value = plan(edit)
        revision = plan_revision(operation, inputs, {"board": before}, value)
        tried.append((edit, before, value, revision))
        if args.dry_run:
            raise _TriedError
        check_plan_revision(args.expected_plan_revision, revision)
        return value

    result: BoardResult[Plan] | None = None
    with contextlib.suppress(_TriedError):
        result = await edit_board(
            ctx,
            args.board,
            run,
            operation=operation,
            expected_revision=args.expected_revision,
            file_only=file_only,
        )
    edit, before, value, revision = tried[0]
    if result is not None:
        fields = result.fields()
    else:
        source = "live" if edit.live else "file"
        fields = {"source": source, "revision": before, "changed": False}
    fields |= {"dry_run": args.dry_run, "plan_revision": revision}
    return Outcome(edit.board if result is None else result.board, value, fields)


def check_plan_revision(expected: str | None, actual: str) -> None:
    if expected is None:
        raise OkmError(
            ErrorKind.INVALID_ARGUMENT,
            "Applying needs the plan_revision of a dry run.",
            hint="Call this first with dry_run: true.",
            reason="plan_revision_required",
            field="expected_plan_revision",
        )
    if expected != actual:
        raise OkmError(
            ErrorKind.STALE_TARGET,
            "The board or the request changed since the dry run. Nothing was changed.",
            hint="Make a new dry run.",
            reason="plan_revision_mismatch",
            expected_plan_revision=expected,
            plan_revision=actual,
        )
