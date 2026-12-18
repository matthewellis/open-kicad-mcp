# SPDX-License-Identifier: Apache-2.0
"""Reading and writing Specctra lists."""

from __future__ import annotations

import pytest

from open_kicad_mcp.kicad.specctra import (
    Out,
    SpecctraError,
    name,
    number,
    parse_specctra,
    write_specctra,
)


def test_strings_are_bare_until_a_quote_character_is_set() -> None:
    root = parse_specctra('(pcb "a b"\n  (parser (string_quote ") (host_cad "Kicad Pcbnew"))\n)')
    assert root.head == "pcb"
    assert root.words() == ['"a', 'b"']
    parser = root.find("parser")
    assert parser is not None
    assert parser.find("string_quote").words() == ['"']  # pyright: ignore[reportOptionalMemberAccess]
    assert parser.find("host_cad").words() == ["Kicad Pcbnew"]  # pyright: ignore[reportOptionalMemberAccess]
    assert parser.line == 2
    assert parser.column == 3


def test_a_quoted_string_has_no_escapes_and_may_hold_parentheses() -> None:
    root = parse_specctra("(x (string_quote ') (net 'A (1)' B\\C))")
    net = root.find("net")
    assert net is not None
    assert net.words() == ["A (1)", "B\\C"]


@pytest.mark.parametrize(
    ("text", "reason", "line", "column"),
    [
        ("(a (b)", "unclosed list", 1, 7),
        ("(a))", "unbalanced ')'", 1, 4),
        ("(a) (b)", "text after the end", 1, 5),
        ("word", "text outside a list", 1, 1),
        ("(a\n ())", "empty list", 2, 3),
        ('(a (string_quote ") (b "open))', "unclosed string", 1, 24),
        ("", "no list", 1, 1),
    ],
)
def test_faults_name_their_place(text: str, reason: str, line: int, column: int) -> None:
    with pytest.raises(SpecctraError) as caught:
        parse_specctra(text)
    assert (caught.value.reason, caught.value.line, caught.value.column) == (reason, line, column)


@pytest.mark.parametrize(
    ("text", "written"),
    [
        ("GND", "GND"),
        ("/VIN", "/VIN"),
        ("-5V", "-5V"),
        ("A-B", '"A-B"'),
        ("", '""'),
        ("#1", '"#1"'),
        ("a b", '"a b"'),
        ("f(x)", '"f(x)"'),
        ("50%", '"50%"'),
        ("{x}", '"{x}"'),
    ],
)
def test_names_are_quoted_only_when_they_must_be(text: str, written: str) -> None:
    assert name(text) == written


def test_a_name_with_the_quote_character_cannot_be_written() -> None:
    with pytest.raises(ValueError, match="quote"):
        name('a"b')


@pytest.mark.parametrize(
    ("value", "places", "written"),
    [
        (1.0, 1, "1"),
        (1.25, 1, "1.2"),
        (1.35, 1, "1.4"),
        (-0.04, 1, "0"),
        (2540.0, 1, "2540"),
        (0.1 + 0.2, 3, "0.3"),
        (-12.5, 1, "-12.5"),
    ],
)
def test_numbers_have_one_written_form(value: float, places: int, written: str) -> None:
    assert number(value, places) == written


def test_infinite_numbers_are_refused() -> None:
    with pytest.raises(ValueError, match="not a finite number"):
        number(float("inf"))


def test_lists_of_words_stay_on_one_line() -> None:
    root = Out("pcb", ["x"]).add(Out("unit", ["um"]), Out("structure").add(Out("layer", ["F.Cu"])))
    text = write_specctra(root)
    assert text == "(pcb x\n  (unit um)\n  (structure\n    (layer F.Cu)\n  )\n)\n"
    again = parse_specctra(text)
    assert [n.head for n in again.lists()] == ["unit", "structure"]
