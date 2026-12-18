# SPDX-License-Identifier: Apache-2.0
"""Run open-kicad-mcp as an isolated MCP stdio process and reduce its replies to plain data."""

from __future__ import annotations

import contextlib
import json
import os
import re
import sys
from collections.abc import AsyncIterator, Collection, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import anyio
import psutil
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from mcp.types import PaginatedRequestParams

from .isolation import isolate, offline_endpoint

HARNESS = Path(__file__).resolve().parent.parent
REPOSITORY = HARNESS.parent
OKM = "okm"
CALL_TIMEOUT_S = 90.0
_SLUG = re.compile(r"[A-Za-z][A-Za-z0-9]*(?:[_-][A-Za-z0-9]+)*")
_RPC_KINDS = {-32601: "unknown_tool", -32602: "invalid_argument"}


@dataclass(frozen=True)
class ServerConfig:
    name: str
    command: str
    args: tuple[str, ...] = ()
    env: Mapping[str, str] = field(default_factory=dict)
    readable: tuple[Path, ...] = ()


def okm_config() -> ServerConfig:
    readable = {Path(sys.prefix), Path(sys.base_prefix).resolve(), REPOSITORY / "src"}
    # A virtual environment's interpreter is a chain of links, often through a version alias
    # (a linked folder), and each link has to be readable.
    link = Path(sys.executable)
    while link.is_symlink():
        link = link.parent / link.readlink()
        readable.add(link.parent.parent)
    return ServerConfig(OKM, sys.executable, ("-m", "open_kicad_mcp"), {}, tuple(sorted(readable)))


@dataclass
class Reply:
    """One observed outcome. ``failure`` means the server broke, not that the tool refused."""

    ok: bool = False
    data: Any = None
    error_kind: str | None = None
    failure: str | None = None
    notifications: int = 0


def _error_kind(data: Any) -> str | None:
    """The machine-readable error name, if the reply has one. Prose is never kept."""
    if not isinstance(data, dict):
        return None
    nested = data.get("error")
    places: list[Any] = []
    if isinstance(nested, dict):
        places += [nested.get(key) for key in ("kind", "code", "type")]
    else:
        places.append(nested)
    places += [data.get(key) for key in ("kind", "error_kind", "code", "error_code")]
    for value in places:
        if isinstance(value, str) and _SLUG.fullmatch(value):
            return value
    return None


def reduce_result(raw: dict[str, Any]) -> Reply:
    """Turn a serialised ``CallToolResult`` into a reply."""
    data = raw.get("structured_content")
    texts = [c.get("text", "") for c in raw.get("content", []) if c.get("type") == "text"]
    if data is None:
        with contextlib.suppress(ValueError, IndexError):
            data = json.loads(texts[0])
    refused = bool(raw.get("is_error"))
    if isinstance(data, dict) and (data.get("success") is False or data.get("error")):
        refused = True
    if refused:
        return Reply(False, data, _error_kind(data))
    return Reply(True, data)


class Server:
    """A connected session."""

    def __init__(self, session: ClientSession, version: str, counter: list[int]) -> None:
        self._session = session
        self._counter = counter
        self.version = version
        self.schemas: dict[str, dict[str, Any]] = {}

    async def list_tools(self) -> Reply:
        start = len(self._counter)
        try:
            with anyio.fail_after(CALL_TIMEOUT_S):
                listed = await self._session.list_tools()
                tools = list(listed.tools)
                while listed.next_cursor:
                    listed = await self._session.list_tools(
                        params=PaginatedRequestParams(cursor=listed.next_cursor)
                    )
                    tools += listed.tools
        except Exception as exc:
            return Reply(failure=_failure(exc))
        # Only names and types survive: descriptions are dropped here and never stored.
        self.schemas = {tool.name: argument_types(tool.input_schema) for tool in tools}
        return Reply(True, {"tools": sorted(self.schemas)}, None, None, len(self._counter) - start)

    async def call(self, tool: str, arguments: dict[str, Any]) -> Reply:
        start = len(self._counter)
        try:
            with anyio.fail_after(CALL_TIMEOUT_S):
                result = await self._session.call_tool(tool, arguments)
                await anyio.sleep(0.05)  # let a notification sent after the reply arrive
            reply = reduce_result(result.model_dump(mode="json"))
        except Exception as exc:
            code = getattr(getattr(exc, "error", None), "code", None)
            if code in _RPC_KINDS:
                reply = Reply(False, None, _RPC_KINDS[code])
            else:
                reply = Reply(failure=_failure(exc))
        reply.notifications = len(self._counter) - start
        return reply


