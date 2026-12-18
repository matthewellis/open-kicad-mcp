# SPDX-License-Identifier: Apache-2.0
"""``manage_exclusions``: hide single violations, with the reason (A-INV-VER-02).

An entry works only when its position is exactly the one of KiCad's marker. The reports do not
always show that position: for two tracks it is the point where they are closest. So new entries
are tried on a private copy of the project, and only one that hides its violation is written.
"""

from __future__ import annotations

import json
import math
import shutil
import tempfile
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, field
from itertools import product
from pathlib import Path
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from open_kicad_mcp.errors import ErrorKind, OkmError
from open_kicad_mcp.handles import file_revision
from open_kicad_mcp.kicad import cli
from open_kicad_mcp.kicad.board import BoardDoc
from open_kicad_mcp.kicad.board.contact import CopperMap, Shape
from open_kicad_mcp.kicad.board.geometry import Point as Place
from open_kicad_mcp.kicad.design_rules import (
    Kind,
    ProjectSettings,
    check_section,
    refuse_open_project,
)
from open_kicad_mcp.kicad.drc import ALL_FINDINGS, CATEGORIES
from open_kicad_mcp.kicad.sexpr import read_bytes
from open_kicad_mcp.projects import ProjectFiles, resolve_project
from open_kicad_mcp.server import ToolContext
from open_kicad_mcp.toolsets import Record, ToolInput, ToolOutput

from .exclusions import NO_ITEM, StoredEntry, parse_entry, uuids_of
from .measure_copper import closest_points
from .settings import (
    ProjectPath,
    ProjectRevision,
    change_severities,
    project_major,
    require_rule,
)

_KEYS = {"erc": "erc_exclusions", "drc": "drc_exclusions"}
#: KiCad's own units in a mm.
_UNITS = {"erc": 10_000, "drc": 1_000_000}
_NEAR_MM = 0.001


class _Reported(BaseModel):
    """Part of a violation as a check returned it. Its other fields are ignored."""

    model_config = ConfigDict(extra="ignore", strict=True)


class ItemRef(_Reported):
    uuid: str


class ReportedPoint(_Reported):
    x: float
    y: float


class ViolationRef(_Reported):
    rule: str
    items: Annotated[list[ItemRef], Field(min_length=1, max_length=2)]
    pos: ReportedPoint | None = None


class ManageExclusionsInput(ToolInput):
    project: ProjectPath
    kind: Kind
    action: Literal["add", "remove", "update_comment", "exclude_rule"] = Field(
        description="exclude_rule ignores the whole rule, for all its violations."
    )
    violations: (
        Annotated[
            list[ViolationRef],
            Field(min_length=1, max_length=1000, description="As run_erc or run_drc gave them."),
        ]
        | None
    ) = None
    comment: Annotated[
        str, Field(max_length=1000, pattern=r"^[^\r\n]*$", description="Why it is acceptable.")
    ] = ""
    rule: str | None = Field(None, description="For exclude_rule.")
    expected_revision: ProjectRevision = None


class ManagedEntry(Record):
    rule: str
    items: list[str]
    comment: str | None
    action: Literal["added", "removed", "updated", "unchanged", "not_found"]


class ManageExclusionsOutput(ToolOutput):
    entries: list[ManagedEntry]
    exclusion_count: int
    revision: str
    changed: bool


def _ids(ref: ViolationRef) -> frozenset[str]:
    return frozenset(item.uuid.lower() for item in ref.items)


def _same(entry: StoredEntry | None, ref: ViolationRef) -> bool:
    return entry is not None and entry.rule == ref.rule and entry.items == _ids(ref)


