# SPDX-License-Identifier: Apache-2.0
"""``get_custom_rules`` and ``set_custom_rules``: the whole rules language (A-INV-VER-03)."""

from __future__ import annotations

import difflib
import math
from collections import Counter
from dataclasses import dataclass
from typing import Annotated, Any, Literal

from pydantic import Field

from open_kicad_mcp.errors import ErrorKind, OkmError
from open_kicad_mcp.handles import file_revision, plan_revision
from open_kicad_mcp.kicad.board import BoardDoc, board_path
from open_kicad_mcp.kicad.board.schemas import BoardPath
from open_kicad_mcp.kicad.custom_rules import (
    BARE_CONSTRAINTS,
    CONSTRAINT_UNITS,
    DELAY_CONSTRAINTS,
    DISALLOWED,
    KICAD_10_CONSTRAINTS,
    KICAD_10_DISALLOWED,
    LAYER_PREFIX,
    VALUE_CONSTRAINTS,
    VERSION_LINE,
    VOLTAGE_PREFIX,
    ZONE_CONNECTIONS,
    Quantity,
    Rule,
    RulesFile,
    after_version,
    check_condition,
    check_name,
    insert_rules,
    limit_text,
    overriders,
    parse_rules,
    remove_rule,
    render_rule,
    replace_rule,
    with_version,
)
from open_kicad_mcp.kicad.export import input_path
from open_kicad_mcp.kicad.sexpr import quote, read_bytes
from open_kicad_mcp.server import ToolContext
from open_kicad_mcp.toolsets import Record, ToolInput, ToolOutput

from .rules import RulesRevision
from .rules_file import RulesEdit, rejected

#: KiCad uses only the minimum of these, so any other limit would check nothing.
_MIN_ONLY = frozenset(
    {
        "clearance",
        "courtyard_clearance",
        "creepage",
        "edge_clearance",
        "hole_clearance",
        "hole_to_hole",
        "mechanical_clearance",
        "mechanical_hole_clearance",
        "physical_clearance",
        "physical_hole_clearance",
        "silk_clearance",
    }
)
#: KiCad reads a negative distance as "may overlap".
_MAY_BE_NEGATIVE = _MIN_ONLY | {
    "skew",
    "solder_mask_expansion",
    "solder_paste_abs_margin",
    "solder_paste_rel_margin",
}


# Reading --------------------------------------------------------------------------------------


class GetCustomRulesInput(ToolInput):
    board: str | None = Field(None, description="The .kicad_pcb that the rules belong to.")
    rules_file: str | None = Field(None, description="Or the .kicad_dru itself.")
    validate_: bool = Field(
        False, alias="validate", description="Also ask KiCad if it accepts the file. Needs board."
    )
    timeout_seconds: Annotated[int, Field(ge=10, le=1800)] = 120


class RulesFileRecord(Record):
    path: str
    exists: bool
    revision: str | None


class ConstraintRecord(Record):
    type: str
    min: float | None
    opt: float | None
    max: float | None
    unit: Literal["mm", "ps", "deg", "none"]
    value: str | None = Field(description="For constraints that take words, such as disallow.")
    raw: str


class Span(Record):
    line_start: int
    line_end: int


class RuleRecord(Record):
    name: str
    index: int
    layer: str | None
    condition: str | None
    severity: str | None
    constraints: list[ConstraintRecord]
    managed_by: Literal["okm_layer", "okm_voltage"] | None
    span: Span


class SyntaxProblem(Record):
    line: int
    column: int
    message: str


class KiCadValidation(Record):
    ran: bool
    accepted: bool | None = None
    messages: list[str] = Field(default_factory=list[str])


class GetCustomRulesOutput(ToolOutput):
    rules_file: RulesFileRecord
    version: int | None
    rules: list[RuleRecord]
    comments_preserved: int = Field(description="Comment lines. Edits keep them.")
    syntax_errors: list[SyntaxProblem] = Field(
        description="When not empty, KiCad ignores the whole file."
    )
    kicad_validation: KiCadValidation
    unknown_constraint_types: list[str]


def _value(quantity: Quantity | None) -> float | None:
    return None if quantity is None or quantity.value is None else round(quantity.value, 9)


