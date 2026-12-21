# SPDX-License-Identifier: Apache-2.0
"""Net classes and net colours in the project file, and the net table of KiCad 9 boards."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Annotated, Any, Literal

from pydantic import Field

from open_kicad_mcp.errors import ErrorKind, OkmError
from open_kicad_mcp.handles import file_revision
from open_kicad_mcp.kicad import formats
from open_kicad_mcp.kicad.board import BoardDoc, BoardEdit, edit_board, read_board
from open_kicad_mcp.kicad.board.access import board_path
from open_kicad_mcp.kicad.board.routing import resolve_net
from open_kicad_mcp.kicad.board.schemas import (
    BoardEditInput,
    BoardEditOutput,
    PositiveMm,
    ReadSource,
)
from open_kicad_mcp.kicad.netclasses import (
    DEFAULT,
    DEFAULT_CLASS,
    SETTINGS,
    Json,
    NetClasses,
    edit_class,
    edit_classes,
    pattern_matches,
    read_project,
)
from open_kicad_mcp.kicad.sexpr import parse_file
from open_kicad_mcp.projects import resolve_project
from open_kicad_mcp.server import ToolContext
from open_kicad_mcp.toolsets import Record, ToolInput, ToolOutput

from .common import bad

_MILS = 0.0254
#: KiCad's numbers for the line styles of wires.
_LINE_STYLES = {"default": -1, "solid": 0, "dash": 1, "dot": 2, "dash_dot": 3, "dash_dot_dot": 4}
_NO_COLOR = "rgba(0, 0, 0, 0.000)"


# Which project ----------------------------------------------------------------------------------


class ProjectInput(ToolInput):
    project: Annotated[
        str | None, Field(description="The .kicad_pro or its directory. Or give board.")
    ] = None
    board: Annotated[
        str | None, Field(description="The .kicad_pcb whose project to use. Or give project.")
    ] = None


class ProjectEditInput(ProjectInput):
    expected_revision: Annotated[
        str | None, Field(description="Refuse when the project file's revision is not this one.")
    ] = None


def _project_file(args: ProjectInput, ctx: ToolContext) -> Path:
    if (args.project is None) == (args.board is None):
        raise bad("project", "one_of_project_board", "Give either project or board.")
    if args.project is not None:
        return resolve_project(args.project, ctx.settings).project_file
    path = board_path(ctx, args.board or "").with_suffix(".kicad_pro")
    if not path.is_file():
        raise OkmError(
            ErrorKind.NOT_FOUND,
            f"There is no project file beside the board: {path.name}.",
            what="project_file",
            name=path.name,
            path=str(path),
        )
    return path


async def _board(
    ctx: ToolContext, project: Path, source: Literal["auto", "live", "saved"] = "saved"
) -> tuple[BoardDoc | None, str | None]:
    """The board of a project and where it came from; None when the project has none."""
    path = project.with_suffix(".kicad_pcb")
    if source == "saved" and not path.is_file():
        return None, None
    try:
        read = await read_board(ctx, str(path), source)
    except OkmError as exc:
        if exc.kind is ErrorKind.NOT_FOUND:
            return None, None
        raise
    return read.board, "live" if read.source == "live" else "saved_board"


def _resolve(board: BoardDoc | None, net: str, allow_absent: bool, ctx: ToolContext) -> str:
    """The net's full name. A net that is not on the board is only for ``allow_absent``."""
    if not net or not net.isprintable():
        raise bad("net", "invalid_net_name", "A net name needs printable characters.")
    if board is not None:
        try:
            return resolve_net(board, net, ctx.warn)
        except OkmError:
            if not allow_absent:
                raise
    elif not allow_absent:
        raise OkmError(
            ErrorKind.NOT_FOUND,
            "The project has no board to look the net up on.",
            what="net",
            name=net,
            hint="Pass allow_absent_net: true to use the name as it is.",
        )
    return net


# Colours ----------------------------------------------------------------------------------------


