# SPDX-License-Identifier: Apache-2.0
from __future__ import annotations

import contextlib
import gc
import time
from decimal import Decimal

import pytest

from open_kicad_mcp.errors import ErrorKind, OkmError
from open_kicad_mcp.kicad.sexpr import Document, build, format_number, parse, quote, sym, unquote

TABBED = (
    b'(kicad_pcb\n\t(version 20241229)\n\t(net 0 "")\n\n\t(net 1 "GND")\n'
    b'\t(future "a (b) \\"c\\"" (deep 1.50 |x+/=|))\n\t(end yes)\n)\n'
)


@pytest.mark.parametrize(
    "data",
    [
        TABBED,
        TABBED.replace(b"\n", b"\r\n"),
        TABBED.replace(b"\t", b"  "),
        b"(a)",
        b"()",
        b"\xef\xbb\xbf  (a(b)(c)  )\n\n",
        b'(a "caf\xe9" "\xc3\xa9"\n)\t\n',
        b'(a "multi\nline" "end\\\\")',
    ],
)
def test_round_trip_is_byte_identical(data: bytes) -> None:
    assert parse(data).to_bytes() == data


@pytest.mark.parametrize("newline", [b"\n", b"\r\n"])
def test_edit_changes_only_the_edited_bytes(newline: bytes) -> None:
    data = TABBED.replace(b"\n", newline)
    doc = parse(data)
    doc.root.find_all("net")
    list(doc.root.find_all("net"))[1].set(1, "VCC")
    assert doc.to_bytes() == data.replace(b'"GND"', b'"VCC"')


def test_insert_append_remove_follow_file_layout() -> None:
    doc = parse(TABBED.replace(b"\n", b"\r\n"))
    nets = list(doc.root.find_all("net"))
    doc.root.insert_after(nets[1], build("net", 2, "A", build("sub", build("x", 1))))
    expected = TABBED.replace(
        b'"GND")\n', b'"GND")\n\t(net 2 "A"\n\t\t(sub\n\t\t\t(x 1)\n\t\t)\n\t)\n'
    )
    assert doc.to_bytes() == expected.replace(b"\n", b"\r\n")
    added = list(doc.root.find_all("net"))[2]
    doc.root.remove(added)
    assert doc.to_bytes() == TABBED.replace(b"\n", b"\r\n")


def test_layout_of_small_edits() -> None:
    doc = parse(b"(a\n  (b 1)\n  (c (d 1))\n)")
    b, c = doc.root.nodes()
    b.append(build("e", 2))
    c.append(build("f", 3))
    assert doc.to_bytes() == b"(a\n  (b 1\n    (e 2)\n  )\n  (c (d 1) (f 3))\n)"
    doc.root.remove(b)
    doc.root.remove(c)
    assert doc.to_bytes() == b"(a)"


def test_points_stay_on_one_line() -> None:
    root = build("wire", build("pts", build("xy", 0, 0), build("xy", 1.5, 0)))
    assert Document(root).to_bytes() == b"(wire\n\t(pts\n\t\t(xy 0 0) (xy 1.5 0)\n\t)\n)\n"


def test_set_keeps_quoting_and_equal_values() -> None:
    doc = parse(b'(a yes "no" 1.50)')
    doc.root.set(2, 1.5)
    doc.root.set(1, "no")
    assert not doc.changed
    doc.root.set(0, "no")
    doc.root.set(1, "x y")
    doc.root.set(3, "new")
    assert doc.to_bytes() == b'(a no "x y" 1.50 "new")'
    with pytest.raises(IndexError):
        doc.root.set(9, 1)


def test_set_child_replace_and_copy() -> None:
    doc = parse(b"(a (at 1 2 90) (b 1))")
    doc.root.set_child("at", 3, 4)
    doc.root.set_child("new", True)
    b = doc.root.find("b")
    assert b is not None
    twin = b.copy()
    twin.set(0, 7)
    doc.root.replace(b, twin)
    assert doc.to_bytes() == b"(a (at 3 4) (b 7) (new yes))"
    with pytest.raises(ValueError, match="already has a parent"):
        doc.root.append(twin)
    with pytest.raises(ValueError, match="cannot contain itself"):
        twin.append(doc.root)


def test_accessors() -> None:
    root = parse(b'(a "q" 2 (b 1) (b 2) (c x))').root
    assert root.head == "a"
    assert root.get(0) == "q"
    assert root.get_float(1) == 2
    assert root.get(5) is None
    assert [n.get(0) for n in root.find_all("b")] == ["1", "2"]
    assert root.value_of("c") == "x"
    assert root.value_of("z", "d") == "d"
    assert [n.head for n in root.walk()] == ["a", "b", "b", "c"]
    with pytest.raises(OkmError):
        root.get_float(0)


