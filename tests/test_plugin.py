# SPDX-License-Identifier: Apache-2.0
"""The Claude Code plugin in plugin/: its manifests, its skills, and the tool names they use."""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

import pytest

from open_kicad_mcp.errors import ErrorKind
from open_kicad_mcp.tools.meta import META_TOOLS
from open_kicad_mcp.toolsets import discover

PLUGIN = Path(__file__).parents[1] / "plugin"
SKILLS = ("kicad-basics", "kicad-schematic", "kicad-pcb", "kicad-review", "kicad-manufacture")
#: Snake-case words in code spans that are neither tools, schema members nor error kinds.
OTHER_WORDS = {
    # reason and warning codes the skills quote from the spec
    "file_open_in_kicad",
    "file_edit_not_in_editor",
    "duplicate_reference",
    "net_settings_upgraded",
    "reference_shared_across_uses",
    "skipped_missing_footprint",
    "known_rules",
    "required_version",
}
SNAKE = re.compile(r"\b[a-z][a-z0-9]*(?:_[a-z0-9]+)+\b")


def _schema_words(schema: Any, into: set[str]) -> None:
    if isinstance(schema, dict):
        for key, value in schema.items():  # pyright: ignore[reportUnknownVariableType]
            if key == "properties" and isinstance(value, dict):
                into.update(str(k) for k in value)  # pyright: ignore[reportUnknownVariableType]
            if key in ("enum", "const"):
                values = value if isinstance(value, list) else [value]  # pyright: ignore[reportUnknownVariableType]
                into.update(v for v in values if isinstance(v, str))  # pyright: ignore[reportUnknownVariableType]
            _schema_words(value, into)
    elif isinstance(schema, list):
        for item in schema:  # pyright: ignore[reportUnknownVariableType]
            _schema_words(item, into)


def _tools() -> dict[str, Any]:
    found = {t.name: t for t in META_TOOLS}
    found.update({t.name: t for toolset in discover() for t in toolset.tools})
    return found


def _texts() -> dict[Path, str]:
    return {path: path.read_text("utf-8") for path in sorted(PLUGIN.rglob("*.md"))}


def _code_words(text: str) -> set[str]:
    spans = re.findall(r"`([^`\n]+)`", text)
    return {word for span in spans for word in SNAKE.findall(span)}


def test_manifests() -> None:
    manifest = json.loads((PLUGIN / ".claude-plugin" / "plugin.json").read_text("utf-8"))
    assert manifest["name"] == "open-kicad-mcp"
    assert manifest["license"] == "Apache-2.0"
    servers = json.loads((PLUGIN / manifest["mcpServers"]).read_text("utf-8"))["mcpServers"]
    [server] = servers.values()
    assert server["command"] == "uvx"
    assert server["args"][:2] == ["open-kicad-mcp", "serve"]
    assert server["args"][-2:] == ["--transport", "stdio"]


@pytest.mark.parametrize("name", SKILLS)
def test_skill_front_matter(name: str) -> None:
    text = (PLUGIN / "skills" / name / "SKILL.md").read_text("utf-8")
    match = re.match(r"---\n(.*?)\n---\n", text, re.S)
    assert match, name
    fields = dict(line.split(": ", 1) for line in match.group(1).splitlines())
    assert fields["name"] == name
    assert 80 <= len(fields["description"]) <= 1024
    assert len(text.splitlines()) <= 80, "keep SKILL.md lean; details go in reference/"
    for link in re.findall(r"\]\(([^)]+)\)", text):
        assert (PLUGIN / "skills" / name / link).is_file(), link


def test_every_tool_named_in_the_plugin_exists() -> None:
    tools = _tools()
    words = set(tools) | {kind.value for kind in ErrorKind} | OTHER_WORDS
    for tool in tools.values():
        for model in (tool.input, tool.output):
            _schema_words(model.model_json_schema(), words)
    unknown = {
        f"{path.relative_to(PLUGIN)}: {word}"
        for path, text in _texts().items()
        for word in _code_words(text)
        if word not in words
    }
    assert not unknown, sorted(unknown)


def test_the_skills_name_many_real_tools() -> None:
    """A guard on the check above: tool names really are being found."""
    tools = _tools()
    named = {word for text in _texts().values() for word in _code_words(text) if word in tools}
    assert len(named) > 100
    assert {"update_pcb_from_schematic", "check_pcb_readiness", "refill_zones"} <= named


def test_no_files_outside_the_plugin_layout() -> None:
    allowed = re.compile(r"^(\.claude-plugin/plugin\.json|\.mcp\.json|skills/[a-z-]+/.+\.md)$")
    stray = [
        str(p.relative_to(PLUGIN))
        for p in PLUGIN.rglob("*")
        if p.is_file() and not allowed.match(str(p.relative_to(PLUGIN)))
    ]
    assert not stray
