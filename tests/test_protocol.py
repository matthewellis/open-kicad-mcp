# SPDX-License-Identifier: Apache-2.0
"""Protocol conformance: stateless HTTP, stdio framing, visibility and the error envelope."""

from __future__ import annotations

import json
import subprocess
import sys
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import anyio
import httpx2 as httpx
import pytest
from pydantic import Field

from open_kicad_mcp.errors import ErrorKind, OkmError
from open_kicad_mcp.handles import encode_profile
from open_kicad_mcp.server import (
    PROFILE_META_KEY,
    OkmServer,
    ToolContext,
    _error_result,
    build_server,
)
from open_kicad_mcp.settings import Settings, StartupError, load_settings
from open_kicad_mcp.toolsets import Record, ToolInput, ToolOutput, Toolset, ToolSpec

VERSION = "2026-07-28"


class EchoInput(ToolInput):
    text: str = "x"


class EchoOutput(ToolOutput):
    text: str


async def echo(args: EchoInput, ctx: ToolContext) -> EchoOutput:
    if args.text == "boom":
        raise RuntimeError("private detail")
    return EchoOutput(text=args.text)


def spec(name: str, mode_class: Any = "read") -> ToolSpec:
    text = f"Run {name.replace('_', ' ')}. More detail."
    return ToolSpec(name, text, EchoInput, EchoOutput, echo, mode_class)


TOOLSETS = [
    Toolset("project", "project", "Project files.", (spec("read_it"), spec("write_it", "write"))),
    Toolset("import", "project", "Foreign designs.", (spec("import_a"), spec("import_b"))),
    Toolset("export", "export", "Plots.", (spec("export_gerbers", "export"),)),
]


@asynccontextmanager
async def http(server: OkmServer) -> AsyncIterator[httpx.AsyncClient]:
    app = server.http_app()
    async with server.mcp.session_manager.run():
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(
            transport=transport, base_url="http://127.0.0.1:8765"
        ) as client:
            yield client


def make(**settings: Any) -> OkmServer:
    """A server that starts with the starter kit, where handles have something to show."""
    values = {"transport": "http", "eager_toolsets": False, **settings}
    return build_server(Settings(**values), TOOLSETS)


async def send(
    client: httpx.AsyncClient,
    method: str,
    params: dict[str, Any] | None = None,
    *,
    profile: str | None = None,
    headers: dict[str, str] | None = None,
) -> httpx.Response:
    meta: dict[str, Any] = {
        "io.modelcontextprotocol/protocolVersion": VERSION,
        "io.modelcontextprotocol/clientCapabilities": {},
    }
    if profile is not None:
        meta[PROFILE_META_KEY] = profile
    params = {**(params or {}), "_meta": meta}
    all_headers = {
        "MCP-Protocol-Version": VERSION,
        "Mcp-Method": method,
        "Accept": "application/json, text/event-stream",
        **({"Mcp-Name": params["name"]} if "name" in params else {}),
        **(headers or {}),
    }
    body = {"jsonrpc": "2.0", "id": 1, "method": method, "params": params}
    return await client.post("/mcp", json=body, headers=all_headers)


async def call(client: httpx.AsyncClient, name: str, /, **arguments: Any) -> dict[str, Any]:
    response = await send(client, "tools/call", {"name": name, "arguments": arguments})
    assert response.status_code == 200, response.text
    return response.json()["result"]


def names(response: httpx.Response) -> set[str]:
    return {t["name"] for t in response.json()["result"]["tools"]}


async def test_request_without_handshake_or_session() -> None:
    async with http(make()) as client:
        found = await send(client, "server/discover")
        assert found.status_code == 200
        assert VERSION in found.json()["result"]["supportedVersions"]
        listed = await send(client, "tools/list")
        result = listed.json()["result"]
        assert result["resultType"] == "complete"
        assert result["cacheScope"] == "private"
        assert "mcp-session-id" not in listed.headers
        assert {"list_toolsets", "read_it"} <= names(listed)
        assert "import_a" not in names(listed)
        assert (await client.get("/health")).text == "ok"


async def test_every_allowed_tool_is_listed_by_default() -> None:
    """MCP 2026-07-28: one stable list per server; deferring definitions is the client's job."""
    server = build_server(Settings(), TOOLSETS)

    class Ctx:
        request = None
        protocol_version = "2026-07-28"
        meta = None
        request_id = 1

    listed = await server.list_tools(Ctx(), None)  # pyright: ignore[reportArgumentType]
    assert {t.name for t in listed.tools} == set(server.registry.tools)
    assert listed.ttl_ms > 0
    again = await server.list_tools(Ctx(), None)  # pyright: ignore[reportArgumentType]
    assert [t.name for t in again.tools] == [t.name for t in listed.tools]


