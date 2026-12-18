# SPDX-License-Identifier: Apache-2.0
"""Parsing and geometry of hand-written Gerber and Excellon files."""

from __future__ import annotations

import json
import math
from collections import Counter

import pytest

from open_kicad_mcp.kicad import gerber, gerber_view
from open_kicad_mcp.kicad.gerber import FabFile, load_set, parse_file
from open_kicad_mcp.kicad.gerber_geometry import Segment, area, box_of
from tests.tools.export_manufacturing.gerber_files import DRILLS, END, HAND, HEAD, at


def parse(text: str, name: str = "x.gbr") -> FabFile:
    return parse_file(name, text.encode())


@pytest.mark.parametrize("name", HAND)
def test_hand_written_gerber(name: str) -> None:
    expected = HAND[name]
    file = parse(expected.text)
    assert file.error is None
    assert file.type == "gerber_x1"
    kinds = Counter(o.kind for o in file.objects)
    assert (kinds["flash"], kinds["draw"], kinds["arc"], kinds["region"]) == expected.counts
    assert file.box == pytest.approx(expected.box, abs=0.0005)
    assert area(file.image) == pytest.approx(expected.area, abs=0.001)
    assert {w.code for w in file.warnings} == expected.warnings


@pytest.mark.parametrize("name", DRILLS)
def test_hand_written_drill_file(name: str) -> None:
    expected = DRILLS[name]
    file = parse(expected.text)
    assert file.error is None
    assert file.type == "excellon"
    assert not file.warnings
    assert (file.units, file.format.zero_suppression) == (expected.units, expected.zeros)
    slots = Counter(o.aperture.code for o in file.objects if o.aperture and o.contours)
    assert {
        code: (
            pytest.approx(tool.params[0]),
            file.uses[code] - slots[code],
            slots[code],
            file.plated[code],
        )
        for code, tool in file.apertures.items()
    } == expected.tools
    assert file.box == pytest.approx(expected.box, abs=0.0005)


def test_line_numbers_and_attributes() -> None:
    text = (
        "%TF.FileFunction,Copper,L1,Top*%\n" + HEAD + "%TA.AperFunction,ViaPad*%\n%ADD10C,1*%\n"
        "%TD*%\nD10*\n%TO.N,A\\u002CB*%\n%TO.C,U1*%\n" + at(0, 0) + "%TD.N*%\n" + at(1, 0)
        + "%TD*%\n\n\nG04 #@! TO.P,R1,2*\n" + at(2, 0) + "%TOMine,1*%\n%TO.Odd,1*%\n" + END
    )  # fmt: skip
    file = parse(text)
    assert file.type == "gerber_x2"
    assert file.layer.function is None
    a, b, c = file.objects
    assert [o.line for o in file.objects] == [10, 12, 17]
    assert (a.nets, a.component) == (("A,B",), "U1")
    assert (b.nets, b.component) == ((), "U1")
    assert (c.component, c.pin) == ("R1", "2")
    assert a.aperture_attributes == {".AperFunction": ("ViaPad",)}
    assert [w.code for w in file.warnings] == ["unknown_attribute"]


@pytest.mark.parametrize(
    ("body", "line", "word"),
    [
        (HEAD + "D10*\n", 3, "D10"),
        (HEAD + at(0, 0), 3, "aperture"),
        ("%FSLAX46Y46*%\n%MOMM*%\n%ADD10Z,1*%\n", 3, "template"),
        ("%MOMM*%\n%FSLAX4Y46*%\n", 2, "FS"),
        (HEAD + "%ADD10C,1*%\nD10*\nX12Q5D03*\n", 5, "X12Q5"),
        (HEAD + "%AMA*1,1,1/0,0,0*%\n%ADD10A*%\n", 4, "AD"),
        (HEAD + "%AMA*1,1," + "(" * 5000 + "*%\n%ADD10A*%\n", 4, "AD"),
        (HEAD + "%ADD10C,1*%\n%ADD10C,1" + "9" * 400 + "*%\n", 4, "range"),
        (HEAD + "%ADD10C,1*%\nD10*\n%SRX9999Y9999I1J1*%\n" + at(0, 0) + "%SR*%\n", 7, "objects"),
    ],
)
def test_damaged_gerber_keeps_what_came_before(body: str, line: int, word: str) -> None:
    file = parse(body + END)
    assert file.error is not None
    assert file.error.line == line
    assert word in file.error.message