async def manage_exclusions(
    args: ManageExclusionsInput, ctx: ToolContext
) -> ManageExclusionsOutput:
    def invalid(field_name: str, message: str) -> OkmError:
        return OkmError(
            ErrorKind.INVALID_ARGUMENT, message, field=field_name, reason="wrong_for_action"
        )

    if args.action == "exclude_rule":
        if args.rule is None or args.violations is not None:
            raise invalid("rule", "exclude_rule takes rule, and no violations.")
    elif args.violations is None or args.rule is not None:
        raise invalid("violations", f"{args.action} takes violations, and no rule.")

    files = resolve_project(args.project, ctx.settings)
    await refuse_open_project(ctx, files)
    settings = ProjectSettings(files.project_file)
    settings.expect(args.expected_revision)
    major = await project_major(files, args.kind, ctx)
    for rule in {args.rule} if args.rule else {v.rule for v in args.violations or ()}:
        require_rule(args.kind, rule, major)

    holder = check_section(settings.data, args.kind, create=True)
    stored: Any = holder.get(_KEYS[args.kind]) or []
    if not isinstance(stored, list):
        raise OkmError(
            ErrorKind.INVALID_ARGUMENT,
            "The exclusions in the project file are not a list.",
            reason="parse_failed",
        )
    rows: list[Any] = list(stored)  # pyright: ignore[reportUnknownArgumentType]
    done: list[ManagedEntry] = []
    if args.action == "exclude_rule":
        change_severities(settings, args.kind, {args.rule or "": "ignore"}, major)
    elif args.action == "add":
        rows, done = await _add(args, ctx, files, settings, rows)
    else:
        rows, done = _change(args, rows)
    if rows != stored:
        holder[_KEYS[args.kind]] = rows
    changed = args.action == "exclude_rule" or rows != stored
    if changed:
        changed = settings.changed
        settings.save(ctx)
    return ManageExclusionsOutput(
        entries=done, exclusion_count=len(rows), revision=settings.revision, changed=changed
    )


def _change(args: ManageExclusionsInput, rows: list[Any]) -> tuple[list[Any], list[ManagedEntry]]:
    done: list[ManagedEntry] = []
    for ref in args.violations or ():
        found = [i for i, row in enumerate(rows) if _same(parse_entry(row), ref)]
        action, comment = "not_found", None
        if found and args.action == "remove":
            entry = parse_entry(rows[found[0]])
            action, comment = "removed", entry.comment if entry else None
            rows = [row for i, row in enumerate(rows) if i not in found]
        elif found:
            action, comment = "unchanged", args.comment
            for i in found:
                entry = parse_entry(rows[i])
                if entry is not None and entry.comment != args.comment:
                    rows[i] = [entry.text, args.comment]
                    action = "updated"
        done.append(_entry(ref, comment, action))
    return rows, done


def _entry(ref: ViolationRef, comment: str | None, action: Any) -> ManagedEntry:
    items = [item.uuid for item in ref.items]
    return ManagedEntry(rule=ref.rule, items=items, comment=comment, action=action)


# Adding ---------------------------------------------------------------------------------------


@dataclass
class _Wanted:
    """A violation to hide, with entries that may do it, the most likely first."""

    ref: ViolationRef
    violation: cli.Violation
    candidates: list[str] = field(default_factory=list[str])


def _identity(v: cli.Violation) -> tuple[Any, ...]:
    places = sorted(
        (i.uuid or "", i.pos.x if i.pos else 0, i.pos.y if i.pos else 0) for i in v.items
    )
    return (v.rule, v.sheet_uuid_path, *places)


async def _add(
    args: ManageExclusionsInput,
    ctx: ToolContext,
    files: ProjectFiles,
    settings: ProjectSettings,
    rows: list[Any],
) -> tuple[list[Any], list[ManagedEntry]]:
    refs = args.violations or []
    try:
        runner = ctx.kicad.cli_runner()
    except OkmError:
        return _add_unchecked(args, ctx, rows)
    role = "root_schematic" if args.kind == "erc" else "board"
    source = files.roles[role]
    if not source.is_file():
        raise OkmError(
            ErrorKind.NOT_FOUND, f"The project has no {source.name}.", what=role, path=str(source)
        )
    with tempfile.TemporaryDirectory(prefix="okm-excl-", ignore_cleanup_errors=True) as folder:
        copy = _Copy(Path(folder), files, args.kind, runner, settings)
        active = await copy.active(rows)
        wanted: list[_Wanted] = []
        done: list[ManagedEntry | None] = []
        for ref in refs:
            found = [v for v in active if v.rule == ref.rule and uuids_of(v) == _ids(ref)]
            at = [v for v in found if _at(v, ref.pos)]
            found = at or found
            if not found:
                if any(_same(parse_entry(row), ref) for row in rows):
                    done.append(_entry(ref, _comment_of(rows, ref), "unchanged"))
                    continue
                raise OkmError(
                    ErrorKind.STALE_TARGET,
                    f"KiCad does not report this {ref.rule} violation now.",
                    reason="violation_not_reported",
                    hint=f"Run run_{args.kind} again and use what it returns.",
                    rule=ref.rule,
                    items=[i.uuid for i in ref.items],
                )
            done.append(None)
            wanted += [_Wanted(ref, v) for v in found]
        if not wanted:
            return rows, [d for d in done if d]
        board = None
        if args.kind == "drc":
            board = CopperMap(BoardDoc.parse(read_bytes(source), file_revision))
        for want in wanted:
            want.candidates = _candidates(want.violation, args.kind, board)
        texts = await _find_working(wanted, rows, copy.active)
    known = {entry.text for row in rows if (entry := parse_entry(row))}
    rows = [*rows, *([t, args.comment] for t in dict.fromkeys(texts) if t not in known)]
    for i, ref in enumerate(refs):
        done[i] = done[i] or _entry(ref, args.comment, "added")
    return rows, [d for d in done if d]


