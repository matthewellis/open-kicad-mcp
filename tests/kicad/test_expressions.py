# SPDX-License-Identifier: Apache-2.0
"""Text expressions. The expected texts are what KiCad 10.0.6 and 10.0.9 plotted for them."""

from __future__ import annotations

import platform
import sys

import pytest

from open_kicad_mcp.kicad.expressions import ExpressionError, evaluate


@pytest.mark.parametrize(
    ("expression", "expected"),
    [
        ("2*3+1", "7"),
        ("2 ^ 3 ^ 2", "512"),
        ("100/4", "25"),
        ('concat("a", 1+1)', "a2"),
        ('if(1,"a",2)', "a"),
        ('upper("abc")', "ABC"),
        ('"1"==1', "1"),
        ("round(1.25,1)", "1.3"),
        ("", ""),
    ],
)
def test_values(expression: str, expected: str) -> None:
    assert evaluate(expression) == expected


#: What kicad-cli 10.0.6 (macOS) and 10.0.9 (Linux) plotted.
SI_NUMBERS = {
    "4k7": ("47000", "4700"),
    "2R2": (None, "2.2"),
    "47n5": ("4.75e-07", "4.75e-08"),
    "enearest(4k8)": ("47000", "4700"),
    "2.5k": ("2500", "2500"),
    "4k": ("4000", "4000"),
}


@pytest.mark.parametrize("expression", sorted(SI_NUMBERS))
def test_si_numbers_follow_the_kicad_release(expression: str) -> None:
    old, new = SI_NUMBERS[expression]
    assert evaluate(expression) == new  # no KiCad known: the newest rules
    assert evaluate(expression, release=(10, 0, 9)) == new
    assert evaluate(expression, release=(10, 1, 0)) == new
    if old is None:
        with pytest.raises(ExpressionError):
            evaluate(expression, release=(10, 0, 6))
    else:
        assert evaluate(expression, release=(10, 0, 6)) == old


@pytest.mark.parametrize("expression", ["2R", "1.5k2", "2.5R1"])
def test_si_numbers_that_are_not_numbers(expression: str) -> None:
    for release in (None, (10, 0, 6)):
        with pytest.raises(ExpressionError):
            evaluate(expression, release=release)


def test_nan_is_printed_as_this_machines_c_library_does() -> None:
    x86 = platform.machine().lower() in {"x86_64", "amd64", "i386", "i686"}
    expected = "-nan" if sys.platform.startswith("linux") and x86 else "nan"
    assert evaluate("pow(-1,0.5)") == expected


@pytest.mark.parametrize("expression", ["1/0", "(1", "1 && 1", "!1", "1?2:3", "nope(1)", " ", "("])
def test_errors(expression: str) -> None:
    with pytest.raises(ExpressionError):
        evaluate(expression)


def test_deep_nesting_is_an_error_not_a_crash() -> None:
    with pytest.raises(ExpressionError):
        evaluate("(" * 100_000 + "1" + ")" * 100_000)
