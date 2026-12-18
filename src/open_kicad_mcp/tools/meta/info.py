# SPDX-License-Identifier: Apache-2.0
"""Meta-tools that describe the server process."""

from __future__ import annotations

import os
import platform
import sys
import time
from dataclasses import asdict
from importlib.metadata import version
from typing import Annotated, Any, Literal

from mcp_types.version import MODERN_PROTOCOL_VERSIONS
from pydantic import Field

from open_kicad_mcp import __version__
from open_kicad_mcp.calls import BUFFER_SIZE
from open_kicad_mcp.errors import OkmError
from open_kicad_mcp.server import PROFILE_META_KEY, STARTER_KIT, ToolContext
from open_kicad_mcp.toolsets import ToolInput, ToolOutput, ToolSpec


class RecentCallsInput(ToolInput):
    limit: Annotated[int, Field(ge=0, le=100, description="0 returns everything buffered.")] = 20
    status: list[Literal["ok", "error", "not_found", "partial", "uncertain"]] | None = None
    tool: str | None = None


class RecentCallsOutput(ToolOutput):
    calls: list[dict[str, Any]]
    count: int
    limit_applied: int
    buffer_size: int
    hint: str


async def get_recent_calls(args: RecentCallsInput, ctx: ToolContext) -> RecentCallsOutput:
    records = [
        r.to_dict()
        for r in reversed(ctx.app.calls.records)
        if (args.status is None or r.status in args.status)
        and (args.tool is None or r.tool == args.tool)
    ]
    records = records[: args.limit or None]
    return RecentCallsOutput(
        calls=records,
        count=len(records),
        limit_applied=args.limit,
        buffer_size=BUFFER_SIZE,
        hint="Newest first. Arguments and results are never recorded, only their sizes.",
    )


class ServerStatsInput(ToolInput):
    pass


class ServerStatsOutput(ToolOutput):
    started_at_ms: int
    uptime_ms: int
    total_calls: int
    ok_calls: int
    error_calls: int
    not_found_calls: int
    partial_calls: int
    uncertain_calls: int
    per_tool: dict[str, dict[str, Any]]
    call_log: dict[str, Any]


async def get_server_stats(args: ServerStatsInput, ctx: ToolContext) -> ServerStatsOutput:
    log = ctx.app.calls
    counters = log.per_tool.values()
    errors = sum(c.errors for c in counters)
    missing = sum(c.not_found for c in counters)
    partial = sum(c.partial for c in counters)
    return ServerStatsOutput(
        started_at_ms=log.started_at_ms,
        uptime_ms=int(time.time() * 1000) - log.started_at_ms,
        total_calls=log.total,
        ok_calls=log.total - errors - missing - partial,
        error_calls=errors,
        not_found_calls=missing,
        partial_calls=partial,
        uncertain_calls=sum(c.uncertain for c in counters),
        per_tool={name: asdict(c) for name, c in log.per_tool.items()},
        call_log={
            "enabled": log.path is not None,
            "path": str(log.path) if log.path else None,
            "write_errors": log.write_errors,
        },
    )


class ServerInfoInput(ToolInput):
    probe: Annotated[
        bool, Field(description="Probe KiCad now; false reports the last cached probe.")
    ] = True
    timeout_seconds: Annotated[int, Field(ge=1, le=60)] = 5


class ServerInfoOutput(ToolOutput):
    server: dict[str, Any]
    mode: str
    mode_source: str
    mode_warning: str | None
    toolsets: dict[str, Any]
    configuration: dict[str, Any]
    kicad_cli: dict[str, Any]
    kicad_gui: dict[str, Any]
    ipc: dict[str, Any]
    capabilities: dict[str, Any] | None
    call_log: dict[str, Any]


