# SPDX-License-Identifier: Apache-2.0
"""Design limits, predefined sizes and check settings in ``.kicad_pro``."""

from __future__ import annotations

from typing import Annotated, Any, Literal

from pydantic import Field

from open_kicad_mcp.errors import ErrorKind, OkmError
from open_kicad_mcp.kicad import formats
from open_kicad_mcp.kicad.cli import CliProbe
from open_kicad_mcp.kicad.design_rules import (
    DEFAULT_PIN_MAP,
    LIMITS,
    PIN_LEVELS,
    PIN_TYPES,
    RETIRED,
    RULES,
    SIZE_LISTS,
    Check,
    Kind,
    ProjectSettings,
    check_section,
    checked_sizes,
    pin_map,
    refuse_open_project,
    section,
    severities,
)
from open_kicad_mcp.projects import ProjectFiles, resolve_project
from open_kicad_mcp.server import ToolContext
from open_kicad_mcp.toolsets import Record, ToolInput, ToolOutput

from .common import ProjectOrBoard, need_kind, project_of

Limit = Annotated[float | None, Field(ge=0, allow_inf_nan=False)]
ProjectPath = Annotated[str, Field(description="Project file or directory.")]
ProjectRevision = Annotated[
    str | None, Field(description="Refuse when the .kicad_pro has another revision.")
]
SeverityName = Literal["error", "warning", "ignore"]
Level = Literal["ok", "warning", "error"]
_SETTINGS = ("board", "design_settings")


class Change(Record):
    key: str
    old: Any
    new: Any


# Limits ---------------------------------------------------------------------------------------


class DesignLimits(Record):
    """Smallest allowed values in mm. Null: the project does not say."""

    min_clearance: float | None
    min_track_width: float | None
    min_via_diameter: float | None
    min_via_annular_width: float | None
    min_through_hole_diameter: float | None
    min_hole_to_hole: float | None
    min_hole_clearance: float | None
    min_copper_edge_clearance: float | None
    min_microvia_diameter: float | None
    min_microvia_drill: float | None
    min_silk_clearance: float | None
    min_text_height: float | None
    min_text_thickness: float | None
    min_connection: float | None
    min_groove_width: float | None
    solder_mask_to_copper_clearance: float | None
    min_resolved_spokes: int | None


class SetDesignRulesInput(ProjectOrBoard):
    min_clearance: Limit = None
    min_track_width: Limit = None
    min_via_diameter: Limit = None
    min_via_annular_width: Limit = None
    min_through_hole_diameter: Limit = Field(
        None, description="Smallest drill of any plated through hole, vias and pads."
    )
    min_hole_to_hole: Limit = None
    min_hole_clearance: Limit = None
    min_copper_edge_clearance: Limit = None
    min_microvia_diameter: Limit = None
    min_microvia_drill: Limit = None
    min_silk_clearance: Limit = None
    min_text_height: Limit = None
    min_text_thickness: Limit = None
    min_connection: Limit = Field(None, description="Narrowest copper connection.")
    min_groove_width: Limit = Field(None, description="Narrowest slot (oval hole).")
    solder_mask_to_copper_clearance: Limit = None
    min_resolved_spokes: Annotated[
        int | None,
        Field(ge=0, le=4, description="Fewest thermal relief spokes; a count, not mm."),
    ] = None
    expected_revision: ProjectRevision = None


class SetDesignRulesOutput(ToolOutput):
    file: str
    changes: list[Change]
    rules: DesignLimits
    revision: str
    changed: bool


class GetDesignRulesInput(ProjectOrBoard):
    pass


class GetDesignRulesOutput(ToolOutput):
    file: str
    rules: DesignLimits
    custom_rules_file: str | None
    revision: str


def _limits(project: dict[str, Any]) -> DesignLimits:
    stored = section(project, *_SETTINGS, "rules")
    values = {k: stored.get(k) for k in LIMITS}
    numbers: dict[str, Any] = {
        k: v if isinstance(v, int | float) else None for k, v in values.items()
    }
    if (spokes := numbers["min_resolved_spokes"]) is not None:
        numbers["min_resolved_spokes"] = int(spokes)
    return DesignLimits(**numbers)


async def set_design_rules(args: SetDesignRulesInput, ctx: ToolContext) -> SetDesignRulesOutput:
    given = {k: v for k in LIMITS if (v := getattr(args, k)) is not None}
    need_kind(bool(given), "Give at least one limit.")
    files = project_of(args, ctx)
    await refuse_open_project(ctx, files)
    settings = ProjectSettings(files.project_file)
    settings.expect(args.expected_revision)
    stored = section(settings.data, *_SETTINGS, "rules", create=True)
    changes = [
        Change(key=k, old=stored.get(k), new=v) for k, v in given.items() if stored.get(k) != v
    ]
    if changes:
        stored.update({c.key: c.new for c in changes})
        settings.save(ctx)
    return SetDesignRulesOutput(
        file=str(files.project_file),
        changes=changes,
        rules=_limits(settings.data),
        revision=settings.revision,
        changed=bool(changes),
    )