async def test_protocol_errors_over_http() -> None:
    async with http(make()) as client:
        assert (await send(client, "nope")).status_code == 404
        mismatch = await send(client, "tools/list", headers={"Mcp-Method": "tools/call"})
        assert (mismatch.status_code, mismatch.json()["error"]["code"]) == (400, -32020)
        unknown = await send(client, "tools/call", {"name": "frobnicate", "arguments": {}})
        assert unknown.json()["error"]["code"] == -32602
        assert unknown.json()["error"]["data"]["kind"] == "unknown_tool"
        headers = {"MCP-Protocol-Version": VERSION}
        assert (await client.get("/mcp", headers=headers)).status_code == 405
        assert (await client.delete("/mcp", headers=headers)).status_code == 405


async def test_scn_sc_x_003() -> None:
    async with http(make()) as client:
        evil = await send(client, "tools/list", headers={"Origin": "http://evil.example"})
        local = await send(client, "tools/list", headers={"Origin": "http://localhost:3000"})
        assert (evil.status_code, local.status_code) == (403, 200)
    with pytest.raises(StartupError, match="OKM_HTTP_AUTH_ISSUER"):
        load_settings(env={"OKM_TRANSPORT": "http", "OKM_HTTP_ADDRESS": "0.0.0.0:8765"})


async def test_authorization_is_enforced() -> None:
    server = make(
        http_auth_issuer="https://issuer.example", http_resource_uri="http://127.0.0.1:8765/mcp"
    )
    async with http(server) as client:
        refused = await send(client, "tools/list")
        assert refused.status_code == 401
        assert "resource_metadata=" in refused.headers["www-authenticate"]
        metadata = await client.get("/.well-known/oauth-protected-resource/mcp")
        assert metadata.json()["resource"] == "http://127.0.0.1:8765/mcp"


async def test_scn_sc_x_002_and_sc_meta_011() -> None:
    async with http(make()) as client:
        handle = (await call(client, "load_toolset", name="import"))["structuredContent"][
            "toolset_profile"
        ]
        assert "import_a" not in names(await send(client, "tools/list"))
        assert "import_a" in names(await send(client, "tools/list", profile=handle))
        active = await call(client, "get_active_toolsets", toolset_profile=handle)
        body = active["structuredContent"]
        assert [t["name"] for t in body["active_toolsets"]] == ["project", "import"]
        assert body["profile_source"] == "profile"
    async with http(make()) as restarted:
        assert "import_a" in names(await send(restarted, "tools/list", profile=handle))


async def test_scn_sc_meta_012() -> None:
    async with http(make()) as client:
        bad = await call(client, "get_active_toolsets", toolset_profile="garbage")
        assert bad["isError"]
        assert bad["structuredContent"]["error"]["reason"] == "malformed_profile"
        stale = await call(
            client, "get_active_toolsets", toolset_profile=encode_profile(["old_set", "import"])
        )
        body = stale["structuredContent"]
        assert [t["name"] for t in body["active_toolsets"]] == ["import"]
        assert body["warnings"][0]["code"] == "unknown_toolset_in_profile"
        assert (await send(client, "tools/list", profile="garbage")).status_code == 400


async def test_error_envelope() -> None:
    async with http(make()) as client:
        extra = await call(client, "read_it", bogus=1)
        assert extra["isError"]
        assert json.loads(extra["content"][0]["text"]) == extra["structuredContent"]
        error = extra["structuredContent"]["error"]
        assert (error["kind"], error["field"]) == ("invalid_argument", "bogus")
        secret = await call(client, "read_it", client_secret="hunter2")
        assert secret["structuredContent"]["error"]["reason"] == "credential_in_arguments"
        assert "hunter2" not in json.dumps(secret)
        for name in ("accessKey", "client-id", "API Key"):
            refused = await call(client, "read_it", **{name: "hunter2"})
            assert refused["structuredContent"]["error"]["reason"] == "credential_in_arguments"
        fault = await call(client, "read_it", text="boom")
        assert fault["structuredContent"]["error"]["kind"] == "internal_error"
        assert "private detail" not in json.dumps(fault)


async def test_scn_sc_meta_009() -> None:
    async with http(make()) as client:
        error = (await call(client, "import_a"))["structuredContent"]["error"]
        assert (error["kind"], error["toolset"]) == ("toolset_not_loaded", "import")
        recent = (await call(client, "get_recent_calls"))["structuredContent"]
        assert recent["calls"][0]["status"] == "not_found"
    async with http(make(auto_load_toolsets=True)) as client:
        body = (await call(client, "import_a"))["structuredContent"]
        assert body["warnings"][0]["code"] == "toolset_auto_loaded"


