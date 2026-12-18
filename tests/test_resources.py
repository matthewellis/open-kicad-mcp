# SPDX-License-Identifier: Apache-2.0
"""The read-only okm:// resources return what their tools return."""

from __future__ import annotations

import json
from pathlib import Path
from urllib.parse import quote

import pytest
from mcp import types
from mcp.shared.exceptions import MCPError

from tests.fixtures.generator import write_divider_project
from tests.helpers import Tools, _Request  # pyright: ignore[reportPrivateUsage]


async def read(tools: Tools, uri: str) -> dict[str, object]:
    params = types.ReadResourceRequestParams(uri=uri)
    result = await tools.server.read_resource(_Request(), params)  # pyright: ignore[reportArgumentType]
    (content,) = result.contents
    assert isinstance(content, types.TextResourceContents)
    assert content.uri == uri
    assert content.mime_type == "application/json"
    return json.loads(content.text)


async def test_templates_are_listed(tmp_path: Path) -> None:
    tools = Tools(tmp_path)
    result = await tools.server.list_resource_templates(_Request(), None)  # pyright: ignore[reportArgumentType]
    assert {t.uri_template for t in result.resource_templates} == {
        "okm://project/{path}",
        "okm://schematic/{path}/components",
        "okm://schematic/{path}/nets",
        "okm://board/{path}/summary",
        "okm://library/symbol/{lib_id}",
        "okm://library/footprint/{lib_id}",
    }
    listed = await tools.server.list_resources(_Request(), None)  # pyright: ignore[reportArgumentType]
    assert listed.resources == []


async def test_resources_match_their_tools(tmp_path: Path) -> None:
    project = write_divider_project(tmp_path / "p", name="demo")
    tools = Tools(tmp_path)
    for uri, tool, arguments in (
        (
            f"okm://project/{quote(str(project.project), safe='')}",
            "open_project",
            {"project": str(project.project)},
        ),
        (
            f"okm://schematic/{quote(str(project.schematic), safe='')}/components",
            "list_schematic_components",
            {"schematic": str(project.schematic)},
        ),
        (
            f"okm://schematic/{quote(str(project.schematic), safe='')}/nets",
            "list_schematic_nets",
            {"schematic": str(project.schematic)},
        ),
        (
            f"okm://board/{quote(str(project.board), safe='')}/summary",
            "get_board_info",
            {"board": str(project.board)},
        ),
    ):
        assert await read(tools, uri) == await tools.ok(tool, **arguments), uri


async def test_unknown_and_refused_resources(tmp_path: Path) -> None:
    tools = Tools(tmp_path)
    for uri in ("okm://nothing/x", "okm://schematic/%2Fx/other", "file:///etc/passwd"):
        with pytest.raises(MCPError) as caught:
            await read(tools, uri)
        assert caught.value.error.code == types.INVALID_PARAMS
    outside = f"okm://project/{quote('/etc/hosts', safe='')}"
    with pytest.raises(MCPError) as caught:
        await read(tools, outside)
    assert (caught.value.error.data or {})["kind"] == "path_not_allowed"
