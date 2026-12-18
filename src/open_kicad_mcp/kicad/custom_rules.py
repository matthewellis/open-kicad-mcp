# SPDX-License-Identifier: Apache-2.0
"""Custom design rules, the ``.kicad_dru`` file beside a board (A-VER-10, A-INV-VER-03).

The file is not one S-expression: it holds a version, rules and comments side by side. So it is
kept as text, and :func:`parse_rules` finds the span of every rule. An edit replaces one span, and
every other byte, comments included, stays as it was.

KiCad skips a whole file that it cannot read and says nothing, so this parser is at least as
strict as KiCad. What it accepts was checked with kicad-cli 9.0.6 and 10.0.6:

* a comment needs a line of its own, strings stay on one line and only ``"`` quotes them;
* lengths need a unit, while counts and track angles must not have one;
* ``||`` binds tighter than ``&&``, although KiCad's manual says they are equal.
"""

from __future__ import annotations

import re
from collections.abc import Iterator, Sequence
from dataclasses import dataclass, field
from typing import Literal

from ..errors import ErrorKind, OkmError
from .sexpr import format_number, quote, unquote

Unit = Literal["mm", "ps", "deg", "none"]

VERSION_LINE = "(version 1)\n"
LAYER_PREFIX = "okm_layer_"
VOLTAGE_PREFIX = "okm_hv_"
VOLTAGE_BEGIN = "# --- open-kicad-mcp voltage clearance rules: begin ---"
VOLTAGE_END = "# --- open-kicad-mcp voltage clearance rules: end ---"

_TOKEN = re.compile(r'[ \t\r\n]*(?:(\()|(\))|("(?:[^"\\\n]|\\[^\n])*")|([^ \t\r\n()"]+))')
_VALUE = re.compile(r"([-+]?(?:\d+\.?\d*|\.\d+))\s*(mm|mil|in|ps|deg)?")
_MM = {"mm": 1.0, "mil": 0.0254, "in": 25.4}
_CLAUSES = ("layer", "condition", "severity", "constraint")
SEVERITIES = ("error", "warning", "ignore", "exclusion")
_BAD_NAME = re.compile(r'["\\\n\r]')

#: The unit of each constraint's numbers.
CONSTRAINT_UNITS: dict[str, Unit] = {
    **dict.fromkeys(
        (
            "annular_width",
            "clearance",
            "connection_width",
            "courtyard_clearance",
            "creepage",
            "diff_pair_gap",
            "diff_pair_uncoupled",
            "edge_clearance",
            "hole_clearance",
            "hole_size",
            "hole_to_hole",
            "length",
            "mechanical_clearance",
            "mechanical_hole_clearance",
            "physical_clearance",
            "physical_hole_clearance",
            "silk_clearance",
            "skew",
            "solder_mask_expansion",
            "solder_paste_abs_margin",
            "solder_paste_rel_margin",
            "text_height",
            "text_thickness",
            "thermal_relief_gap",
            "thermal_spoke_width",
            "track_segment_length",
            "track_width",
            "via_diameter",
        ),
        "mm",
    ),
    "track_angle": "deg",
    "via_count": "none",
    "min_resolved_spokes": "none",
    "assertion": "none",
    "bridged_mask": "none",
    "disallow": "none",
    "via_dangling": "none",
    "zone_connection": "none",
}
#: Constraints that take words instead of min, opt and max.
VALUE_CONSTRAINTS = frozenset({"min_resolved_spokes", "assertion", "disallow", "zone_connection"})
BARE_CONSTRAINTS = frozenset({"bridged_mask", "via_dangling"})
#: Constraints whose values may also be delays, from KiCad 10 on.
DELAY_CONSTRAINTS = frozenset({"length", "skew"})
KICAD_10_CONSTRAINTS = BARE_CONSTRAINTS | {
    "solder_mask_expansion",
    "solder_paste_abs_margin",
    "solder_paste_rel_margin",
}
KICAD_10_DISALLOWED = ("through_via", "blind_via")
DISALLOWED = (
    *("track", "via", "micro_via", "buried_via", "pad", "zone", "text", "graphic", "hole"),
    "footprint",
    *KICAD_10_DISALLOWED,
)
ZONE_CONNECTIONS = ("solid", "thermal_reliefs", "none")

