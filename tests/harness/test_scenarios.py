# SPDX-License-Identifier: Apache-2.0
from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from harness.runner.drivers import Reply
from harness.runner.engine import Results, StepResult, with_reply
from harness.runner.fixtures import FIXTURES, hier
from harness.runner.report import to_markdown
from harness.runner.scenarios import (
    ScenarioError,
    Step,
    UnresolvedReference,
    act,
    check,
    contents,
    load_scenario,
    on_release,
    resolve,
)
from open_kicad_mcp.kicad.formats import inspect_file
from open_kicad_mcp.kicad.sexpr import parse_file


@pytest.mark.parametrize(
    "change",
    [
        {"fixture": "F-NONE"},
        {"only_okm": True},
        {"step": [{"tool": "a", "list_tools": True}]},
        {"step": [{"tool": "a", "expect": {"value": {}}}]},
        {"surprise": 1},
    ],
)
def test_wrong_scenarios_are_refused(change: dict[str, Any]) -> None:
    good = {"id": "S", "title": "t", "fixture": "F-EMPTY", "step": [{"tool": "a"}]}
    assert load_scenario({**good}, "x").steps[0].tool == "a"
    with pytest.raises(ScenarioError):
        load_scenario({**good, **change}, "x")


def problems(tmp_path: Path, data: Any, ok: bool = True, **expect: Any) -> list[str]:
    kind = data["error"]["kind"] if not ok else None
    return check(Step("t", expect=expect), Reply(ok, data, kind), tmp_path, contents(tmp_path))


def test_expectations(tmp_path: Path) -> None:
    data = {"a": {"b": None}, "list": [{"id": "g-1"}]}
    good = {"values": {"a.b": "null"}, "count": {"list": 1}, "prefix": {"list.*.id": "g-"}}
    assert problems(tmp_path, data, **good, unchanged=True, notifications=0) == []
    bad = {"values": {"a.c": 1}, "present": ["a.b"], "files": ["x"], "contains": {"list": [1]}}
    assert len(problems(tmp_path, data, **bad)) == 4


def test_expected_errors(tmp_path: Path) -> None:
    data = {"error": {"kind": "not_found", "field": "name"}}
    assert problems(tmp_path, data, False, error="not_found", error_field="name") == []
    assert len(problems(tmp_path, data, False, error="conflict", error_field="x")) == 2
    assert problems(tmp_path, data, False) == ["expected success, got not_found"]
    refused = {"error": {"kind": "plan_blocked", "reason": "api_x", "capability": "Not A Slug"}}
    assert problems(tmp_path, refused, False) == [
        "expected success, got plan_blocked (reason api_x)"
    ]
    assert problems(tmp_path, {}, error="conflict") == ["expected conflict, but the call succeeded"]
    either = ["unsupported_capability", "not_found"]
    assert problems(tmp_path, data, False, error=either) == []
    assert problems(tmp_path, data, False, error=["conflict", "busy"]) == [
        "expected conflict or busy, got not_found"
    ]


def test_file_actions(tmp_path: Path) -> None:
    act(Step(write={"file": "d/x", "text": "a1"}), tmp_path)
    act(Step(edit={"file": "d/x", "find": r"\d", "replace": "2"}), tmp_path)
    assert (tmp_path / "d/x").read_text() == "a2"
    with pytest.raises(ScenarioError):
        act(Step(edit={"file": "d/x", "find": "z", "replace": ""}), tmp_path)


def test_an_argument_can_come_from_the_previous_reply() -> None:
    step = Step(tool="t", args={"a": 1}, from_reply={"plan": "plan_revision", "b": "missing"})
    assert with_reply(step, Reply(data={"plan_revision": "r1"})).args == {"a": 1, "plan": "r1"}