def _css(raw: str, field: str) -> str:
    """KiCad's form of a hexadecimal colour."""
    match = re.fullmatch(r"#?([0-9a-fA-F]{6})([0-9a-fA-F]{2})?", raw)
    if match is None:
        raise bad(field, "invalid_color", f"{raw!r} is not a colour such as #FF7D00.")
    red, green, blue = bytes.fromhex(match[1])
    if match[2] in (None, "FF", "ff"):
        return f"rgb({red}, {green}, {blue})"
    return f"rgba({red}, {green}, {blue}, {int(match[2], 16) / 255:.3f})"


# create_netclass and get_netclasses -------------------------------------------------------------


class SchematicStyle(ToolInput):
    """How wires of the class look in schematics. What is left out does not change."""

    wire_width: Annotated[PositiveMm | None, Field(description="mm")] = None
    bus_width: Annotated[PositiveMm | None, Field(description="mm")] = None
    color: Annotated[
        str | None, Field(description="#RRGGBB or #RRGGBBAA; null: the default colour.")
    ] = None
    line_style: Literal["solid", "dash", "dot", "dash_dot", "dash_dot_dot", "default"] | None = None


class CreateNetclassInput(ProjectEditInput):
    name: Annotated[str, Field(min_length=1)]
    clearance: PositiveMm | None = None
    track_width: PositiveMm | None = None
    via_diameter: PositiveMm | None = None
    via_drill: PositiveMm | None = None
    microvia_diameter: PositiveMm | None = None
    microvia_drill: PositiveMm | None = None
    diff_pair_width: PositiveMm | None = None
    diff_pair_gap: PositiveMm | None = None
    diff_pair_via_gap: PositiveMm | None = None
    priority: Annotated[
        int | None,
        Field(ge=0, description="The lowest number wins. Default: after the existing classes."),
    ] = None
    nets: Annotated[list[str] | None, Field(description="Nets to put in the class.")] = None
    schematic: SchematicStyle | None = None
    pcb_color: Annotated[
        str | None, Field(description="#RRGGBB or #RRGGBBAA; null: no colour.")
    ] = None
    tuning_profile: Annotated[
        str | None, Field(description="KiCad 10: name of a tuning profile; null: none.")
    ] = None


class NotAssigned(Record):
    net: str
    reason: str


class _ProjectEditOutput(ToolOutput):
    file: str
    revision: str
    changed: bool


class CreateNetclassOutput(_ProjectEditOutput):
    netclass: dict[str, Any]
    created: bool
    nets_assigned: list[str]
    nets_not_assigned: list[NotAssigned]
    source: Annotated[
        Literal["file", "live"],
        Field(
            description="live: changed in the project KiCad has open (KiCad 10.0.9 and later); "
            "it reaches the file when the board is saved there. revision is then KiCad's."
        ),
    ] = "file"


def _row(classes: NetClasses, row: Json) -> Json:
    """A class with every setting resolved against Default."""
    base = {**DEFAULT_CLASS, **(classes.get(DEFAULT) or {})}
    full = {**base, **{k: v for k, v in row.items() if v is not None}}
    style = {number: name for name, number in _LINE_STYLES.items()}
    is_default = row.get("name") == DEFAULT
    return {
        "name": row.get("name"),
        "is_default": is_default,
        "priority": full["priority"] if is_default else row.get("priority", 0),
        **{name: full[name] for name in SETTINGS},
        "inherits": [] if is_default else [name for name in SETTINGS if row.get(name) is None],
        "schematic": {
            "wire_width": round(full["wire_width"] * _MILS, 6),
            "bus_width": round(full["bus_width"] * _MILS, 6),
            "color": None if full["schematic_color"] == _NO_COLOR else full["schematic_color"],
            "line_style": style.get(full["line_style"], "default"),
        },
        "pcb_color": None if full["pcb_color"] == _NO_COLOR else full["pcb_color"],
        "tuning_profile": full.get("tuning_profile") or None,
    }


