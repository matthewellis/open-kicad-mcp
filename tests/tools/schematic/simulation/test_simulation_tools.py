# SPDX-License-Identifier: Apache-2.0
"""run_simulation refuses before it runs anything."""

from __future__ import annotations

from pathlib import Path

import pytest

from tests.fixtures.generator import write_divider_project
from tests.helpers import Tools


async def test_scn_sc_inv_sch_031_ngspice_missing_before_any_netlist(
    tools: Tools, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    project = write_divider_project(tmp_path / "demo", name="demo")
    missing = tmp_path / "no-ngspice"
    monkeypatch.setenv("OKM_NGSPICE", str(missing))
    error = await tools.fail(
        "run_simulation", project=str(project.project), analysis={"kind": "op"}
    )
    assert (error["reason"], error["searched"]) == ("ngspice_not_found", [str(missing)])


async def test_arguments_are_checked_first(tools: Tools, tmp_path: Path) -> None:
    project = write_divider_project(tmp_path / "demo", name="demo")
    sch = str(project.schematic)
    error = await tools.fail("run_simulation", schematic=sch, analysis={"kind": "tran", "step": 1})
    assert error["kind"] == "invalid_argument"
    error = await tools.fail(
        "run_simulation", schematic=sch, analysis={"kind": "op"}, directives=["shell ls"]
    )
    assert error["reason"] == "directive_not_allowed"
    error = await tools.fail(
        "run_simulation", schematic=sch, project=str(project.project), analysis={"kind": "op"}
    )
    assert error["reason"] == "exactly_one_of"
    error = await tools.fail(
        "run_simulation", schematic=sch, analysis={"kind": "op"}, output_dir="/elsewhere"
    )
    assert error["kind"] == "path_not_allowed"
    error = await tools.fail("set_simulation_model", schematic=sch, references=["R1"])
    assert error["reason"] == "nothing_to_change"
    error = await tools.fail(
        "set_simulation_model", schematic=sch, references=["R1"], model={"kind": "builtin"}
    )
    assert error["reason"] == "missing_field"