async def get_design_rules(args: GetDesignRulesInput, ctx: ToolContext) -> GetDesignRulesOutput:
    files = project_of(args, ctx)
    settings = ProjectSettings(files.project_file)
    rules = files.roles["custom_rules"]
    return GetDesignRulesOutput(
        file=str(files.project_file),
        rules=_limits(settings.data),
        custom_rules_file=str(rules) if rules.is_file() else None,
        revision=settings.revision,
    )


# Predefined sizes -----------------------------------------------------------------------------


class ViaSize(ToolInput):
    diameter: float
    drill: float


class PairSize(ToolInput):
    width: float
    gap: float
    via_gap: float


class SetPredefinedSizesInput(ProjectOrBoard):
    track_widths: list[float] | None = Field(None, description="In mm. Replaces the stored list.")
    via_dimensions: list[ViaSize] | None = None
    diff_pair_dimensions: list[PairSize] | None = None
    expected_revision: ProjectRevision = None


class GetPredefinedSizesInput(ProjectOrBoard):
    pass


class PredefinedSizesOutput(ToolOutput):
    """Each list starts with KiCad's own 0 entry, which means "use the net class"."""

    file: str
    track_widths: list[float]
    via_dimensions: list[dict[str, float]]
    diff_pair_dimensions: list[dict[str, float]]
    revision: str


class SetPredefinedSizesOutput(PredefinedSizesOutput):
    replaced: list[str] = Field(description="The lists that changed.")
    changed: bool
    note: str


def _sizes(settings: ProjectSettings) -> dict[str, Any]:
    stored = section(settings.data, *_SETTINGS)
    return {name: stored.get(name) or [] for name in SIZE_LISTS}


async def set_predefined_sizes(
    args: SetPredefinedSizesInput, ctx: ToolContext
) -> SetPredefinedSizesOutput:
    given = {k: v for k, v in args.model_dump().items() if k in SIZE_LISTS and v is not None}
    need_kind(bool(given), "Give at least one list.")
    lists = {name: checked_sizes(name, entries) for name, entries in given.items()}
    files = project_of(args, ctx)
    await refuse_open_project(ctx, files)
    settings = ProjectSettings(files.project_file)
    settings.expect(args.expected_revision)
    stored = section(settings.data, *_SETTINGS, create=True)
    replaced = [name for name, rows in lists.items() if stored.get(name) != rows]
    if replaced:
        stored.update({name: lists[name] for name in replaced})
        settings.save(ctx)
    return SetPredefinedSizesOutput(
        file=str(files.project_file),
        **_sizes(settings),
        revision=settings.revision,
        replaced=replaced,
        changed=bool(replaced),
        note="KiCad shows these sizes when the project is next opened.",
    )


async def get_predefined_sizes(
    args: GetPredefinedSizesInput, ctx: ToolContext
) -> PredefinedSizesOutput:
    files = project_of(args, ctx)
    settings = ProjectSettings(files.project_file)
    return PredefinedSizesOutput(
        file=str(files.project_file), **_sizes(settings), revision=settings.revision
    )


# Check settings -------------------------------------------------------------------------------


class RuleSeverity(Record):
    rule: str
    severity: SeverityName
    source: Literal["file", "default"]
    description: str | None


class PinMap(Record):
    electrical_types: list[str]
    matrix: list[list[Level]]
    source: Literal["file", "default"]


class GetCheckSettingsInput(ToolInput):
    project: ProjectPath
    kind: Kind
    include_defaults: bool = Field(
        True, description="Also list checks that the project leaves at KiCad's default."
    )


class GetCheckSettingsOutput(ToolOutput):
    kind: Kind
    project_file: str
    revision: str
    kicad_version: int = Field(description="The major version whose checks are listed.")
    severities: list[RuleSeverity]
    pin_map: PinMap | None = None
    show_all_errors: bool | None = Field(
        None, description="Null: KiCad keeps this with the user's own settings, not the project."
    )
    unknown_rules: list[str]