def _failure(exc: BaseException) -> str:
    """The kind of breakage only, without the message."""
    code = getattr(getattr(exc, "error", None), "code", None)
    return type(exc).__name__ + (f" {code}" if code is not None else "")


def argument_types(schema: Mapping[str, Any]) -> dict[str, Any]:
    """Property names, types, allowed values and the required list, also of nested objects.

    Nothing else of an input schema is kept.
    """
    types: dict[str, Any] = {}
    allowed: dict[str, Any] = {}
    nested: dict[str, Any] = {}
    for name, entry in (schema.get("properties") or {}).items():
        kinds: list[str] = []
        for option in [entry, *entry.get("anyOf", []), *entry.get("oneOf", [])]:
            kind = option.get("type")
            kinds += kind if isinstance(kind, list) else [kind] if kind else []
            items = option.get("items") or {}
            for inner in (option, items):
                if inner.get("properties"):
                    nested[name] = argument_types(inner)
                if "enum" in inner:
                    allowed[name] = inner["enum"]
        types[name] = sorted(set(kinds))
    result: dict[str, Any] = {"types": types, "required": sorted(schema.get("required") or [])}
    result |= {"allowed": allowed} if allowed else {}
    return result | ({"nested": nested} if nested else {})


@contextlib.asynccontextmanager
async def connect(
    config: ServerConfig,
    root: Path,
    *,
    work: Path,
    launched: Collection[Path] = (),
    endpoint: str | None = None,
    okm_env: Mapping[str, str] | None = None,
) -> AsyncIterator[Server]:
    """Start ``config`` inside ``root`` under the isolation profile."""
    env = dict(config.env)
    env["KICAD_API_SOCKET"] = endpoint or offline_endpoint(root)
    # Scenario settings go first, so they cannot loosen the sandbox.
    env |= {**(okm_env or {}), "OKM_TEST_SANDBOX": "1", "OKM_ALLOWED_ROOTS": str(work)}
    # The only socket OKM may try: the launched KiCad's, or the private path nobody serves.
    env["OKM_SANDBOX_SOCKETS"] = env["KICAD_API_SOCKET"].removeprefix("ipc://")
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    wrapped = isolate(
        root, config.command, config.args, env=env, readable=config.readable, launched=launched
    )
    changed: list[int] = []

    async def on_message(message: Any) -> None:
        method = getattr(message, "method", getattr(getattr(message, "root", None), "method", ""))
        if method == "notifications/tools/list_changed":
            changed.append(1)

    before = {child.pid for child in psutil.Process().children(recursive=True)}
    parameters = StdioServerParameters(
        command=wrapped.command, args=wrapped.args, env=wrapped.env, cwd=wrapped.cwd
    )
    started: list[psutil.Process] = []
    with Path(os.devnull).open("w") as sink:
        try:
            async with (
                stdio_client(parameters, errlog=sink) as (reader, writer),
                ClientSession(reader, writer, message_handler=on_message) as session,
            ):
                with anyio.fail_after(60):
                    hello = await session.initialize()
                server = Server(session, hello.server_info.version, changed)
                try:
                    yield server
                finally:
                    children = psutil.Process().children(recursive=True)
                    started = [child for child in children if child.pid not in before]
        finally:
            for process in started:  # only our own descendants; psutil guards against pid reuse
                with contextlib.suppress(psutil.Error):
                    process.kill()