def _check_profile(project: Path, content: Json, name: str) -> None:
    for suffix in (".kicad_pcb", ".kicad_sch"):
        beside = project.with_suffix(suffix)
        if beside.is_file() and (formats.inspect(parse_file(beside)).major or 10) < 10:
            raise OkmError(
                ErrorKind.UNSUPPORTED_CAPABILITY,
                "KiCad 9 projects have no tuning profiles.",
                capability="fmt_tuning_profile",
                required_version="10",
            )
    stored: Any = content.get("tuning_profiles")
    rows: Any = stored.get("tuning_profiles_impedance_geometric") if stored else None
    names = [row.get("profile_name") for row in rows or []]
    if name not in names:
        raise OkmError(
            ErrorKind.NOT_FOUND,
            f"The project has no tuning profile {name!r}.",
            what="tuning_profile",
            name=name,
            candidates=names,
        )


def _style(args: CreateNetclassInput, ctx: ToolContext) -> Json:
    """The stored form of the options that are not sizes."""
    found: Json = {}
    if args.schematic is not None:
        for name in ("wire_width", "bus_width"):
            value = getattr(args.schematic, name)
            if value is None:
                continue
            found[name] = max(1, round(value / _MILS))
            if abs(found[name] * _MILS - value) > 1e-6:
                ctx.warn(
                    "rounded_to_mils",
                    f"KiCad stores {name} in whole mils: {found[name] * _MILS:g} mm.",
                )
        if "color" in args.schematic.model_fields_set:
            raw = args.schematic.color
            found["schematic_color"] = _css(raw, "schematic.color") if raw else _NO_COLOR
        if args.schematic.line_style is not None:
            found["line_style"] = _LINE_STYLES[args.schematic.line_style]
    if "pcb_color" in args.model_fields_set:
        found["pcb_color"] = _css(args.pcb_color, "pcb_color") if args.pcb_color else _NO_COLOR
    if "tuning_profile" in args.model_fields_set:
        found["tuning_profile"] = args.tuning_profile or ""
    return found


async def create_netclass(args: CreateNetclassInput, ctx: ToolContext) -> CreateNetclassOutput:
    path = _project_file(args, ctx)
    wanted = {n: getattr(args, n) for n in SETTINGS if getattr(args, n) is not None}
    wanted |= _style(args, ctx)
    board = (await _board(ctx, path))[0] if args.nets else None
    present: list[str] = []
    absent: list[NotAssigned] = []
    for net in args.nets or ():
        try:
            present.append(_resolve(board, net, False, ctx))
        except OkmError:
            absent.append(NotAssigned(net=net, reason="not_on_board"))

    def change(classes: NetClasses) -> tuple[Json, bool]:
        if args.tuning_profile:
            _check_profile(path, classes.project, args.tuning_profile)
        row, created = classes.get(args.name), False
        if row is None:
            created = True
            row = Json(name=args.name)
            if args.name != DEFAULT:
                used = [int(c.get("priority") or 0) for c in classes.classes if _other(c)]
                row["priority"] = max(used, default=-1) + 1
            classes.rows("classes").append(row)
        row |= wanted
        if args.priority is not None and args.name != DEFAULT:
            row["priority"] = args.priority
        if args.name == DEFAULT:
            for name, value in DEFAULT_CLASS.items():
                row.setdefault(name, value)
        shown = _row(classes, row)
        for drill, diameter in (
            ("via_drill", "via_diameter"),
            ("microvia_drill", "microvia_diameter"),
        ):
            if {drill, diameter} & wanted.keys() and shown[drill] >= shown[diameter]:
                raise bad(
                    drill,
                    "drill_too_large",
                    f"{drill} ({shown[drill]:g}) must be below {diameter} ({shown[diameter]:g}).",
                )
        for net in present:
            classes.assign(net, args.name)
        return shown, created

    edited = await edit_class(
        ctx, path, args.name, change, args.expected_revision, cannot=_not_live(args)
    )
    shown, created = edited.value
    return CreateNetclassOutput(
        netclass=shown,
        created=created,
        nets_assigned=present,
        nets_not_assigned=absent,
        file=str(path),
        revision=edited.revision,
        changed=edited.changed,
        source="live" if edited.source == "live" else "file",
    )


