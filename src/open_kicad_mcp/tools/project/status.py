# SPDX-License-Identifier: Apache-2.0
"""The project descriptor and the KiCad health check."""

from __future__ import annotations

from datetime import UTC, datetime
from itertools import islice
from pathlib import Path
from typing import Annotated, Any

from pydantic import Field

from open_kicad_mcp.errors import ErrorKind, OkmError
from open_kicad_mcp.kicad.ipc import canonical_path
from open_kicad_mcp.kicad.processes import kicad_processes
from open_kicad_mcp.kicad.project_files import file_kind, project_tree
from open_kicad_mcp.kicad.safety import transaction_status
from open_kicad_mcp.projects import resolve_project
from open_kicad_mcp.server import ToolContext
from open_kicad_mcp.settings import resolve_path
from open_kicad_mcp.toolsets import ToolInput, ToolOutput

from . import describe


class OpenProjectInput(ToolInput):
    project: Annotated[
        str,
        Field(description="Project file (.kicad_pro), its directory, or its schematic or board."),
    ]
    check_live: Annotated[bool, Field(description="Ask KiCad which documents are open.")] = True
    include_sheets: Annotated[bool, Field(description="Describe every sheet file.")] = True
    timeout_seconds: Annotated[int, Field(ge=1, le=60)] = 5
    list_files: Annotated[
        bool, Field(description="List every file of the project folder, without hidden folders.")
    ] = False
    max_files: Annotated[int, Field(ge=1, le=20_000, description="Cap for files_tree.")] = 2000


class OpenProjectOutput(ToolOutput):
    project: dict[str, str]
    files: dict[str, dict[str, Any]]
    sheets: list[dict[str, Any]] | None = None
    kicad_version_family: dict[str, Any]
    live: dict[str, Any] | None = None
    pending_transactions: list[str]
    files_tree: list[dict[str, Any]] | None = None
    files_tree_truncated: bool | None = None


async def open_project(args: OpenProjectInput, ctx: ToolContext) -> OpenProjectOutput:
    files = resolve_project(args.project, ctx.settings)
    if files.stem_mismatch:
        ctx.warn("stem_mismatch", "The file's name differs from the project's name.")
    described = {role: describe.describe_file(path, ctx.warn) for role, path in files.roles.items()}
    if described["project_file"]["format_version"] is not None:
        meta = describe.json_object(describe.load_project_json(files.project_file), "meta")
        if meta.get("filename") not in (None, files.project_file.name):
            ctx.warn("name_mismatch", "The project file records a different file name.")

    design = [described["root_schematic"], described["board"]]
    sheets = None
    root = files.roles["root_schematic"]
    if args.include_sheets:
        sheets = []
        for sheet in describe.walk_sheets(root, ctx.settings, ctx.warn) if root.exists() else []:
            facts = (
                described["root_schematic"]
                if sheet.path == root
                else describe.describe_file(sheet.path, ctx.warn)
            )
            if sheet.path != root:
                design.append(facts)
            keys = ("path", "exists", "revision", "format_version", "generator_version")
            sheets.append(
                {
                    **{key: facts[key] for key in keys},
                    "sheet_instance_count": sheet.instances,
                    "lock_present": facts["lock_present"],
                }
            )
    majors = [f["kicad_major"] for f in design if f["kicad_major"] is not None]
    newer = any(f["newer_than_supported"] for f in design)
    mixed = len(set(majors)) > 1
    if mixed:
        ctx.warn("mixed_format_versions", "The files were saved by different KiCad versions.")
    if newer:
        ctx.warn("file_newer_than_supported", "A file is newer than the known KiCad formats.")
    tree = None
    if args.list_files:
        # One more than the cap shows whether there are more.
        tree = list(islice(project_tree(files.directory), args.max_files + 1))
    return OpenProjectOutput(
        project={
            "name": files.name,
            "directory": str(files.directory),
            "project_file": str(files.project_file),
        },
        files=described,
        sheets=sheets,
        kicad_version_family={
            "min_major": min(majors, default=None),
            "max_major": max(majors, default=None),
            "mixed": mixed,
            "newer_than_supported": newer,
        },
        live=await _live(files.roles, args.timeout_seconds, ctx) if args.check_live else None,
        pending_transactions=_pending(files.directory, ctx),
        files_tree=None
        if tree is None
        else [_tree_entry(path, files.directory) for path in tree[: args.max_files]],
        files_tree_truncated=None if tree is None else len(tree) > args.max_files,
    )


def _tree_entry(path: Path, folder: Path) -> dict[str, Any]:
    stat = path.lstat()
    kind = file_kind(path)
    return {
        "path": path.relative_to(folder).as_posix(),
        "kind": "other" if kind == "assembly" else kind,
        "size": stat.st_size,
        "modified": datetime.fromtimestamp(stat.st_mtime, UTC).isoformat(timespec="seconds"),
    }