@pytest.mark.parametrize(
    ("value", "text"),
    [
        (1, "1"),
        (1.0, "1"),
        (-0.0, "0"),
        (1e-7, "0"),
        (1.27, "1.27"),
        (0.1 + 0.2, "0.3"),
        (1e20, "100000000000000000000"),
        (1e-6, "0.000001"),
        (100.0, "100"),
        (Decimal("2.50"), "2.5"),
    ],
)
def test_format_number(value: int | float | Decimal, text: str) -> None:
    assert format_number(value) == text


@pytest.mark.parametrize("value", [float("nan"), float("inf"), Decimal("NaN")])
def test_format_number_rejects_non_finite(value: float | Decimal) -> None:
    with pytest.raises(OkmError):
        format_number(value)


def test_strings() -> None:
    for text in ['a "b" \\ c', "line\nbreak\ttab", "(x)", "", "é"]:
        assert unquote(quote(text)) == text
        assert parse(f"(a {quote(text)})").root.get(0) == text
    with pytest.raises(ValueError, match="not a bare token"):
        sym("a b")


@pytest.mark.parametrize(
    ("data", "line", "column"),
    [
        (b"", 1, 1),
        (b"(a\n  (b)\n", 3, 1),
        (b'(a\n "x', 2, 2),
        (b"x", 1, 1),
        (b"(a\n# note\n)", 2, 1),
    ],
)
def test_parse_errors(data: bytes, line: int, column: int) -> None:
    with pytest.raises(OkmError) as info:
        parse(data, path="/x/y.kicad_sch")
    body = info.value.to_dict()
    assert info.value.kind is ErrorKind.INVALID_ARGUMENT
    assert (body["reason"], body["path"]) == ("parse_failed", "/x/y.kicad_sch")
    assert (body["line"], body["column"]) == (line, column)


@pytest.mark.parametrize(
    "tail",
    [
        b")\n",  # a stray closing parenthesis
        b"\r\n)\r\n\r\n",
        b"(item (at 1 2))\n)\n",  # the root closed early: the rest is ignored
        b"\n(second (root))\n",  # two top-level lists, as in a clipboard snippet
        b"</not> an expression\n",
        b'"unterminated\n',
    ],
)
def test_text_after_the_root_is_kept_like_kicad_ignores_it(tail: bytes) -> None:
    """Found in real-world files: KiCad reads the first list and ignores the rest."""
    head = b'(kicad_pcb (version 20241229)\n\t(net 0 "")\n)'
    doc = parse(head + tail)
    assert doc.to_bytes() == head + tail
    assert doc.trailing_text
    assert [c.head for c in doc.root.nodes()] == ["version", "net"]
    doc.root.find("net").set(0, 1)  # type: ignore[union-attr]
    assert doc.to_bytes() == head.replace(b"(net 0", b"(net 1") + tail


def test_no_trailing_text() -> None:
    assert not parse(b"(a)\n\n").trailing_text


@pytest.mark.parametrize("newline", [b"\n", b"\r\n"])
def test_comment_lines_before_the_root_are_kept(newline: bytes) -> None:
    """KiCad's reader skips ``#`` lines before the first list; they are written back."""
    lines = [b"# made by a script", b"  # indented", b"", b"(footprint (layer x))", b""]
    data = newline.join(lines)
    doc = parse(data)
    assert doc.root.head == "footprint"
    assert doc.to_bytes() == data
    doc.root.find("layer").set(0, "y")  # type: ignore[union-attr]
    assert doc.to_bytes() == data.replace(b"(layer x)", b"(layer y)")


@pytest.mark.parametrize("data", [b"(a (b))", b"(a", b"# only a comment\n"])
def test_parse_leaves_the_garbage_collector_as_it_was(data: bytes) -> None:
    gc.enable()
    with contextlib.suppress(OkmError):
        parse(data)
    assert gc.isenabled()
    gc.disable()
    try:
        with contextlib.suppress(OkmError):
            parse(data)
        assert not gc.isenabled()
    finally:
        gc.enable()


def test_deep_nesting() -> None:
    depth = 100_000
    data = b"(a " * depth + b")" * depth
    doc = parse(data)
    assert doc.to_bytes() == data
    deepest = list(doc.root.walk())[-1]
    deepest.set(0, 5)
    twin = doc.root.copy()
    assert (
        doc.to_bytes() == Document(twin, suffix="").to_bytes() == data.replace(b"(a )", b"(a 5 )")
    )


def test_large_board_speed() -> None:
    segment = (
        b"\t(segment\n\t\t(start 1.5 2.5)\n\t\t(end 3 4)\n\t\t(width 0.25)\n"
        b'\t\t(layer "F.Cu")\n\t\t(net 1)\n\t)\n'
    )
    data = b"(kicad_pcb\n" + segment * 50_000 + b")\n"  # about 5 MB
    started = time.perf_counter()
    doc = parse(data)
    for _ in range(5_000):
        doc.root.append(build("via", build("at", 1, 2)))
    out = doc.to_bytes()
    assert time.perf_counter() - started < 20
    assert out.startswith(data[:-2])