def _not_live(args: CreateNetclassInput) -> str | None:
    """Why KiCad's API cannot make this change in an open project, if it cannot."""
    if args.nets:
        return NO_LIVE_ASSIGNMENT
    if args.microvia_diameter is not None or args.microvia_drill is not None:
        return "KiCad's API cannot set microvia sizes"
    if args.schematic is not None and args.schematic.line_style is not None:
        return "KiCad's API cannot set the schematic line style"
    return None


#: Why net assignments are refused while KiCad has the project open.
NO_LIVE_ASSIGNMENT = (
    "KiCad's API cannot put nets in a class (patterns and assignments are kept only in the file)"
)


def _other(row: Json) -> bool:
    return row.get("name") != DEFAULT


class GetNetclassesInput(ProjectInput):
    board_source: ReadSource = "auto"
    include_nets: Annotated[bool, Field(description="Match the classes to the board's nets.")] = (
        True
    )


class PatternRow(Record):
    netclass: str | None
    pattern: str


class GetNetclassesOutput(ToolOutput):
    file: str
    revision: str
    count: int
    netclasses: list[dict[str, Any]]
    nets_on_board: int | None
    orphan_patterns: Annotated[
        list[PatternRow], Field(description="Patterns for a class that does not exist.")
    ]
    unmatched_patterns: Annotated[
        list[PatternRow] | None,
        Field(description="Patterns that match no net of the board; null without a board."),
    ]
    explicit_assignments: dict[str, Any]
    sources: dict[str, str | None]


async def get_netclasses(args: GetNetclassesInput, ctx: ToolContext) -> GetNetclassesOutput:
    path = _project_file(args, ctx)
    project, data = read_project(path)
    classes = NetClasses(project)
    board, source = (
        await _board(ctx, path, args.board_source) if args.include_nets else (None, None)
    )
    nets = None if board is None else sorted(board.net_names())
    of_net = {net: [c.get("name") for c in classes.classes_of(net)] for net in nets or ()}
    patterns = [
        PatternRow(netclass=p.get("netclass"), pattern=str(p.get("pattern") or ""))
        for p in classes.patterns
    ]
    rows: list[Json] = []
    for stored in classes.classes:
        row = _row(classes, stored)
        row["patterns"] = [p.pattern for p in patterns if p.netclass == row["name"]]
        row["matched_nets"] = [
            net
            for net, names in of_net.items()
            if row["name"] in names or (row["is_default"] and not names)
        ]
        if row["is_default"]:
            row["missing_fields"] = [n for n in SETTINGS if stored.get(n) is None]
        rows.append(row)
    known = {row["name"] for row in rows}
    if source == "live":
        ctx.warn(
            "unsaved_editor_changes_not_included",
            f"KiCad has the project open: the classes are read from {path.name}, without changes "
            "made in KiCad since it was last saved.",
        )
    return GetNetclassesOutput(
        file=str(path),
        revision=file_revision(data),
        count=len(rows),
        netclasses=rows,
        nets_on_board=None if nets is None else len(nets),
        orphan_patterns=[p for p in patterns if p.netclass not in known],
        unmatched_patterns=None
        if nets is None
        else [
            p
            for p in patterns
            if p.netclass in known and not any(pattern_matches(p.pattern, n) for n in nets)
        ],
        explicit_assignments=(project.get("net_settings") or {}).get("netclass_assignments") or {},
        sources={"definitions": "project_file", "nets": source},
    )


# assign_net_to_class ----------------------------------------------------------------------------


class AssignNetToClassInput(ProjectEditInput):
    netclass: Annotated[str, Field(description="An existing class.")]
    net: str | None = None
    nets: Annotated[list[str] | None, Field(min_length=1)] = None
    pattern: Annotated[
        str | None, Field(min_length=1, description="Assign every net that matches instead.")
    ] = None
    pattern_kind: Annotated[
        Literal["wildcard", "regex"], Field(description="wildcard: * and ?. KiCad accepts both.")
    ] = "wildcard"
    allow_absent_net: Annotated[
        bool, Field(description="Also accept nets that are not on the board yet.")
    ] = False
    replace_existing: Annotated[
        bool, Field(description="Remove the same pattern from other classes.")
    ] = False