#: The functions in KiCad's manual. KiCad ignores their case.
FUNCTIONS = frozenset(
    {
        "enclosedbyarea",
        "existsonlayer",
        "fromto",
        "getfield",
        "hascomponentclass",
        "hasexactnetclass",
        "hasnetclass",
        "indiffpair",
        "insidearea",
        "insidebackcourtyard",
        "insidecourtyard",
        "insidefrontcourtyard",
        "intersectsarea",
        "intersectsbackcourtyard",
        "intersectscourtyard",
        "intersectsfrontcourtyard",
        "isblindburiedvia",
        "iscoupleddiffpair",
        "ismicrovia",
        "isplated",
        "memberof",
        "memberoffootprint",
        "memberofgroup",
        "memberofsheet",
        "memberofsheetorchildren",
    }
)
KICAD_10_FUNCTIONS = frozenset({"isblindvia", "isburiedvia"})


# Reading ----------------------------------------------------------------------------------------


@dataclass(frozen=True)
class Fault:
    line: int
    column: int
    message: str


@dataclass(frozen=True)
class Quantity:
    """``value`` is in mm, ps or degrees; None when it is an expression or a text variable."""

    value: float | None
    unit: Unit


@dataclass(frozen=True)
class Constraint:
    type: str
    raw: str
    min: Quantity | None = None
    opt: Quantity | None = None
    max: Quantity | None = None
    words: tuple[str, ...] = ()

    @property
    def unit(self) -> Unit:
        given = self.min or self.opt or self.max
        return given.unit if given else "none"


@dataclass
class Rule:
    name: str
    index: int
    start: int
    end: int
    layer: str | None = None
    condition: str | None = None
    severity: str | None = None
    constraints: list[Constraint] = field(default_factory=list[Constraint])
    managed_by: Literal["okm_layer", "okm_voltage"] | None = None

    def constrains(self, kind: str) -> bool:
        return any(c.type == kind for c in self.constraints)


@dataclass
class RulesFile:
    """The rules of one file. ``faults`` is not empty when KiCad would skip the file."""

    text: str
    version: int | None = None
    rules: list[Rule] = field(default_factory=list[Rule])
    comments: int = 0
    faults: list[Fault] = field(default_factory=list[Fault])
    unknown_constraints: list[str] = field(default_factory=list[str])

    def rule(self, name: str) -> Rule | None:
        return next((r for r in self.rules if r.name == name), None)

    def line_of(self, offset: int) -> int:
        return self.text.count("\n", 0, offset) + 1

    def require_usable(self) -> None:
        """Raise ``plan_blocked`` for a file that KiCad would skip."""
        if self.faults:
            fault = self.faults[0]
            raise OkmError(
                ErrorKind.PLAN_BLOCKED,
                f"KiCad would ignore the existing rules file: {fault.message} "
                f"(line {fault.line}, column {fault.column}). Nothing was changed.",
                reason="rules_file_unparseable",
                hint="Repair the file first, or write it anew with set_custom_rules: replace_all "
                "and include_managed.",
                line=fault.line,
                column=fault.column,
            )

    def in_force(self) -> bool:
        """Whether there is anything in the file that a check could miss."""
        return bool(self.rules or self.faults)


@dataclass
class _Form:
    start: int
    end: int = 0
    items: list[_Form | _Word] = field(default_factory=list["_Form | _Word"])

    @property
    def head(self) -> str:
        first = self.items[0] if self.items else None
        return first.value if isinstance(first, _Word) else ""


@dataclass(frozen=True)
class _Word:
    raw: str
    start: int

    @property
    def value(self) -> str:
        return unquote(self.raw)


class _BrokenError(Exception):
    def __init__(self, offset: int, message: str) -> None:
        super().__init__(message)
        self.offset = offset


def parse_rules(text: str) -> RulesFile:
    """Read a rules file. Rules before the first fault stay usable."""
    file = RulesFile(text)
    if not text.strip():
        return file
    try:
        for form in _forms(file):
            _add_form(file, form)
        if file.version is None and file.text.strip() and not _only_comments(text):
            raise _BrokenError(0, "The file must start with (version 1).")
    except _BrokenError as exc:
        line = file.line_of(exc.offset)
        column = exc.offset - text.rfind("\n", 0, exc.offset)
        file.faults.append(Fault(line, column, str(exc)))
    _mark_managed(file)
    return file


