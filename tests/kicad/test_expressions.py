# SPDX-License-Identifier: Apache-2.0
"""Text expressions. The expected texts are what KiCad 10.0.6 plotted for them."""

from __future__ import annotations

import pytest

from open_kicad_mcp.kicad.expressions import ExpressionError, evaluate


@pytest.mark.parametrize(
    ("expression", "expected"),
    [
        ("2*3+1", "7"),
        ("2 ^ 3 ^ 2", "512"),
        ("4k7", "47000"),
        ("100/4", "25"),
        ('concat("a", 1+1)', "a2"),
        ('if(1,"a",2)', "a"),
        ('upper("abc")', "ABC"),
        ('"1"==1', "1"),
        ("round(1.25,1)", "1.3"),
        ("pow(-1,0.5)", "nan"),
        ("", ""),
    ],
)
def test_values(expression: str, expected: str) -> None:
    assert evaluate(expression) == expected


@pytest.mark.parametrize("expression", ["1/0", "(1", "1 && 1", "!1", "1?2:3", "nope(1)", " ", "("])
def test_errors(expression: str) -> None:
    with pytest.raises(ExpressionError):
        evaluate(expression)


def test_deep_nesting_is_an_error_not_a_crash() -> None:
    with pytest.raises(ExpressionError):
        evaluate("(" * 100_000 + "1" + ")" * 100_000)
