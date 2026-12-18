# SPDX-License-Identifier: Apache-2.0
"""open_schematic_viewer: show a schematic to the person, in their viewer or as SVG pages."""

from __future__ import annotations

import asyncio
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import Annotated, Literal

from pydantic import Field

from open_kicad_mcp.errors import ErrorKind, OkmError
from open_kicad_mcp.kicad.cli import CliRunner, Output
from open_kicad_mcp.kicad.ipc import sandbox_active
from open_kicad_mcp.kicad.schematic import find_hierarchy
from open_kicad_mcp.server import ToolContext
from open_kicad_mcp.settings import Settings, resolve_path
from open_kicad_mcp.toolsets import Record, ToolInput, ToolOutput

from .common import not_found

VIEWER_VARIABLE = "OKM_SCHEMATIC_VIEWER"
#: How long a started viewer is watched for an immediate failure.
START_CHECK_S = 1.0
POLL_S = 1.0
#: Files beside the schematic that kicad-cli reads when it plots.
_COMPANIONS = (".kicad_pro", ".kicad_prl", ".kicad_sym")
_PLOTTED = re.compile(r"Plotted to '(.+?\.svg)'")


class ViewerInput(ToolInput):
    schematic: Annotated[str, Field(description="The root .kicad_sch.")]
    viewer: Annotated[
        Literal["auto", "configured", "system"],
        Field(
            description="configured: the program in OKM_SCHEMATIC_VIEWER, given the schematic. "
            "system: SVG pages, the first opened by the system's default program. auto: "
            "configured when set."
        ),
    ] = "auto"
    watch: Annotated[
        bool, Field(description="system: render the pages again when the sheets change.")
    ] = True


class Page(Record):
    sheet_path: str
    svg_path: str


class ViewerOutput(ToolOutput):
    viewer: Literal["configured", "system"]
    pid: int | None
    render_dir: str | None
    pages: list[Page]
    watching: bool


def viewer_command(settings: Settings) -> list[str] | None:
    """The configured viewer as an argument vector. Its program must be an absolute path."""
    if not settings.schematic_viewer or not settings.schematic_viewer.strip():
        return None
    try:
        argv = shlex.split(settings.schematic_viewer, posix=os.name != "nt")
    except ValueError as exc:
        raise _bad_viewer(f"cannot be split into arguments: {exc}") from exc
    if not Path(argv[0]).is_absolute():
        raise _bad_viewer("must name its program by an absolute path")
    return argv


def _bad_viewer(problem: str) -> OkmError:
    return OkmError(
        ErrorKind.INVALID_CONFIGURATION,
        f"The schematic viewer setting {problem}.",
        reason="wrong_type",
        field="schematic_viewer",
        path=VIEWER_VARIABLE,
    )


def _start(argv: list[str], what: str) -> subprocess.Popen[bytes]:
    """Start a program apart from the server, without a shell, and fail if it fails at once."""
    try:
        process = subprocess.Popen(
            argv,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            start_new_session=True,
        )
    except OSError as exc:
        raise OkmError(
            ErrorKind.EXTERNAL_TOOL_FAILED,
            f"The {what} could not be started: {exc.strerror}",
            tool=argv[0],
            reason="start_failed",
        ) from exc
    try:
        code = process.wait(START_CHECK_S)
    except subprocess.TimeoutExpired:
        return process  # still running: a viewer window
    stderr = process.stderr.read() if process.stderr else b""
    if code != 0:
        raise OkmError(
            ErrorKind.EXTERNAL_TOOL_FAILED,
            f"The {what} exited with code {code}.",
            tool=argv[0],
            exit_code=code,
            stderr_tail=stderr.decode("utf-8", "replace")[-1000:] or None,
        )
    return process


def open_with_system(path: Path) -> subprocess.Popen[bytes]:
    """Open a file with the system's default program. Tests replace this."""
    if sys.platform == "darwin":
        argv = ["/usr/bin/open", str(path)]
    elif os.name == "nt":
        argv = ["explorer", str(path)]
    else:
        argv = [shutil.which("xdg-open") or "xdg-open", str(path)]
    return _start(argv, "system viewer")


def has_desktop() -> bool:
    if sys.platform == "darwin" or os.name == "nt":
        return True
    has_display = bool(os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY"))
    return has_display and shutil.which("xdg-open") is not None


def _copy_sources(root: Path, target: Path) -> tuple[Path, list[Path]]:
    """Copy the sheets and their project into ``target``, so KiCad's saves are never blocked.

    Returns the copied root and the original sheet files.
    """
    hierarchy = find_hierarchy(root)
    base = root.parent
    sheets = sorted({i.path for i in hierarchy.instances} | {root})
    extra = [p for p in base.iterdir() if p.is_file() and p.suffix in _COMPANIONS]
    extra += [base / "sym-lib-table"] if (base / "sym-lib-table").is_file() else []
    for source in [*sheets, *extra]:
        if not source.is_relative_to(base):
            continue  # a sheet outside the project folder is plotted as missing
        copy = target / source.relative_to(base)
        copy.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source, copy)
    return target / root.name, sheets


