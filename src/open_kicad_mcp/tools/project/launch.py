# SPDX-License-Identifier: Apache-2.0
"""launch_kicad (A-PRJ-06). Starts a KiCad program and leaves it to the user."""

from __future__ import annotations

import asyncio
import os
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from typing import Annotated, Any, Literal

from pydantic import Field

from open_kicad_mcp.errors import ErrorKind, OkmError
from open_kicad_mcp.kicad import processes
from open_kicad_mcp.kicad.ipc import Endpoint, KiCadIpc, default_socket_paths, sandbox_active
from open_kicad_mcp.server import ToolContext
from open_kicad_mcp.settings import resolve_path
from open_kicad_mcp.toolsets import ToolInput, ToolOutput

App = Literal[
    "kicad", "eeschema", "pcbnew", "gerbview", "bitmap2component", "pcb_calculator", "pl_editor"
]
#: Programs with an API server.
WITH_API = frozenset({"kicad", "eeschema", "pcbnew"})
PROJECT_FILES = (".kicad_pro", ".kicad_sch", ".kicad_pcb")
STDERR_BYTES = 4096
#: How long a program must stay up to count as started, when its API is not awaited.
SETTLE_S = 1.0


class LaunchInput(ToolInput):
    project: Annotated[
        str | None, Field(description="A .kicad_pro, .kicad_sch or .kicad_pcb to open.")
    ] = None
    app: Annotated[App, Field(description="The KiCad program, from the same install.")] = "kicad"
    documents: Annotated[
        list[str] | None, Field(description="Other files to open in that program.")
    ] = None
    wait_ready: Annotated[bool, Field(description="Wait until KiCad's API answers.")] = True
    timeout_seconds: Annotated[int, Field(ge=1, le=300)] = 30
    if_running: Annotated[
        Literal["report", "launch"],
        Field(description="report: start nothing when KiCad already runs. launch: start anyway."),
    ] = "report"


class LaunchOutput(ToolOutput):
    launched: bool
    already_running: bool
    pid: int | None
    executable: str | None
    executable_source: str | None
    project: str | None
    ipc_ready: bool | None
    endpoint: str | None
    elapsed_ms: int
    note: str


async def launch_kicad(args: LaunchInput, ctx: ToolContext) -> LaunchOutput:
    if ctx.settings.test_sandbox or sandbox_active():
        raise OkmError(
            ErrorKind.NOT_PERMITTED,
            "Tests may not start KiCad with this tool; they use a sandboxed KiCad.",
            reason="test_sandbox",
        )
    started = time.monotonic()
    files = _files(args, ctx)
    location = ctx.kicad.gui()
    if location.path is None:
        raise OkmError(
            ErrorKind.NOT_FOUND,
            "KiCad was not found. Set OKM_KICAD_BINARY or kicad_binary in the config.",
            what="kicad_executable",
            searched=list(location.searched),
        )
    kicad = Path(location.path)
    executable = kicad if args.app == "kicad" else _program(kicad, args.app)
    source = {"environment": "config"}.get(location.source, location.source)
    cli = ctx.kicad.cli().path
    if cli and Path(os.path.realpath(cli)).parent == Path(os.path.realpath(kicad)).parent:
        source = "beside_kicad_cli"

    def result(**fields: Any) -> LaunchOutput:
        return LaunchOutput(
            executable=str(executable),
            executable_source=source,
            project=args.project and str(files[0]),
            elapsed_ms=round((time.monotonic() - started) * 1000),
            **fields,
        )

    running = processes.kicad_processes()
    if running and args.if_running == "report":
        return result(
            launched=False,
            already_running=True,
            pid=None,
            ipc_ready=None,
            endpoint=None,
            note="KiCad is already running, so nothing was started.",
        )
    sockets = _sockets()
    taken = {s for s in sockets if Path(s).exists()}
    process, stderr = _spawn([str(executable), *map(str, files)])
    waiting = args.wait_ready and args.app in WITH_API
    ready, endpoint = None, None
    deadline = started + (args.timeout_seconds if waiting else SETTLE_S)
    while time.monotonic() < deadline:
        if process.poll() is not None:
            raise OkmError(
                ErrorKind.EXTERNAL_TOOL_FAILED,
                f"{executable.name} exited with code {process.returncode} right after starting.",
                tool=executable.name,
                exit_code=process.returncode,
                stderr_tail=_tail(stderr),
            )
        if waiting:
            endpoint = _own_socket(process.pid, sockets, taken)
            if endpoint is not None and await _answers(endpoint):
                ready = True
                break
        await asyncio.sleep(0.5)
    _reap(process, stderr)
    if waiting and not ready:
        ready = False
        ctx.warn(
            "ipc_never_answered",
            "KiCad started but its API did not answer. It may be turned off in KiCad's "
            "preferences, under Plugins.",
        )
    return result(
        launched=True,
        already_running=bool(running),
        pid=process.pid,
        ipc_ready=ready,
        endpoint=endpoint,
        note="Started. The server does not manage or stop it.",
    )