async def test_scn_sc_x_009_and_sc_meta_010() -> None:
    for raw, mode, shown in [
        ("readonly", "readonly", set[str]()),
        ("Read-Only", "readonly", set[str]()),
        ("banana", "readonly", set[str]()),
        ("manufacturing", "manufacturing", {"export_gerbers"}),
        ("write", "write", {"export_gerbers", "write_it"}),
    ]:
        settings = load_settings(
            env={"OKM_MODE": raw, "OKM_EAGER_TOOLSETS": "1", "OKM_TRANSPORT": "http"}
        )
        assert settings.mode == mode
        assert (settings.mode_source == "fail_closed") == (raw == "banana")
        async with http(build_server(settings, TOOLSETS)) as client:
            listed = names(await send(client, "tools/list"))
            assert listed & {"export_gerbers", "write_it"} == shown
            if mode == "readonly":
                error = (await call(client, "write_it"))["structuredContent"]["error"]
                assert error["kind"] == "not_permitted"


async def test_scn_sc_meta_013_and_014(tmp_path: Path) -> None:
    log = tmp_path / "logs" / "calls.jsonl"
    async with http(make(call_log=log)) as client:
        for _ in range(150):
            await call(client, "read_it", text="sensitive")
        recent = (await call(client, "get_recent_calls", limit=0))["structuredContent"]
        assert recent["count"] == 100
        assert "sensitive" not in json.dumps(recent)
        two = (await call(client, "get_recent_calls", limit=2))["structuredContent"]
        assert [c["tool"] for c in two["calls"]] == ["get_recent_calls", "read_it"]
        stats = (await call(client, "get_server_stats"))["structuredContent"]
        assert stats["total_calls"] == 152
        assert sum(t["total"] for t in stats["per_tool"].values()) == 152
    assert len(log.read_text().splitlines()) == 153


async def test_scn_sc_meta_007_and_008() -> None:
    async with http(make()) as client:
        body = (await call(client, "search_tools", query="import"))["structuredContent"]
        assert body["matches"][0]["tool"] == "import_a"
        assert body["matches"][0]["summary"] == "Run import a."
        assert body["toolsets_to_load"] == ["import"]
        cut = (await call(client, "search_tools", query="run", limit=1))["structuredContent"]
        assert cut["truncated"]
        assert cut["total_matches"] > 1
        none = await call(client, "search_tools", query="zzzz")
        assert not none["isError"]
        assert none["structuredContent"]["count"] == 0


