# SPDX-License-Identifier: Apache-2.0
"""The MCP server: request dispatch, visibility, and the stdio and HTTP transports.

Targets MCP 2026-07-28 (stateless). A request is served from its own content: the toolset
profile handle in ``_meta`` selects what is visible. Only clients of older revisions on stdio
get a process-wide loaded set, because the current revision forbids ``tools/list`` from
changing as a side effect of other requests (see docs/decision-log.md).
"""

from __future__ import annotations

import json
import logging
import re
import secrets
import time
from collections.abc import Collection, Iterable, Sequence
from dataclasses import dataclass, field
from typing import Any

import anyio
from mcp import types
from mcp.server.auth.settings import AuthSettings
from mcp.server.context import ServerRequestContext
from mcp.server.lowlevel.server import NotificationOptions, Server
from mcp.server.stdio import stdio_server
from mcp.server.subscriptions import InMemorySubscriptionBus, ListenHandler
from mcp.server.transport_security import TransportSecuritySettings
from mcp.shared.exceptions import MCPError
from mcp.shared.message import SessionMessage
from mcp_types.version import MODERN_PROTOCOL_VERSIONS
from pydantic import ValidationError
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import PlainTextResponse
from starlette.routing import Route

from . import __version__
from .auth import JwtVerifier
from .calls import CallLog
from .errors import ErrorKind, OkmError
from .handles import decode_profile
from .kicad.safety import current_tool
from .kicad_access import KiCadAccess
from .resources import read_resource, resource_templates
from .settings import Settings, check_http, load_settings
from .toolsets import MODE_ALLOWS, Notice, Registry, Toolset, ToolSpec, discover

logger = logging.getLogger(__name__)

PROFILE_META_KEY = "io.github.open-kicad-mcp/toolset_profile"
TOOL_LIST_TTL_MS = 300_000
STARTER_KIT = ("project", "config")
INSTRUCTIONS = (
    "open-kicad-mcp reads, edits, checks and exports KiCad designs. Lengths are in millimetres. "
    "Tools are grouped in toolsets; search_tools finds one by task. If the server lists only "
    "some toolsets, load_toolset adds more: send the toolset_profile it returns in the request "
    f"_meta key {PROFILE_META_KEY}."
)
_CREDENTIAL_WORDS = (
    "secret",
    "token",
    "password",
    "passwd",
    "apikey",
    "accesskey",
    "clientid",
)


@dataclass
class ToolContext:
    """What a handler may use: settings, the application, and this request's visibility."""

    app: OkmServer
    transport: str
    loaded: tuple[str, ...]
    profile_source: str
    #: True when this caller's loads change the process state (older clients on stdio).
    stateful: bool
    warnings: list[Notice] = field(default_factory=list[Notice])
    list_changed: bool = False
    #: Extra result blocks, such as images, sent after the JSON text.
    content: list[types.ContentBlock] = field(default_factory=list[types.ContentBlock])

    @property
    def settings(self) -> Settings:
        return self.app.settings

    @property
    def kicad(self) -> KiCadAccess:
        return self.app.kicad

    def warn(self, code: str, message: str) -> None:
        self.warnings.append(Notice(code=code, message=message))

    def use_profile(self, handle: str | None) -> None:
        """Apply a handle, dropping toolsets that this build does not have."""
        if handle is None:
            return
        names = decode_profile(handle)
        self.loaded = tuple(n for n in names if n in self.app.registry.toolsets)
        self.profile_source, self.stateful = "profile", False
        self.warnings = [w for w in self.warnings if w.code != "unknown_toolset_in_profile"]
        if missing := [n for n in names if n not in self.app.registry.toolsets]:
            self.warn("unknown_toolset_in_profile", "Unknown toolsets: " + ", ".join(missing))

    def set_loaded(self, names: Iterable[str]) -> bool:
        """Replace the loaded set; report whether it changed."""
        new = tuple(dict.fromkeys(names))
        changed = set(new) != set(self.loaded)
        self.loaded = new
        if self.stateful:
            self.app.process_loaded = new
            self.list_changed = self.list_changed or changed
        else:
            self.profile_source = "profile"
        return changed