def _record(file: RulesFile, rule: Rule) -> RuleRecord:
    return RuleRecord(
        name=rule.name,
        index=rule.index,
        layer=rule.layer,
        condition=rule.condition,
        severity=rule.severity,
        constraints=[
            ConstraintRecord(
                type=c.type,
                min=_value(c.min),
                opt=_value(c.opt),
                max=_value(c.max),
                unit=c.unit,
                value=" ".join(c.words) or None,
                raw=c.raw,
            )
            for c in rule.constraints
        ],
        managed_by=rule.managed_by,
        span=Span(line_start=file.line_of(rule.start), line_end=file.line_of(rule.end - 1)),
    )


def _problems(file: RulesFile) -> list[SyntaxProblem]:
    return [SyntaxProblem(line=f.line, column=f.column, message=f.message) for f in file.faults]


async def get_custom_rules(args: GetCustomRulesInput, ctx: ToolContext) -> GetCustomRulesOutput:
    def invalid(message: str) -> OkmError:
        return OkmError(ErrorKind.INVALID_ARGUMENT, message, reason="one_of")

    if (args.board is None) == (args.rules_file is None):
        raise invalid("Give either board or rules_file.")
    if args.validate_ and args.board is None:
        raise invalid("validate needs board, because KiCad reads rules only with a board.")
    major = None
    if args.board is not None:
        board = board_path(ctx, args.board)
        path = board.with_suffix(".kicad_dru")
        major = BoardDoc.parse(read_bytes(board), file_revision, path=str(board)).info.major
    else:
        path = input_path(args.rules_file or "", "rules_file", ".kicad_dru", ctx.settings)
    data = read_bytes(path) if path.is_file() else None
    # Damaged text still has rules worth showing, and it is listed as a syntax error.
    text = "" if data is None else data.decode("utf-8", "replace")
    file = parse_rules(text)
    problems = _problems(file)
    if data is not None and "�" in text:
        at = text.index("�")
        column = at - text.rfind("\n", 0, at)
        message = "The file is not UTF-8 text here."
        problems.append(SyntaxProblem(line=file.line_of(at), column=column, message=message))

    validation = KiCadValidation(ran=False)
    if args.validate_ and data is not None:
        ctx.kicad.cli_runner()  # says why, when there is none
        verdict = await RulesEdit(ctx, path.with_suffix(".kicad_pcb")).ask_kicad(text)
        if verdict is not None:
            messages = list(verdict.messages)
            validation = KiCadValidation(ran=True, accepted=verdict.works, messages=messages)
    unknown = list(file.unknown_constraints)
    if major is not None and major <= 9:
        used = {c.type for rule in file.rules for c in rule.constraints}
        unknown += sorted(used & KICAD_10_CONSTRAINTS)
    return GetCustomRulesOutput(
        rules_file=RulesFileRecord(
            path=str(path),
            exists=data is not None,
            revision=None if data is None else file_revision(data),
        ),
        version=file.version,
        rules=[_record(file, rule) for rule in file.rules],
        comments_preserved=file.comments,
        syntax_errors=problems,
        kicad_validation=validation,
        unknown_constraint_types=unknown,
    )


# Writing --------------------------------------------------------------------------------------

Number = Annotated[float | None, Field(allow_inf_nan=False)]


class ConstraintInput(ToolInput):
    type: str = Field(description="Such as clearance, track_width, disallow or length.")
    min: Number = Field(None, description="In mm, degrees or a count, as the type needs.")
    opt: Number = None
    max: Number = None
    value: str | list[str] | None = Field(
        None, description="For disallow, zone_connection, assertion and min_resolved_spokes."
    )
    unit: Literal["mm", "ps"] = Field(
        "mm", description="ps makes length and skew a delay. Needs KiCad 10."
    )


class RuleInput(ToolInput):
    name: str
    condition: str | None = Field(
        None, description="KiCad expression, such as A.hasNetclass('HV'). Text in single quotes."
    )
    layer: str | None = Field(None, description="A layer of the board, or outer or inner.")
    severity: Literal["error", "warning", "ignore", "exclusion"] | None = None
    constraints: Annotated[list[ConstraintInput], Field(min_length=1)]