class Stdio:
    """A raw newline-delimited JSON-RPC client for the real server process."""

    def __init__(self, tmp_path: Path) -> None:
        self.process = subprocess.Popen(
            [sys.executable, "-m", "open_kicad_mcp"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            cwd=tmp_path,
            env={"HOME": str(tmp_path), "OKM_TEST_SANDBOX": "1", "PATH": ""},
        )

    def write(self, line: str | dict[str, Any]) -> None:
        assert self.process.stdin
        text = line if isinstance(line, str) else json.dumps({"jsonrpc": "2.0", **line})
        self.process.stdin.write(text + "\n")
        self.process.stdin.flush()

    def read(self) -> dict[str, Any]:
        assert self.process.stdout
        return json.loads(self.process.stdout.readline())

    def finish(self) -> str:
        out, _ = self.process.communicate(timeout=10)
        return out


@pytest.fixture
def stdio(tmp_path: Path):
    client = Stdio(tmp_path)
    yield client
    client.process.kill()
    client.process.wait()


def initialize(client: Stdio) -> None:
    client.write(
        {
            "id": 0,
            "method": "initialize",
            "params": {
                "protocolVersion": "2025-11-25",
                "capabilities": {},
                "clientInfo": {"name": "test", "version": "1"},
            },
        }
    )
    assert client.read()["result"]["capabilities"]["tools"]["listChanged"]
    client.write({"method": "notifications/initialized"})


def test_scn_sc_x_001(stdio: Stdio) -> None:
    stdio.write("{bad json")
    reply = stdio.read()
    assert (reply["id"], reply["error"]["code"]) == (None, -32700)
    initialize(stdio)
    stdio.write({"id": 99, "result": {}})
    stdio.write({"id": 1, "method": "nope"})
    assert stdio.read()["error"]["code"] == -32601
    stdio.write({"id": 2, "method": "ping"})
    assert stdio.read()["result"] == {}
    assert stdio.finish() == ""


def test_modern_stdio_round_trip(stdio: Stdio) -> None:
    meta = {
        "io.modelcontextprotocol/protocolVersion": VERSION,
        "io.modelcontextprotocol/clientCapabilities": {},
    }
    stdio.write({"id": 1, "method": "tools/list", "params": {"_meta": meta}})
    before = stdio.read()["result"]
    assert "search_tools" in {t["name"] for t in before["tools"]}
    params = {"name": "unload_toolset", "arguments": {"name": "all"}, "_meta": meta}
    stdio.write({"id": 2, "method": "tools/call", "params": params})
    assert stdio.read()["result"]["structuredContent"]["profile_source"] == "profile"
    # The list must not change as a side effect of another request.
    stdio.write({"id": 3, "method": "tools/list", "params": {"_meta": meta}})
    assert stdio.read()["result"] == before
    assert stdio.finish() == ""


async def test_scn_sc_meta_003_to_006_legacy_process_state() -> None:
    """Older clients on stdio: loads change the process state, with one notification each."""
    from mcp.shared.message import SessionMessage
    from mcp.types import CallToolRequestParams, JSONRPCResponse, PaginatedRequestParams

    from open_kicad_mcp.server import StdioWriter

    class Ctx:
        request = None
        protocol_version = "2025-11-25"
        meta = None
        request_id = 1

    class Sink(list[Any]):
        async def send(self, item: Any) -> None:
            self.append(item.message)

    server, sink, ctx = build_server(Settings(eager_toolsets=False), TOOLSETS), Sink(), Ctx()
    writer = StdioWriter(sink, server.notify_after)

    async def run(tool: str, name: Any) -> Any:
        params = CallToolRequestParams(name=tool, arguments={"name": name})
        result = await server.call_tool(ctx, params)  # pyright: ignore[reportArgumentType]
        sink.clear()
        await writer.send(SessionMessage(JSONRPCResponse(jsonrpc="2.0", id=1, result={})))
        return result.structured_content, len(sink) - 1

    body, notes = await run("load_toolset", ["import", "nope", "import"])
    assert (body["loaded"], body["unknown"], body["tools_added"]) == (["import"], ["nope"], 2)
    assert (body["profile_source"], notes) == ("process", 1)
    assert sink[-1].method == "notifications/tools/list_changed"
    listed = await server.list_tools(ctx, PaginatedRequestParams())  # pyright: ignore[reportArgumentType]
    assert "import_a" in {t.name for t in listed.tools}
    body, notes = await run("load_toolset", "import")
    assert (body["already_loaded"], body["list_changed"], notes) == (["import"], False, 0)
    for name in (["x", "y"], "x"):
        body, notes = await run("load_toolset", name)
        assert (body["error"]["kind"], body["error"]["field"]) == ("invalid_argument", "name")
    body, notes = await run("unload_toolset", "import")
    assert (body["unloaded"], notes) == (["import"], 1)
    body, notes = await run("unload_toolset", "import")
    assert (body["not_loaded"], body["list_changed"], notes) == (["import"], False, 0)


def test_errors_never_show_credentials() -> None:
    error = OkmError(ErrorKind.INTERNAL_ERROR, "GET /?k=s3cret failed", urls=["a/s3cret"])
    result = _error_result(error, ["s3cret"])
    assert "s3cret" not in result.model_dump_json()
    assert result.structured_content is not None
    assert result.structured_content["error"]["urls"] == ["a/***"]


class Move(Record):
    from_: int = Field(alias="from")


class MoveOutput(ToolOutput):
    moves: list[Move]


async def test_results_use_the_names_of_the_output_schema() -> None:
    async def move(args: EchoInput, ctx: ToolContext) -> MoveOutput:
        return MoveOutput(moves=[Move.model_validate({"from": 1})])

    tool = ToolSpec("move_it", "Move it.", EchoInput, MoveOutput, move, "read")
    toolset = Toolset("project", "project", "Project files.", (tool,))
    async with http(build_server(Settings(transport="http"), [toolset])) as client:
        result = await call(client, "move_it")
    assert result["structuredContent"]["moves"] == [{"from": 1}]


async def test_a_tool_may_need_longer_than_the_usual_limit() -> None:
    async def slow(args: EchoInput, ctx: ToolContext) -> EchoOutput:
        await anyio.sleep(0.3)
        return EchoOutput(text="done")

    tool = ToolSpec("slow", "Slow.", EchoInput, EchoOutput, slow, time_needed=lambda _: 5)
    toolset = Toolset("project", "project", "Project files.", (tool,))
    for sources, failed in (({}, False), ({"tool_timeout_s": "environment"}, True)):
        settings = Settings(transport="http", tool_timeout_s=0.1, sources=sources)
        async with http(build_server(settings, [toolset])) as client:
            assert bool((await call(client, "slow")).get("isError")) is failed