def _at(violation: cli.Violation, pos: ReportedPoint | None) -> bool:
    here = violation.pos
    return (
        pos is not None
        and here is not None
        and math.dist((here.x, here.y), (pos.x, pos.y)) <= _NEAR_MM
    )


def _comment_of(rows: Sequence[Any], ref: ViolationRef) -> str | None:
    return next((e.comment for row in rows if _same(e := parse_entry(row), ref) and e), None)


def _add_unchecked(
    args: ManageExclusionsInput, ctx: ToolContext, rows: list[Any]
) -> tuple[list[Any], list[ManagedEntry]]:
    """Without kicad-cli, trust the position in the report."""
    if args.kind == "erc" or any(ref.pos is None for ref in args.violations or ()):
        raise OkmError(
            ErrorKind.EXTERNAL_TOOL_FAILED,
            "Adding this exclusion needs kicad-cli, which was not found.",
            reason="kicad_cli_not_found",
            tool="kicad-cli",
        )
    done: list[ManagedEntry] = []
    for ref in args.violations or ():
        if any(_same(parse_entry(row), ref) for row in rows):
            done.append(_entry(ref, _comment_of(rows, ref), "unchanged"))
            continue
        ids = [i.uuid for i in ref.items] + [NO_ITEM]
        assert ref.pos is not None
        rows = [*rows, [_text(ref.rule, (ref.pos.x, ref.pos.y), ids, "drc"), args.comment]]
        done.append(_entry(ref, args.comment, "added"))
    ctx.warn(
        "exclusion_unconfirmed",
        "kicad-cli was not found, so nothing proves that the new exclusions hide anything.",
    )
    return rows, done


def _text(
    rule: str, at: Place, ids: Sequence[str], kind: Kind, sheet: str = "", nudge: Place = (0, 0)
) -> str:
    unit = _UNITS[kind]
    x, y = round(at[0] * unit + nudge[0]), round(at[1] * unit + nudge[1])
    text = f"{rule}|{x}|{y}|{ids[0]}|{ids[1]}"
    if kind == "drc":
        return text
    # The sheet of the marker, then the sheet of each item.
    return f"{text}|{sheet}|{sheet}|{sheet if ids[1] != NO_ITEM else ''}"


def _candidates(violation: cli.Violation, kind: Kind, board: CopperMap | None) -> list[str]:
    ids = [i.uuid or NO_ITEM for i in violation.items] + [NO_ITEM]
    places: list[Place] = [(i.pos.x, i.pos.y) for i in violation.items if i.pos]
    if board is not None and len(violation.items) > 1:
        places = _meeting_points(board, ids[0], ids[1]) + places
    orders = [ids[:2]] if len(violation.items) < 2 else [ids[:2], ids[1::-1]]
    sheet = violation.sheet_uuid_path or ""
    exact = [_text(violation.rule, p, o, kind, sheet) for p, o in product(places, orders)]
    steps = [(dx, dy) for dx, dy in product((-1, 0, 1), repeat=2) if dx or dy]
    near = [
        _text(violation.rule, p, o, kind, sheet, step)
        for p, o, step in product(places, orders, steps)
        if kind == "drc"
    ]
    return list(dict.fromkeys([*exact, *near]))


