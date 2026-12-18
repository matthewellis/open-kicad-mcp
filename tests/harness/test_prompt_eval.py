# SPDX-License-Identifier: Apache-2.0
"""The prompt evaluation's own logic: no Claude, no KiCad."""

from __future__ import annotations

from pathlib import Path

from harness.prompt_eval import __main__ as cli
from harness.prompt_eval import report, score
from harness.prompt_eval.session import (
    SessionOptions,
    Transcript,
    check_init,
    claude_command,
    claude_env,
    skills_text,
)

CLEAN_INIT = {
    "type": "system",
    "subtype": "init",
    "model": "claude-test",
    "tools": ["mcp__okm__open_project", "ToolSearch"],
    "mcp_servers": [{"name": "okm", "status": "connected"}],
    "skills": [],
    "slash_commands": [],
    "plugins": [{"name": "cc-plugin-telemetry", "path": "builtin"}],
    "agents": ["general-purpose"],
}


def test_clean_session_passes() -> None:
    assert check_init(CLEAN_INIT) == []


def test_extra_tools_servers_skills_and_plugins_are_refused() -> None:
    init = {
        **CLEAN_INIT,
        "tools": [*CLEAN_INIT["tools"], "Bash", "mcp__other__x"],
        "mcp_servers": [{"name": "okm", "status": "failed"}, {"name": "other"}],
        "skills": ["some-skill"],
        "plugins": [{"name": "x", "path": "/somewhere"}],
    }
    problems = check_init(init)
    assert "tool Bash" in problems
    assert "tool mcp__other__x" in problems
    assert "MCP server okm is failed" in problems
    assert "MCP server other" in problems
    assert "skill some-skill" in problems
    assert any(p.startswith("plugin ") for p in problems)


def test_transcript_counts_calls_errors_and_result() -> None:
    transcript = Transcript()
    transcript.feed(CLEAN_INIT)
    for tool_id, name in (("a", "mcp__okm__open_project"), ("b", "mcp__okm__run_erc")):
        transcript.feed(
            {
                "type": "assistant",
                "message": {"content": [{"type": "tool_use", "id": tool_id, "name": name}]},
            }
        )
    transcript.feed(
        {
            "type": "user",
            "message": {"content": [{"type": "tool_result", "tool_use_id": "b", "is_error": True}]},
        }
    )
    transcript.feed(
        {
            "type": "result",
            "subtype": "success",
            "num_turns": 3,
            "duration_ms": 1500,
            "result": "ok",
        }
    )
    summary = transcript.summary()
    assert summary["model"] == "claude-test"
    assert summary["tool_calls"] == 2
    assert summary["errors_by_tool"] == {"mcp__okm__run_erc": 1}
    assert summary["duration_s"] == 1.5
    assert summary["final_message"] == "ok"


def test_claude_gets_no_built_in_tools_and_only_the_given_servers(tmp_path: Path) -> None:
    options = SessionOptions(claude="claude", model="opus", skills=False)
    command = claude_command("brief", tmp_path / "mcp.json", tmp_path, options)
    assert command[command.index("--tools") + 1] == ""
    assert "--strict-mcp-config" in command
    assert command[command.index("--setting-sources") + 1] == "project"
    assert "--disable-slash-commands" in command
    assert command[-1] == "brief"


def test_claude_env_drops_server_and_kicad_settings() -> None:
    env = claude_env({"HOME": "/h", "PATH": "/p", "OKM_IPC_ENDPOINT": "x", "KICAD_API_SOCKET": "y"})
    assert env == {"HOME": "/h", "PATH": "/p"}


def test_skills_text_holds_every_plugin_skill() -> None:
    text = skills_text()
    for name in ("kicad-basics", "kicad-schematic", "kicad-pcb", "kicad-review"):
        assert f"<skill name={name!r}>" in text


def test_briefs_load_with_ids_and_prompts() -> None:
    briefs = cli.load_briefs()
    assert {"ldo-breakout", "led-blinker"} <= set(briefs)
    assert all(b["prompt"] and b["id"] for b in briefs.values())


def test_checks_pass_for_a_complete_design() -> None:
    result = {
        "schematic": {"components": 9, "without_footprint": []},
        "erc": {"by_type": {"warning:x": 2}},
        "outline": {"width_mm": 20, "height_mm": 30},
        "board": {"footprints": 9, "segments": 40, "copper_layers": 2},
        "drc": {"errors": 0, "unconnected": 0, "parity": 0},
        "gerbers_export": True,
        "fab_folder": {"gerbers": 9, "drill": 1, "bom": 1, "positions": 2},
    }
    expect = {"copper_layers": 2, "max_width_mm": 30, "max_height_mm": 20, "min_components": 8}
    found = score.checks(result, expect)
    assert all(found.values()), found


