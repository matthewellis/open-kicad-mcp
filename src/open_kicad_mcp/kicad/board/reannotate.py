# SPDX-License-Identifier: Apache-2.0
"""Geographical reannotation of a board, written to its schematic too (A-INV-PCB-07)."""

from __future__ import annotations

import re
from collections import defaultdict
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

from ...errors import ErrorKind, OkmError
from ...handles import file_revision
from ..safety import FileChange, run_transaction
from ..schematic.edit import DesignEdit, edit_design
from ..schematic.hierarchy import Hierarchy, SheetInstance
from ..schematic.instances import instance_entries
from ..sexpr import Node, read_bytes
from .access import BoardEdit, BoardResult, edit_board, prepare_board_file, route_board
from .footprint_model import fields_of, reference_of
from .items import facts_of, is_locked, item_id, point_of
from .layers import is_back
from .model import BoardDoc

if TYPE_CHECKING:
    from ...server import ToolContext

Direction = Literal[
    "top_to_bottom_left_to_right",
    "top_to_bottom_right_to_left",
    "bottom_to_top_left_to_right",
    "bottom_to_top_right_to_left",
    "left_to_right_top_to_bottom",
    "left_to_right_bottom_to_top",
    "right_to_left_top_to_bottom",
    "right_to_left_bottom_to_top",
]
_REFERENCE = re.compile(r"^(.*?)(\d+)$")


@dataclass(frozen=True)
class Options:
    direction: Direction = "top_to_bottom_left_to_right"
    scope: Literal["all", "front", "back", "references"] = "all"
    references: Sequence[str] = ()
    sort_by: Literal["footprint_position", "reference_text_position"] = "footprint_position"
    grid: float = 1.27
    front_start: int = 1
    back_start: int = 1
    back_start_after_front: bool = False
    front_prefix: str = ""
    back_prefix: str = ""
    remove_prefixes: bool = False
    exclude_locked: bool = False
    exclude_prefixes: Sequence[str] = ()
    board_only: bool = False


@dataclass
class Part:
    node: Node
    reference: str
    back: bool
    x: float
    y: float
    base: str = ""
    new: str = ""


@dataclass
class Plan:
    renames: list[dict[str, Any]] = field(default_factory=list[dict[str, Any]])
    unchanged: list[str] = field(default_factory=list[str])
    excluded: list[str] = field(default_factory=list[str])
    schematic_changes: list[dict[str, Any]] = field(default_factory=list[dict[str, Any]])

    def plain(self) -> dict[str, Any]:
        return {
            "renames": self.renames,
            "unchanged": self.unchanged,
            "excluded": self.excluded,
            "schematic_changes": self.schematic_changes,
        }


def _blocked(reason: str, message: str, **fields: Any) -> OkmError:
    return OkmError(ErrorKind.PLAN_BLOCKED, message, reason=reason, **fields)


# Numbering ----------------------------------------------------------------------------------------


def _strip(reference: str, options: Options) -> str:
    if options.remove_prefixes:
        for prefix in (options.front_prefix, options.back_prefix):
            if prefix and reference.startswith(prefix) and len(reference) > len(prefix):
                return reference[len(prefix) :]
    return reference


def _letters(reference: str) -> str:
    match = _REFERENCE.match(reference)
    return match[1] if match else reference.rstrip("?")


def _key(part: Part, options: Options) -> tuple[float, float]:
    def snap(value: float) -> float:
        return round(value / options.grid) * options.grid if options.grid > 0 else value

    # The back is seen from below, so left and right swap there.
    x, y = snap(-part.x if part.back else part.x), snap(part.y)
    words = options.direction.split("_")
    first, second = "_".join(words[:3]), "_".join(words[3:])
    keys = {
        "top_to_bottom": y,
        "bottom_to_top": -y,
        "left_to_right": x,
        "right_to_left": -x,
    }
    return keys[first], keys[second]