class SetCheckSettingsInput(ToolInput):
    project: ProjectPath
    kind: Kind
    severities: dict[str, SeverityName | None] | None = Field(
        None, description="New severity by rule. Null goes back to KiCad's default."
    )
    pin_map: dict[str, Level] | None = Field(
        None, description='ERC only. Levels by pair of pin types, such as "output/output".'
    )
    pin_matrix: Annotated[
        list[
            Annotated[
                list[Level | Annotated[int, Field(ge=0, le=2)]], Field(min_length=12, max_length=12)
            ]
        ]
        | None,
        Field(
            min_length=12,
            max_length=12,
            description="ERC only. The whole 12 by 12 map, as erc.pin_map in a .kicad_pro: rows "
            "and columns in KiCad's pin type order, 0 or ok, 1 or warning, 2 or error. pin_map "
            "changes apply on top of it.",
        ),
    ] = None
    reset_pin_map: bool = Field(False, description="ERC only. Start from KiCad's own pin map.")
    show_all_errors: bool | None = Field(
        None, description="Not part of KiCad's project files; giving it is refused."
    )
    expected_revision: ProjectRevision = None


class CheckChange(Record):
    target: str
    before: str | None
    after: str | None


class SetCheckSettingsOutput(ToolOutput):
    project_file: str
    changes: list[CheckChange]
    revision: str
    changed: bool


async def project_major(files: ProjectFiles, kind: Kind, ctx: ToolContext) -> int:
    """The KiCad version that a project is for: 9 or 10.

    The project file does not say, so the file that the check reads does.
    """
    roles = ("root_schematic", "board") if kind == "erc" else ("board", "root_schematic")
    for role in roles:
        path = files.roles[role]
        if path.is_file():
            try:
                if (major := formats.inspect_file(path).major) is not None:
                    return 9 if major <= 9 else 10
            except OkmError:
                continue
    program = ctx.kicad.cli().path
    return 9 if program is not None and await CliProbe(program).major() <= 9 else 10


def _known(kind: Kind, major: int) -> dict[str, Check]:
    return {k: c for k, c in RULES[kind].items() if c.default(major) is not None}


def require_rule(kind: Kind, rule: str, major: int) -> None:
    known = _known(kind, major)
    if rule in known:
        return
    if rule in RULES[kind] and major <= 9:
        raise OkmError(
            ErrorKind.UNSUPPORTED_CAPABILITY,
            f"The check {rule} is new in KiCad 10, and this project is for KiCad {major}.",
            capability=f"rule:{rule}",
            required_version="10",
            detected_version=str(major),
        )
    raise OkmError(
        ErrorKind.INVALID_ARGUMENT,
        f"KiCad {major} has no {kind.upper()} check named {rule!r}.",
        field="severities",
        reason="unknown_rule",
        known_rules=sorted(known),
    )


async def get_check_settings(
    args: GetCheckSettingsInput, ctx: ToolContext
) -> GetCheckSettingsOutput:
    files = resolve_project(args.project, ctx.settings)
    settings = ProjectSettings(files.project_file)
    major = await project_major(files, args.kind, ctx)
    known, stored = _known(args.kind, major), severities(settings.data, args.kind)
    rows: list[RuleSeverity] = []
    for rule, check in known.items():
        value = stored.get(rule)
        in_file = value in ("error", "warning", "ignore")
        if rule in stored and not in_file:
            ctx.warn("unknown_severity", f"The project gives {rule} the severity {value!r}.")
        if in_file or args.include_defaults:
            rows.append(
                RuleSeverity(
                    rule=rule,
                    severity=value if in_file else check.default(major) or "error",
                    source="file" if in_file else "default",
                    description=check.description,
                )
            )
    pins = None
    if args.kind == "erc":
        own = check_section(settings.data, "erc").get("pin_map") is not None
        pins = PinMap(
            electrical_types=list(PIN_TYPES),
            matrix=[[_level(v) for v in row] for row in pin_map(settings.data)],
            source="file" if own else "default",
        )
    return GetCheckSettingsOutput(
        kind=args.kind,
        project_file=str(files.project_file),
        revision=settings.revision,
        kicad_version=major,
        severities=rows,
        pin_map=pins,
        show_all_errors=None,
        unknown_rules=sorted(stored.keys() - known.keys()),
    )


def _level(value: int) -> Level:
    levels: tuple[Level, ...] = ("ok", "warning", "error")
    return levels[value]


def _erc_only(args: SetCheckSettingsInput) -> None:
    if args.show_all_errors is not None:
        raise OkmError(
            ErrorKind.UNSUPPORTED_CAPABILITY,
            'KiCad 9 and 10 do not keep "show all errors" in the project, so it cannot be set.',
            capability="erc_show_all_errors",
            hint="Change it in the ERC dialog of KiCad 10.",
        )
    for name in ("pin_map", "pin_matrix", "reset_pin_map"):
        if args.kind == "drc" and getattr(args, name):
            raise OkmError(
                ErrorKind.INVALID_ARGUMENT,
                f"{name} is for ERC only.",
                field=name,
                reason="erc_only",
            )
    if args.pin_matrix is not None and args.reset_pin_map:
        raise OkmError(
            ErrorKind.INVALID_ARGUMENT,
            "Give pin_matrix or reset_pin_map, not both.",
            field="pin_matrix",
            reason="conflicting_arguments",
        )


