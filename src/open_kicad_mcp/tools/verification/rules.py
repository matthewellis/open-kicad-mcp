# SPDX-License-Identifier: Apache-2.0
"""Generated custom rules: limits per layer (A-VER-10) and spacing by voltage (A-VER-11)."""

from __future__ import annotations

import re
from itertools import combinations, pairwise
from typing import Annotated, Literal

from pydantic import Field

from open_kicad_mcp.errors import ErrorKind, OkmError
from open_kicad_mcp.kicad.board import board_path
from open_kicad_mcp.kicad.board.schemas import BoardPath
from open_kicad_mcp.kicad.cli import CliProbe
from open_kicad_mcp.kicad.custom_rules import (
    LAYER_PREFIX,
    VOLTAGE_PREFIX,
    insert_rules,
    layers_meet,
    limit_text,
    parse_rules,
    remove_rule,
    render_rule,
    replace_rule,
    set_voltage_block,
    with_version,
)
from open_kicad_mcp.kicad.netclasses import DEFAULT, NetClasses
from open_kicad_mcp.kicad.sexpr import format_number
from open_kicad_mcp.server import ToolContext
from open_kicad_mcp.toolsets import Record, ToolInput, ToolOutput

from .common import need_kind
from .rules_file import RulesEdit

RulesRevision = Annotated[
    str | None, Field(description="Refuse when the .kicad_dru has another revision.")
]
Limit = Annotated[float | None, Field(ge=0, allow_inf_nan=False)]
Mm = Annotated[float, Field(ge=0, allow_inf_nan=False)]
Volts = Annotated[float, Field(allow_inf_nan=False)]

_LAYER_KINDS = {
    "min_clearance": "clearance",
    "min_track_width": "track_width",
    "min_via_diameter": "via_diameter",
    "min_hole_size": "hole_size",
}


# Limits per layer -----------------------------------------------------------------------------


class SetLayerConstraintsInput(ToolInput):
    """Null removes the rule of that kind. A kind that is not given stays as it is."""

    board: BoardPath
    layer: str = Field(description="A copper layer of the board.")
    min_clearance: Limit = Field(None, description="In mm. Null removes this limit.")
    min_track_width: Limit = None
    min_via_diameter: Limit = None
    min_hole_size: Limit = Field(None, description="Drills of vias and of pads on this layer.")
    expected_revision: RulesRevision = None


class LayerRule(Record):
    name: str
    kind: str
    min: float | None
    action: Literal["inserted", "replaced", "removed", "unchanged"]


class SetLayerConstraintsOutput(ToolOutput):
    rules_file: str
    layer: str
    rules: list[LayerRule]
    later_rules: list[str] = Field(
        description="Rules further down that limit the same things. KiCad prefers later rules."
    )
    revision: str | None
    changed: bool


async def set_layer_constraints(
    args: SetLayerConstraintsInput, ctx: ToolContext
) -> SetLayerConstraintsOutput:
    given = {k: getattr(args, k) for k in _LAYER_KINDS if k in args.model_fields_set}
    need_kind(bool(given), "Give at least one limit.")
    if re.search(r'["\\()\r\n]', args.layer):
        raise OkmError(
            ErrorKind.INVALID_ARGUMENT,
            "A layer name cannot hold quotes, backslashes, parentheses or line breaks.",
            field="layer",
            reason="bad_name",
        )
    edit = await RulesEdit.open(ctx, args.board, args.expected_revision)
    layer = edit.doc.layers.resolve(args.layer, allowed=lambda name: name.endswith(".Cu"))
    edit.file.require_usable()

    text, rules = edit.text, list[LayerRule]()
    for field_name, value in given.items():
        kind = _LAYER_KINDS[field_name]
        name = f"{LAYER_PREFIX}{layer}_{kind}"
        file = parse_rules(text)
        old = file.rule(name)
        action: Literal["inserted", "replaced", "removed", "unchanged"] = "unchanged"
        if value is None:
            if old is not None:
                text, action = remove_rule(file, old), "removed"
        else:
            limit = f"(constraint {kind} {limit_text('min', value, 'mm')})"
            if kind == "via_diameter":
                # KiCad 10.0.9 measures a via's diameter on its first layer only, so a layer
                # clause for any other layer never applies. This holds on every release.
                condition = f"A.existsOnLayer('{layer}')"
                block = render_rule(name, [limit], condition=condition)
            else:
                block = render_rule(name, [limit], layer=layer)
            if old is None:
                base = parse_rules(with_version(text))
                text, action = insert_rules(base, [block]), "inserted"
            elif file.text[old.start : old.end].replace("\r\n", "\n") != block:
                text, action = replace_rule(file, old, block), "replaced"
        rules.append(LayerRule(name=name, kind=kind, min=value, action=action))

    if text != edit.text:
        await edit.check(text)
    revision = edit.save(text) if text != edit.text else edit.revision
    file = parse_rules(text)
    later: dict[str, None] = {}
    for rule in rules:
        if (mine := file.rule(rule.name)) is not None:
            for other in file.rules[mine.index + 1 :]:
                own = other.name.startswith(f"{LAYER_PREFIX}{layer}_")
                if not own and other.constrains(rule.kind) and layers_meet(layer, other.layer):
                    later[other.name] = None
    return SetLayerConstraintsOutput(
        rules_file=str(edit.path),
        layer=layer,
        rules=rules,
        later_rules=list(later),
        revision=revision,
        changed=text != edit.text,
    )


