# SPDX-License-Identifier: Apache-2.0
from __future__ import annotations

import pytest

from open_kicad_mcp.kicad.lint import Lint, check_schematic, check_symbol_library

GOOD = '(kicad_sch\n\t(version 1)\n\t(title "a ) ( \\" b\nc")\n\t(symbol\n\t\t(uuid "x")\n\t)\n)\n'


def codes(text: str, root: str = "kicad_sch") -> list[tuple[str, int, int]]:
    return [(i.code, i.line, i.column) for i in Lint(text, root).issues]


def test_good_file_has_no_issues() -> None:
    assert codes(GOOD) == []


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("", [("empty_file", 1, 1)]),
        ('(kicad_sch (a "open', [
            ("unterminated_string", 1, 15), ("unclosed_form", 1, 12), ("unclosed_form", 1, 1),
        ]),
        ("(kicad_sch (a)", [("unclosed_form", 1, 1)]),
        ("(kicad_sch)\n)", [("unbalanced_close", 2, 1)]),
        ("(kicad_sch)\n (more)", [("trailing_content", 2, 2)]),
        ("(kicad_pcb)", [("wrong_root", 1, 1)]),
        # One ")" is missing after (b, and an extra one further down hides that.
        ("(kicad_sch\n\t(a\n\t\t(b\n\t)\n\t(c)\n\t(d))\n)", [("indent_depth_mismatch", 5, 2)]),
        # A nested form at column 1 is a legal hand edit.
        ("(kicad_sch\n\t(a\n(b)\n\t)\n)", []),
    ],
)  # fmt: skip
def test_structure(text: str, expected: list[tuple[str, int, int]]) -> None:
    assert codes(text) == expected


def test_schematic_content() -> None:
    lint = Lint(
        "(kicad_sch (property a b) (sheet_instances (path / (page 1)) (symbol (pin (path x))))"
        ' (symbol (property "Reference" "R99") (instances (project "p"'
        ' (path "/r" (reference "R1")) (path "/gone" (reference "R99"))))))',
        "kicad_sch",
    )
    assert check_schematic(lint, {"p": {"/r"}}) == 1
    assert [(i.severity, i.code) for i in lint.issues] == [
        ("error", "orphan_fragment"),
        ("error", "item_in_sheet_instances"),
        ("warning", "reference_mismatch"),
        ("warning", "missing_lib_symbols"),
    ]
    # Data of other projects, and of paths the design does not reach, is ignored.
    lint = Lint(lint.text, "kicad_sch")
    check_schematic(lint, {"other": {"/r"}})
    assert "reference_mismatch" not in {i.code for i in lint.issues}


def test_library_content() -> None:
    lint = Lint(
        '(kicad_symbol_lib (symbol "Foo" (hide yes) (property "a" "b") (symbol "Foo_1_1"))'
        ' (symbol "Foo_1_1") (symbol "Bar" (symbol "Old_1_1")) (symbol "Foo") (symbol))',
        "kicad_symbol_lib",
    )
    assert check_symbol_library(lint) == 5
    assert [i.code for i in lint.issues] == [
        "orphan_fragment",
        "escaped_unit",
        "unit_name_mismatch",
        "duplicate_symbol",
        "unnamed_symbol",
    ]