def test_the_hierarchical_fixture_links_its_child(tmp_path: Path) -> None:
    hier(tmp_path)
    root = parse_file(tmp_path / "demo/demo.kicad_sch").root
    child = parse_file(tmp_path / "demo/child.kicad_sch").root
    sheet, symbol = root.find("sheet"), child.find("symbol")
    assert sheet is not None and symbol is not None
    path = next(node for node in symbol.walk() if node.head == "path")
    assert path.get(0) == f"/{root.value_of('uuid')}/{sheet.value_of('uuid')}"
    assert path.value_of("reference") == "C1"


def test_the_report_lists_failures_and_missing_tools() -> None:
    results = Results(
        [
            StepResult("S", 1, "t", "pass"),
            StepResult("S", 2, "t", "fail", ["x is 1, expected 2"]),
            StepResult("S", 3, "u", "missing"),
        ]
    )
    text = to_markdown(results, {"started": "now", "kicad_cli": "10"})
    assert "| `t` | 1 fail, 1 pass |" in text and "| `u` | 1 missing |" in text
    assert "- S step 2 `t`\n  - x is 1, expected 2" in text
    assert "## Missing tools\n\n- S step 3 `u`" in text


def test_step_references() -> None:
    good = {"id": "S", "title": "t", "fixture": "F-EMPTY", "kicad_version": "9"}
    steps = [
        {"tool": "a", "name": "dry"},
        {"tool": "b", "args": {"rev": "{steps.dry.plan.revision}", "n": "x{steps.dry.n}y"}},
    ]
    scenario = load_scenario({**good, "step": steps}, "x")
    assert scenario.major == 9 and scenario.steps[0].name == "dry"
    results = {"dry": {"plan": {"revision": "p1:a"}, "n": 3}}
    assert resolve(scenario.steps[1].args, results) == {"rev": "p1:a", "n": "x3y"}
    assert resolve({"list": ["{steps.dry.n}"]}, results) == {"list": [3]}
    with pytest.raises(UnresolvedReference, match="no plan.other"):
        resolve({"rev": "{steps.dry.plan.other}"}, results)
    with pytest.raises(UnresolvedReference):
        resolve({"rev": "{steps.dry.n}"}, {})
    for wrong in (
        [{"tool": "b", "args": {"r": "{steps.dry.x}"}}, {"tool": "a", "name": "dry"}],
        [{"tool": "a", "name": "dry"}, {"tool": "a", "name": "dry"}],
        [{"tool": "a", "name": "a b"}],
    ):
        with pytest.raises(ScenarioError):
            load_scenario({**good, "step": wrong}, "x")
    with pytest.raises(ScenarioError, match="kicad_version"):
        load_scenario({**good, "kicad_version": "8", "step": steps}, "x")


def test_a_run_on_one_release() -> None:
    raw = {"title": "t", "fixture": "F-EMPTY", "step": [{"tool": "a"}]}
    free, newer, pinned = (
        load_scenario({**raw, "id": "A"}, "x"),
        load_scenario({**raw, "id": "B", "min_kicad": "10"}, "x"),
        load_scenario({**raw, "id": "C", "kicad_version": "10"}, "x"),
    )
    on_9 = on_release([free, newer, pinned], "9")
    assert [(s.kicad_version, s.skip_reason) for s in on_9] == [
        ("9", None),
        ("9", "needs KiCad 10 or newer"),
        ("10", None),
    ]
    assert [s.skip_reason for s in on_release([newer], "10")] == [None]
    for wrong in (
        {"min_kicad": "8"},
        {"min_kicad": "10", "kicad_version": "9"},
        {"skip_reason": "x"},
    ):
        with pytest.raises(ScenarioError, match="min_kicad"):
            load_scenario({**raw, "id": "D", **wrong}, "x")


@pytest.mark.parametrize("major", [9, 10])
def test_fixtures_in_either_format(tmp_path: Path, major: int) -> None:
    for name, build in FIXTURES.items():
        work = tmp_path / name
        work.mkdir()
        build(work, major)
        for path in work.rglob("*.kicad_sch"):
            if ".kicad_block" in path.parent.name:
                continue  # block libraries are written in the KiCad 10 format (KiCad 10 first)
            assert inspect_file(path).major == major, (name, path.name)
