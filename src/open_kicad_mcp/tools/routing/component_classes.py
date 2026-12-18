# SPDX-License-Identifier: Apache-2.0
"""set_component_classes: component classes and the rules that put footprints in them.

KiCad 10 keeps them in the project file under ``component_class_settings.assignments``: each has a
``component_class``, a ``conditions_operator`` (ALL or ANY) and ``conditions`` with a ``type`` and
``primary`` and ``secondary`` values (A-INV-RTE-11). The names were read from KiCad 10.0.6's own
library, which also shows the condition each kind of rule becomes.
"""

from __future__ import annotations

from fnmatch import fnmatchcase
from pathlib import Path
from typing import Annotated, Any, Literal

from pydantic import Field

from open_kicad_mcp.errors import ErrorKind, OkmError
from open_kicad_mcp.kicad.board.contact import reference_of
from open_kicad_mcp.kicad.custom_rules import check_condition
from open_kicad_mcp.kicad.netclasses import NetClasses, edit_classes
from open_kicad_mcp.kicad.sexpr import Node, parse_file
from open_kicad_mcp.server import ToolContext
from open_kicad_mcp.toolsets import Record, ToolInput, ToolOutput

from .common import Row, bad
from .netclass_tools import ProjectEditInput, _project_file  # pyright: ignore[reportPrivateUsage]

By = Literal["reference", "footprint", "side", "rotation", "field", "sheet", "expression"]
#: Our rule kinds and KiCad's condition types.
_TYPES: dict[str, str] = {
    "reference": "REFERENCE",
    "footprint": "FOOTPRINT",
    "side": "SIDE",
    "rotation": "ROTATION",
    "field": "FOOTPRINT_FIELD",
    "sheet": "SHEET_NAME",
    "expression": "CUSTOM",
}
_BY = {kicad: ours for ours, kicad in _TYPES.items()}
_SIDES = {"front": "Front", "back": "Back"}


class ClassRule(ToolInput):
    by: By
    pattern: Annotated[
        str,
        Field(description="Text with * and ?; front or back for side; degrees for rotation."),
    ]
    field_name: Annotated[str | None, Field(description="With by: field.")] = None


class ComponentClass(ToolInput):
    name: Annotated[str, Field(min_length=1)]
    match: Literal["any", "all"] = "all"
    rules: list[ClassRule] = []


class SetComponentClassesInput(ProjectEditInput):
    action: Literal["upsert", "delete", "replace_all"]
    classes: list[ComponentClass]


class StoredClass(Record):
    name: str
    match: Literal["any", "all"]
    rules: list[Row]


class SetComponentClassesOutput(ToolOutput):
    classes: list[StoredClass]
    matches: Annotated[
        dict[str, list[Row]] | None,
        Field(description="Per class, the footprints of the board that its rules match now."),
    ]
    file: str
    revision: str
    changed: bool


def _condition(rule: ClassRule) -> dict[str, str]:
    primary, secondary = rule.pattern, ""
    if rule.by == "side":
        if rule.pattern.lower() not in _SIDES:
            raise bad("classes", "bad_side", "A side rule takes front or back.")
        primary = _SIDES[rule.pattern.lower()]
    elif rule.by == "rotation":
        try:
            primary = f"{float(rule.pattern):g}"
        except ValueError:
            raise bad("classes", "bad_rotation", "A rotation rule takes degrees.") from None
    elif rule.by == "field":
        if not rule.field_name:
            raise bad("classes", "field_name_missing", "A field rule needs field_name.")
        primary, secondary = rule.field_name, rule.pattern
    elif rule.by == "expression":
        try:
            check_condition(rule.pattern)
        except OkmError as exc:
            exc.fields |= {"field": "classes", "line": 1}
            raise
    if not primary:
        raise bad("classes", "empty_pattern", "A rule needs a pattern.")
    return {"type": _TYPES[rule.by], "primary": primary, "secondary": secondary}


def _stored(row: dict[str, Any]) -> StoredClass:
    rules: list[Row] = []
    for condition in row.get("conditions") or []:
        kind = _BY.get(str(condition.get("type")), str(condition.get("type")).lower())
        primary, secondary = condition.get("primary", ""), condition.get("secondary", "")
        if kind == "field":
            rules.append({"by": kind, "field_name": primary, "pattern": secondary})
        else:
            rules.append({"by": kind, "pattern": primary.lower() if kind == "side" else primary})
    match = "any" if str(row.get("conditions_operator")).upper() == "ANY" else "all"
    return StoredClass(name=str(row.get("component_class") or ""), match=match, rules=rules)