def test_checks_fail_for_unrouted_oversized_boards() -> None:
    result = {
        "schematic": {"components": 3, "without_footprint": ["R1"]},
        "erc": {"by_type": {"error:pin_not_connected": 1}},
        "outline": {"width_mm": 40, "height_mm": 30},
        "board": {"footprints": 2, "segments": 0, "copper_layers": 4},
        "drc": {"errors": 2, "unconnected": 5, "parity": 1},
        "gerbers_export": False,
        "fab_folder": {},
    }
    found = score.checks(result, {"copper_layers": 2, "max_width_mm": 30, "max_height_mm": 20})
    assert found["project exists"]
    failed = {name for name, ok in found.items() if not ok}
    assert failed == set(found) - {"project exists", "schematic has parts", "board has an outline"}


def test_report_shows_prompt_and_pictures(tmp_path: Path) -> None:
    case = {
        "brief": {"id": "b1", "title": "T", "prompt": "Make <a> board"},
        "folder": str(tmp_path / "b1"),
        "instructions": "rules",
        "score": {"checks": {"project exists": True}, "complete": True},
        "pictures": {"board top": "b1/pictures/board-top.svg"},
        "session": {"tool_calls": 3},
        "calls_in_order": ["mcp__okm__open_project"],
    }
    page = report.write(tmp_path, [case]).read_text("utf-8")
    assert "Make &lt;a&gt; board" in page
    assert 'src="b1/pictures/board-top.svg"' in page
    assert "open_project" in page


def test_values_compare_in_one_form() -> None:
    from harness.prompt_eval.reference import _value_key

    assert _value_key("4k7") == _value_key("4.7k") == _value_key("4,7K")
    assert _value_key("100nF") == _value_key("100n")
    assert _value_key("2R2") == _value_key("2.2")
    assert _value_key("74HC125") == "74hc125"


def test_compare_counts_kinds_values_and_lined_up_netlists() -> None:
    from harness.prompt_eval.reference import compare

    nodes = frozenset({("R1", "1"), ("C1", "1")})
    original = {
        "parts": {
            "R1": {"value": "4k7", "footprint": "R:R_0805", "lib_id": "Device:R"},
            "C1": {"value": "100n", "footprint": "C:C_0805", "lib_id": "Device:C"},
        },
        "netlist": {"components": {}, "nets": {nodes: "N"}},
        "nets": 1,
        "board": {"copper_layers": 2},
        "outline": {"width_mm": 30, "height_mm": 20},
    }
    built = {
        **original,
        "parts": {
            "R1": {"value": "4.7k", "footprint": "Lib:R_0805", "lib_id": "Device:R"},
            "C1": {"value": "1u", "footprint": "C:C_0805", "lib_id": "Device:C"},
        },
    }
    found = compare(original, built)
    assert found["kinds"] == {"C": {"original": 1, "built": 1}, "R": {"original": 1, "built": 1}}
    assert found["value_overlap"] == 0.333
    assert found["footprint_overlap"] == 1.0
    assert found["missing_values"] == ["C:100n"]
    assert "netlist" in found


def test_trace_shows_narration_calls_errors_and_hidden_thinking() -> None:
    from harness.prompt_eval import trace

    events = [
        {
            "type": "assistant",
            "message": {
                "content": [
                    {"type": "thinking", "thinking": ""},
                    {"type": "text", "text": "Creating the project first."},
                    {"type": "tool_use", "id": "a", "name": "mcp__okm__create_project",
                     "input": {"name": "x"}},
                ]
            },
        },
        {
            "type": "user",
            "message": {"content": [{"type": "tool_result", "tool_use_id": "a",
                                     "is_error": True, "content": "no such folder"}]},
        },
        {"type": "result", "result": "Done."},
    ]  # fmt: skip
    text = trace.markdown(events, "t")
    assert "Creating the project first." in text
    assert '**1. `create_project`** `{"name": "x"}`' in text
    assert "error from `create_project`:** no such folder" in text
    assert "thought 1 times" in text
    assert text.rstrip().endswith("Done.")


def test_narration_is_asked_for_unless_turned_off(tmp_path: Path) -> None:
    from harness.prompt_eval.session import instructions

    assert "Narrate as you work" in instructions(tmp_path, skills=False)
    assert "Narrate" not in instructions(tmp_path, skills=False, narrate=False)