def _only_comments(text: str) -> bool:
    return all(not (s := line.strip()) or s.startswith("#") for line in text.splitlines())


def _forms(file: RulesFile) -> Iterator[_Form]:
    """The top-level forms in order. Raises at the first place that KiCad cannot read."""
    text = file.text
    open_forms: list[_Form] = []
    pos = 0
    while True:
        # Comments first: KiCad knows them only at the start of a line.
        while blank := re.compile(r"[ \t\r\n]*").match(text, pos):
            at = blank.end()
            if at < len(text) and text[at] == "#" and not text[:at].rpartition("\n")[2].strip():
                file.comments += 1
                end = text.find("\n", at)
                pos = len(text) if end < 0 else end
                continue
            break
        match = _TOKEN.match(text, pos)
        if match is None:
            rest = len(text) - len(text[pos:].lstrip())
            if rest < len(text):
                raise _BrokenError(rest, "This string has no end on its line.")
            if open_forms:
                form = open_forms[0]
                raise _BrokenError(form.start, f"({form.head} ...) is never closed.")
            return
        kind, start = match.lastindex or 0, match.start(match.lastindex or 0)
        pos = match.end()
        if kind == 1:
            open_forms.append(_Form(start))
        elif not open_forms:
            what = "This ')' closes nothing." if kind == 2 else "Only (...) forms belong here."
            if match[0].strip().startswith("#"):
                what = "A comment needs a line of its own."
            raise _BrokenError(start, what)
        elif kind == 2:
            form = open_forms.pop()
            form.end = pos
            if open_forms:
                if form.head == "rule":
                    outer = open_forms[0]
                    raise _BrokenError(outer.start, f"({outer.head} ...) is never closed.")
                open_forms[-1].items.append(form)
            else:
                yield form
        else:
            raw = match[kind]
            if raw.startswith("#"):
                raise _BrokenError(start, "A comment needs a line of its own.")
            if raw.startswith("'"):
                raise _BrokenError(start, 'KiCad quotes strings with " only.')
            open_forms[-1].items.append(_Word(raw, start))


def _add_form(file: RulesFile, form: _Form) -> None:
    if file.version is None:
        number = form.items[1] if form.head == "version" and len(form.items) == 2 else None
        if not isinstance(number, _Word) or not number.value.isdigit():
            raise _BrokenError(form.start, "The file must start with (version 1).")
        file.version = int(number.value)
        return
    if form.head != "rule":
        raise _BrokenError(form.start, f"KiCad knows no ({form.head} ...) here, only rules.")
    if len(form.items) < 2 or not isinstance(form.items[1], _Word):
        raise _BrokenError(form.start, "This rule has no name.")
    rule = Rule(form.items[1].value, len(file.rules), form.start, form.end)
    for item in form.items[2:]:
        if isinstance(item, _Word) or item.head not in _CLAUSES:
            word = item.value if isinstance(item, _Word) else f"({item.head} ...)"
            raise _BrokenError(item.start, f"KiCad knows no {word} in a rule.")
        if item.head == "constraint":
            constraint = _constraint(file.text, item)
            rule.constraints.append(constraint)
            if constraint.type not in {*CONSTRAINT_UNITS, *file.unknown_constraints}:
                file.unknown_constraints.append(constraint.type)
            continue
        value = item.items[1] if len(item.items) == 2 else None
        if not isinstance(value, _Word):
            raise _BrokenError(item.start, f"({item.head} ...) takes one value.")
        if item.head == "layer" and rule.layer is not None:
            raise _BrokenError(item.start, "A rule can have only one layer.")
        if item.head == "severity" and value.value not in SEVERITIES:
            raise _BrokenError(value.start, f"The severity must be one of {', '.join(SEVERITIES)}.")
        setattr(rule, item.head, value.value)
    file.rules.append(rule)


def _constraint(text: str, form: _Form) -> Constraint:
    if len(form.items) < 2 or not isinstance(form.items[1], _Word):
        raise _BrokenError(form.start, "This constraint has no type.")
    kind = form.items[1].value
    limits: dict[str, Quantity] = {}
    words: list[str] = []
    for item in form.items[2:]:
        if isinstance(item, _Word):
            words.append(item.value)
        elif item.head in ("min", "opt", "max"):
            limits[item.head] = _quantity(text, item, kind)
        else:
            words.append(text[item.start : item.end])
    return Constraint(
        kind,
        text[form.start : form.end],
        limits.get("min"),
        limits.get("opt"),
        limits.get("max"),
        tuple(words),
    )