def _settings(project: dict[str, Any]) -> list[dict[str, Any]]:
    settings = project.setdefault("component_class_settings", {})
    return settings.setdefault("assignments", [])


def _change(
    args: SetComponentClassesInput, classes: NetClasses, ctx: ToolContext
) -> list[StoredClass]:
    project = classes.project
    names = [c.name for c in args.classes]
    if len(set(names)) != len(names):
        raise bad("classes", "duplicate_class", "A class is given twice.")
    if args.action == "delete":
        rows: list[dict[str, Any]] = (project.get("component_class_settings") or {}).get(
            "assignments"
        ) or []
        known = {str(r.get("component_class")) for r in rows}
        if missing := [n for n in names if n not in known]:
            raise OkmError(
                ErrorKind.NOT_FOUND,
                f"The project has no rules for the component class {missing[0]}.",
                what="component_class",
                name=missing[0],
                candidates=sorted(known),
            )
        _settings(project)[:] = [r for r in rows if r.get("component_class") not in names]
        return [_stored(r) for r in _settings(project)]
    new = {
        c.name: {
            "component_class": c.name,
            "conditions_operator": c.match.upper(),
            "conditions": [_condition(r) for r in c.rules],
        }
        for c in args.classes
    }
    if empty := [c.name for c in args.classes if not c.rules]:
        ctx.warn(
            "class_has_no_rules",
            f"{', '.join(empty)} has no rules on the board side, so nothing is stored for it; "
            "footprints get it from the Component Class field of their symbols.",
        )
    rows = _settings(project)
    kept = (
        []
        if args.action == "replace_all"
        else [r for r in rows if r.get("component_class") not in new]
    )
    rows[:] = [*kept, *(row for row in new.values() if row["conditions"])]
    return [_stored(r) for r in rows]


def _matches(project: Path, stored: list[StoredClass]) -> dict[str, list[Row]] | None:
    board = project.with_suffix(".kicad_pcb")
    if not board.is_file():
        return None
    footprints = list(parse_file(board).root.find_all("footprint"))
    found: dict[str, list[Row]] = {}
    for cls in stored:
        rows: list[Row] = []
        for footprint in footprints:
            results = [_rule(footprint, rule) for rule in cls.rules]
            if None in results:
                verdict: bool | None = None
            else:
                verdict = all(results) if cls.match == "all" else any(results)
            if verdict is not False and cls.rules:
                rows.append({"reference": reference_of(footprint), "certain": verdict is True})
        found[cls.name] = rows
    return found


def _rule(footprint: Node, rule: Row) -> bool | None:
    """Whether one rule takes this footprint; None when only KiCad can tell."""
    by, pattern = rule["by"], str(rule["pattern"])
    if by == "reference":
        return fnmatchcase(reference_of(footprint), pattern)
    if by == "footprint":
        return fnmatchcase(footprint.get(0) or "", pattern)
    if by == "side":
        back = (footprint.value_of("layer") or "F.Cu") == "B.Cu"
        return back == (pattern == "back")
    if by == "rotation":
        at = footprint.find("at")
        angle = (at.get_float(2) if at is not None else None) or 0.0
        return abs((angle - float(pattern) + 180) % 360 - 180) <= 0.01
    if by == "field":
        name = rule.get("field_name")
        value = next(
            (p.get(1) or "" for p in footprint.find_all("property") if p.get(0) == name), None
        )
        return value is not None and fnmatchcase(value, pattern)
    if by == "sheet":
        return fnmatchcase(footprint.value_of("sheetname") or "", pattern)
    return None


async def set_component_classes(
    args: SetComponentClassesInput, ctx: ToolContext
) -> SetComponentClassesOutput:
    path = _project_file(args, ctx)
    stored, revision, changed = await edit_classes(
        ctx, path, lambda classes: _change(args, classes, ctx), args.expected_revision
    )
    if args.action == "delete":
        _warn_used(path, [c.name for c in args.classes], ctx)
    return SetComponentClassesOutput(
        classes=stored,
        matches=_matches(path, stored) if stored else None,
        file=str(path),
        revision=revision,
        changed=changed,
    )


def _warn_used(project: Path, names: list[str], ctx: ToolContext) -> None:
    rules = project.with_suffix(".kicad_dru")
    text = rules.read_text("utf-8", errors="replace") if rules.is_file() else ""
    board = project.with_suffix(".kicad_pcb")
    areas = board.read_text("utf-8", errors="replace") if board.is_file() else ""
    for name in names:
        if f"'{name}'" in text or f'(component_class "{name}")' in areas:
            ctx.warn(
                "class_used_in_rules",
                f"Custom rules or rule areas still name the component class {name}.",
            )