def _scrub(value: Any, secret_values: Collection[str]) -> Any:
    """The same JSON value with every credential replaced."""
    if isinstance(value, str):
        for secret in secret_values:
            value = value.replace(secret, "***")
        return value
    if isinstance(value, dict):
        return {k: _scrub(v, secret_values) for k, v in value.items()}  # pyright: ignore[reportUnknownVariableType]
    if isinstance(value, list | tuple):
        return [_scrub(v, secret_values) for v in value]  # pyright: ignore[reportUnknownVariableType]
    return value


def _error_result(error: OkmError, secret_values: Collection[str] = ()) -> types.CallToolResult:
    body = {"error": _scrub(error.to_dict(), secret_values)}
    return types.CallToolResult(
        content=[types.TextContent(type="text", text=json.dumps(body, ensure_ascii=False))],
        structured_content=body,
        is_error=True,
    )


def _argument_path(location: Sequence[int | str]) -> str:
    path = "".join(f"[{p}]" if isinstance(p, int) else f".{p}" for p in location)
    return path.removeprefix(".")


def _invalid_arguments(exc: ValidationError, arguments: dict[str, Any]) -> OkmError:
    issues = exc.errors(include_url=False, include_input=False, include_context=False)
    for issue in issues:
        name = re.sub(r"[\W_]", "", str(issue["loc"][-1])).lower() if issue["loc"] else ""
        if issue["type"] == "extra_forbidden" and any(w in name for w in _CREDENTIAL_WORDS):
            return OkmError(
                ErrorKind.INVALID_ARGUMENT,
                "Credentials are read from the environment only, never from arguments.",
                reason="credential_in_arguments",
                hint="Replace this credential: it has been shown to the client.",
                field=_argument_path(issue["loc"]),
            )
    first = issues[0]
    return OkmError(
        ErrorKind.INVALID_ARGUMENT,
        first["msg"],
        reason=first["type"],
        field=_argument_path(first["loc"]),
    )