def number(board: BoardDoc, options: Options) -> tuple[list[Part], list[str], list[str]]:
    """The footprints that get new references, in order; and the ones left alone."""
    wanted = set(options.references)
    if options.scope == "references" and (
        missing := wanted - {reference_of(f) for f in board.footprints()}
    ):
        raise OkmError(
            ErrorKind.NOT_FOUND,
            f"The board has no {', '.join(sorted(missing))}.",
            field="references",
            missing=sorted(missing),
        )
    parts: list[Part] = []
    excluded: list[str] = []
    for footprint in board.footprints():
        reference = reference_of(footprint)
        back = is_back(footprint.value_of("layer") or "")
        in_scope = {
            "all": True,
            "front": not back,
            "back": back,
            "references": reference in wanted,
        }[options.scope]
        base = _strip(reference, options)
        if (
            not in_scope
            or (options.exclude_locked and is_locked(footprint))
            or _letters(base) in options.exclude_prefixes
            or not _letters(base)
        ):
            excluded.append(reference)
            continue
        if options.sort_by == "reference_text_position":
            x, y = fields_of(footprint)["Reference"]["position"]
        else:
            x, y = point_of(footprint, "at")
        parts.append(Part(footprint, reference, back, x, y, _letters(base)))
    taken = set(excluded)
    highest: dict[str, int] = defaultdict(int)
    for back in (False, True):
        side = sorted((p for p in parts if p.back == back), key=lambda p: _key(p, options))
        prefix = options.back_prefix if back else options.front_prefix
        counters: dict[str, int] = {}
        for part in side:
            if part.base not in counters:
                if back and options.back_start_after_front:
                    counters[part.base] = highest[part.base] + 1
                else:
                    counters[part.base] = options.back_start if back else options.front_start
            while (new := f"{prefix}{part.base}{counters[part.base]}") in taken:
                counters[part.base] += 1
            part.new = new
            taken.add(new)
            if not back:
                highest[part.base] = max(highest[part.base], counters[part.base])
            counters[part.base] += 1
    return parts, excluded, [p.reference for p in parts if p.new == p.reference]


# The schematic -----------------------------------------------------------------------------------


@dataclass(frozen=True)
class Link:
    """The symbol units on one sheet use that a footprint stands for."""

    use: SheetInstance
    uuids: tuple[str, ...]
    reference: str


def _footprint_path(use: SheetInstance, uuid: str) -> str:
    return "/" + "/".join([*use.uuid_path.split("/")[2:], uuid])


def links(hierarchy: Hierarchy) -> dict[str, Link]:
    """Each footprint ``path`` of the design and what it stands for."""
    found: dict[str, Link] = {}
    for use in hierarchy.instances:
        by_reference: dict[str, list[str]] = defaultdict(list)
        uuid_of: dict[str, str] = {}
        for symbol in use.root.find_all("symbol"):
            uuid = symbol.value_of("uuid") or ""
            for path, entry in instance_entries(symbol, hierarchy.project_name):
                if path == use.uuid_path:
                    reference = entry.value_of("reference") or ""
                    by_reference[reference].append(uuid)
                    uuid_of[uuid] = reference
        for uuid, reference in uuid_of.items():
            found[_footprint_path(use, uuid)] = Link(use, tuple(by_reference[reference]), reference)
    return found


def schematic_changes(
    parts: list[Part], hierarchy: Hierarchy, options: Options
) -> list[dict[str, Any]]:
    """What the schematic needs; refuses parts that it cannot follow."""
    if options.board_only:
        return []
    known = links(hierarchy)
    changes: list[dict[str, Any]] = []
    for part in parts:
        path = part.node.value_of("path")
        link = known.get(path or "")
        if link is None:
            if _board_only(part.node):
                continue
            raise _blocked(
                "unlinked_footprint",
                f"{part.reference} has no symbol in the schematic, so its new reference could not "
                "be written there.",
                hint="Run update_pcb_from_schematic, or pass board_only: true.",
                reference=part.reference,
            )
        if link.reference != part.reference:
            raise _blocked(
                "board_schematic_out_of_sync",
                f"{part.reference} is {link.reference} in the schematic.",
                hint="Run update_pcb_from_schematic first.",
                reference=part.reference,
                schematic_reference=link.reference,
            )
        if part.new != part.reference:
            changes.append(
                {
                    "sheet": str(link.use.path),
                    "symbol_path": link.use.uuid_path,
                    "symbols": list(link.uuids),
                    "from": part.reference,
                    "to": part.new,
                }
            )
    return changes


def _board_only(footprint: Node) -> bool:
    row = footprint.find("attr")
    return row is not None and any(a.raw == "board_only" for a in row.atoms())


def write_schematic(design: DesignEdit, changes: list[dict[str, Any]]) -> dict[Path, bytes]:
    """Apply ``changes`` to the sheets; return each changed sheet's bytes before."""
    originals: dict[Path, bytes] = {}
    for change in changes:
        path = Path(change["sheet"])
        sheet = design.sheet(path)
        if sheet.original is not None:
            originals.setdefault(path, sheet.original)
        uuids = set(change["symbols"])
        for symbol in sheet.root.find_all("symbol"):
            if symbol.value_of("uuid") not in uuids:
                continue
            for name, entry in instance_entries(symbol, sheet.hierarchy.project_name):
                if name == change["symbol_path"]:
                    entry.set_child("reference", change["to"])
            uses = len(sheet.hierarchy.uses(path))
            field = next((p for p in symbol.find_all("property") if p.get(0) == "Reference"), None)
            if field is not None and uses == 1:
                field.set(1, change["to"])
    return originals


# The board ---------------------------------------------------------------------------------------