def _matrix(rows: list[list[Any]]) -> list[list[int]]:
    """A pin map given as levels or as KiCad's numbers, in KiCad's numbers."""
    return [[c if isinstance(c, int) else PIN_LEVELS.index(c) for c in row] for row in rows]


def _known_severities(
    kind: Kind, wanted: dict[str, SeverityName | None], major: int, ctx: ToolContext
) -> dict[str, SeverityName | None]:
    """The severities to write. Names that this KiCad dropped are left out with a warning."""
    kept: dict[str, SeverityName | None] = {}
    for rule, severity in wanted.items():
        if rule in RETIRED[kind] or (
            rule in RULES[kind]
            and RULES[kind][rule].in_9
            and major >= 10
            and RULES[kind][rule].in_10 is None
        ):
            ctx.warn(
                "retired_rule",
                f"KiCad {major} has no {kind.upper()} check {rule} any more and ignores it in "
                "project files. It was not written.",
            )
            continue
        require_rule(kind, rule, major)
        kept[rule] = severity
    return kept


async def set_check_settings(
    args: SetCheckSettingsInput, ctx: ToolContext
) -> SetCheckSettingsOutput:
    _erc_only(args)
    given = bool(
        args.severities or args.pin_map or args.pin_matrix is not None or args.reset_pin_map
    )
    need_kind(given, "Give severities, pin_map, pin_matrix or reset_pin_map.")
    files = resolve_project(args.project, ctx.settings)
    await refuse_open_project(ctx, files)
    settings = ProjectSettings(files.project_file)
    settings.expect(args.expected_revision)
    major = await project_major(files, args.kind, ctx)
    changes: list[CheckChange] = []
    holder = check_section(settings.data, args.kind, create=True)

    if args.severities:
        wanted = _known_severities(args.kind, args.severities, major, ctx)
        changes += change_severities(settings, args.kind, wanted, major)
    if args.pin_map or args.pin_matrix is not None or args.reset_pin_map:
        before = pin_map(settings.data)
        start = DEFAULT_PIN_MAP if args.reset_pin_map else before
        if args.pin_matrix is not None:
            start = _matrix(args.pin_matrix)
        after = [list(row) for row in start]
        for pair, level in (args.pin_map or {}).items():
            a, b = _pin_pair(pair)
            after[a][b] = after[b][a] = PIN_LEVELS.index(level)
        size = range(len(PIN_TYPES))
        if any(after[a][b] != after[b][a] for a in size for b in size):
            ctx.warn(
                "pin_map_not_symmetric",
                "The pin map gives some pairs of pin types a different level in each order. "
                "It was written as given; KiCad's ERC dialog always sets both.",
            )
        changes += [
            CheckChange(
                target=f"pin_map:{PIN_TYPES[a]}/{PIN_TYPES[b]}",
                before=PIN_LEVELS[before[a][b]],
                after=PIN_LEVELS[after[a][b]],
            )
            for a in size
            for b in size
            if before[a][b] != after[a][b]
            and (a <= b or (before[b][a], after[b][a]) != (before[a][b], after[a][b]))
        ]
        if before != after:
            holder["pin_map"] = after
    if changes:
        settings.save(ctx)
    return SetCheckSettingsOutput(
        project_file=str(files.project_file),
        changes=changes,
        revision=settings.revision,
        changed=bool(changes),
    )


def change_severities(
    settings: ProjectSettings, kind: Kind, wanted: dict[str, SeverityName | None], major: int
) -> list[CheckChange]:
    """Set severities in the project's data and say what changed."""
    holder = check_section(settings.data, kind, create=True)
    stored = section(holder, "rule_severities", create=True)
    changes: list[CheckChange] = []
    for rule, severity in wanted.items():
        old = stored.get(rule)
        if severity is None:
            stored.pop(rule, None)
        else:
            stored[rule] = severity
        if old != severity:
            default = RULES[kind][rule].default(major)
            changes.append(
                CheckChange(
                    target=f"severity:{rule}",
                    before=str(old or default),
                    after=severity or default,
                )
            )
    return changes


def _pin_pair(pair: str) -> tuple[int, int]:
    names = pair.split("/")
    if len(names) != 2 or any(n not in PIN_TYPES for n in names):
        raise OkmError(
            ErrorKind.INVALID_ARGUMENT,
            f"{pair!r} is not a pair of pin types, such as output/output.",
            field="pin_map",
            reason="unknown_pin_type",
            known_types=list(PIN_TYPES),
        )
    return PIN_TYPES.index(names[0]), PIN_TYPES.index(names[1])