def _pending(directory: Path, ctx: ToolContext) -> list[str]:
    try:
        found = transaction_status(directory, allowed_roots=ctx.settings.allowed_roots)
    except OkmError as exc:
        ctx.warn("journal_unreadable", exc.message)
        return []
    if found:
        ctx.warn(
            "pending_transaction", "An edit was interrupted; run: okm transaction status <dir>"
        )
    return [status.id for status in found]


async def _live(roles: dict[str, Path], timeout_s: int, ctx: ToolContext) -> dict[str, Any]:
    live: dict[str, Any] = {
        "kicad_reachable": False,
        "ipc_failure": None,
        "kicad_version": None,
        "board_open": None,
        "schematic_open": None,
        "open_documents": [],
        "message": "",
    }
    try:
        status = await ctx.kicad.live_status(timeout_s)
    except OkmError as exc:  # the sandbox refused the socket
        failure = {"kind": "access_denied", "message": exc.message}
        return {**live, "ipc_failure": failure, "message": exc.message}
    failure = status.failure
    live.update(
        kicad_reachable=status.responsive,
        ipc_failure=failure.to_dict() if failure else None,
        kicad_version=status.version,
        open_documents=status.document_list(),
    )
    if not status.responsive:
        reason = failure.message if failure else "it did not answer in time"
        return {**live, "message": f"KiCad is not reachable: {reason}"}

    def is_open(editor: str, path: Path) -> bool | None:
        listed = [d for d in status.documents if d.type == editor]
        if any(d.path and canonical_path(d.path) == canonical_path(path) for d in listed):
            return True
        return None if failure or any(d.path is None for d in listed) else False

    live["board_open"] = is_open("pcb", roles["board"])
    if "schematic" in status.unaddressable:
        live["schematic_open"] = describe.locked(roles["root_schematic"])
        live["schematic_open_evidence"] = "lock_file"
    else:
        live["schematic_open"] = is_open("schematic", roles["root_schematic"])
    live["message"] = f"KiCad {status.version or ''} is answering."
    return live


class KiCadStatusInput(ToolInput):
    timeout_seconds: Annotated[int, Field(ge=1, le=300)] = 5
    board: Annotated[str | None, Field(description="A .kicad_pcb to check.")] = None
    include_processes: bool = True


class KiCadStatusOutput(ToolOutput):
    running: bool
    process_detected: bool
    processes: list[dict[str, Any]]
    ipc: dict[str, Any]
    open_documents: list[dict[str, str | None]]
    unaddressable_editors: list[str]
    board_check: dict[str, Any] | None = None
    capabilities: dict[str, Any]
    message: str


async def get_kicad_status(args: KiCadStatusInput, ctx: ToolContext) -> KiCadStatusOutput:
    board = None
    if args.board is not None:
        board = resolve_path(args.board, ctx.settings)
        if board.suffix != ".kicad_pcb":
            raise OkmError(
                ErrorKind.INVALID_ARGUMENT,
                "Expected a .kicad_pcb file.",
                field="board",
                reason="unsupported_extension",
            )
    status = await ctx.kicad.live_status(args.timeout_seconds)
    processes = kicad_processes()
    endpoint = status.endpoint
    check = None
    if board is not None:
        route = await ctx.kicad.route_board(board, status)
        check = {
            "board": str(board),
            "open_in_kicad": route.open_in_kicad,
            "lock_present": describe.locked(board),
            "write_route": route.write_route,
            "read_route": route.read_route,
            "reason": route.reason,
        }
    ipc: dict[str, Any] = {
        "endpoint": endpoint.redacted(),
        "origin": endpoint.origin,
        "responsive": status.responsive,
        "ipc_failure": status.failure.to_dict() if status.failure else None,
        "timed_out": status.timed_out,
        "elapsed_ms": status.elapsed_ms,
    }
    if status.responsive:
        ipc["kicad_version"] = status.version
        message = f"KiCad {status.version or ''} is running and its API answers."
    elif processes:
        message = "KiCad is running, but its API does not answer. Check that the API is enabled."
    else:
        message = "KiCad is not running."
    view = ctx.kicad.capabilities()
    capabilities = view.cached() if status.timed_out else await view.get()
    return KiCadStatusOutput(
        running=bool(processes) or status.responsive,
        process_detected=bool(processes),
        processes=processes if args.include_processes else [],
        ipc=ipc,
        open_documents=status.document_list(),
        unaddressable_editors=status.unaddressable,
        board_check=check,
        capabilities=capabilities.to_dict()["features"] if capabilities else {},
        message=message,
    )