def rename_footprints(edit: BoardEdit, renames: list[dict[str, Any]]) -> None:
    for rename in renames:
        node = edit.board.item(rename["uuid"])
        if node is None or reference_of(node) != rename["from"]:
            raise OkmError(
                ErrorKind.STALE_TARGET,
                f"{rename['from']} changed since the plan was made.",
                reason="plan_revision_mismatch",
            )
        old = facts_of(node)["fields"]["Reference"]
        edit.update(node, {"fields": {"Reference": {**old, "value": rename["to"]}}})


def plan_of(board: BoardDoc, hierarchy: Hierarchy | None, options: Options) -> Plan:
    parts, excluded, unchanged = number(board, options)
    plan = Plan(unchanged=unchanged, excluded=excluded)
    plan.renames = [
        {
            "from": p.reference,
            "to": p.new,
            "uuid": item_id(p.node),
            "side": "back" if p.back else "front",
            "x": p.x,
            "y": p.y,
        }
        for p in parts
        if p.new != p.reference
    ]
    if hierarchy is not None:
        plan.schematic_changes = schematic_changes(parts, hierarchy, options)
    return plan


# Applying ----------------------------------------------------------------------------------------


@dataclass
class Applied:
    board: BoardResult[None]
    sheets: list[str]
    transaction: bool


async def apply(
    ctx: ToolContext, board: Path, plan: Plan, operation: str, expected: str | None
) -> Applied:
    """Write the board and the sheets as one change (A-X-03)."""
    route = await route_board(ctx.kicad.ipc(), board)
    if route.refusal is not None:
        raise route.refusal
    if route.write == "file":
        change, result = prepare_board_file(
            ctx,
            board,
            lambda e: rename_footprints(e, plan.renames),
            operation,
            expected,
            route.fallback,
        )

        def both(design: DesignEdit) -> None:
            write_schematic(design, plan.schematic_changes)
            if change is not None:
                assert change.data is not None
                design.file(board, change.before, change.data)

        done = await edit_design(ctx, both)
        return Applied(result, [str(p) for p in done.changed], True)
    return await _apply_live(ctx, board, plan, operation, expected)


async def _apply_live(
    ctx: ToolContext, board: Path, plan: Plan, operation: str, expected: str | None
) -> Applied:
    originals: dict[Path, bytes] = {}

    def sheets(design: DesignEdit) -> None:
        originals.update(write_schematic(design, plan.schematic_changes))

    written = (await edit_design(ctx, sheets)).changed
    try:
        result = await edit_board(
            ctx,
            str(board),
            lambda e: rename_footprints(e, plan.renames),
            operation=operation,
            expected_revision=expected,
        )
    except OkmError as exc:
        names = [str(p) for p in written]
        if exc.kind in (ErrorKind.OUTCOME_UNCERTAIN, ErrorKind.READBACK_MISMATCH):
            # The board may have changed, so the sheets that match it stay.
            raise OkmError(
                ErrorKind.OUTCOME_UNCERTAIN,
                f"The schematic was changed, and whether KiCad changed the board is not known: "
                f"{exc.message}",
                reason="board_outcome_unknown",
                hint="Check the board in KiCad. The schematic has the new references.",
                written_sheets=names,
                board_error=exc.kind.value,
            ) from exc
        restored, kept = restore(ctx, board, originals, {p: s.revision for p, s in written.items()})
        if kept:
            raise OkmError(
                ErrorKind.OUTCOME_UNCERTAIN,
                f"KiCad refused the board change ({exc.message}), and not every sheet could be put "
                "back.",
                reason="schematic_not_restored",
                hint="Compare the sheets listed in not_restored with the board.",
                restored=restored,
                not_restored=kept,
                board_error=exc.kind.value,
            ) from exc
        exc.message = f"{exc.message} The schematic was put back as it was."
        exc.fields["restored"] = restored
        raise
    return Applied(result, [str(p) for p in written], False)


def restore(
    ctx: ToolContext, board: Path, originals: dict[Path, bytes], ours: dict[Path, str]
) -> tuple[list[str], list[str]]:
    """Put back each sheet that still holds exactly what was written."""
    changes: list[FileChange] = []
    kept: list[str] = []
    for path, data in originals.items():
        if path not in ours:
            continue
        try:
            now = file_revision(read_bytes(path))
        except OSError:
            now = None
        if now != ours[path]:
            kept.append(str(path))
        else:
            changes.append(FileChange(path, ours[path], data))
    settings = ctx.settings
    try:
        if changes:
            run_transaction(
                board.parent,
                changes,
                lock_dir=settings.lock_dir,
                backup=settings.backup_policy,
                allowed_roots=settings.allowed_roots,
                label="restore after a refused board change",
            )
    except OkmError:
        return [], sorted([*kept, *(str(c.path) for c in changes)])
    return sorted(str(c.path) for c in changes), sorted(kept)
