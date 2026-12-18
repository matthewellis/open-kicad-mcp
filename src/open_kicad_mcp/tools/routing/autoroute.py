# SPDX-License-Identifier: Apache-2.0
"""The ``autoroute`` toolset: Freerouting by its command line, round trip through Specctra.

Flow: check_freerouting, export_specctra_dsn, route_specctra_dsn, plan_specctra_ses_import,
apply_specctra_ses; or autoroute for all of it in one call.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import tempfile
import time
from collections.abc import Sequence
from pathlib import Path
from typing import Annotated, Any, Literal

from pydantic import Field

from open_kicad_mcp.errors import ErrorKind, OkmError
from open_kicad_mcp.kicad import freerouting as fr
from open_kicad_mcp.kicad.board import read_board
from open_kicad_mcp.kicad.board.access import BoardRead
from open_kicad_mcp.kicad.board.schemas import ReadSource
from open_kicad_mcp.kicad.dsn_export import ExportOptions, export_dsn
from open_kicad_mcp.kicad.netclasses import read_project
from open_kicad_mcp.kicad.ses_plan import Plan, plan_session, sha256
from open_kicad_mcp.kicad.specctra import SpecctraError, parse_specctra
from open_kicad_mcp.server import ToolContext
from open_kicad_mcp.settings import resolve_path
from open_kicad_mcp.toolsets import Record, ToolInput, ToolOutput

Json = dict[str, Any]
Interface = Literal["auto", "mcp", "cli"]


def bad(field: str, message: str, reason: str, **extra: Any) -> OkmError:
    return OkmError(ErrorKind.INVALID_ARGUMENT, message, field=field, reason=reason, **extra)


def new_file(raw: str, field: str, suffix: str, ctx: ToolContext) -> Path:
    """A path for a file that must not exist yet, in a folder that does."""
    path = resolve_path(raw, ctx.settings)
    if path.suffix.lower() != suffix:
        raise bad(field, f"{field} must end in {suffix}.", "unsupported_extension")
    if path.exists():
        raise OkmError(
            ErrorKind.CONFLICT,
            f"{path.name} exists already. Choose a new file.",
            reason="output_exists",
            field=field,
            paths=[str(path)],
        )
    if not path.parent.is_dir():
        raise bad(field, f"The folder of {field} does not exist.", "no_folder")
    return path


def existing(raw: str, field: str, suffix: str, ctx: ToolContext) -> Path:
    path = resolve_path(raw, ctx.settings)
    if path.suffix.lower() != suffix:
        raise bad(field, f"{field} must end in {suffix}.", "unsupported_extension")
    if not path.is_file():
        raise OkmError(ErrorKind.NOT_FOUND, f"{path} does not exist.", what=field, path=str(path))
    return path


def project_of(board: Path) -> Json | None:
    try:
        return read_project(board.with_suffix(".kicad_pro"))[0]
    except OkmError:
        return None


async def board_text(read: BoardRead) -> bytes:
    """The exact text of the board; a live board that changes while it is read is refused."""
    data = read.board.document.to_bytes()
    if read.live is not None:
        again = (await read.live.snapshot()).document.to_bytes()
        if again != data:
            raise OkmError(
                ErrorKind.STALE_TARGET,
                "The board changed in KiCad while it was read.",
                reason="changed_during_capture",
                hint="Retry when nobody edits the board.",
            )
    return data


# check_freerouting --------------------------------------------------------------------------------


class JavaInfo(Record):
    found: bool
    path: str | None
    version: str | None
    required_major: int
    version_ok: bool


class Interfaces(Record):
    cli: bool
    mcp: bool | None


class CheckFreeroutingInput(ToolInput):
    jar_path: str | None = Field(
        None, description="A Freerouting JAR to use. No search happens when it is given."
    )
    probe_mcp: bool = Field(
        True, description="Also try Freerouting's headless MCP server. Not offered yet."
    )


class CheckFreeroutingOutput(ToolOutput):
    ready: bool
    engine_found: bool
    jar_path: str | None
    jar_source: Literal["argument", "env", "config", "search"] | None
    java: JavaInfo
    freerouting_version: str | None
    interfaces: Interfaces
    mcp: Json | None
    preferred_interface: Literal["mcp", "cli", "none"]
    diagnostics: list[str]
    stderr_tail: str | None = None
    note: str


def _launch_refused(exc: OkmError) -> bool:
    return exc.kind is ErrorKind.NOT_PERMITTED and exc.reason == "test_sandbox"


async def check_freerouting(
    args: CheckFreeroutingInput, ctx: ToolContext
) -> CheckFreeroutingOutput:
    diagnostics: list[str] = []
    found = fr.locate(ctx.settings, args.jar_path)
    if found.path is None:
        if found.source == "argument":
            diagnostics.append(f"jar_path {args.jar_path} does not exist; nothing was searched.")
        elif found.source in ("env", "config"):
            diagnostics.append(f"The configured Freerouting JAR ({found.source}) does not exist.")
        else:
            diagnostics.append("No Freerouting JAR was found in the places that were searched.")
    required = fr.required_java(found.path) if found.path else fr.MIN_JAVA
    version: str | None = None
    tail: str | None = None
    java = fr.Java(required_major=required)
    with tempfile.TemporaryDirectory(prefix="okm-java-", ignore_cleanup_errors=True) as raw:
        work = Path(os.path.realpath(raw))
        try:
            java, notes = await asyncio.to_thread(fr.find_java, ctx.settings, required, work)
            diagnostics += notes
            if not java.found:
                diagnostics.append(f"No Java {required} or newer was found.")
            if found.path and java.version_ok and java.path:
                version, ran = await asyncio.to_thread(
                    fr.freerouting_version, java.path, found.path, work
                )
                if version is None:
                    diagnostics.append("The JAR did not answer --version.")
                    tail = (ran.stderr[-4000:]).decode("utf-8", "replace") or None
        except OkmError as exc:
            if not _launch_refused(exc):
                raise
            diagnostics.append("Test sandbox mode: Java was not started.")
    if args.probe_mcp:
        diagnostics.append(
            "Freerouting's MCP interface is not used by this version; the command line is."
        )
    cli = version is not None
    return CheckFreeroutingOutput(
        ready=bool(found.path and java.version_ok and cli),
        engine_found=found.path is not None,
        jar_path=str(found.path) if found.path else None,
        jar_source=found.source if found.path else None,  # pyright: ignore[reportArgumentType]
        java=JavaInfo(**java.__dict__),
        freerouting_version=version,
        interfaces=Interfaces(cli=cli, mcp=None),
        mcp=None,
        preferred_interface="cli" if cli else "none",
        diagnostics=diagnostics,
        stderr_tail=tail,
        note="Freerouting runs from its command line, with analytics off, no GUI and no "
        "network. Docker or Podman are not used.",
    )


# export_specctra_dsn ------------------------------------------------------------------------------


class ExportOptionsInput(ToolInput):
    route_nets: list[str] = Field(
        default_factory=list[str], description="Wildcard patterns of nets to route; empty: all."
    )
    exclude_nets: list[str] = Field(
        default_factory=list[str], description="Patterns of nets to leave out after route_nets."
    )
    zone_policy: Literal["refuse", "ignore"] = "refuse"
    custom_rules_policy: Literal["refuse", "ignore"] = "refuse"


class ExportSpecctraDsnInput(ExportOptionsInput):
    board: str
    board_source: ReadSource = "auto"
    output: str = Field(description="A new .dsn file.")
    manifest_output: str | None = Field(None, description="Default: <output>.okm.json.")


class ExportSpecctraDsnOutput(ToolOutput):
    method: Literal["okm_exporter"]
    output: str
    manifest_output: str
    source_sha256: str
    board_revision: str
    component_count: int
    pad_count: int
    net_count: int
    routed_net_count: int
    nets_left_out: list[str]
    routing_class_count: int
    copper_layers: list[str]
    plane_layers: list[str]
    fixed_wiring: dict[str, int]
    keepouts_added: int
    copper_edge_clearance: Json
    source: str


def _options(args: ExportOptionsInput) -> ExportOptions:
    return ExportOptions(
        route_nets=tuple(args.route_nets),
        exclude_nets=tuple(args.exclude_nets),
        zone_policy=args.zone_policy,
        custom_rules_policy=args.custom_rules_policy,
    )


async def make_dsn(
    ctx: ToolContext,
    board: str,
    source: Any,
    options: ExportOptions,
    output: Path,
    manifest_output: Path,
) -> tuple[Json, Json, str]:
    """Export and write the pair; the summary, the manifest and the board source."""
    read = await read_board(ctx, board, source)
    data = await board_text(read)
    export = export_dsn(
        read.board,
        project_of(read.path),
        path=read.path,
        source_sha256=sha256(data),
        has_rules_file=read.path.with_suffix(".kicad_dru").is_file(),
        options=options,
    )
    for code, message in export.warnings:
        ctx.warn(code, message)
    manifest = {**export.manifest, "dsn_file": output.name}
    fr.publish_new(export.dsn.encode(), output)
    try:
        text = json.dumps(manifest, indent=1, sort_keys=True) + "\n"
        fr.publish_new(text.encode(), manifest_output)
    except BaseException:
        with contextlib.suppress(OSError):
            output.unlink()
        raise
    return export.summary, manifest, read.source


async def export_specctra_dsn(
    args: ExportSpecctraDsnInput, ctx: ToolContext
) -> ExportSpecctraDsnOutput:
    output = new_file(args.output, "output", ".dsn", ctx)
    raw_manifest = args.manifest_output or f"{output}.okm.json"
    manifest_output = new_file(raw_manifest, "manifest_output", ".json", ctx)
    if manifest_output == output:
        raise bad("manifest_output", "The manifest cannot be the DSN.", "same_file")
    summary, manifest, source = await make_dsn(
        ctx, args.board, args.board_source, _options(args), output, manifest_output
    )
    return ExportSpecctraDsnOutput(
        method="okm_exporter",
        output=str(output),
        manifest_output=str(manifest_output),
        source_sha256=manifest["source_sha256"],
        board_revision=manifest["board_revision"],
        source=source,
        **summary,
    )


# route_specctra_dsn -------------------------------------------------------------------------------


class RouterOptions(ToolInput):
    jar_path: str | None = None
    interface: Interface = Field("auto", description="auto uses the command line.")
    signal_layers: list[str] | None = Field(
        None, description="cli only: other copper layers get no tracks (vias still pass)."
    )
    layer_trace_costs: dict[str, Annotated[float, Field(gt=0)]] | None = Field(
        None, description="cli only: layer -> cost of a track along its preferred direction."
    )
    router_settings: dict[str, Any] | None = Field(
        None, description="cli only: extra --router.<key>=<value> options."
    )
    job_timeout_seconds: Annotated[int, Field(ge=0, le=86400)] | None = Field(
        None, description="Router budget. 0: none. Default: derived from the overall limit."
    )


class RouteSpecctraDsnInput(RouterOptions):
    dsn: str
    ses_output: str = Field(description="A new .ses file.")
    max_passes: Annotated[int, Field(ge=1, le=100)] | None = None
    optimizer_enabled: bool | None = None
    overall_timeout_seconds: Annotated[int, Field(ge=10, le=86400)] = 900
    threads: Annotated[int, Field(ge=1, le=256)] | None = None


class SettingApplied(Record):
    name: str
    value: Any
    honoured: bool | Literal["unknown"]


class Engine(Record):
    jar_path: str
    version: str | None
    execution: Literal["local"]


class RouteSpecctraDsnOutput(ToolOutput):
    ses_output: str
    ses_bytes: int
    interface_used: Literal["cli"]
    engine: Engine
    final_state: Literal["COMPLETED"]
    time_budget_reached: bool | None
    settings_applied: list[SettingApplied]
    router_settings_rejected: list[str]
    elapsed_seconds: float
    diagnostics_path: str | None


def dsn_layers(path: Path) -> list[str]:
    try:
        root = parse_specctra(path.read_text("utf-8", "replace"))
    except (OSError, SpecctraError) as exc:
        raise bad("dsn", f"The DSN cannot be read: {exc}.", "structure") from exc
    structure = root.find("structure")
    if root.head != "pcb" or structure is None:
        raise bad("dsn", "The file is not a Specctra pcb design.", "structure")
    return [(n.words() or [""])[0] for n in structure.find_all("layer")]


def check_router_options(
    args: RouterOptions, layers: Sequence[str], *, several_attempts: bool
) -> list[str]:
    """Refuse bad options before anything runs; the router arguments."""
    if args.interface == "mcp":
        for name in ("signal_layers", "layer_trace_costs", "router_settings"):
            if getattr(args, name) is not None:
                raise bad(name, f"{name} works only with the command line.", "cli_only")
        raise OkmError(
            ErrorKind.UNSUPPORTED_CAPABILITY,
            "This version runs Freerouting from its command line only.",
            capability="freerouting_mcp",
            hint='Use interface "auto" or "cli".',
        )
    for name in ("signal_layers", "layer_trace_costs"):
        for layer in getattr(args, name) or ():
            if layer not in layers:
                raise bad(name, f"{layer} is not a copper layer of the design.", "unknown_layer")
    if args.signal_layers is not None and not args.signal_layers:
        raise bad("signal_layers", "signal_layers cannot be empty.", "empty")
    return fr.check_router_settings(args.router_settings or {}, several_attempts=several_attempts)


def find_engine(ctx: ToolContext, jar_path: str | None) -> tuple[fr.Found, fr.Java]:
    found = fr.locate(ctx.settings, jar_path)
    if found.path is None:
        raise OkmError(
            ErrorKind.NOT_FOUND,
            "No Freerouting JAR was found.",
            what="freerouting",
            hint="Set OKM_FREEROUTING_JAR or freerouting.jar_path, or install Freerouting "
            "through KiCad's plugin manager. check_freerouting shows where it looked.",
        )
    required = fr.required_java(found.path)
    with tempfile.TemporaryDirectory(prefix="okm-java-", ignore_cleanup_errors=True) as raw:
        java, _ = fr.find_java(ctx.settings, required, Path(os.path.realpath(raw)))
    if not java.version_ok or java.path is None:
        raise OkmError(
            ErrorKind.NOT_FOUND,
            f"No Java {required} or newer was found to run Freerouting.",
            what="java",
            required_major=required,
            hint="Install a Java runtime, or set OKM_JAVA.",
        )
    return found, java


def requested_settings(
    args: RouteSpecctraDsnInput | Any, budget: float | None, rejected: Sequence[str]
) -> list[SettingApplied]:
    rows = [
        SettingApplied(name=name, value=value, honoured="unknown")
        for name in ("max_passes", "optimizer_enabled", "threads")
        if (value := getattr(args, name, None)) is not None
    ]
    if budget is not None:
        rows.append(SettingApplied(name="job_timeout", value=fr.hms(budget), honoured="unknown"))
    for key, value in sorted((args.router_settings or {}).items()):
        honoured: bool | Literal["unknown"] = False if key in rejected else "unknown"
        rows.append(SettingApplied(name=f"router.{key}", value=value, honoured=honoured))
    return rows


async def route_once(
    ctx: ToolContext,
    args: Any,
    dsn: Path,
    ses: Path,
    *,
    found: fr.Found,
    java: fr.Java,
    router_arguments: list[str],
    layers: Sequence[str],
    max_passes: int | None,
    threads: int | None,
    overall: float,
) -> tuple[fr.JobResult, float | None]:
    budget = fr.time_budget(overall, args.job_timeout_seconds)
    rules = None
    if args.signal_layers is not None or args.layer_trace_costs:
        rules = fr.rules_file(dsn.stem, layers, args.signal_layers, args.layer_trace_costs)
    assert found.path is not None
    assert java.path is not None
    job = fr.Job(
        java=java.path,
        jar=found.path,
        dsn=dsn,
        ses=ses,
        overall_timeout_s=overall,
        budget_s=budget,
        max_passes=max_passes,
        threads=threads,
        optimizer_enabled=getattr(args, "optimizer_enabled", None),
        rules=rules,
        router_arguments=router_arguments,
    )
    return await asyncio.to_thread(fr.run_job, job), budget


async def route_specctra_dsn(
    args: RouteSpecctraDsnInput, ctx: ToolContext
) -> RouteSpecctraDsnOutput:
    dsn = existing(args.dsn, "dsn", ".dsn", ctx)
    ses = new_file(args.ses_output, "ses_output", ".ses", ctx)
    layers = dsn_layers(dsn)
    arguments = check_router_options(args, layers, several_attempts=False)
    found, java = find_engine(ctx, args.jar_path)
    started = time.monotonic()
    result, budget = await route_once(
        ctx,
        args,
        dsn,
        ses,
        found=found,
        java=java,
        router_arguments=arguments,
        layers=layers,
        max_passes=args.max_passes,
        threads=args.threads,
        overall=args.overall_timeout_seconds,
    )
    diagnostics: str | None = None
    if result.stderr:
        target = ses.with_name(ses.name + ".stderr.txt")
        try:
            fr.publish_new(result.stderr, target)
            diagnostics = str(target)
        except OkmError:
            ctx.warn("stderr_not_saved", f"{target.name} exists, so the engine log was not saved.")
    named = fr.VERSION.search(found.path.name if found.path else "")
    version = named[0] if named else None
    return RouteSpecctraDsnOutput(
        ses_output=str(ses),
        ses_bytes=result.ses_bytes,
        interface_used="cli",
        engine=Engine(jar_path=str(found.path), version=version, execution="local"),
        final_state="COMPLETED",
        time_budget_reached=result.time_budget_reached,
        settings_applied=requested_settings(args, budget, result.rejected_settings),
        router_settings_rejected=result.rejected_settings,
        elapsed_seconds=round(time.monotonic() - started, 3),
        diagnostics_path=diagnostics,
    )


# plan_specctra_ses_import -------------------------------------------------------------------------


class PlanSpecctraSesImportInput(ToolInput):
    board: str
    board_source: ReadSource = "auto"
    ses: str
    manifest: str


class PlannedTrack(Record):
    start: dict[str, float]
    end: dict[str, float]
    width: float
    layer: str
    net: str


class PlannedArc(PlannedTrack):
    mid: dict[str, float]


class PlannedVia(Record):
    position: dict[str, float]
    diameter: float
    drill: float
    net: str


class PlanSpecctraSesImportOutput(ToolOutput):
    plan_revision: str
    source_sha256: str
    session_id: str
    track_count: int
    arc_count: int
    via_count: int
    tracks: list[PlannedTrack]
    arcs: list[PlannedArc]
    vias: list[PlannedVia]
    preserved_locked_routing: dict[str, int]
    width_rules_checked: int
    copper_edge_check: Json
    plane_layers: list[str]
    nets_routed: list[str]
    nets_unrouted: list[str]
    mutated: Literal[False]
    source: str


def _xy(point: Any) -> dict[str, float]:
    return {"x": point[0], "y": point[1]}


def read_manifest(path: Path) -> tuple[Json, bytes]:
    data = path.read_bytes()
    try:
        manifest = json.loads(data)
    except ValueError as exc:
        raise bad("manifest", f"The manifest is not JSON: {exc}.", "structure") from exc
    if not isinstance(manifest, dict):
        raise bad("manifest", "The manifest is not a JSON object.", "structure")
    return manifest, data  # pyright: ignore[reportUnknownVariableType]


async def make_plan(
    ctx: ToolContext, board: str, source: Any, ses: Path, manifest_path: Path
) -> tuple[Plan, Json, BoardRead, bytes]:
    read = await read_board(ctx, board, source)
    data = await board_text(read)
    manifest, raw = read_manifest(manifest_path)
    dsn_file = manifest.get("dsn_file")
    plan = plan_session(
        ses.read_bytes(),
        manifest,
        raw,
        read.board,
        data,
        read.path,
        project_of(read.path),
        Path(dsn_file).stem if isinstance(dsn_file, str) else None,
    )
    return plan, manifest, read, data


def plan_output(plan: Plan, manifest: Json, source: str) -> PlanSpecctraSesImportOutput:
    return PlanSpecctraSesImportOutput(
        plan_revision=plan.revision,
        source_sha256=manifest["source_sha256"],
        session_id=plan.session_id,
        track_count=len(plan.tracks),
        arc_count=len(plan.arcs),
        via_count=len(plan.vias),
        tracks=[
            PlannedTrack(**{**t, "start": _xy(t["start"]), "end": _xy(t["end"])})
            for t in plan.tracks
        ],
        arcs=[
            PlannedArc(
                **{**a, "start": _xy(a["start"]), "mid": _xy(a["mid"]), "end": _xy(a["end"])}
            )
            for a in plan.arcs
        ],
        vias=[PlannedVia(**{**v, "position": _xy(v["position"])}) for v in plan.vias],
        preserved_locked_routing=plan.preserved,
        width_rules_checked=plan.width_rules_checked,
        copper_edge_check=plan.edge,
        plane_layers=plan.plane_layers,
        nets_routed=plan.nets_routed,
        nets_unrouted=plan.nets_unrouted,
        mutated=False,
        source=source,
    )


async def plan_specctra_ses_import(
    args: PlanSpecctraSesImportInput, ctx: ToolContext
) -> PlanSpecctraSesImportOutput:
    ses = existing(args.ses, "ses", ".ses", ctx)
    manifest_path = existing(args.manifest, "manifest", ".json", ctx)
    plan, manifest, read, _ = await make_plan(
        ctx, args.board, args.board_source, ses, manifest_path
    )
    return plan_output(plan, manifest, read.source)