class AssignResult(Record):
    net: str
    pattern: str
    assigned: bool
    already_assigned: bool
    previous_class: str | None


class AssignNetToClassOutput(_ProjectEditOutput):
    netclass: str
    results: list[AssignResult]
    patterns: Annotated[list[PatternRow], Field(description="The entries as stored.")]
    matched_nets: Annotated[
        list[str], Field(description="Nets of the board that the entries match now.")
    ]


def _check_pattern(pattern: str, kind: str) -> None:
    if kind == "regex":
        try:
            re.compile(pattern)
        except re.error as exc:
            raise bad("pattern", "invalid_regex", f"This is no regular expression: {exc}") from exc
    elif found := re.search(r"[\[\]^$|\\]", pattern):
        raise bad(
            "pattern",
            "not_a_wildcard",
            f"{found[0]!r} is special in a regular expression; a wildcard has only * and ?.",
            hint='Pass pattern_kind: "regex" if that is meant.',
        )


async def assign_net_to_class(
    args: AssignNetToClassInput, ctx: ToolContext
) -> AssignNetToClassOutput:
    if sum(v is not None for v in (args.net, args.nets, args.pattern)) != 1:
        raise bad("net", "one_of_net_nets_pattern", "Give exactly one of net, nets and pattern.")
    path = _project_file(args, ctx)
    board, _ = await _board(ctx, path)
    if args.pattern is not None:
        _check_pattern(args.pattern, args.pattern_kind)
    asked = [args.net] if args.net is not None else args.nets or []

    def change(classes: NetClasses) -> tuple[list[AssignResult], list[PatternRow]]:
        classes.require(args.netclass)
        if args.pattern is not None:
            _assign_pattern(classes, args.pattern, args)
            return [], [PatternRow(netclass=args.netclass, pattern=args.pattern)]
        # All are resolved before the first one is stored.
        nets = [_resolve(board, net, args.allow_absent_net, ctx) for net in asked]
        results: list[AssignResult] = []
        for net in dict.fromkeys(nets):
            pattern, before, changed = classes.assign(net, args.netclass)
            results.append(
                AssignResult(
                    net=net,
                    pattern=pattern,
                    assigned=True,
                    already_assigned=not changed,
                    previous_class=before,
                )
            )
            explicit = classes.assignments.get(net, [])
            if explicit and args.netclass not in explicit:
                ctx.warn(
                    "explicit_assignment_differs",
                    f"The schematic puts {net} in {', '.join(explicit)} as well.",
                )
        return results, [PatternRow(netclass=args.netclass, pattern=r.pattern) for r in results]

    (results, patterns), revision, changed = await edit_classes(
        ctx, path, change, args.expected_revision, cannot=NO_LIVE_ASSIGNMENT
    )
    names = sorted(board.net_names()) if board is not None else []
    matched = [n for n in names if any(pattern_matches(p.pattern, n) for p in patterns)]
    if args.pattern is not None and not matched:
        ctx.warn("pattern_matches_nothing", "No net of the board matches this pattern.")
    return AssignNetToClassOutput(
        netclass=args.netclass,
        results=results,
        patterns=patterns,
        matched_nets=matched,
        file=str(path),
        revision=revision,
        changed=changed,
    )


def _assign_pattern(classes: NetClasses, pattern: str, args: AssignNetToClassInput) -> None:
    rows = classes.rows("netclass_patterns")
    same = [r for r in rows if r.get("pattern") == pattern]
    if args.replace_existing:
        for row in same:
            if row.get("netclass") != args.netclass:
                rows.remove(row)
    if not any(r.get("netclass") == args.netclass for r in same):
        rows.append({"netclass": args.netclass, "pattern": pattern})


# set_net_color ----------------------------------------------------------------------------------


class SetNetColorInput(ProjectEditInput):
    net: str
    color: Annotated[str | None, Field(description="#RRGGBB")] = None
    clear: Annotated[bool, Field(description="Remove the net's colour.")] = False
    allow_absent_net: bool = False


class SetNetColorOutput(_ProjectEditOutput):
    net: str
    color: str | None