class Before(ToolInput):
    before: str


class After(ToolInput):
    after: str


class SetCustomRulesInput(ToolInput):
    board: BoardPath
    action: Literal["upsert", "delete", "replace_all"]
    rules: list[RuleInput] | None = None
    raw: str | None = Field(None, description="Rules as text, instead of rules.")
    names: list[str] | None = Field(None, description="For delete.")
    position: Literal["end", "start"] | Before | After = Field(
        "end", description="Where new rules go. KiCad prefers later rules."
    )
    include_managed: bool = Field(
        False, description="Also touch the rules that other tools here have generated."
    )
    dry_run: bool = Field(True, description="Return the plan without writing it.")
    validate_with_kicad: bool = Field(True, description="Let KiCad read the new file first.")
    expected_plan_revision: str | None = Field(
        None, description="The plan_revision of the dry run. Needed to write."
    )
    expected_revision: RulesRevision = None


class PlannedRule(Record):
    name: str
    action: Literal["inserted", "replaced", "deleted", "unchanged"]


class RulesPlan(Record):
    text: str
    diff: str
    rules: list[PlannedRule]


class RulesValidation(Record):
    okm_parse: Literal["ok"] | list[SyntaxProblem]
    kicad: KiCadValidation


class Overridden(Record):
    rule: str
    overridden_by: list[str]


class SetCustomRulesOutput(ToolOutput):
    plan: RulesPlan
    validation: RulesValidation
    later_rules_overriding: list[Overridden]
    plan_revision: str
    revision: str | None
    changed: bool


def _bad(field: str, message: str, reason: str, **extra: Any) -> OkmError:
    return OkmError(ErrorKind.INVALID_ARGUMENT, message, field=field, reason=reason, **extra)


def _needs_10(capability: str, what: str) -> OkmError:
    return OkmError(
        ErrorKind.UNSUPPORTED_CAPABILITY,
        f"{what} needs KiCad 10, and this board is for KiCad 9.",
        capability=capability,
        required_version="10",
        detected_version="9",
    )


def _constraint_text(c: ConstraintInput, where: str, major: int) -> str:
    kind = c.type
    if kind not in CONSTRAINT_UNITS:
        message = f"KiCad has no constraint {kind!r}."
        known = sorted(CONSTRAINT_UNITS)
        raise _bad(f"{where}.type", message, "unknown_constraint_type", known_types=known)
    if major <= 9 and kind in KICAD_10_CONSTRAINTS:
        raise _needs_10(f"constraint:{kind}", f"The constraint {kind}")
    limits = {name: v for name in ("min", "opt", "max") if (v := getattr(c, name)) is not None}
    if c.unit == "ps" and kind not in DELAY_CONSTRAINTS:
        raise _bad(f"{where}.unit", f"{kind} cannot be a delay.", "wrong_unit")
    if c.unit == "ps" and major <= 9:
        raise _needs_10("fmt_drc_delay_constraints", "A delay")
    if kind in VALUE_CONSTRAINTS:
        if limits or c.value is None:
            raise _bad(where, f"{kind} takes value, and no min, opt or max.", "wrong_limits")
        return f"(constraint {kind} {_words(c, f'{where}.value', major)})"
    if c.value is not None:
        raise _bad(f"{where}.value", f"{kind} takes no value.", "wrong_limits")
    if kind in BARE_CONSTRAINTS:
        if limits:
            raise _bad(where, f"{kind} takes no limits.", "wrong_limits")
        return f"(constraint {kind})"
    if not limits:
        raise _bad(where, f"{kind} needs min, opt or max.", "wrong_limits")
    if kind in _MIN_ONLY and set(limits) != {"min"}:
        raise _bad(where, f"KiCad uses only the min of {kind}.", "wrong_limits")
    values = list(limits.values())
    if values != sorted(values):
        raise _bad(where, f"{kind} needs min <= opt <= max.", "limits_reversed")
    if min(values) < 0 and kind not in _MAY_BE_NEGATIVE:
        raise _bad(where, f"{kind} cannot be negative.", "negative_limit")
    if kind == "via_count" and any(v != math.floor(v) for v in values):
        raise _bad(where, "via_count needs whole numbers.", "wrong_limits")
    unit = c.unit if CONSTRAINT_UNITS[kind] == "mm" else CONSTRAINT_UNITS[kind]
    texts = [limit_text(name, v, unit) for name, v in limits.items()]
    return f"(constraint {kind} {' '.join(texts)})"