class OkmServer:
    def __init__(
        self, settings: Settings | None = None, toolsets: Iterable[Toolset] | None = None
    ) -> None:
        from .tools.meta import META_TOOLS

        self.settings = settings or load_settings()
        self.registry = Registry(META_TOOLS, discover() if toolsets is None else toolsets)
        self.calls = CallLog(self.settings.call_log)
        self.kicad = KiCadAccess(self.settings)
        self.bus = InMemorySubscriptionBus()
        self.active_transports: tuple[str, ...] = (
            ("stdio", "http") if self.settings.transport == "both" else (self.settings.transport,)
        )
        self.process_loaded = self.default_loaded
        #: Requests whose response must be followed by a list-changed notification (stdio).
        self.notify_after: set[types.RequestId] = set()
        self.mcp: Server[Any] = Server(
            "open-kicad-mcp",
            title="open-kicad-mcp",
            version=__version__,
            instructions=INSTRUCTIONS,
            on_list_tools=self.list_tools,
            on_call_tool=self.call_tool,
            on_list_resources=self.list_resources,
            on_list_resource_templates=self.list_resource_templates,
            on_read_resource=self.read_resource,
            on_subscriptions_listen=ListenHandler(self.bus),
            get_tool_input_schema=self._input_schema,
        )

    @property
    def default_loaded(self) -> tuple[str, ...]:
        names = self.registry.toolsets
        return tuple(
            names if self.settings.eager_toolsets else (n for n in STARTER_KIT if n in names)
        )

    def _input_schema(self, name: str) -> dict[str, Any] | None:
        entry = self.registry.tools.get(name)
        return entry[0].definition.input_schema if entry else None

    def _context(self, ctx: ServerRequestContext[Any, Any]) -> ToolContext:
        transport = "stdio" if ctx.request is None else "http"
        stateful = transport == "stdio" and ctx.protocol_version not in MODERN_PROTOCOL_VERSIONS
        context = ToolContext(
            app=self,
            transport=transport,
            loaded=self.process_loaded if stateful else self.default_loaded,
            profile_source="process" if stateful else "default",
            stateful=stateful,
        )
        handle = (ctx.meta or {}).get(PROFILE_META_KEY)
        if handle is not None:
            context.use_profile(handle if isinstance(handle, str) else "")
        return context

    async def list_tools(
        self, ctx: ServerRequestContext[Any, Any], params: types.PaginatedRequestParams | None
    ) -> types.ListToolsResult:
        try:
            context = self._context(ctx)
        except OkmError as exc:
            raise MCPError(types.INVALID_PARAMS, exc.message, exc.to_dict()) from exc
        visible = self.registry.visible(context.loaded, self.settings.mode)
        # Without a handle or process state, the list is fixed until the server restarts.
        fixed = context.profile_source == "default"
        return types.ListToolsResult(
            tools=[tool.definition for tool in visible],
            ttl_ms=TOOL_LIST_TTL_MS if fixed else 0,
        )

    async def list_resources(
        self, ctx: ServerRequestContext[Any, Any], params: types.PaginatedRequestParams | None
    ) -> types.ListResourcesResult:
        return types.ListResourcesResult(resources=[])  # only templates: see resources.py

    async def list_resource_templates(
        self, ctx: ServerRequestContext[Any, Any], params: types.PaginatedRequestParams | None
    ) -> types.ListResourceTemplatesResult:
        return types.ListResourceTemplatesResult(resource_templates=resource_templates(self))

    async def read_resource(
        self, ctx: ServerRequestContext[Any, Any], params: types.ReadResourceRequestParams
    ) -> types.ReadResourceResult:
        try:
            context = self._context(ctx)
        except OkmError as exc:
            raise MCPError(types.INVALID_PARAMS, exc.message, exc.to_dict()) from exc
        return await read_resource(self, context, params.uri)

    async def call_tool(
        self, ctx: ServerRequestContext[Any, Any], params: types.CallToolRequestParams
    ) -> types.CallToolResult:
        started, ts_ms = time.perf_counter(), int(time.time() * 1000)
        arguments = dict(params.arguments or {})
        entry = self.registry.tools.get(params.name)
        result: types.CallToolResult | None = None
        status, kind = "error", None
        try:
            context = self._context(ctx)
            result = await self._run(params.name, arguments, context)
            status = "ok"
            outcome = (result.structured_content or {}).get("outcome")
            if isinstance(outcome, dict) and outcome.get("status") in {"partial", "uncertain"}:  # pyright: ignore[reportUnknownMemberType]
                status = str(outcome["status"])  # pyright: ignore[reportUnknownArgumentType]
            if context.list_changed and ctx.request_id is not None:
                self.notify_after.add(ctx.request_id)
            return result
        except OkmError as exc:
            kind = exc.kind.value
            if exc.kind is ErrorKind.OUTCOME_UNCERTAIN:
                status = "uncertain"
            elif exc.kind in {ErrorKind.UNKNOWN_TOOL, ErrorKind.TOOLSET_NOT_LOADED}:
                status = "not_found"
            if exc.kind is ErrorKind.UNKNOWN_TOOL:
                raise MCPError(types.INVALID_PARAMS, exc.message, exc.to_dict()) from exc
            result = _error_result(exc, self.settings.credentials.values())
            return result
        except Exception:
            incident = secrets.token_hex(6)
            kind = ErrorKind.INTERNAL_ERROR.value
            logger.exception("tool %s failed (incident %s)", params.name, incident)
            result = _error_result(
                OkmError(
                    ErrorKind.INTERNAL_ERROR,
                    "The server hit an unexpected fault; its log has the details.",
                    incident_id=incident,
                )
            )
            return result
        finally:
            self.calls.record(
                ts_ms=ts_ms,
                tool=params.name,
                toolset=entry[1] if entry else None,
                duration_ms=round((time.perf_counter() - started) * 1000, 3),
                status=status,
                error_kind=kind,
                args_bytes=len(json.dumps(arguments).encode()),
                result_bytes=sum(len(c.model_dump_json()) for c in result.content) if result else 0,
                transport="stdio" if ctx.request is None else "http",
            )

    async def _run(
        self, name: str, arguments: dict[str, Any], context: ToolContext
    ) -> types.CallToolResult:
        entry = self.registry.tools.get(name)
        if entry is None:
            raise OkmError(ErrorKind.UNKNOWN_TOOL, f"Unknown tool: {name}", tool=name)
        tool, toolset = entry
        if tool.mode_class not in MODE_ALLOWS[self.settings.mode]:
            raise OkmError(
                ErrorKind.NOT_PERMITTED,
                f"{name} is not available in {self.settings.mode} mode.",
                tool=name,
                mode=self.settings.mode,
                mode_class=tool.mode_class,
            )
        if toolset is not None and toolset not in context.loaded:
            self._auto_load(tool, toolset, context)
        try:
            request = tool.input.model_validate(arguments)
        except ValidationError as exc:
            raise _invalid_arguments(exc, arguments) from exc
        current_tool.set(name)
        limit = self.settings.tool_timeout_s
        if tool.time_needed is not None and "tool_timeout_s" not in self.settings.sources:
            limit = max(limit, tool.time_needed(request))  # a limit that the user set stands
        with anyio.move_on_after(limit) as scope:
            output = await tool.handler(request, context)
            output.warnings = [*context.warnings, *output.warnings]
            body = output.model_dump(mode="json", by_alias=True)
            return types.CallToolResult(
                content=[
                    types.TextContent(type="text", text=json.dumps(body, ensure_ascii=False)),
                    *context.content,
                ],
                structured_content=body,
            )
        assert scope.cancelled_caught
        raise OkmError(
            ErrorKind.EXTERNAL_TOOL_FAILED
            if tool.mode_class != "write"
            else ErrorKind.OUTCOME_UNCERTAIN,
            f"{name} did not finish within {limit:g} s.",
            reason="timeout",
            tool=name,
            operation=name,
        )

    def _auto_load(self, tool: ToolSpec, toolset: str, context: ToolContext) -> None:
        if not self.settings.auto_load_toolsets:
            raise OkmError(
                ErrorKind.TOOLSET_NOT_LOADED,
                f"{tool.name} is in the toolset {toolset}, which is not loaded.",
                hint=f"Call load_toolset with name {toolset!r}, then retry.",
                tool=tool.name,
                toolset=toolset,
            )
        if context.stateful:
            context.set_loaded([*context.loaded, toolset])
        else:
            context.warn("toolset_auto_loaded", f"Ran from the unloaded toolset {toolset}.")

    # Transports

    async def run_stdio(self) -> None:
        async with stdio_server() as (read, write):
            framed = StdioWriter(write, self.notify_after)
            await self.mcp.run(
                StdioReader(read, framed),
                framed,
                self.mcp.create_initialization_options(NotificationOptions(tools_changed=True)),
            )

    def http_app(self) -> Starlette:
        check_http(self.settings)
        host, port = self.settings.http_host_port
        names = ["127.0.0.1", "localhost", "[::1]"]
        origins = [f"http://{n}{suffix}" for n in names for suffix in ("", ":*")]
        hosts = [f"{n}{suffix}" for n in names for suffix in ("", ":*")]
        auth, verifier = None, None
        if self.settings.http_auth_issuer and self.settings.http_resource_uri:
            resource = self.settings.http_resource_uri
            verifier = JwtVerifier(self.settings.http_auth_issuer, resource)
            auth = AuthSettings.model_validate(
                {
                    "issuer_url": self.settings.http_auth_issuer,
                    "resource_server_url": resource,
                    "validate_token_resource": False,  # JwtVerifier checks the audience
                }
            )
            hosts += [resource.split("://", 1)[-1].split("/", 1)[0], f"{host}:{port}"]

        async def health(_: Request) -> PlainTextResponse:
            return PlainTextResponse("ok")

        return self.mcp.streamable_http_app(
            stateless_http=True,
            host=host,
            transport_security=TransportSecuritySettings(
                enable_dns_rebinding_protection=True,
                allowed_hosts=hosts,
                allowed_origins=[*origins, *self.settings.http_allowed_origins],
            ),
            auth=auth,
            token_verifier=verifier,
            custom_starlette_routes=[Route("/health", health, methods=["GET"])],
        )

    async def run_http(self) -> None:
        import uvicorn

        host, port = self.settings.http_host_port
        config = uvicorn.Config(
            self.http_app(), host=host, port=port, log_config=None, access_log=False
        )
        await uvicorn.Server(config).serve()

    async def run(self) -> None:
        if self.settings.transport == "stdio":
            await self.run_stdio()
        elif self.settings.transport == "http":
            await self.run_http()
        else:
            async with anyio.create_task_group() as group:
                group.start_soon(self.run_http)
                await self.run_stdio()
                group.cancel_scope.cancel()


