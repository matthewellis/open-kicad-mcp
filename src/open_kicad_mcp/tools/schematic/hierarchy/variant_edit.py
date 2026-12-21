# SPDX-License-Identifier: Apache-2.0
"""edit_variant: rename, copy, delete or describe a variant, or select one in KiCad."""

from __future__ import annotations

import copy
from collections.abc import Iterable
from pathlib import Path
from typing import Annotated, Literal, cast

from pydantic import Field

from open_kicad_mcp.errors import ErrorKind, OkmError
from open_kicad_mcp.handles import file_revision, plan_revision
from open_kicad_mcp.kicad.board import variant_list
from open_kicad_mcp.kicad.board.access import LiveBoard, open_live_board
from open_kicad_mcp.kicad.board.variant_list import BoardVariant, LiveChange
from open_kicad_mcp.kicad.formats import inspect
from open_kicad_mcp.kicad.json_file import Json, dump_json, parse_json
from open_kicad_mcp.kicad.schematic import variants
from open_kicad_mcp.kicad.schematic.edit import DesignEdit, edit_design
from open_kicad_mcp.kicad.schematic.instances import instance_entries
from open_kicad_mcp.kicad.sexpr import Node, parse, read_bytes
from open_kicad_mcp.projects import resolve_project
from open_kicad_mcp.server import ToolContext
from open_kicad_mcp.toolsets import Record, ToolInput, ToolOutput

from ..edit.library import check_plan
from .variants import (  # pyright: ignore[reportPrivateUsage]
    LIVE_ONLY_BOARD,
    Project,
    VariantName,
    _walk,
    live_board_hint,
    validate_live_name,
)

Action = Literal["rename", "copy", "delete", "describe", "set_current"]
CAPABILITY = "ipc_current_variant"


class EditVariantInput(ToolInput):
    project: Project
    action: Action
    variant: VariantName
    new_name: Annotated[
        str | None, Field(description="rename, copy: a name that no variant has.")
    ] = None
    description: Annotated[
        str | None, Field(description="describe: the new description; empty clears it.")
    ] = None
    target: Annotated[
        Literal["project", "live_board"],
        Field(
            description="'live_board': change only the board open in KiCad's PCB editor, with "
            "its variant commands (set_current always needs it)."
        ),
    ] = "project"
    board: Annotated[
        str | None,
        Field(description="live_board: the board open in KiCad. Default: the project's board."),
    ] = None
    dry_run: Annotated[bool, Field(description="rename, copy, delete: only report the plan.")] = (
        True
    )
    expected_plan_revision: Annotated[
        str | None, Field(description="When applying: plan_revision of the dry run.")
    ] = None


class VariantRow(Record):
    name: str
    description: str
    #: Null when it is not known which variant is current.
    current: bool | None


class PlanEntry(Record):
    file: str
    clauses_changed: int


class EditVariantOutput(ToolOutput):
    variants: list[VariantRow]
    plan: list[PlanEntry] | None
    plan_revision: str | None
    dry_run: bool
    revisions: dict[str, str] | None
    changed: bool
    current_variant: str | None = None


def _bad(message: str, reason: str, field: str) -> OkmError:
    return OkmError(ErrorKind.INVALID_ARGUMENT, message, field=field, reason=reason)