async def get_server_info(args: ServerInfoInput, ctx: ToolContext) -> ServerInfoOutput:
    settings, kicad = ctx.settings, ctx.kicad
    for text in settings.warnings:
        ctx.warn("configuration", text)
    view = kicad.capabilities()
    probe = await view.get(timeout_s=args.timeout_seconds) if args.probe else view.cached()
    cli, gui = kicad.cli(), kicad.gui()
    major = (probe.kicad_version or "").split(".", 1)[0] if probe else ""
    if major.isdigit() and int(major) < 10:
        ctx.warn("kicad_cli_older_than_baseline", f"KiCad {major} lacks some KiCad 10 features.")
    elif major.isdigit() and int(major) > 10:
        ctx.warn("kicad_version_best_effort", f"KiCad {major} is supported on a best-effort basis.")

    ipc: dict[str, Any] = {
        "configured": False,
        "endpoint": None,
        "origin": "unresolved",
        "origin_path": None,
        "token_set": bool(os.environ.get("KICAD_API_TOKEN")),
        "reachable": probe.ipc_reachable if probe else None,
        "ipc_failure": probe.ipc_failure.to_dict() if probe and probe.ipc_failure else None,
    }
    try:
        endpoint = kicad.endpoint()
    except OkmError as exc:  # the sandbox refused the socket
        ipc["ipc_failure"] = {"kind": "access_denied", "message": exc.message}
    else:
        ipc.update(
            configured=endpoint.configured,
            endpoint=endpoint.redacted(),
            origin=endpoint.origin,
            origin_path=endpoint.origin_path,
        )
        if not endpoint.configured:
            message = "No KiCad API socket was found."
            ipc.update(reachable=False, ipc_failure={"kind": "not_configured", "message": message})

    capabilities = None
    if probe is not None:
        capabilities = {**probe.to_dict(), "age_s": round(probe.age_s, 1)}
    status = "not_probed" if cli.path else "not_found"
    transports = ctx.app.active_transports
    return ServerInfoOutput(
        server={
            "name": "open-kicad-mcp",
            "version": __version__,
            "commit": None,
            "python_version": platform.python_version(),
            "mcp_sdk_version": version("mcp"),
            "protocol_version": MODERN_PROTOCOL_VERSIONS[-1],
            "platform": {"os": platform.system(), "arch": platform.machine()},
            "executable": sys.executable,
            "pid": os.getpid(),
            "transports": list(transports),
            "http_address": settings.http_address if "http" in transports else None,
        },
        mode=settings.mode,
        mode_source=settings.mode_source,
        mode_warning=settings.mode_warning,
        toolsets={
            "starter_kit": list(STARTER_KIT),
            "eager": settings.eager_toolsets,
            "auto_load": settings.auto_load_toolsets,
            "profile_header_key": PROFILE_META_KEY,
        },
        configuration={
            "source": settings.config_source,
            "selected_path": str(settings.config_path) if settings.config_path else None,
            "skipped_existing_paths": [str(p) for p in settings.skipped_config_paths],
            "environment_overrides": list(settings.environment_overrides),
            "allowed_roots": [str(p) for p in settings.allowed_roots],
            "data_dir": str(settings.data_dir),
        },
        kicad_cli={
            "path": cli.path,
            "path_source": cli.source,
            "version": probe.cli_version if probe else None,
            "probe_status": probe.cli_status if probe else status,
            "message": probe.cli_message if probe else None,
        },
        kicad_gui={
            "path": gui.path,
            "path_source": gui.source,
            "probe_status": "ok" if gui.path else "not_found",
        },
        ipc=ipc,
        capabilities=capabilities,
        call_log={
            "enabled": settings.call_log is not None,
            "path": str(settings.call_log) if settings.call_log else None,
        },
    )


INFO_TOOLS = (
    ToolSpec(
        name="get_recent_calls",
        description="Return the most recent tool calls handled by this server, newest first.",
        input=RecentCallsInput,
        output=RecentCallsOutput,
        handler=get_recent_calls,
        idempotent=False,
    ),
    ToolSpec(
        name="get_server_stats",
        description="Return call counts and timings for this server process.",
        input=ServerStatsInput,
        output=ServerStatsOutput,
        handler=get_server_stats,
        idempotent=False,
        aliases=("server_stats",),
    ),
    ToolSpec(
        name="get_server_info",
        description="Describe this server: its version, configuration and mode, and which KiCad "
        "it uses and what that KiCad can do.",
        input=ServerInfoInput,
        output=ServerInfoOutput,
        handler=get_server_info,
        aliases=("get_installation_info",),
    ),
)