def test_recoverable_problems_are_warnings() -> None:
    region = HEAD + "G36*\n" + at(0, 0, "D02") + at(4, 0, "D01") + at(4, 4, "D01") + "G37*\n"
    file = parse(region)
    assert {w.code for w in file.warnings} == {"unclosed_region", "missing_end"}
    assert area(file.image) == pytest.approx(8)
    assert parse("M48\nMETRIC\nT1C1\n%\nT7\nM30\n").error is not None


def test_clear_objects_do_not_extend_the_image() -> None:
    file = parse(HEAD + "%ADD10C,2*%\nD10*\n" + at(0, 0) + "%LPC*%\n" + at(50, 0) + END)
    assert file.box == pytest.approx((-1, -1, 1, 1), abs=0.0005)


def test_distances() -> None:
    file = parse(
        HEAD + "%ADD10C,1*%\n%ADD11R,2X2*%\nD10*\n" + at(0, 0) + "D11*\n" + at(5, 0)
        + at(0.5, 0.5) + END
    )  # fmt: skip
    disc, square, over = file.objects
    assert disc.edge_distance(square) == pytest.approx(3.5, abs=0.0005)
    assert square.edge_distance(disc) == pytest.approx(3.5, abs=0.0005)
    assert disc.edge_distance(over) == 0
    assert disc.distance_to((0.1, 0)) == 0
    assert square.distance_to((7, 2)) == pytest.approx(math.sqrt(2))


def test_full_circle_strokes() -> None:
    for radius, width in ((5, 1), (0.3, 1), (2, 0.1)):
        for clockwise in (False, True):
            ring = Segment((radius, 0), (radius, 0), (0, 0), clockwise).stroke(width)
            box = box_of(ring)
            outer = radius + width / 2
            assert box == pytest.approx((-outer, -outer, outer, outer), abs=0.001)


@pytest.mark.parametrize(
    ("name", "function", "kicad"),
    [
        ("a-F_Cu.gbr", "Copper,L1,Top", "F.Cu"),
        ("a-In2_Cu.gbr", "Copper,L3,Inr", "In2.Cu"),
        ("a-B_Cu.gbr", "Copper,L3,Bot", "B.Cu"),
        ("board.GTS", "Soldermask,Top", "F.Mask"),
        ("board.gbo", "Legend,Bot", "B.SilkS"),
        ("a-Edge_Cuts.gbr", "Profile,NP", "Edge.Cuts"),
        ("a-F_Courtyard.gbr", None, "F.CrtYd"),
        ("unknown.gbr", None, None),
    ],
)
def test_layers_from_file_names(name: str, function: str | None, kicad: str | None) -> None:
    others = [(n, (HEAD + END).encode()) for n in ("b-F_Cu.gbr", "b-In1_Cu.gbr")]
    file = load_set([(name, (HEAD + END).encode()), *others]).files[0]
    assert (file.layer.function, file.layer.kicad_layer) == (function, kicad)
    assert file.layer.source == ("filename" if kicad else None)


def test_outline_is_recognised_by_content() -> None:
    corners = [(0, 0), (9, 0), (9, 9), (0, 9), (0, 0)]
    lines = "".join(at(x, y, "D01" if i else "D02") for i, (x, y) in enumerate(corners))
    text = HEAD + "%ADD10C,0.1*%\nD10*\n" + lines
    closed, open_ = (
        load_set([("shape.gbr", t.encode())]).files[0].layer
        for t in (text + END, text + at(5, 5, "D01") + END)
    )
    assert (closed.kicad_layer, closed.source) == ("Edge.Cuts", "content")
    assert open_.function is None