def _files(args: LaunchInput, ctx: ToolContext) -> list[Path]:
    files: list[Path] = []
    if args.project is not None:
        project = resolve_path(args.project, ctx.settings)
        if project.suffix not in PROJECT_FILES:
            raise OkmError(
                ErrorKind.INVALID_ARGUMENT,
                f"Expected one of {', '.join(PROJECT_FILES)}.",
                field="project",
                reason="unsupported_extension",
            )
        files.append(project)
    files += [resolve_path(raw, ctx.settings) for raw in args.documents or ()]
    for path in files:
        if not path.exists():
            raise OkmError(
                ErrorKind.NOT_FOUND, f"{path.name} does not exist.", what="file", path=str(path)
            )
    return files


def _program(kicad: Path, app: str) -> Path:
    """A program of the same install as ``kicad``. On macOS each is an app inside KiCad.app."""
    contents = kicad.parent.parent
    candidates = [kicad.with_name(app + kicad.suffix)]
    if contents.name == "Contents":
        candidates.insert(0, contents / f"Applications/{app}.app/Contents/MacOS/{app}")
    found = next((c for c in candidates if os.access(c, os.X_OK) and c.is_file()), None)
    if found is None:
        raise OkmError(
            ErrorKind.NOT_FOUND,
            f"KiCad's program {app} is not installed beside {kicad}.",
            what="kicad_program",
            name=app,
            searched=[str(c) for c in candidates],
        )
    return found


def _spawn(command: list[str]) -> tuple[subprocess.Popen[bytes], Any]:
    """Start detached, so that the program outlives the server and gets none of its signals."""
    stderr = tempfile.TemporaryFile()  # noqa: SIM115 - it outlives this function
    windows = sys.platform == "win32"
    flags = 0
    if windows:
        flags = subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.CREATE_NO_WINDOW  # pyright: ignore[reportAttributeAccessIssue]
    try:
        process = subprocess.Popen(
            command,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=stderr,
            start_new_session=not windows,
            creationflags=flags,
        )
    except OSError as exc:
        stderr.close()
        raise OkmError(
            ErrorKind.EXTERNAL_TOOL_FAILED,
            f"{Path(command[0]).name} could not be started: {exc.strerror}",
            tool=Path(command[0]).name,
        ) from exc
    return process, stderr


def _tail(stderr: Any) -> str:
    stderr.seek(0)
    return stderr.read(STDERR_BYTES).decode("utf-8", "replace")


def _reap(process: subprocess.Popen[bytes], stderr: Any) -> None:
    """Wait for the end in the background, only to collect the exit status. Never stops it."""

    def wait() -> None:
        process.wait()
        stderr.close()

    threading.Thread(target=wait, name="okm-launched-kicad", daemon=True).start()


def _sockets() -> list[str]:
    return default_socket_paths()


def _own_socket(pid: int, defaults: list[str], taken: set[str]) -> str | None:
    """The socket of the started KiCad, never that of a KiCad that ran before.

    KiCad takes the default path when it is free, otherwise one named after its process id.
    """
    for default in defaults:
        own = str(Path(default).parent / f"api-{pid}.sock")
        if Path(own).exists():
            return own
        if default not in taken and Path(default).exists():
            return default
    return None


async def _answers(path: str) -> bool:
    ipc = KiCadIpc(Endpoint(path, "detected", None, path))
    try:
        return (await ipc.ping(2)).responsive
    finally:
        await ipc.close()