def _words(c: ConstraintInput, where: str, major: int) -> str:
    words = c.value if isinstance(c.value, list) else [c.value or ""]
    if c.type == "assertion":
        if len(words) != 1:
            raise _bad(where, "An assertion is one expression.", "wrong_value")
        return quote(words[0])
    if c.type == "min_resolved_spokes":
        if len(words) != 1 or not words[0].isdigit():
            raise _bad(where, "min_resolved_spokes needs a whole number.", "wrong_value")
        return words[0]
    allowed = ZONE_CONNECTIONS if c.type == "zone_connection" else DISALLOWED
    words = [w for word in words for w in word.split()]
    if (
        not words
        or any(w not in allowed for w in words)
        or (c.type == "zone_connection" and len(words) > 1)
    ):
        raise _bad(where, f"{c.type} takes {', '.join(allowed)}.", "wrong_value")
    if major <= 9 and (new := [w for w in words if w in KICAD_10_DISALLOWED]):
        raise _needs_10(f"disallow:{new[0]}", f"disallow {new[0]}")
    return " ".join(words)


@dataclass
class _New:
    name: str
    block: str
    #: Comments that stood before the rule in ``raw``.
    lead: str = ""
    tail: str = ""


def _from_rules(args: SetCustomRulesInput, edit: RulesEdit, major: int) -> list[_New]:
    found: list[_New] = []
    for i, rule in enumerate(args.rules or ()):
        where = f"rules[{i}]"
        try:
            check_name(rule.name)
        except OkmError as exc:
            exc.fields["field"] = f"{where}.name"
            raise
        limits = [
            _constraint_text(c, f"{where}.constraints[{j}]", major)
            for j, c in enumerate(rule.constraints)
        ]
        units = {
            c.type: {d.unit for d in rule.constraints if d.type == c.type} for c in rule.constraints
        }
        if mixed := [kind for kind, seen in units.items() if len(seen) > 1]:
            raise _bad(where, f"{mixed[0]} cannot mix mm and ps.", "wrong_unit")
        layer = rule.layer
        if layer is not None and layer not in ("outer", "inner"):
            layer = edit.doc.layers.resolve(layer, field=f"{where}.layer")
        if rule.condition is not None and not rule.condition.strip():
            raise _bad(f"{where}.condition", "The condition is empty.", "empty_condition")
        block = render_rule(
            rule.name, limits, layer=layer, condition=rule.condition, severity=rule.severity
        )
        found.append(_New(rule.name, block))
    return found


def _from_raw(raw: str, major: int) -> list[_New]:
    own_version = parse_rules(raw).version is not None
    text = raw if own_version else VERSION_LINE + raw
    file = parse_rules(text)
    if file.faults:
        fault = file.faults[0]
        line = fault.line - (0 if own_version else 1)
        raise _bad(
            "raw", f"{fault.message}", "parse_failed", line=max(1, line), column=fault.column
        )
    if not file.rules:
        raise _bad("raw", "There is no rule in raw.", "nothing_to_change")
    found: list[_New] = []
    end = after_version(file)
    for rule in file.rules:
        check_name(rule.name)
        for c in rule.constraints:
            if c.type not in CONSTRAINT_UNITS:
                message = f"KiCad has no constraint {c.type!r}."
                known = sorted(CONSTRAINT_UNITS)
                raise _bad("raw", message, "unknown_constraint_type", known_types=known)
            if major <= 9 and c.type in KICAD_10_CONSTRAINTS:
                raise _needs_10(f"constraint:{c.type}", f"The constraint {c.type}")
            if major <= 9 and c.unit == "ps":
                raise _needs_10("fmt_drc_delay_constraints", "A delay")
            values = [q.value for q in (c.min, c.opt, c.max) if q and q.value is not None]
            if values != sorted(values):
                message = f"Rule {rule.name}: {c.type} needs min <= opt <= max."
                raise _bad("raw", message, "limits_reversed")
        if not rule.constraints:
            raise _bad("raw", f"Rule {rule.name} has no constraint.", "missing_constraints")
        found.append(_New(rule.name, text[rule.start : rule.end], text[end : rule.start].strip()))
        end = rule.end
    if text[end:].strip() and found:
        found[-1].tail = text[end:].strip()
    return found


