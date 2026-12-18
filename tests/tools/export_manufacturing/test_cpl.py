# SPDX-License-Identifier: Apache-2.0
"""CPL rotation, corrections and the BOM cross-check (A-EXP-12, A-EXP-13)."""

from __future__ import annotations

import pytest

from open_kicad_mcp.errors import OkmError
from open_kicad_mcp.tools.export_manufacturing.cpl import (
    BUILT_IN,
    Placement,
    Policy,
    Rule,
    base_rotation,
    bom_designators,
    check_cpl,
    corrected_rotation,
    cross_check,
    write_cpl,
)


def _part(name: str, lib_id: str, bottom: bool, rotation: float) -> Placement:
    return Placement(name, lib_id, bottom, rotation, (10, 20), (10.5, 20.25), "pad_bbox_union")


def test_the_expected_rotations() -> None:
    assert corrected_rotation(0, False, 270) == 270  # top SOIC-8 at 0
    assert base_rotation(90, True) == 90  # bottom, unmatched, at 90
    assert corrected_rotation(0, True, 270) == 90  # bottom SOIC-8 at 0
    assert base_rotation(-90, False) == 270
    assert base_rotation(360, False) == 0


def test_rows_corrections_and_axes() -> None:
    project = Policy(
        "p",
        "project",
        "p.json",
        by_designator=(Rule("u3", 0, 0.5, 0, designator="U3"),),
    )
    parts = [
        _part("U10", "Package_SO:SOIC-8_3.9x4.9mm_P1.27mm", False, 0),
        _part("U3", "Package_SO:SOIC-8_3.9x4.9mm_P1.27mm", False, 0),
        _part("R5", "R:R_0603", True, 90),
    ]
    cpl = write_cpl(parts, [project, BUILT_IN])
    lines = cpl.text.splitlines()
    assert lines[0] == "Designator,Mid X,Mid Y,Layer,Rotation"
    assert [line.split(",")[0] for line in lines[1:]] == ["R5", "U3", "U10"]
    assert lines[1] == "R5,10.500000,-20.250000,bottom,90"
    assert lines[2] == "U3,11.000000,-20.250000,top,0"
    assert lines[3] == "U10,10.500000,-20.250000,top,270"
    assert cpl.unmatched == ["R5"]
    assert check_cpl(cpl.text) == ["R5", "U3", "U10"]


def test_a_cpl_is_never_empty_or_ambiguous() -> None:
    with pytest.raises(OkmError):
        write_cpl([], [BUILT_IN])
    with pytest.raises(OkmError):
        write_cpl([_part("R1", "x", False, 0), _part("R1", "x", False, 0)], [BUILT_IN])
    with pytest.raises(ValueError, match="invalid side"):
        check_cpl("Designator,Mid X,Mid Y,Layer,Rotation\nR1,1,1,side,0\n")


def test_bom_designators() -> None:
    names, rows = bom_designators('"Designator","Value"\n"R1,R2","10k"\n"C1","1u"\n', None, ",")
    assert (names, rows) == (["R1", "R2", "C1"], 2)
    for bad, reason in (
        ('"Reference"\n"R1-R4"\n', "bom_range:R1-R4"),
        ('"Reference"\n"R1,"\n', "bom_empty_designator"),
        ('"Reference"\n"R1"\n"R1"\n', "bom_duplicate:R1"),
    ):
        with pytest.raises(OkmError) as error:
            bom_designators(bad, None, ",")
        assert reason in error.value.fields["reasons"]


def test_cross_check() -> None:
    check = cross_check(["R1", "R2"], ["R1", "R2", "FID1"], {"FID1"})
    assert (check.bom_only, check.placement_only_excluded_from_bom, check.matched) == (
        [],
        ["FID1"],
        2,
    )
    with pytest.raises(OkmError) as error:
        cross_check(["R1", "R9"], ["R1", "R3"], set())
    assert error.value.fields["reasons"] == ["bom_only:R9", "placement_only:R3"]
