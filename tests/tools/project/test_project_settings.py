# SPDX-License-Identifier: Apache-2.0
"""Text expansion, project settings and importing them, without KiCad."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from tests.fixtures.generator import FixtureProject
from tests.helpers import Tools

from .demo import codes, edit_json, without_state, write_demo


@pytest.fixture
def tools(tmp_path: Path) -> Tools:
    return Tools(tmp_path, kicad_cli=str(tmp_path / "no-kicad-cli"))


@pytest.fixture
def demo(tmp_path: Path) -> FixtureProject:
    return write_demo(tmp_path / "demo")


@pytest.fixture
def demo9(tmp_path: Path) -> FixtureProject:
    return write_demo(tmp_path / "demo9", major=9)


def variables(**values: str) -> Any:
    return lambda body: body.update(text_variables=values)


async def test_scn_sc_inv_prj_009(tools: Tools, demo: FixtureProject) -> None:
    edit_json(demo.project, variables(REV="C", A="${B}", B="${A}"))
    text = demo.schematic.read_text()
    field = '(property "Tolerance" "1%" (at 0 0 0) (effects (font (size 1.27 1.27))))\n'
    at = text.index('(property "Reference" "R1"')
    demo.schematic.write_text(text[:at] + field + text[at:])
    before = without_state(demo.folder)
    result = await tools.ok(
        "expand_text",
        project=str(demo.project),
        items=[
            {"text": "Rev ${REV} ${R1:Tolerance} ${PROJECTNAME} ${UNKNOWN}"},
            {"text": "${A}"},
        ],
    )
    first, loop = result["results"]
    assert first["expanded"] == "Rev C 1% demo ${UNKNOWN}"
    assert first["unresolved"] == ["UNKNOWN"]
    assert loop["expression_errors"]
    assert without_state(demo.folder) == before


async def test_scn_sc_inv_prj_010(
    tools: Tools, demo: FixtureProject, demo9: FixtureProject
) -> None:
    text = "@{2*3+1} @{1/0}"
    result = await tools.ok("expand_text", project=str(demo.project), text=text)
    [item] = result["results"]
    assert item["expanded"] == "7 @{1/0}"
    assert len(item["expression_errors"]) == 1
    result = await tools.ok("expand_text", project=str(demo9.project), text=text)
    assert result["results"][0]["expanded"] == text
    assert "expressions_not_supported_in_kicad9" in codes(result)


async def test_expand_in_a_child_sheet_and_on_the_board(tools: Tools, demo: FixtureProject) -> None:
    args: dict[str, Any] = {"project": str(demo.project)}
    result = await tools.ok(
        "expand_text",
        **args,
        text="${SHEETNAME} ${#} ${R11:VALUE}",
        context={"schematic": str(demo.folder / "child.kicad_sch")},
    )
    assert result["results"][0]["expanded"] == "Child 2 10k"
    result = await tools.ok(
        "expand_text", **args, text="${J1:REFERENCE}", context={"board": str(demo.board)}
    )
    assert result["results"][0]["expanded"] == "J1"


async def test_scn_sc_inv_prj_011(tools: Tools, demo: FixtureProject) -> None:
    original = json.loads(demo.project.read_bytes())
    args: dict[str, Any] = {"project": str(demo.project)}
    aliases = {"DATA": ["D[0..7]", "WR", "RD"]}
    await tools.ok("set_kicad_project_settings", **args, section="bus_aliases", values=aliases)
    formatting = {"junction_size": "large", "default_text_size": 1.524}
    result = await tools.ok(
        "set_kicad_project_settings", **args, section="schematic_formatting", values=formatting
    )
    assert result["changed"]
    read = await tools.ok(
        "get_kicad_project_settings", **args, sections=["bus_aliases", "schematic_formatting"]
    )
    assert read["bus_aliases"] == aliases
    assert formatting.items() <= read["schematic_formatting"].items()
    stored = json.loads(demo.project.read_bytes())
    assert stored["schematic"]["bus_aliases"] == aliases
    assert stored["schematic"]["drawing"]["junction_size_choice"] == 4
    assert stored["schematic"]["drawing"]["default_text_size"] == 60
    for key in original.keys() - {"schematic"}:
        assert stored[key] == original[key], key
    again = await tools.ok(
        "set_kicad_project_settings", **args, section="schematic_formatting", values=formatting
    )
    assert not again["changed"]
    assert again["revision"] == read["revision"]
    error = await tools.fail(
        "set_kicad_project_settings",
        **args,
        section="text_variables",
        values={"OK": "1"},
        expected_revision="r1:0000000000000000",
    )
    assert error["kind"] == "conflict"


async def test_settings_values_are_checked(tools: Tools, demo: FixtureProject) -> None:
    before = without_state(demo.folder)
    for section, values in (
        ("schematic_formatting", {"junction_size": "huge"}),
        ("schematic_formatting", {"bogus": 1}),
        ("text_variables", {"TITLE": "x"}),
        ("text_variables", {"a b": "x"}),
        ("net_class_colors", {"Nope": "#FF0000"}),
        ("net_class_colors", {"Default": "red"}),
        ("field_name_templates", [{"name": "A"}, {"name": "A"}]),
    ):
        error = await tools.fail(
            "set_kicad_project_settings", project=str(demo.project), section=section, values=values
        )
        assert error["kind"] == "invalid_argument", (section, values)
    assert without_state(demo.folder) == before


async def test_scn_sc_inv_prj_012(tools: Tools, demo9: FixtureProject) -> None:
    before = without_state(demo9.folder)
    for section, values in (
        ("annotation", {"allow_reference_reuse": True}),
        ("pin_swap", {"allow_unconstrained": True}),
    ):
        error = await tools.fail(
            "set_kicad_project_settings", project=str(demo9.project), section=section, values=values
        )
        assert (error["kind"], error["required_version"]) == ("unsupported_capability", "10")
    assert without_state(demo9.folder) == before


def add_source_settings(body: dict[str, Any]) -> None:
    classes = body["net_settings"]["classes"]
    classes.append({**classes[0], "name": "PWR", "track_width": 0.5})
    rules = body.setdefault("board", {}).setdefault("design_settings", {}).setdefault("rules", {})
    rules["min_clearance"] = 0.2
    body["text_variables"] = {"REV": "B"}


async def test_scn_sc_inv_prj_005(tools: Tools, demo: FixtureProject, tmp_path: Path) -> None:
    source = write_demo(tmp_path / "source", name="source")
    edit_json(source.project, add_source_settings)
    before, other = without_state(demo.folder), without_state(source.folder)
    args: dict[str, Any] = {
        "source": str(source.project),
        "target": str(demo.project),
        "categories": ["net_classes", "design_rules", "text_variables"],
    }
    plan = await tools.ok("import_project_settings", **args)
    assert {p["category"] for p in plan["plan"]} == set(args["categories"])
    assert without_state(demo.folder) == before
    done = await tools.ok(
        "import_project_settings",
        **args,
        dry_run=False,
        expected_plan_revision=plan["plan_revision"],
    )
    assert done["changed"]
    stored = json.loads(demo.project.read_bytes())
    widths = {c["name"]: c.get("track_width") for c in stored["net_settings"]["classes"]}
    assert widths["PWR"] == 0.5
    assert stored["board"]["design_settings"]["rules"]["min_clearance"] == 0.2
    assert stored["text_variables"]["REV"] == "B"
    assert stored["meta"]["filename"] == "demo.kicad_pro"
    after = without_state(demo.folder)
    assert [n for n in before if after[n] != before[n]] == ["demo.kicad_pro"]
    assert without_state(source.folder) == other
    error = await tools.fail(
        "import_project_settings",
        **args,
        dry_run=False,
        expected_plan_revision=plan["plan_revision"],
    )
    assert error["kind"] == "stale_target"


async def test_scn_sc_inv_prj_006(
    tools: Tools, demo: FixtureProject, demo9: FixtureProject
) -> None:
    edit_json(demo.project, lambda b: b.update(component_class_settings={"assignments": []}))
    before = without_state(demo9.folder)
    error = await tools.fail(
        "import_project_settings",
        source=str(demo.project),
        target=str(demo9.project),
        categories=["component_classes"],
    )
    assert error["kind"] == "unsupported_capability"
    assert (error["capability"], error["required_version"]) == ("fmt_component_classes_pcb", "10")
    assert without_state(demo9.folder) == before


async def test_scn_sc_inv_prj_013_lock(tools: Tools, demo: FixtureProject, tmp_path: Path) -> None:
    source = write_demo(tmp_path / "source", name="source")
    edit_json(source.project, add_source_settings)
    (demo.folder / "~demo.kicad_pro.lck").write_text("{}")
    before = without_state(demo.folder)
    for name, args in (
        (
            "set_kicad_project_settings",
            {"project": str(demo.project), "section": "text_variables", "values": {"A": "1"}},
        ),
        (
            "import_project_settings",
            {
                "source": str(source.project),
                "target": str(demo.project),
                "categories": ["net_classes"],
            },
        ),
    ):
        error = await tools.fail(name, **args)
        assert (error["kind"], error["reason"]) == ("not_permitted", "file_open_in_kicad")
        assert "Close" in error["hint"]
    assert without_state(demo.folder) == before