def test_job_file_names_layers() -> None:
    attributes = {"Path": "one.gbr", "FileFunction": "SolderMask,Bot", "FilePolarity": "Negative"}
    job = json.dumps({"Header": {"GenerationSoftware": {}}, "FilesAttributes": [attributes]})
    found = load_set([("one.gbr", (HEAD + END).encode()), ("x.gbrjob", job.encode())])
    layer = found.files[0].layer
    assert (layer.source, layer.kicad_layer, layer.negative) == ("job_file", "B.Mask", True)


def test_pairing_without_functions() -> None:
    def files(prefix: str, *names: str) -> list[FabFile]:
        return load_set((f"{prefix}-{n}", (HEAD + END).encode()) for n in names).files

    a = files("old", "F_Cu.gbr", "notes.gbr", "extra.gbr")
    b = files("new_name", "F_Cu.gtl", "notes.gbr")
    pairs = [(x and x.name, y and y.name) for x, y in gerber_view.pair_files(a, b)]
    assert pairs[0] == ("old-F_Cu.gbr", "new_name-F_Cu.gtl")
    assert pairs[1] == ("old-notes.gbr", "new_name-notes.gbr")
    assert pairs[2] == ("old-extra.gbr", None)


def test_drill_difference() -> None:
    def hole(x: float, y: float, d: float = 1.0) -> gerber_view.Hole:
        return gerber_view.Hole(d, ((x, y),))

    slot = gerber_view.Hole(1.0, ((50, 0), (55, 0)))
    turned = gerber_view.Hole(1.0, ((55, 0), (50, 0)))
    a = [hole(0, 0), hole(10, 0), hole(20, 0), hole(30, 0), slot]
    b = [hole(0.004, 0), hole(10, 0.9), hole(20, 0, 1.2), hole(40, 0), turned]
    found = gerber_view.drill_difference(a, b, 0.005)
    assert found.moved == [(a[1], b[1])]
    assert found.diameter_changed == [(a[2], b[2])]
    assert (found.removed, found.added) == ([a[3]], [b[3]])


def test_colours() -> None:
    assert gerber_view.parse_colour("#0f8") == (0, 255, 136)
    assert gerber_view.parse_colour("rgb(1, 2, 3)") == (1, 2, 3)
    for bad in ('"/><image/>', "#12345", "nocolour"):
        with pytest.raises(ValueError, match="unknown colour"):
            gerber_view.parse_colour(bad)


def test_type_detection() -> None:
    assert gerber.detect_type(b"# Readme\n") == "unknown"
    assert gerber.detect_type(b'{"a": 1}') == "unknown"
    assert gerber.detect_type(b"{broken") == "unknown"
    assert gerber.detect_type(b"INCH\nT1C0.1\n%\n") == "excellon"


def test_difference_of_holes_inside_a_shared_outline() -> None:
    def plate(x: float) -> FabFile:
        cut = "%LPC*%\nD11*\n" + at(x, 0) + "%LPD*%\n" + at(x, 4)
        return parse(HEAD + "%ADD10R,10X10*%\n%ADD11C,1*%\nD10*\n" + at(0, 0) + cut + END)

    a, b = plate(3), plate(-3)
    difference = gerber_view.layer_difference(a.image, b.image, 0.005)
    assert area(difference) == pytest.approx(2 * math.pi / 4, abs=0.001)
    assert len(difference) == 2


def test_repeated_polarity_changes() -> None:
    """Rings inside rings: only the parts near each change are recomputed."""
    body, expected = "", 0.0
    for index, d in enumerate(range(20, 0, -2)):
        body += f"%LP{'DC'[index % 2]}*%\nD{d + 10}*\n" + at(0, 0) + at(50, 0)
        expected += (-1) ** index * 2 * math.pi * d * d / 4
    apertures = "".join(f"%ADD{d + 10}C,{d}*%\n" for d in range(2, 21, 2))
    file = parse(HEAD + apertures + body + END)
    assert area(file.image) == pytest.approx(expected, abs=0.001)
    (shape,) = gerber_view.layer_shapes(file, (1, 2, 3))
    assert area(shape.paths) == pytest.approx(expected, abs=0.001)