# Spacing by voltage ---------------------------------------------------------------------------


class VoltageClass(ToolInput):
    name: str
    voltage: Volts | Annotated[list[Volts], Field(min_length=2, max_length=2)] = Field(
        description="In V against one shared reference; or [lowest, highest]."
    )


class SpacingRow(ToolInput):
    up_to: Mm = Field(description="Highest working voltage of this row, in V.")
    clearance: Mm
    creepage: Mm | None = None


class VoltagePair(ToolInput):
    a: str
    b: str
    voltage: Mm = Field(description="Working voltage between the two classes, in V.")


class SetVoltageClearanceRulesInput(ToolInput):
    board: BoardPath
    classes: Annotated[list[VoltageClass], Field(min_length=1)]
    spacing: Annotated[list[SpacingRow], Field(min_length=1)]
    pairs: list[VoltagePair] = Field(default_factory=list[VoltagePair])
    other_nets_voltage: Volts | Annotated[list[Volts], Field(min_length=2, max_length=2)] | None = (
        Field(0, description="Of all nets in no listed class. Null: no rules against those.")
    )
    exclude_unconnected_nets: bool = Field(
        False, description="Leave KiCad's unconnected-* nets out of the rules for other nets."
    )
    dry_run: bool = Field(False, description="Return the rules without writing them.")
    expected_revision: RulesRevision = None


class VoltageRule(Record):
    a: str
    b: str
    voltage: float
    voltage_source: Literal["difference", "pair", "other_nets"]
    clearance: float
    creepage: float | None
    rule_name: str


class SetVoltageClearanceRulesOutput(ToolOutput):
    rules: list[VoltageRule]
    rules_text: str | None = None
    rules_file: str
    revision: str | None
    changed: bool


def _bad(field: str, message: str, reason: str) -> OkmError:
    return OkmError(ErrorKind.INVALID_ARGUMENT, message, field=field, reason=reason)


def _range(value: float | list[float], field: str) -> tuple[float, float]:
    low, high = value if isinstance(value, list) else (value, value)
    if low > high:
        raise _bad(field, f"{field} must be [lowest, highest].", "range_reversed")
    return low, high


def _spacing(rows: list[SpacingRow]) -> list[SpacingRow]:
    table = sorted(rows, key=lambda r: r.up_to)
    for low, high in pairwise(table):
        at = f"{format_number(high.up_to)} V"
        if low.up_to == high.up_to:
            raise _bad("spacing", f"Two rows end at {at}.", "duplicate_up_to")
        if low.creepage is not None and high.creepage is None:
            raise _bad("spacing", f"The row for {at} has no creepage.", "creepage_dropped")
        if high.clearance < low.clearance or (high.creepage or 0) < (low.creepage or 0):
            raise _bad("spacing", f"The spacing falls at {at}.", "spacing_falls")
    return table


