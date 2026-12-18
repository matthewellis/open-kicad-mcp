# SPDX-License-Identifier: Apache-2.0
"""What the footprint tools share: choosing footprints, changing them and describing them."""

from __future__ import annotations

import contextlib
from collections.abc import Callable, Sequence
from typing import Annotated, Any, Literal, TypeVar

from pydantic import Field

from open_kicad_mcp.errors import ErrorKind, OkmError
from open_kicad_mcp.kicad.board import (
    BoardDoc,
    BoardEdit,
    BoardResult,
    Box,
    Facts,
    edit_board,
    facts_of,
    item_id,
    refuse_locked,
)
from open_kicad_mcp.kicad.board.footprint_messages import changed_by_api, lost_by_api
from open_kicad_mcp.kicad.board.footprint_model import normal_angle, reference_of
from open_kicad_mcp.kicad.board.footprints import flip_footprint, require_flip
from open_kicad_mcp.kicad.board.items import differences, is_locked
from open_kicad_mcp.kicad.board.schemas import BoardEditInput
from open_kicad_mcp.kicad.sexpr import Node
from open_kicad_mcp.server import ToolContext
from open_kicad_mcp.toolsets import Record, ToolOutput

T = TypeVar("T")
Side = Literal["F.Cu", "B.Cu"]
Degrees = Annotated[float, Field(allow_inf_nan=False)]
Name = Annotated[str, Field(min_length=1)]
Reference = Annotated[
    str | None, Field(min_length=1, description="Designator, such as R1. Or give uuid.")
]
Uuid = Annotated[str | None, Field(min_length=1, description="Instead of reference.")]


def bad(field: str, reason: str, message: str, **fields: Any) -> OkmError:
    return OkmError(ErrorKind.INVALID_ARGUMENT, message, field=field, reason=reason, **fields)


# Choosing ---------------------------------------------------------------------------------------


def pick(board: BoardDoc, reference: str | None, uuid: str | None) -> Node:
    """The one footprint that ``reference`` or ``uuid`` names (pcb.md P11)."""
    if (reference is None) == (uuid is None):
        raise bad("reference", "one_of", "Give either reference or uuid.")
    if reference is not None:
        return pick_all(board, [reference])[0]
    for footprint in board.footprints():
        if item_id(footprint) == uuid:
            return footprint
    raise OkmError(
        ErrorKind.NOT_FOUND,
        f"The board has no footprint with the UUID {uuid}.",
        what="footprint",
        name=uuid,
    )


def pick_all(board: BoardDoc, references: Sequence[str], field: str = "references") -> list[Node]:
    """The footprints with these references, in the same order. Every one must exist."""
    if len(set(references)) != len(references):
        twice = sorted({r for r in references if references.count(r) > 1})
        raise bad(field, "duplicate", f"Listed more than once: {', '.join(twice)}.")
    known: dict[str, list[Node]] = {}
    for footprint in board.footprints():
        known.setdefault(reference_of(footprint), []).append(footprint)
    if missing := sorted(r for r in references if r not in known):
        raise OkmError(
            ErrorKind.NOT_FOUND,
            f"Not on the board: {', '.join(missing)}. Nothing was changed.",
            what="footprint",
            name=missing[0],
            missing=missing,
        )
    for reference in references:
        if len(found := known[reference]) > 1:
            raise OkmError(
                ErrorKind.AMBIGUOUS_TARGET,
                f"{len(found)} footprints are called {reference}.",
                hint="Choose one by uuid.",
                candidates=[
                    {k: v for k, v in summary(n).items() if k not in ("value", "locked")}
                    for n in found
                ],
            )
    return [known[reference][0] for reference in references]


def pick_some(
    board: BoardDoc,
    reference: str | None,
    uuid: str | None,
    references: list[str] | None,
    *,
    optional: bool,
) -> list[Node]:
    """For tools that take one of three forms. With none of them, every footprint if allowed."""
    given = sum(v is not None for v in (reference, uuid, references))
    if given > 1 or (not given and not optional):
        raise bad("reference", "one_of", "Give one of reference, uuid or references.")
    if references is not None:
        return pick_all(board, references)
    return [pick(board, reference, uuid)] if given else board.footprints()


# Changing ---------------------------------------------------------------------------------------