def _quantity(text: str, form: _Form, kind: str) -> Quantity:
    words = " ".join(i.value for i in form.items[1:] if isinstance(i, _Word))
    expected = CONSTRAINT_UNITS.get(kind, "mm")
    match = _VALUE.fullmatch(words)
    if match is None:
        if not words:
            raise _BrokenError(form.start, f"({form.head} ...) has no value.")
        return Quantity(None, expected)
    number, unit = float(match[1]), match[2]
    if unit in _MM:
        return Quantity(number * _MM[unit], "mm")
    if unit == "ps":
        return Quantity(number, "ps")
    # KiCad takes a negative number without a unit, as "any overlap is fine".
    if expected == "mm" and unit is None and kind in CONSTRAINT_UNITS and not words.startswith("-"):
        raise _BrokenError(form.start, f"{words} needs a unit, such as {words}mm.")
    if unit == "deg" and expected != "deg":  # KiCad accepts this, but it means nothing
        return Quantity(None, expected)
    return Quantity(number, expected)


def _mark_managed(file: RulesFile) -> None:
    try:
        block = voltage_block(file.text)
    except OkmError:  # no end marker, so nobody knows which rules belong to the block
        block = None
    for rule in file.rules:
        if rule.name.startswith(LAYER_PREFIX):
            rule.managed_by = "okm_layer"
        elif block and block[0] <= rule.start < block[1]:
            rule.managed_by = "okm_voltage"


# Conditions -------------------------------------------------------------------------------------

_CONDITION_TOKEN = re.compile(
    r"\s*(?:'[^']*'|([A-Za-z_]\w*)\s*(\()?|([()])|(&&|\|\||.))", re.DOTALL
)


def check_condition(text: str, major: int | None = None) -> list[tuple[str, str]]:
    """Doubts about an expression, as (code, message). Raises when KiCad cannot read it."""
    depth, pos = 0, 0
    found: list[tuple[str, str]] = []
    operators: dict[int, set[str]] = {}
    if '"' in text:
        raise _bad("double_quote", "Use single quotes for text inside an expression.")
    if text.count("'") % 2:
        raise _bad("unbalanced_quotes", "A single quote in the expression is not closed.")
    known = FUNCTIONS if major == 9 else FUNCTIONS | KICAD_10_FUNCTIONS
    while match := _CONDITION_TOKEN.match(text, pos):
        pos = match.end()
        word, call, bracket, operator = match.groups()
        if call and word.lower() not in known:
            message = f"{word}() is not in KiCad's manual. KiCad may skip the rule or the file."
            found.append(("unknown_function", message))
        if call or bracket == "(":
            depth += 1
        elif bracket == ")":
            operators.pop(depth, None)
            depth -= 1
            if depth < 0:
                break
        elif operator in ("&&", "||"):
            operators.setdefault(depth, set()).add(operator)
            if len(operators[depth]) == 2 and all(code != "mixed_operators" for code, _ in found):
                message = "KiCad evaluates || before &&. Add parentheses to say what you mean."
                found.append(("mixed_operators", message))
    if depth:
        raise _bad("unbalanced_parentheses", "The parentheses in the expression do not match.")
    return found


def _bad(reason: str, message: str) -> OkmError:
    return OkmError(ErrorKind.INVALID_ARGUMENT, message, reason=reason)


# Writing ----------------------------------------------------------------------------------------


def check_name(name: str, what: str = "rule name") -> str:
    if not name.strip() or _BAD_NAME.search(name):
        raise _bad("bad_name", f"A {what} must not be empty or hold quotes, backslashes or lines.")
    return name


def limit_text(head: str, value: float, unit: Unit) -> str:
    # KiCad wants no unit on an angle.
    return f"({head} {format_number(value)}{unit if unit in ('mm', 'ps') else ''})"