async def render(runner: CliRunner, root: Path, render_dir: Path) -> tuple[list[Page], list[Path]]:
    """Plot every sheet of ``root`` to SVG files in ``render_dir``; also the sheet files read."""
    with tempfile.TemporaryDirectory(prefix="okm-viewer-src-") as tmp:
        copy, sheets = _copy_sources(root, Path(tmp))
        names = [i.sheet_path for i in find_hierarchy(copy).instances]
        output = Output("pages", publish_to=render_dir, kind="directory")
        result = await runner.run(["sch", "export", "svg", "-o", output, copy])
    plotted = [Path(p).name for p in _PLOTTED.findall(result.stdout)]
    files = plotted or sorted(p.name for p in render_dir.glob("*.svg"))
    paths = names if len(names) == len(files) else [f"/{Path(f).stem}/" for f in files]
    pages = [
        Page(sheet_path=s, svg_path=str(render_dir / f)) for s, f in zip(paths, files, strict=True)
    ]
    return pages, sheets


@dataclass
class Watcher:
    """Renders the pages again when a sheet file changes, until stopped or the pages go."""

    root: Path
    render_dir: Path
    cli: str
    sheets: list[Path]
    stop: threading.Event = field(default_factory=threading.Event)

    def stamps(self) -> dict[Path, tuple[int, int] | None]:
        out: dict[Path, tuple[int, int] | None] = {}
        for sheet in self.sheets:
            try:
                info = sheet.stat()
                out[sheet] = (info.st_mtime_ns, info.st_size)
            except OSError:
                out[sheet] = None
        return out

    def run(self) -> None:
        seen = self.stamps()
        while not self.stop.wait(POLL_S) and self.render_dir.is_dir():
            now = self.stamps()
            if now == seen:
                continue
            seen = now
            try:
                _, self.sheets = asyncio.run(
                    render(CliRunner(self.cli), self.root, self.render_dir)
                )
            except (OkmError, OSError):
                continue  # a half-saved file: the next save renders again
            seen = self.stamps()


_WATCHERS: dict[Path, Watcher] = {}
_LOCK = threading.Lock()


def stop_watching(root: Path | None = None) -> None:
    with _LOCK:
        for key in [k for k in _WATCHERS if root is None or k == root]:
            _WATCHERS.pop(key).stop.set()


def _watch(watcher: Watcher) -> None:
    stop_watching(watcher.root)
    with _LOCK:
        _WATCHERS[watcher.root] = watcher
    threading.Thread(target=watcher.run, name="okm-schematic-watch", daemon=True).start()


async def open_schematic_viewer(args: ViewerInput, ctx: ToolContext) -> ViewerOutput:
    root = resolve_path(args.schematic, ctx.settings)
    if root.suffix != ".kicad_sch" or not root.is_file():
        raise not_found("schematic", root)
    command = viewer_command(ctx.settings)
    mode = "configured" if args.viewer == "auto" and command else args.viewer
    if mode == "configured":
        if command is None:
            raise OkmError(
                ErrorKind.INVALID_ARGUMENT,
                f"No viewer is configured: set {VIEWER_VARIABLE}.",
                reason="viewer_not_configured",
                field="viewer",
            )
        process = _start([*command, str(root)], "configured viewer")
        return ViewerOutput(
            viewer="configured", pid=process.pid, render_dir=None, pages=[], watching=False
        )
    if ctx.settings.test_sandbox or sandbox_active():
        raise OkmError(
            ErrorKind.NOT_PERMITTED,
            "In test sandbox mode no viewer window may open.",
            reason="test_sandbox",
            hint=f"Use viewer: configured with {VIEWER_VARIABLE}.",
        )
    if not has_desktop():
        raise OkmError(
            ErrorKind.UNSUPPORTED_CAPABILITY,
            "This server has no desktop to show a viewer on.",
            capability="desktop_session",
        )
    runner = ctx.kicad.cli_runner()
    render_dir = Path(tempfile.mkdtemp(prefix="okm-schematic-"))
    pages, sheets = await render(runner, root, render_dir)
    if not pages:
        raise OkmError(
            ErrorKind.EXTERNAL_TOOL_FAILED, "kicad-cli plotted no pages.", tool="kicad-cli"
        )
    process = open_with_system(Path(pages[0].svg_path))
    if args.watch:
        _watch(Watcher(root, render_dir, runner.path, sheets))
    return ViewerOutput(
        viewer="system",
        pid=process.pid if process.poll() is None else None,
        render_dir=str(render_dir),
        pages=pages,
        watching=args.watch,
    )