def plan_voltage_rules(args: SetVoltageClearanceRulesInput) -> list[VoltageRule]:
    """The working voltage and the spacing of every pair (A-VER-11)."""
    levels: dict[str, tuple[float, float]] = {}
    for i, entry in enumerate(args.classes):
        where = f"classes[{i}]"
        if not entry.name.strip() or re.search(r"[\"'\\()*?\r\n]", entry.name):
            message = "A class name in a rule cannot hold quotes, backslashes, parentheses, "
            raise _bad(f"{where}.name", message + "* or ?.", "bad_name")
        if entry.name.lower() in {name.lower() for name in levels}:
            raise _bad(f"{where}.name", f"{entry.name} is listed twice.", "duplicate_class")
        levels[entry.name] = _range(entry.voltage, f"{where}.voltage")
    table = _spacing(args.spacing)
    explicit: dict[frozenset[str], float] = {}
    for i, pair in enumerate(args.pairs):
        key = frozenset({pair.a, pair.b})
        if len(key) < 2 or not key <= levels.keys():
            raise _bad(f"pairs[{i}]", "A pair needs two different listed classes.", "bad_pair")
        if key in explicit:
            raise _bad(f"pairs[{i}]", "This pair is listed twice.", "duplicate_pair")
        explicit[key] = pair.voltage

    rules: list[VoltageRule] = []

    def add(a: str, b: str, volts: float, source: Literal["difference", "pair", "other_nets"]):
        row = next((r for r in table if r.up_to >= volts), None)
        if row is None:
            message = f"{a} against {b} is {format_number(volts)} V, above the last row."
            raise _bad("spacing", message, "voltage_above_table")
        name = f"{VOLTAGE_PREFIX}{len(rules) + 1}_{a}_{b}".replace("(other nets)", "other")
        rules.append(
            VoltageRule(
                a=a,
                b=b,
                voltage=volts,
                voltage_source=source,
                clearance=row.clearance,
                creepage=row.creepage,
                rule_name=name,
            )
        )

    def between(a: tuple[float, float], b: tuple[float, float]) -> float:
        return max(abs(a[1] - b[0]), abs(b[1] - a[0]))

    if args.other_nets_voltage is not None:
        others = _range(args.other_nets_voltage, "other_nets_voltage")
        for name, level in levels.items():
            add(name, "(other nets)", between(level, others), "other_nets")
    for a, b in combinations(levels, 2):
        given = explicit.get(frozenset({a, b}))
        if given is None:
            add(a, b, between(levels[a], levels[b]), "difference")
        else:
            add(a, b, given, "pair")
    return rules


def _render(rule: VoltageRule, classes: list[str], skip_unconnected: bool) -> str:
    def has(item: str, name: str) -> str:
        return f"{item}.hasNetclass('{name}')"

    if rule.voltage_source == "other_nets":
        terms = [has("A", rule.a), *(f"!{has('B', name)}" for name in classes)]
        if skip_unconnected:
            terms.append("B.NetName != 'unconnected-*'")
    else:
        terms = [has("A", rule.a), has("B", rule.b)]
    limits = [f"(constraint clearance {limit_text('min', rule.clearance, 'mm')})"]
    if rule.creepage is not None:
        limits.append(f"(constraint creepage {limit_text('min', rule.creepage, 'mm')})")
    source = {"difference": "difference", "pair": "given", "other_nets": "difference"}
    volts = format_number(rule.voltage)
    comment = f"# {rule.a} - {rule.b}: {volts} V ({source[rule.voltage_source]})"
    return f"{comment}\n{render_rule(rule.rule_name, limits, condition=' && '.join(terms))}"


async def set_voltage_clearance_rules(
    args: SetVoltageClearanceRulesInput, ctx: ToolContext
) -> SetVoltageClearanceRulesOutput:
    rules = plan_voltage_rules(args)
    if args.dry_run:
        edit = RulesEdit(ctx, board_path(ctx, args.board))
    else:
        edit = await RulesEdit.open(ctx, args.board, args.expected_revision)
    program = ctx.kicad.cli().path
    if program is not None and (major := await CliProbe(program).major()) < 9:
        raise OkmError(
            ErrorKind.UNSUPPORTED_CAPABILITY,
            f"kicad-cli {major} cannot check creepage or net classes in custom rules.",
            capability="creepage_rules",
            required_version="9",
            detected_version=str(major),
        )
    names = [entry.name for entry in args.classes]
    body = "\n\n".join(_render(r, names, args.exclude_unconnected_nets) for r in rules)
    edit.file.require_usable()
    base = set_voltage_block(with_version(edit.text), body)
    text = re.sub(r"(\r?\n)(?:[ \t]*\r?\n){2,}", r"\1\1", base)

    project = NetClasses.of_board(edit.board)
    missing = [n for n in names if n != DEFAULT and project.get(n) is None]
    if missing:
        message = f"The project has no net class {', '.join(missing)}, so its rules match nothing."
        ctx.warn("netclass_not_defined", message)
    outline = edit.doc.outline
    if any(r.creepage is not None for r in rules) and (not outline.loops or outline.open_pieces):
        ctx.warn(
            "creepage_needs_outline",
            "The board has no closed outline. KiCad cannot check creepage without one, and "
            "run_drc refuses such a board.",
        )
    if text != edit.text:
        await edit.check(text)
    revision = edit.revision if args.dry_run else edit.save(text)
    return SetVoltageClearanceRulesOutput(
        rules=rules,
        rules_text=text if args.dry_run else None,
        rules_file=str(edit.path),
        revision=revision,
        changed=not args.dry_run and text != edit.text,
    )