def render_rule(
    name: str,
    constraints: Sequence[str],
    *,
    layer: str | None = None,
    condition: str | None = None,
    severity: str | None = None,
) -> str:
    """One rule as text, without a line end. ``constraints`` are ready-made clauses."""
    lines = [f"(rule {quote(check_name(name))}"]
    if layer is not None:
        lines.append(f"  (layer {quote(layer)})")
    if condition is not None:
        lines.append(f"  (condition {quote(condition)})")
    if severity is not None:
        lines.append(f"  (severity {severity})")
    return "\n".join([*lines, *(f"  {c}" for c in constraints), ")"])


def _newline(text: str) -> str:
    return "\r\n" if "\r\n" in text else "\n"


def with_version(text: str) -> str:
    """The text, started with a version when it holds nothing but comments."""
    if not text.strip():
        return VERSION_LINE
    if parse_rules(text).version is None and _only_comments(text):
        return text.rstrip() + _newline(text) + VERSION_LINE
    return text


def replace_rule(file: RulesFile, rule: Rule, block: str) -> str:
    block = block.replace("\n", _newline(file.text))
    return file.text[: rule.start] + block + file.text[rule.end :]


def remove_rule(file: RulesFile, rule: Rule) -> str:
    """Cut a rule with its line end and one blank line after it."""
    end = rule.end
    if blank := re.compile(r"[ \t]*(?:\r?\n|\Z)(?:[ \t]*\r?\n)?").match(file.text, end):
        end = blank.end()
    before, after = file.text[: rule.start], file.text[end:]
    if not after.strip():  # the last rule: drop the blank line that set it apart
        return before.rstrip() + _newline(file.text) + after
    return before + after


def insert_rules(file: RulesFile, blocks: Sequence[str], at: int | None = None) -> str:
    """Put rules at an offset between two rules, or at the end, with blank lines around them."""
    if not blocks:
        return file.text
    line = _newline(file.text)
    body = "\n\n".join(blocks).replace("\n", line)
    if at is None:
        # Rules must stay before the voltage block, which is always last.
        block = voltage_block(file.text)
        at = block[0] if block else len(file.text)
    before, after = file.text[:at].rstrip(), file.text[at:]
    return before + line * 2 + body + line + (line + after.lstrip("\r\n") if after.strip() else "")


def after_version(file: RulesFile) -> int:
    """The offset just after the version form."""
    match = re.compile(r"^[ \t]*\(\s*version\s+\d+\s*\)", re.MULTILINE).search(file.text)
    return match.end() if match else 0


def voltage_block(text: str) -> tuple[int, int] | None:
    """The span of the managed block, markers included."""
    start = text.find(VOLTAGE_BEGIN)
    if start < 0:
        return None
    end = text.find(VOLTAGE_END, start)
    if end < 0:
        raise OkmError(
            ErrorKind.PLAN_BLOCKED,
            "The voltage rules in this file have a begin marker but no end marker.",
            reason="managed_block_unterminated",
            hint="Put the end marker back, or delete the block by hand.",
            line=text.count("\n", 0, start) + 1,
        )
    return start, end + len(VOLTAGE_END)


def set_voltage_block(text: str, body: str) -> str:
    """Put the managed block at the end, in place of an earlier one."""
    line = _newline(text)
    if block := voltage_block(text):
        kept = text[: block[0]].rstrip() + line * 2 + text[block[1] :].strip()
    else:
        kept = text
    block_text = f"{VOLTAGE_BEGIN}\n{body}\n{VOLTAGE_END}\n".replace("\n", line)
    return kept.rstrip() + line * 2 + block_text


def overriders(file: RulesFile, rule: Rule) -> list[str]:
    """Later rules that limit the same things and may win, because KiCad takes the last match."""
    kinds = {c.type for c in rule.constraints}
    return [
        later.name
        for later in file.rules[rule.index + 1 :]
        if any(later.constrains(kind) for kind in kinds) and layers_meet(rule.layer, later.layer)
    ]


def layers_meet(a: str | None, b: str | None) -> bool:
    if a is None or b is None or a == b:
        return True
    for group, name in ((a, b), (b, a)):
        if group == "outer" and name in ("F.Cu", "B.Cu"):
            return True
        if group == "inner" and re.fullmatch(r"In\d+\.Cu", name):
            return True
    # Custom layer names and wildcards are not resolved here, so they count as meeting.
    plain = re.compile(r"(F|B|In\d+)\.Cu|outer|inner")
    return not (plain.fullmatch(a) and plain.fullmatch(b))