def _managed(name: str) -> bool:
    return name.startswith((LAYER_PREFIX, VOLTAGE_PREFIX))


def _new_rules(args: SetCustomRulesInput, edit: RulesEdit, ctx: ToolContext) -> list[_New]:
    if args.action == "delete":
        if not args.names or args.rules is not None or args.raw is not None:
            raise _bad("names", "delete takes names, and no rules.", "wrong_for_action")
        return []
    if args.names is not None or (args.rules is None) == (args.raw is None):
        message = f"{args.action} takes either rules or raw, and no names."
        raise _bad("rules", message, "wrong_for_action")
    major = edit.doc.info.major or 10
    raw = (args.raw or "").replace("\r\n", "\n")
    new = _from_rules(args, edit, major) if args.raw is None else _from_raw(raw, major)
    if not new and args.action == "upsert":
        raise _bad("rules", "Give at least one rule.", "nothing_to_change")
    twice = [name for name, n in Counter(r.name for r in new).items() if n > 1]
    if twice:
        raise _bad("rules", f"The rule {twice[0]} is given twice.", "duplicate_name")
    for rule in parse_rules(VERSION_LINE + "\n".join(r.block for r in new)).rules:
        expressions = [rule.condition] if rule.condition is not None else []
        expressions += [c.words[0] for c in rule.constraints if c.type == "assertion" and c.words]
        for expression in expressions:
            for code, message in check_condition(expression, major):
                ctx.warn(code, f"Rule {rule.name}: {message}")
    return new


def _insert_at(args: SetCustomRulesInput, file: RulesFile) -> int | None:
    if args.position == "end":
        return None
    if args.position == "start":
        return after_version(file)
    name = args.position.before if isinstance(args.position, Before) else args.position.after
    found = file.rule(name)
    if found is None:
        raise _bad("position", f"There is no rule {name!r}.", "unknown_rule")
    return found.start if isinstance(args.position, Before) else found.end


def _refuse_managed(names: list[str]) -> None:
    raise OkmError(
        ErrorKind.PLAN_BLOCKED,
        f"Another tool here manages {', '.join(names)}. Nothing was changed.",
        reason="managed_rule",
        hint="Use set_layer_constraints or set_voltage_clearance_rules, or pass include_managed.",
        rules=names,
    )


def _plan(
    args: SetCustomRulesInput, edit: RulesEdit, new: list[_New]
) -> tuple[str, list[PlannedRule]]:
    text, file = edit.text, edit.file
    wanted = {rule.name: rule for rule in new}
    if args.action == "replace_all" and file.faults and args.include_managed:
        fresh = insert_rules(parse_rules(VERSION_LINE), [_with_lead(r) for r in new])
        return fresh, [PlannedRule(name=r.name, action="inserted") for r in new]
    file.require_usable()
    is_managed = {r.name for r in file.rules if r.managed_by} | set(filter(_managed, wanted))
    touched = list(args.names or wanted)
    if not args.include_managed and (hit := [n for n in touched if n in is_managed]):
        _refuse_managed(hit)
    counts = Counter(r.name for r in file.rules)
    if twice := [name for name in wanted if counts[name] > 1]:
        raise OkmError(
            ErrorKind.PLAN_BLOCKED,
            f"The file holds several rules named {twice[0]}. Nothing was changed.",
            reason="duplicate_rule_name",
            hint="Delete the name first; that removes all of them.",
        )

    done: dict[str, PlannedRule] = {}

    def note(name: str, action: Literal["inserted", "replaced", "deleted", "unchanged"]) -> None:
        done[name] = PlannedRule(name=name, action=action)

    if args.action == "delete":
        doomed = set(args.names or ())
        for name in args.names or ():
            note(name, "unchanged")
    elif args.action == "replace_all":
        keep = wanted.keys() | (set[str]() if args.include_managed else is_managed)
        doomed = {r.name for r in file.rules if r.name not in keep}
    else:
        doomed = set[str]()
    for rule in reversed(file.rules):  # from the end, so that earlier places stay right
        here = parse_rules(text)
        if rule.name in doomed:
            text = remove_rule(here, here.rules[rule.index])
            note(rule.name, "deleted")
        elif rule.name in wanted:
            block = wanted[rule.name].block
            same = file.text[rule.start : rule.end].replace("\r\n", "\n") == block
            note(rule.name, "unchanged" if same else "replaced")
            if not same:
                text = replace_rule(here, here.rules[rule.index], block)
    fresh_rules = [rule for rule in new if rule.name not in done]
    if fresh_rules:
        here = parse_rules(with_version(text))
        text = insert_rules(here, [_with_lead(r) for r in fresh_rules], _insert_at(args, here))
        for rule in fresh_rules:
            note(rule.name, "inserted")
    return text, list(done.values())