class Changes:
    """The changes of one call to the footprints of a board."""

    def __init__(self, edit: BoardEdit) -> None:
        self.edit = edit
        self.board = edit.board
        self.altered: dict[str, list[str]] = {}

    def update(self, footprint: Node, facts: Facts) -> None:
        """Like ``edit.update``, with the refusals and warnings of pcb.md P12."""
        changed = differences(facts, facts_of(footprint))
        if not changed:
            return
        if is_locked(footprint) and {"position", "rotation"} & set(changed):
            refuse_locked([footprint], "moved")
        self._check_api(footprint)
        self.edit.update(footprint, facts)

    def rebuild(
        self, footprint: Node, change: Callable[[], object], same: Callable[[Node, Node], bool]
    ) -> None:
        """Like ``edit.rebuild``, with the refusals and warnings of pcb.md P12."""
        self._check_api(footprint)

        def checked() -> None:
            change()
            self._check_api(footprint)

        self.edit.rebuild(footprint, checked, same)

    def _check_api(self, footprint: Node) -> None:
        if not self.edit.live:
            return
        if lost := lost_by_api(footprint, self.edit.version):
            raise unrepresentable(footprint, lost)
        if altered := changed_by_api(footprint):
            self.altered[reference_of(footprint)] = altered

    def flip(self, footprint: Node) -> None:
        if is_locked(footprint):
            refuse_locked([footprint], "flipped")
        if self.edit.live:
            require_flip(self.edit.version)
        flip_footprint(self.edit, footprint)

    def put(
        self,
        footprint: Node,
        position: tuple[float, float] | None,
        rotation: float | None,
        layer: str | None = None,
    ) -> bool:
        """Place a footprint; true when it changed sides. ``rotation`` is the final one."""
        turn = layer is not None and facts_of(footprint)["layer"] != layer
        facts: Facts = {} if position is None else {"position": position}
        if rotation is not None:
            facts["rotation"] = normal_angle(rotation)
        if turn:
            self.flip(footprint)
        self.update(footprint, facts)
        return turn


def unrepresentable(footprint: Node, lost: str) -> OkmError:
    reference = reference_of(footprint)
    return OkmError(
        ErrorKind.PLAN_BLOCKED,
        f"KiCad's API would lose {lost} from {reference}. Nothing was changed.",
        reason="api_unrepresentable_footprint",
        hint="Change it in KiCad, or close the board there and retry.",
        operation="update",
        reasons=[
            {
                "code": "api_unrepresentable_footprint",
                "message": f"The API does not carry {lost}.",
                "detail": lost,
                "uuid": item_id(footprint),
                "reference": reference,
                "kind": "footprint",
            }
        ],
    )


async def edit_footprints(
    ctx: ToolContext, args: BoardEditInput, plan: Callable[[Changes], T], operation: str
) -> BoardResult[T]:
    made: list[Changes] = []

    def run(edit: BoardEdit) -> T:
        made.append(Changes(edit))
        return plan(made[-1])

    result = await edit_board(
        ctx, args.board, run, operation=operation, expected_revision=args.expected_revision
    )
    if altered := made[-1].altered:
        details = sorted({detail for found in altered.values() for detail in found})
        ctx.warn(
            "api_rewrite_lossy",
            f"KiCad's API does not keep every detail of {', '.join(sorted(altered))}: "
            f"{'; '.join(details)}.",
        )
    return result


class _DryRunError(Exception):
    """Leaves a plan without changing anything."""


async def plan_or_edit(
    ctx: ToolContext,
    args: BoardEditInput,
    plan: Callable[[Changes], T],
    operation: str,
    *,
    dry_run: bool,
) -> tuple[T, dict[str, Any], BoardResult[T] | None]:
    """Like ``edit_footprints``, or only plan. Returns the plan, the output fields and the edit."""
    if not dry_run:
        result = await edit_footprints(ctx, args, plan, operation)
        return result.value, result.fields(), result
    found: list[tuple[T, dict[str, Any]]] = []

    def stop(changes: Changes) -> T:
        # The plan edits the board in memory, so note what was read first.
        source = "live" if changes.edit.live else "saved_file"
        fields = {"source": source, "revision": changes.board.revision}
        found.append((plan(changes), fields))
        raise _DryRunError

    with contextlib.suppress(_DryRunError):
        await edit_footprints(ctx, args, stop, operation)
    return *found[0], None


class PlanOutput(ToolOutput):
    """The edit fields are null on a dry run, which changes nothing."""

    dry_run: bool
    source: Literal["live", "file", "saved_file"]
    revision: str
    fallback_reason: dict[str, str] | None = None
    changed: bool | None = None
    undo: dict[str, Any] | None = None
    saved: bool | None = None


# Describing -------------------------------------------------------------------------------------


class Placement(Record):
    reference: str
    uuid: str
    x: float
    y: float
    rotation: float
    layer: str


class Summary(Placement):
    value: str
    footprint: str
    locked: bool


def placement(footprint: Node) -> dict[str, Any]:
    facts = facts_of(footprint)
    return {
        "reference": reference_of(footprint),
        "uuid": item_id(footprint) or "",
        "x": round(facts["position"][0], 6),
        "y": round(facts["position"][1], 6),
        "rotation": facts["rotation"],
        "layer": facts["layer"],
    }


def summary(footprint: Node) -> dict[str, Any]:
    facts = facts_of(footprint)
    value = facts["fields"].get("Value")
    return {
        **placement(footprint),
        "value": value["value"] if value else "",
        "footprint": facts["footprint"],
        "locked": facts["locked"],
    }


class Bounds(Record):
    x_min: float
    y_min: float
    x_max: float
    y_max: float
    width: float
    height: float


def bounds(box: Box | None) -> Bounds | None:
    return None if box is None else Bounds(**box.to_dict())