def _meeting_points(board: CopperMap, first: str, second: str) -> list[Place]:
    """Where KiCad may put the marker of two items that are too close."""
    ids = [(n.value_of("uuid") or "").lower() for n in (c.node for c in board.items)]
    pair = [
        [c for c, i in zip(board.items, ids, strict=True) if i == u.lower()]
        for u in (first, second)
    ]
    found: list[Place] = []
    for a, b in product(*pair):
        for layer in a.shapes.keys() & b.shapes.keys():
            # On the centre line of each item, and on its edge.
            for shape_a, shape_b in (
                (_thin(a.shapes[layer]), _thin(b.shapes[layer])),
                (a.shapes[layer], b.shapes[layer]),
                (_thin(a.shapes[layer]), b.shapes[layer]),
                (a.shapes[layer], _thin(b.shapes[layer])),
            ):
                _, p, q = closest_points(shape_a, shape_b)
                found += [p, q, ((p[0] + q[0]) / 2, (p[1] + q[1]) / 2)]
        found += [a.position, b.position]
    return list(dict.fromkeys(found))


def _thin(shape: Shape) -> Shape:
    return tuple(type(s)(s.points, 0.0, s.filled) for s in shape)


async def _find_working(
    wanted: list[_Wanted],
    rows: list[Any],
    active: Callable[[list[Any]], Awaitable[list[cli.Violation]]],
) -> list[str]:
    """One entry for every violation that KiCad accepts, found by halving the candidates."""

    async def hidden(tries: list[list[str]]) -> list[bool]:
        extra = [[text, "okm"] for texts in tries for text in texts]
        left = {_identity(v) for v in await active([*rows, *extra])}
        return [_identity(w.violation) not in left for w in wanted]

    pools = [w.candidates for w in wanted]
    first = await hidden([pool[:1] for pool in pools])
    pools = [pool[:1] if ok else pool[1:] for ok, pool in zip(first, pools, strict=True)]
    if not all(first):
        for want, ok in zip(wanted, await hidden(pools), strict=True):
            if not ok:
                raise OkmError(
                    ErrorKind.PLAN_BLOCKED,
                    f"KiCad's marker position for this {want.ref.rule} violation could not be "
                    "found, and an exclusion without it would have no effect. Nothing was changed.",
                    reason="position_unknown",
                    hint="Exclude this violation in KiCad's own dialog.",
                    rule=want.ref.rule,
                    items=[i.uuid for i in want.ref.items],
                )
    while any(len(pool) > 1 for pool in pools):
        halves = [pool[: (len(pool) + 1) // 2] for pool in pools]
        works = await hidden(halves)
        pools = [
            half if ok else pool[len(half) :]
            for ok, half, pool in zip(works, halves, pools, strict=True)
        ]
    if not all(await hidden(pools)):
        raise OkmError(
            ErrorKind.PLAN_BLOCKED,
            "KiCad did not accept the new exclusions together. Nothing was changed.",
            reason="position_unknown",
            hint="Add the exclusions one by one.",
        )
    return [pool[0] for pool in pools]


class _Copy:
    """A private copy of the project to try exclusions on."""

    def __init__(
        self,
        folder: Path,
        files: ProjectFiles,
        kind: Kind,
        runner: cli.CliRunner,
        settings: ProjectSettings,
    ) -> None:
        self.kind: Kind = kind
        self.runner = runner
        self.project = ProjectFiles(folder / files.project_file.name)
        self.settings = settings
        for item in files.directory.iterdir():
            target = folder / item.name
            if item.name.startswith("~") or item.name == "fp-info-cache":
                continue
            if item.is_file() and item.stem == files.name:
                shutil.copyfile(item, target)
            else:
                target.symlink_to(item.resolve())

    async def active(self, rows: list[Any]) -> list[cli.Violation]:
        """What KiCad still reports with these exclusions."""
        data = ProjectSettings(self.settings.path).data
        check_section(data, self.kind, create=True)[_KEYS[self.kind]] = rows
        self.project.project_file.write_text(json.dumps(data), encoding="utf-8")
        if self.kind == "erc":
            root = self.project.roles["root_schematic"]
            report, _ = await cli.run_erc(self.runner, root, extra_args=ALL_FINDINGS[:2])
            return [v for v in report.violations if not v.excluded]
        flags = [*ALL_FINDINGS]
        if await cli.CliProbe(self.runner.path).has_flag("pcb drc", "--refill-zones"):
            flags.append("--refill-zones")
        board = self.project.roles["board"]
        parity = board.with_suffix(".kicad_sch").is_file()
        result, _ = await cli.run_drc(self.runner, board, schematic_parity=parity, extra_args=flags)
        rows_of = (getattr(result, name) for name in CATEGORIES)
        return [v for found in rows_of for v in found or () if not v.excluded]