def _with_lead(rule: _New) -> str:
    return "\n".join(part for part in (rule.lead, rule.block, rule.tail) if part)


async def set_custom_rules(args: SetCustomRulesInput, ctx: ToolContext) -> SetCustomRulesOutput:
    if args.dry_run:
        edit = RulesEdit(ctx, board_path(ctx, args.board))
    else:
        if args.expected_plan_revision is None:
            message = "Writing needs the plan_revision of a dry run."
            raise _bad("expected_plan_revision", message, "plan_revision_required")
        edit = await RulesEdit.open(ctx, args.board, args.expected_revision)
    new = _new_rules(args, edit, ctx)
    text, rules = _plan(args, edit, new)
    inserted = {r.name for r in rules if r.action == "inserted"}
    if any((r.lead or r.tail) and r.name not in inserted for r in new):
        message = "Comments around a rule that was there already were not taken from raw."
        ctx.warn("raw_comments_dropped", message)
    inputs = args.model_dump(
        exclude={"dry_run", "expected_plan_revision", "expected_revision", "validate_with_kicad"}
    )
    files = {str(edit.board): edit.doc.revision, str(edit.path): edit.revision or ""}
    plan = plan_revision("set_custom_rules", inputs, files, text)
    if not args.dry_run and args.expected_plan_revision != plan:
        raise OkmError(
            ErrorKind.STALE_TARGET,
            "The files or the arguments are not those of the dry run. Nothing was changed.",
            reason="plan_revision_mismatch",
            hint="Run the dry run again.",
            expected_revision=args.expected_plan_revision,
            current_revision=plan,
        )
    after = parse_rules(text)
    problems = _problems(after)
    kicad = KiCadValidation(ran=False)
    changed = text != edit.text
    if args.validate_with_kicad and changed:
        verdict = await edit.ask_kicad(text)
        if verdict is None:
            ctx.warn(
                "rules_unconfirmed",
                "kicad-cli was not found, so nothing proves that KiCad accepts the rules file.",
            )
        else:
            if not verdict.works and not args.dry_run:
                raise rejected(verdict)
            messages = list(verdict.messages)
            kicad = KiCadValidation(ran=True, accepted=verdict.works, messages=messages)
    if problems and not args.dry_run:
        after.require_usable()
    revision = edit.revision if args.dry_run or not changed else edit.save(text)
    old, now = (t.replace("\r\n", "\n").splitlines(keepends=True) for t in (edit.text, text))
    name = edit.path.name
    return SetCustomRulesOutput(
        plan=RulesPlan(
            text=text,
            diff="".join(difflib.unified_diff(old, now, f"a/{name}", f"b/{name}")),
            rules=rules,
        ),
        validation=RulesValidation(okm_parse=problems or "ok", kicad=kicad),
        later_rules_overriding=[
            Overridden(rule=rule.name, overridden_by=names)
            for rule in after.rules
            if rule.name in {r.name for r in new} and (names := overriders(after, rule))
        ],
        plan_revision=plan,
        revision=revision,
        changed=changed and not args.dry_run,
    )