class StdioWriter:
    """Adds one list-changed notification straight after the response that caused it."""

    def __init__(self, stream: Any, notify_after: set[types.RequestId]) -> None:
        self._stream = stream
        self.notify_after = notify_after

    async def send(self, item: SessionMessage) -> None:
        await self._stream.send(item)
        message = item.message
        if (
            isinstance(message, types.JSONRPCResponse | types.JSONRPCError)
            and message.id in self.notify_after
        ):
            self.notify_after.discard(message.id)
            note = types.JSONRPCNotification(
                jsonrpc="2.0", method="notifications/tools/list_changed"
            )
            await self._stream.send(SessionMessage(note))

    async def aclose(self) -> None:
        await self._stream.aclose()

    async def __aenter__(self) -> Any:
        await self._stream.__aenter__()
        return self

    async def __aexit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> bool | None:
        return await self._stream.__aexit__(exc_type, exc_val, exc_tb)


class StdioReader:
    """Answers lines that are not JSON-RPC, which the SDK would drop."""

    def __init__(self, stream: Any, writer: StdioWriter) -> None:
        self._stream = stream
        self._writer = writer

    @property
    def last_context(self) -> Any:
        return getattr(self._stream, "last_context", None)

    async def receive(self) -> SessionMessage | Exception:
        while True:
            item = await self._stream.receive()
            if not isinstance(item, Exception):
                return item
            parse = isinstance(item, ValidationError) and any(
                e["type"] == "json_invalid" for e in item.errors(include_url=False)
            )
            error = types.ErrorData(
                code=types.PARSE_ERROR if parse else types.INVALID_REQUEST,
                message="Parse error" if parse else "Invalid request",
            )
            reply = types.JSONRPCError(jsonrpc="2.0", id=None, error=error)
            await self._writer.send(SessionMessage(reply))

    async def aclose(self) -> None:
        await self._stream.aclose()

    def __aiter__(self) -> Any:
        return self

    async def __anext__(self) -> SessionMessage | Exception:
        try:
            return await self.receive()
        except anyio.EndOfStream:
            raise StopAsyncIteration from None

    async def __aenter__(self) -> Any:
        await self._stream.__aenter__()
        return self

    async def __aexit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> bool | None:
        return await self._stream.__aexit__(exc_type, exc_val, exc_tb)


def build_server(
    settings: Settings | None = None, toolsets: Iterable[Toolset] | None = None
) -> OkmServer:
    return OkmServer(settings, toolsets)
