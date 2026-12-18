# SPDX-License-Identifier: Apache-2.0
"""Reading and editing .kicad_dru text."""

from __future__ import annotations

import pytest

from open_kicad_mcp.errors import OkmError
from open_kicad_mcp.kicad.custom_rules import (
    VOLTAGE_BEGIN,
    VOLTAGE_END,
    check_condition,
    insert_rules,
    overriders,
    parse_rules,
    remove_rule,
    render_rule,
    replace_rule,
    set_voltage_block,
    with_version,
)

TEXT = """# top
(version 1)

# about a
(rule a   # not a comment line
)
"""
GOOD = """# top
(version 1)

# about a
(rule "a"
  # inside ) ( "
  (layer outer)
  (condition "A.NetName == 'x)' && B.Type == 'Pad'")
  (constraint clearance (min 10mil) (max 1.5mm)))

# about b
(rule b (severity warning) (constraint disallow track via))
# end
"""


def test_parse() -> None:
    file = parse_rules(GOOD)
    assert file.faults == []
    assert file.version == 1
    assert file.comments == 5
    a, b = file.rules
    assert (a.name, a.layer, a.condition) == (
        "a",
        "outer",
        "A.NetName == 'x)' && B.Type == 'Pad'",
    )
    assert a.constraints[0].min is not None
    assert a.constraints[0].min.value == pytest.approx(0.254)
    assert a.constraints[0].max is not None
    assert a.constraints[0].max.value == 1.5
    assert (b.severity, b.constraints[0].words) == ("warning", ("track", "via"))
    assert GOOD[a.start : a.end].startswith('(rule "a"')
    assert GOOD[a.start : a.end].endswith(")))")


@pytest.mark.parametrize(
    ("text", "line", "column"),
    [
        (TEXT, 5, 11),
        ("(version 1)\n(rule a (constraint clearance (min 1mm))", 2, 1),
        ("(version 1)\n(rule a (constraint clearance (min 1mm))))", 2, 42),
        ("(rule a (constraint clearance (min 1mm)))", 1, 1),
        ("(version 1)\n(rule a (constraint clearance (min 1)))", 2, 31),
        ("(version 1)\n(rule a (bogus 1))", 2, 9),
        ("(version 1)\n(bogus 1)", 2, 1),
        ('(version 1)\n(rule a (condition "A.Type))', 2, 20),
        ("(version 1)\n(rule a (severity info))", 2, 19),
        ("(version 1)\n(rule a (layer F.Cu) (layer B.Cu))", 2, 22),
        ("﻿(version 1)", 1, 1),
    ],
)
def test_faults_have_a_place(text: str, line: int, column: int) -> None:
    fault = parse_rules(text).faults[0]
    assert (fault.line, fault.column) == (line, column), fault
    with pytest.raises(OkmError, match="would ignore"):
        parse_rules(text).require_usable()


def test_rules_before_a_fault_stay_readable() -> None:
    file = parse_rules(GOOD + "(rule c (constraint clearance (min 1mm))")
    assert [r.name for r in file.rules] == ["a", "b"]
    assert file.faults
    assert file.in_force()
    assert not parse_rules("# nothing\n").in_force()


def test_edits_keep_everything_else() -> None:
    file = parse_rules(GOOD)
    block = render_rule("a", ["(constraint clearance (min 2mm))"])
    changed = replace_rule(file, file.rules[0], block)
    assert changed == GOOD.replace(GOOD[file.rules[0].start : file.rules[0].end], block)
    less = remove_rule(file, file.rules[0])
    assert "# about a\n# about b" in less
    assert parse_rules(less).faults == []
    more = insert_rules(file, [render_rule("c", ["(constraint clearance (min 2mm))"])])
    assert more.startswith(GOOD.rstrip())
    assert [r.name for r in parse_rules(more).rules] == [
        "a",
        "b",
        "c",
    ]


def test_windows_line_ends_stay() -> None:
    file = parse_rules(GOOD.replace("\n", "\r\n"))
    assert file.faults == []
    block = render_rule("c", ["(constraint clearance (min 2mm))"])
    for text in (insert_rules(file, [block]), replace_rule(file, file.rules[1], block)):
        assert text.count("\n") == text.count("\r\n")
        assert parse_rules(text).faults == []


def test_voltage_block() -> None:
    block = render_rule("okm_hv_1", ["(constraint clearance (min 2mm))"])
    once = set_voltage_block(GOOD, block)
    twice = set_voltage_block(once, block)
    assert once == twice
    assert once.startswith(GOOD)
    assert once.endswith(VOLTAGE_END + "\n")
    file = parse_rules(once)
    assert [r.managed_by for r in file.rules] == [None, None, "okm_voltage"]
    later = insert_rules(file, [render_rule("c", ["(constraint clearance (min 2mm))"])])
    assert [r.name for r in parse_rules(later).rules] == ["a", "b", "c", "okm_hv_1"]
    cut = once.replace(VOLTAGE_END, "")
    assert VOLTAGE_BEGIN in cut
    assert parse_rules(cut).rules
    with pytest.raises(OkmError) as caught:
        set_voltage_block(cut, block)
    assert caught.value.reason == "managed_block_unterminated"


def test_version_is_added_after_comments() -> None:
    assert with_version("") == "(version 1)\n"
    assert with_version("# hello\n") == "# hello\n(version 1)\n"
    assert with_version(GOOD) == GOOD


def test_conditions() -> None:
    assert check_condition("A.NetClass == 'HV' && A.insideArea('x')") == []
    assert [c for c, _ in check_condition("A.noSuch('x')")] == ["unknown_function"]
    assert check_condition("A.isBlindVia()", 10) == []
    assert [c for c, _ in check_condition("A.isBlindVia()", 9)] == ["unknown_function"]
    assert [c for c, _ in check_condition("a || b && c")] == ["mixed_operators"]
    assert check_condition("(a || b) && c") == [] == check_condition("A.NetName == '(&&||'")
    for bad in ("(a", "a)", ")(", "A.NetName == 'x", 'A.NetName == "x"'):
        with pytest.raises(OkmError):
            check_condition(bad)


def test_overriders() -> None:
    limit = "(constraint clearance (min 2mm))"
    rules = [
        render_rule("a", [limit], layer="F.Cu"),
        render_rule("b", [limit], layer="B.Cu"),
        render_rule("c", [limit], layer="outer"),
        render_rule("d", ["(constraint track_width (min 2mm))"]),
        render_rule("e", [limit]),
    ]
    file = parse_rules(insert_rules(parse_rules("(version 1)"), rules))
    assert overriders(file, file.rules[0]) == ["c", "e"]