async def edit_variant(args: EditVariantInput, ctx: ToolContext) -> EditVariantOutput:
    if args.action == "set_current":
        return await _set_current(args, ctx)
    if args.action in ("rename", "copy") and args.new_name is None:
        raise _bad(f"{args.action} needs new_name.", "missing_argument", "new_name")
    if args.action == "describe" and args.description is None:
        raise _bad("describe needs description.", "missing_argument", "description")
    if args.target == "live_board":
        return await _edit_live(args, ctx)
    files = resolve_project(args.project, ctx.settings)
    planned: list[PlanEntry] = []
    tokens: list[str] = []
    read: dict[str, str] = {}
    rows: list[VariantRow] = []
    applying = args.action == "describe" or not args.dry_run

    def plan(design: DesignEdit) -> None:
        design.anchor = files.directory
        data = read_bytes(files.project_file)
        project = parse_json(data, files.project_file)
        tree = _walk(ctx, files)
        inspect(tree.root.document).require("fmt_variants")
        variants.find_registered(project, args.variant)
        _change_registry(args, project)
        rows.extend(_rows(project))
        revisions = {str(files.project_file): file_revision(data)}
        planned.append(PlanEntry(file=str(files.project_file), clauses_changed=0))
        board = files.roles["board"]
        if args.action == "describe":
            if board.is_file():
                before = read_bytes(board)
                document = parse(before, path=board)
                assert args.description is not None
                if variant_list.change_list(
                    document.root, "describe", args.variant, description=args.description
                ):
                    read[str(board)] = file_revision(before)
                    planned.append(PlanEntry(file=str(board), clauses_changed=1))
                    design.file(board, read[str(board)], document.to_bytes())
        else:
            for path in tree.files:
                edit = design.sheet(path, project=files.project_file)
                revisions[str(path)] = edit.revision
                count = sum(_rewrite(args, _entries(edit.root, tree.project_name)))
                if count:
                    planned.append(PlanEntry(file=str(path), clauses_changed=count))
            if board.is_file():
                before = read_bytes(board)
                revisions[str(board)] = file_revision(before)
                document = parse(before, path=board)
                footprints = document.root.find_all("footprint")
                count = sum(_rewrite(args, footprints))
                # The board's own list of variants, which KiCad's PCB editor reads.
                action = cast(variant_list.Action, args.action)
                count += variant_list.change_list(
                    document.root, action, args.variant, new_name=args.new_name
                )
                if count:
                    planned.append(PlanEntry(file=str(board), clauses_changed=count))
                    design.file(board, revisions[str(board)], document.to_bytes())
            read.update(revisions)
            inputs = args.model_dump(exclude={"dry_run", "expected_plan_revision"})
            plan_rows = [p.model_dump() for p in planned]
            tokens.append(plan_revision("edit_variant", inputs, revisions, plan_rows))
            if applying:
                check_plan(args.expected_plan_revision, tokens[0])
        read.setdefault(str(files.project_file), file_revision(data))
        design.file(files.project_file, file_revision(data), dump_json(project, like=data))

    try:
        await edit_design(ctx, plan, dry_run=not applying)
    except OkmError as exc:
        live_board_hint(exc)
        raise
    after = {p.file: file_revision(read_bytes(Path(p.file))) for p in planned}
    changed = applying and any(read.get(file) != revision for file, revision in after.items())
    return EditVariantOutput(
        variants=rows,
        plan=None if args.action == "describe" else planned,
        plan_revision=tokens[0] if tokens else None,
        dry_run=not applying,
        revisions=after if applying else None,
        changed=changed,
    )


def _change_registry(args: EditVariantInput, project: Json) -> None:
    schematic = cast(Json, project["schematic"])
    listed = cast("list[Json]", schematic["variants"])
    index = next(i for i, row in enumerate(listed) if row.get("name") == args.variant)
    if args.action == "describe":
        assert args.description is not None
        listed[index] = {**listed[index], "description": args.description}
        return
    if args.action == "delete":
        del listed[index]
        return
    assert args.new_name is not None
    trial = copy.deepcopy(project)
    if args.action == "rename":
        del cast("list[Json]", trial["schematic"]["variants"])[index]
    try:
        variants.register(trial, args.new_name, None)
    except OkmError as exc:
        if exc.kind == ErrorKind.CONFLICT:
            exc.kind, exc.reason = ErrorKind.INVALID_ARGUMENT, "name_in_use"
        exc.fields["field"] = "new_name"
        raise
    if args.action == "rename":
        listed[index] = {**listed[index], "name": args.new_name}
    else:
        listed.insert(index + 1, {**copy.deepcopy(listed[index]), "name": args.new_name})


def _rows(project: Json) -> list[VariantRow]:
    return [
        VariantRow(name=v.name, description=v.description, current=None)
        for v in variants.registered(project)
    ]


def _entries(sheet: Node, project: str) -> list[Node]:
    items = [*sheet.find_all("symbol"), *sheet.find_all("sheet")]
    return [entry for item in items for _, entry in instance_entries(item, project)]


def _rewrite(args: EditVariantInput, holders: Iterable[Node]) -> Iterable[int]:
    """Change the clauses of the variant in each holder; yield how many changed."""
    for holder in holders:
        found = variants.clauses(holder, args.variant)
        if not found:
            continue
        if args.action == "delete":
            for clause in found:
                holder.remove(clause)
            yield len(found)
        elif args.action == "rename":
            assert args.new_name is not None
            for clause in found:
                clause.set_child("name", args.new_name)
            yield len(found)
        else:
            assert args.new_name is not None
            for stale in variants.clauses(holder, args.new_name):
                holder.remove(stale)
            twin = found[-1].copy()
            twin.set_child("name", args.new_name)
            holder.insert_after(found[-1], twin)
            yield 1


# The board in KiCad -----------------------------------------------------------------------------