async def set_net_color(args: SetNetColorInput, ctx: ToolContext) -> SetNetColorOutput:
    if (args.color is None) != args.clear:
        raise bad("color", "one_of_color_clear", "Give either color or clear: true.")
    if args.color is not None and not re.fullmatch(r"#?[0-9a-fA-F]{6}", args.color):
        raise bad("color", "invalid_color", f"{args.color!r} is not a colour such as #FF7D00.")
    path = _project_file(args, ctx)
    board, _ = await _board(ctx, path)
    net = _resolve(board, args.net, args.allow_absent_net or args.clear, ctx)
    color = None if args.color is None else _css(args.color, "color")

    def change(classes: NetClasses) -> None:
        colors = (classes.project.get("net_settings") or {}).get("net_colors") or {}
        if color is None and net not in colors:
            return
        kept = {name: value for name, value in colors.items() if name != net}
        classes.settings()["net_colors"] = kept if color is None else {**colors, net: color}

    _, revision, changed = await edit_classes(
        ctx, path, change, args.expected_revision, cannot="KiCad's API cannot set net colours"
    )
    return SetNetColorOutput(
        net=net, color=color, file=str(path), revision=revision, changed=changed
    )


# add_net ----------------------------------------------------------------------------------------


class AddNetInput(BoardEditInput):
    net: Annotated[str, Field(min_length=1)]
    netclass: Annotated[
        str | None, Field(description="Also put the net in this existing class.")
    ] = None


class AddNetOutput(BoardEditOutput):
    net: str
    netcode: int
    created: bool
    netclass_assignment: AssignNetToClassOutput | None
    outcome: Annotated[
        dict[str, str] | None,
        Field(description="Set when the net was added but the class was not assigned."),
    ] = None


def _no_net_table() -> OkmError:
    return OkmError(
        ErrorKind.UNSUPPORTED_CAPABILITY,
        "KiCad 10 boards have no list of nets: a net exists when an item names it.",
        hint="Use update_pcb_from_schematic to bring nets in from the schematic, or name the "
        "net on copper (route_trace, add_zone) or with edit_board_net.",
        capability="board_net_table",
    )


async def _live_table(ctx: ToolContext, args: AddNetInput) -> bool:
    """Whether the board that KiCad holds has a net table; true when that cannot be read."""
    try:
        read = await read_board(ctx, args.board, "live")
    except OkmError:
        return True
    return read.board.info.supports("net_table")


async def add_net(args: AddNetInput, ctx: ToolContext) -> AddNetOutput:
    if not args.net.isprintable():
        raise bad("net", "invalid_net_name", "A net name cannot have control characters.")
    assign = AssignNetToClassInput(board=args.board, net=args.net, netclass=args.netclass or "")
    if args.netclass is not None:
        NetClasses(read_project(_project_file(assign, ctx))[0]).require(args.netclass)

    def plan(edit: BoardEdit) -> bool:
        board = edit.board
        if not board.info.supports("net_table"):
            raise _no_net_table()
        new = args.net not in board.net_names()
        if new:
            edit.set(lambda b: b.net_node(args.net), read=lambda b: args.net in b.net_names())
        return new

    try:
        result = await edit_board(
            ctx,
            args.board,
            plan,
            operation="add_net",
            expected_revision=args.expected_revision,
            file_only=True,
        )
    except OkmError as exc:
        # Closing the board only helps when it has a net table: a KiCad 10 board has none.
        if exc.reason == "file_open_in_kicad" and not await _live_table(ctx, args):
            raise _no_net_table() from exc
        raise
    assignment, outcome = None, None
    if args.netclass is not None:
        try:
            assignment = await assign_net_to_class(assign, ctx)
        except OkmError as exc:
            if not result.value:
                raise
            outcome = {
                "status": "partial",
                "message": f"The net was added, but not put in {args.netclass}: {exc.message}",
                "retry": "assign_net_to_class",
            }
    codes = {name: code for code, name in result.board.net_table.items()}
    return AddNetOutput(
        net=args.net,
        netcode=codes[args.net],
        created=result.value,
        netclass_assignment=assignment,
        outcome=outcome,
        **result.fields(),
    )