async def _live(args: EditVariantInput, ctx: ToolContext) -> LiveBoard:
    board = args.board
    if board is None:
        board = str(resolve_project(args.project, ctx.settings).roles["board"])
    return await open_live_board(ctx, board)


def _known(known: list[BoardVariant], name: str) -> BoardVariant:
    found = variant_list.find(known, name)
    if found is None:
        raise OkmError(
            ErrorKind.NOT_FOUND,
            f"The board in KiCad has no variant named {name!r}.",
            what="variant",
            name=name,
            registered=[v.name for v in known],
        )
    return found


def _live_rows(known: list[BoardVariant], current: str | None) -> list[VariantRow]:
    return [
        VariantRow(name=v.name, description=v.description, current=v.name == current) for v in known
    ]


async def _edit_live(args: EditVariantInput, ctx: ToolContext) -> EditVariantOutput:
    """rename, copy, delete or describe the variant on the board in KiCad only (no file)."""
    live = await _live(args, ctx)
    action = cast(variant_list.Action, args.action)
    async with variant_list.turn(live):
        known = await variant_list.live_list(live)
        variant = _known(known, args.variant)
        if args.new_name is not None and action in ("rename", "copy"):
            others = [v for v in known if not (action == "rename" and v is variant)]
            validate_live_name(args.new_name, others, field="new_name")
        before = await live.snapshot()
        planned: list[PlanEntry] | None = None
        token: str | None = None
        if action != "describe":
            count = variant_list.footprint_clauses(before.root, variant.name)
            planned = [PlanEntry(file=str(live.path), clauses_changed=count)]
            inputs = args.model_dump(exclude={"dry_run", "expected_plan_revision"})
            rows = [p.model_dump() for p in planned]
            token = plan_revision("edit_variant", inputs, {str(live.path): before.revision}, rows)
        applying = action == "describe" or not args.dry_run
        changed = False
        if applying:
            if token is not None:
                check_plan(args.expected_plan_revision, token)
            same = action == "describe" and variant.description == args.description
            if not same:
                description = args.description if action == "describe" else variant.description
                change = LiveChange(action, variant.name, args.new_name, description)
                known = await variant_list.apply_live(live, change, "edit_variant")
                changed = True
                ctx.warn(LIVE_ONLY_BOARD, _live_only_message(live))
        current = await variant_list.live_current(live)
    return EditVariantOutput(
        variants=_live_rows(known, current),
        plan=planned,
        plan_revision=token,
        dry_run=not applying,
        revisions=None,
        changed=changed,
        current_variant=current or variants.DEFAULT_NAME,
    )


def _live_only_message(live: LiveBoard) -> str:
    return (
        f"Only the board in KiCad changed: the project file and the schematic did not, and "
        f"{live.path.name} changes on disk when it is saved in KiCad. KiCad's PCB editor has no "
        "undo step for a variant change."
    )


async def _set_current(args: EditVariantInput, ctx: ToolContext) -> EditVariantOutput:
    if args.target == "project":
        raise OkmError(
            ErrorKind.UNSUPPORTED_CAPABILITY,
            "KiCad 10 keeps the current variant in its editors, not in the project file.",
            capability="fmt_current_variant",
            required_version=None,
            hint='Pass target: "live_board" to switch the variant of a board open in KiCad.',
        )
    live = await _live(args, ctx)
    async with variant_list.turn(live):
        found = await live.query(lambda b: b.get_variants(), capability=CAPABILITY)
        known = [BoardVariant(v.name, v.description) for v in found]
        default = args.variant in ("", variants.DEFAULT_NAME)
        # KiCad compares variant names without regard to case, and answers with its own spelling.
        wanted = None if default else _known(known, args.variant).name
        before = await live.query(lambda b: b.get_current_variant(), capability=CAPABILITY)
        await live.command(
            lambda b: b.set_current_variant(wanted),
            operation="set_current_variant",
            capability=CAPABILITY,
        )
        current = await live.query(lambda b: b.get_current_variant(), capability=CAPABILITY)
    if current != wanted:
        raise OkmError(
            ErrorKind.READBACK_MISMATCH,
            f"KiCad shows {current or variants.DEFAULT_NAME} as the current variant, "
            f"not {wanted or variants.DEFAULT_NAME}.",
            operation="set_current_variant",
            details=[f"current variant is {current!r}"],
        )
    return EditVariantOutput(
        variants=_live_rows(known, current),
        plan=None,
        plan_revision=None,
        dry_run=False,
        revisions=None,
        changed=before != current,
        current_variant=current or variants.DEFAULT_NAME,
    )


__all__ = ["EditVariantInput", "EditVariantOutput", "edit_variant"]
