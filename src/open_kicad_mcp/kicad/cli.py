# SPDX-License-Identifier: Apache-2.0
"""kicad-cli runner, capability probe and ERC/DRC report parsing (architecture section 4.4)."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import shutil
import subprocess
import tempfile
import time
import uuid
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, ClassVar, Literal
from weakref import WeakValueDictionary

from ..errors import ErrorKind, OkmError
from .discovery import temporary_private_env
from .embedded_files import check_document
from .libraries import Kind, find_paths, share_of
from .process import kill_tree
from .safety import atomic_write
from .sexpr import read_bytes

logger = logging.getLogger(__name__)

STDERR_TAIL_BYTES = 4096
MAX_CAPTURE_BYTES = 1 << 20
DEFAULT_TIMEOUT_S = 300.0
_DOCUMENTS = (".kicad_pcb", ".kicad_sch", ".kicad_mod", ".kicad_sym")
PROBE_TIMEOUT_S = 20.0

OutputKind = Literal["file", "directory"]
#: Receives the staged files by relative name and returns the final path of each one to publish.
Placement = Callable[[Mapping[str, Path]], Mapping[str, Path]]


@dataclass(frozen=True)
class Output:
    """An output kicad-cli writes in the private staging directory.

    Put the object itself in the argument vector where its path belongs. ``publish_to`` is the
    final file, or for a directory output the directory that receives the files produced.
    It can also be a function that checks the staged files and gives each one its final path; it
    may raise to stop the publication, and files it leaves out are dropped.
    With ``publish_to=None`` the output is only returned in memory (``CliResult.contents``).
    ``entry`` is for a command that writes more files beside the one it is told to write: the
    argument then names that file inside the staged directory, and the whole directory is published.
    """

    name: str
    publish_to: Path | Placement | None = None
    kind: OutputKind = "file"
    entry: str | None = None

    def __post_init__(self) -> None:
        if not _is_plain_name(self.name):
            raise ValueError("a staged output name must be a plain file name")
        if self.entry is not None and (self.kind != "directory" or not _is_plain_name(self.entry)):
            raise ValueError("an entry must be a plain file name in a directory output")


def _is_plain_name(name: str) -> bool:
    return name not in ("", ".", "..") and not re.search(r"[/\\\0]", name)


Argument = str | Path | Output


@dataclass(frozen=True)
class CliResult:
    exit_code: int
    stdout: str
    stderr_tail: str
    files: tuple[Path, ...] = ()
    contents: Mapping[str, bytes] = field(default_factory=dict[str, bytes])
    warnings: tuple[dict[str, Any], ...] = ()
    duration_s: float = 0.0
    argv: tuple[str, ...] = ()


def _tail(path: Path, limit: int = STDERR_TAIL_BYTES) -> str:
    with path.open("rb") as handle:
        size = handle.seek(0, os.SEEK_END)
        handle.seek(max(0, size - MAX_CAPTURE_BYTES))
        # A broken system font configuration prints pages of these and would hide the real message.
        lines = [x for x in handle.readlines() if not x.startswith(b"Fontconfig ")]
    return b"".join(lines)[-limit:].decode("utf-8", "replace")


def _staged_files(stage: Path, output: Output) -> list[tuple[Path, Path]]:
    """(staged path, path relative to the output) for each file this run produced."""
    path = stage / output.name
    if output.kind == "file":
        return [(path, Path(output.name))] if path.is_file() and path.stat().st_size else []
    if output.entry is not None:
        entry = path / output.entry
        if not entry.is_file() or not entry.stat().st_size:
            return []
    files = (p for p in sorted(path.rglob("*")) if p.is_file() and not p.is_symlink())
    found = [(p, p.relative_to(path)) for p in files]
    return found if any(p.stat().st_size for p, _ in found) else []


def _refuse_linked_folder(folder: Path, relative: Path) -> None:
    """A linked folder inside the output would lead its files somewhere else."""
    for parent in relative.parents[:-1]:
        if (folder / parent).is_symlink():
            raise OkmError(
                ErrorKind.INVALID_ARGUMENT,
                f"{folder / parent} is a symbolic link, which could lead to a design file",
                reason="output_is_design_file",
                paths=[str(folder / parent)],
            )


def refuse_git_folder(target: Path) -> None:
    """Git runs programs that its folder names, so an untrusted jobset must not write there."""
    real = Path(os.path.realpath(target))
    if any(part.rstrip(". ").lower() == ".git" for part in (*target.parts, *real.parts)):
        raise OkmError(
            ErrorKind.PATH_NOT_ALLOWED,
            "Exports never write into a .git folder.",
            reason="git_folder",
            path=str(target),
        )


def publish_files(pairs: Sequence[tuple[Path, Path]], overwrite: bool) -> tuple[Path, ...]:
    """Copy every file next to its destination first, then rename them all into place."""
    existing = [str(target) for _, target in pairs if target.exists()]
    if existing and not overwrite:
        raise OkmError(
            ErrorKind.CONFLICT, "The output already exists", reason="output_exists", paths=existing
        )
    for _, target in pairs:
        refuse_git_folder(target)
    if links := [str(target) for _, target in pairs if target.is_symlink()]:
        raise OkmError(
            ErrorKind.INVALID_ARGUMENT,
            "An output file is a symbolic link, which could lead to a design file",
            reason="output_is_design_file",
            paths=links,
        )
    prepared: list[tuple[Path, Path]] = []
    published: list[str] = []
    try:
        for source, requested in pairs:
            target = Path(os.path.realpath(requested))
            target.parent.mkdir(parents=True, exist_ok=True)
            sibling = target.with_name(f".okm-{uuid.uuid4().hex}.tmp")
            prepared.append((sibling, target))
            shutil.copyfile(source, sibling)
            with sibling.open("rb+") as handle:
                os.fsync(handle.fileno())
        for sibling, target in prepared:
            Path(sibling).replace(target)
            published.append(str(target))
    except OSError as exc:
        message = f"The output could not be written: {exc.strerror}"
        if published:
            raise OkmError(
                ErrorKind.OUTCOME_UNCERTAIN, message, reason="partly_published", published=published
            ) from exc
        raise OkmError(
            ErrorKind.INVALID_ARGUMENT, message, reason="output_not_writable", path=exc.filename
        ) from exc
    finally:
        for sibling, _ in prepared:
            sibling.unlink(missing_ok=True)
    return tuple(target for _, target in prepared)


def publish_data(data: bytes, target: Path, *, overwrite: bool = True) -> Path:
    """Write one file made in memory under the same rules as kicad-cli's own outputs."""
    with tempfile.TemporaryDirectory(prefix="okm-cli-") as tmp:
        source = Path(tmp) / "data"
        source.write_bytes(data)
        return publish_files([(source, target)], overwrite)[0]


class _LocalSettings:
    """Keeps a run from changing the ``.kicad_prl`` beside its input.

    KiCad 10 creates or rewrites ``<input stem>.kicad_prl`` whenever it loads a board, or a
    schematic with a project file of the same name, or runs a jobset. KiCad 9 does not.
    The file holds the user's view settings, so it is put back as it was.
    """

    _locks: ClassVar[WeakValueDictionary[str, asyncio.Lock]] = WeakValueDictionary()

    def __init__(self, document: Path) -> None:
        self.path = Path(os.path.realpath(document)).with_suffix(".kicad_prl")
        self._saved: tuple[bytes, int] | None = None
        self._watching = False

    @property
    def lock(self) -> asyncio.Lock:
        """Shared by the runs on one file. Without it a run could save what another one wrote."""
        return self._locks.setdefault(str(self.path), asyncio.Lock())

    def _open_in_kicad(self) -> bool:
        # An open KiCad may be writing the file itself, so it is left alone then.
        return any(self.path.parent.glob("~*.lck"))

    def save(self) -> None:
        try:
            if self._open_in_kicad():
                return
            if self.path.exists():
                self._saved = (self.path.read_bytes(), self.path.stat().st_mtime_ns)
            self._watching = True
        except OSError as exc:
            logger.warning("cannot read %s: %s", self.path, exc)

    def restore(self) -> dict[str, Any] | None:
        """Undo the run's change. A failure is returned as a warning."""
        try:
            if not self._watching or self._open_in_kicad():
                return None
            if self._saved is None:
                self.path.unlink(missing_ok=True)
                return None
            data, modified_ns = self._saved
            if not self.path.exists() or self.path.read_bytes() != data:
                if os.access(self.path.parent, os.W_OK):
                    atomic_write(self.path, data)
                else:  # in a read-only folder KiCad can still overwrite an existing file
                    self.path.write_bytes(data)
                os.utime(self.path, ns=(modified_ns, modified_ns))
            return None
        except (OSError, OkmError) as exc:
            logger.warning("cannot restore %s: %s", self.path, exc)
            return {
                "code": "local_settings_not_restored",
                "message": f"KiCad changed {self.path}, and it could not be put back: {exc}",
            }


def _check_embedded_files(args: Sequence[Argument]) -> None:
    """Refuse a document with a damaged embedded file, because KiCad can hang on it."""
    for path in (Path(a) for a in args if isinstance(a, Path)):
        files = [path]
        if path.suffix == ".pretty":
            files = sorted(path.glob("*.kicad_mod"))
        elif path.suffix == ".kicad_pro":  # for a jobset
            files = [path.with_suffix(".kicad_sch"), path.with_suffix(".kicad_pcb")]
        for file in files:
            if file.suffix in _DOCUMENTS and file.is_file():
                check_document(read_bytes(file), file.name)


class CliRunner:
    """Runs one kicad-cli executable. Real runs inherit the user's KiCad configuration.

    ``env`` replaces the inherited environment; tests pass a private one.
    """

    def __init__(
        self,
        path: str | Path,
        *,
        timeout_s: float = DEFAULT_TIMEOUT_S,
        concurrency: int = 2,
        env: Mapping[str, str] | None = None,
    ) -> None:
        self.path = str(path)
        self.timeout_s = timeout_s
        self._env = None if env is None else dict(env)
        self._slots = asyncio.Semaphore(max(1, concurrency))

    async def run(
        self,
        args: Sequence[Argument],
        *,
        timeout_s: float | None = None,
        overwrite: bool = True,
        env: Mapping[str, str] | None = None,
        check: bool = True,
    ) -> CliResult:
        """Run kicad-cli; success means every ``Output`` in ``args`` was really produced.

        A run without outputs is judged by its exit code, or by the caller with ``check=False``.
        """
        await asyncio.to_thread(_check_embedded_files, args)
        suffixes = (".kicad_sch", ".kicad_pcb", ".kicad_pro")
        document = next((a for a in args if isinstance(a, Path) and a.suffix in suffixes), None)
        if document is None:
            return await self._run_in_slot(args, timeout_s, overwrite, env, check)
        settings = _LocalSettings(document)
        warning = None
        with tempfile.TemporaryDirectory(prefix="okm-config-", ignore_cleanup_errors=True) as tmp:
            env = await self._with_template_tables(env, Path(tmp))
            async with settings.lock:
                settings.save()
                try:
                    result = await self._run_in_slot(args, timeout_s, overwrite, env, check)
                finally:
                    warning = settings.restore()
        return result if warning is None else replace(result, warnings=(*result.warnings, warning))

    async def _with_template_tables(
        self, env: Mapping[str, str] | None, overlay: Path
    ) -> Mapping[str, str] | None:
        """The environment for a document run, with KiCad's template library tables if needed.

        Before KiCad's first start the configuration has no global library tables. The library
        tools then read KiCad's template tables (A-LIB-01), but kicad-cli reads none and reports
        every stock footprint as missing. So the run gets a private copy of the configuration
        folder with the template tables added; the user's own folder is never written.
        """
        template = share_of(self.path) / "template"
        tables = [k.table for k in Kind if (template / k.table).is_file()]
        if not tables:
            return env
        try:
            major = await CliProbe(self.path).major()
        except OkmError:
            return env
        environ = self._env if env is None else env
        config = find_paths(self.path, major, env=os.environ if environ is None else environ)
        own = config.config_dir
        missing = [t for t in tables if own is None or not (own / t).is_file()]
        if not missing:
            return env
        folder = overlay / f"{major}.0"
        folder.mkdir(parents=True)
        for item in own.iterdir() if own is not None else ():
            if item.is_file():  # settings and tables; colours and caches are not needed
                await asyncio.to_thread(shutil.copy2, item, folder / item.name)
        for table in missing:
            await asyncio.to_thread(shutil.copy2, template / table, folder / table)
        return {**(os.environ if environ is None else environ), "KICAD_CONFIG_HOME": str(overlay)}

    async def _run_in_slot(
        self,
        args: Sequence[Argument],
        timeout_s: float | None,
        overwrite: bool,
        env: Mapping[str, str] | None,
        check: bool,
    ) -> CliResult:
        async with self._slots:
            with tempfile.TemporaryDirectory(prefix="okm-cli-", ignore_cleanup_errors=True) as tmp:
                return await self._run(
                    Path(os.path.realpath(tmp)),
                    args,
                    self.timeout_s if timeout_s is None else timeout_s,
                    overwrite,
                    self._env if env is None else dict(env),
                    check,
                )

    async def _run(
        self,
        private: Path,
        args: Sequence[Argument],
        timeout_s: float,
        overwrite: bool,
        env: dict[str, str] | None,
        check: bool,
    ) -> CliResult:
        stage = private / "out"
        stage.mkdir()
        outputs = [a for a in args if isinstance(a, Output)]
        if len({o.name for o in outputs}) != len(outputs):
            raise ValueError("staged output names must be unique")
        argv = [self.path]
        for arg in args:
            if isinstance(arg, Output):
                if arg.kind == "directory":
                    (stage / arg.name).mkdir()
                argv.append(str(stage / arg.name / (arg.entry or "")))
            else:
                # The working directory is private, so relative input paths must be resolved.
                argv.append(os.path.abspath(arg) if isinstance(arg, Path) else arg)  # noqa: PTH100 - normalised, links kept

        stdout_path, stderr_path = private / "stdout", private / "stderr"
        started = time.monotonic()
        # Files, not pipes: a surviving grandchild can then never block us on a pipe read.
        with stdout_path.open("wb") as out, stderr_path.open("wb") as err:
            try:
                process = subprocess.Popen(
                    argv,
                    stdin=subprocess.DEVNULL,
                    stdout=out,
                    stderr=err,
                    cwd=private,
                    env=env,
                    start_new_session=True,
                )
            except OSError as exc:
                missing = isinstance(exc, FileNotFoundError)
                raise OkmError(
                    ErrorKind.EXTERNAL_TOOL_FAILED,
                    f"kicad-cli could not be started: {exc.strerror}",
                    reason="kicad_cli_not_found" if missing else "start_failed",
                    tool="kicad-cli",
                    searched=[self.path] if missing else None,
                ) from exc
        delay = 0.01
        try:
            while process.poll() is None:
                if time.monotonic() - started > timeout_s:
                    # In a thread, because a stuck process takes some seconds to give up.
                    ended = await asyncio.to_thread(kill_tree, process)
                    message = f"kicad-cli did not finish within {timeout_s:g} s"
                    if not ended:
                        message += (
                            f", and its process {process.pid} cannot be killed. It does no harm, "
                            "and a restart of the computer clears it"
                        )
                    raise OkmError(
                        ErrorKind.EXTERNAL_TOOL_FAILED,
                        message,
                        reason="timeout",
                        tool="kicad-cli",
                        stderr_tail=_tail(stderr_path),
                        stuck_pid=None if ended else process.pid,
                    )
                await asyncio.sleep(delay)
                delay = min(delay * 1.5, 0.1)
        except OkmError:
            raise
        except BaseException:  # cancelled
            if process.returncode is None:
                kill_tree(process)
            raise

        code = process.returncode
        stderr_tail = _tail(stderr_path)
        produced = {o.name: _staged_files(stage, o) for o in outputs}
        missing_outputs = [name for name, files in produced.items() if not files]
        # A negative code means a signal killed it, so even non-empty output may be truncated.
        if missing_outputs or code < 0 or (check and not outputs and code != 0):
            raise OkmError(
                ErrorKind.EXTERNAL_TOOL_FAILED,
                f"kicad-cli failed (exit code {code})",
                reason="no_output" if missing_outputs and code == 0 else None,
                tool="kicad-cli",
                exit_code=code,
                stderr_tail=stderr_tail,
                missing_outputs=missing_outputs or None,
            )
        contents: dict[str, bytes] = {}
        pairs: list[tuple[Path, Path]] = []
        for output in outputs:
            files = produced[output.name]
            if callable(output.publish_to):
                staged = {relative.as_posix(): source for source, relative in files}
                places = output.publish_to(staged)
                pairs.extend((staged[name], target) for name, target in places.items())
                continue
            for source, relative in files:
                if output.publish_to is None:
                    key = output.name if output.kind == "file" else f"{output.name}/{relative}"
                    contents[key] = source.read_bytes()
                elif output.kind == "file":
                    pairs.append((source, output.publish_to))
                else:
                    _refuse_linked_folder(output.publish_to, relative)
                    pairs.append((source, output.publish_to / relative))
        warnings: tuple[dict[str, Any], ...] = ()
        if code != 0 and outputs:
            message = f"kicad-cli exited with {code} but wrote its output: {stderr_tail}"
            warnings = ({"code": "kicad_cli_nonzero_exit", "message": message},)
        return CliResult(
            exit_code=code,
            stdout=stdout_path.read_text("utf-8", "replace"),
            stderr_tail=stderr_tail,
            files=publish_files(pairs, overwrite),
            contents=contents,
            warnings=warnings,
            duration_s=time.monotonic() - started,
            argv=tuple(argv),
        )


# --- Per-version command facts -------------------------------------------------------------

# How `-o` behaves, checked by running 9.0.6 and 10.0.6. The OUTPUT_DIR / OUTPUT_FILE names in
# `--help` are not reliable: 10 calls `pcb export pdf -o` a directory but writes a file by default.
_DIRECTORY_COMMANDS = frozenset(
    {
        "fp export svg",
        "fp upgrade",
        "pcb export drill",
        "pcb export gerbers",
        "sch export dxf",
        "sch export hpgl",
        "sch export ps",
        "sch export svg",
        "sym export svg",
    }
)
# command -> flag -> major version -> kind. The empty flag is the default without a mode flag.
_MODE_OUTPUTS: dict[str, dict[str, dict[int, OutputKind]]] = {
    "pcb export pdf": {
        "": {9: "file", 10: "file"},
        "--mode-single": {9: "file", 10: "file"},
        "--mode-multipage": {9: "directory", 10: "file"},
        "--mode-separate": {9: "directory", 10: "directory"},
    },
    "pcb export svg": {
        "": {9: "file", 10: "file"},
        "--mode-single": {9: "file", 10: "file"},
        "--mode-multi": {9: "directory", 10: "directory"},
    },
    "pcb export dxf": {
        "": {9: "directory", 10: "directory"},
        "--mode-single": {9: "file", 10: "file"},
        "--mode-multi": {9: "directory", 10: "directory"},
    },
}


def output_kind(command: str, major: int, flags: Sequence[str] = ()) -> OutputKind:
    """Whether ``-o`` names a file or a directory. Versions after 10 follow 10."""
    modes = _MODE_OUTPUTS.get(command)
    if modes is None:
        return "directory" if command in _DIRECTORY_COMMANDS else "file"
    mode = next((f for f in flags if f in modes), "")
    return modes[mode][9 if major <= 9 else 10]


# Commands and flags that first appeared after KiCad 9, checked against --help of 9.0.6 and 10.0.6:
# command, flag or (command, flag) -> (capability, first version). The pair is looked up first.
_ADDED: dict[str | tuple[str, str], tuple[str, str]] = {
    "--variant": ("cli_variant", "10"),
    "--draw-hop-over": ("cli_draw_hop_over", "10"),
    "--check-zones": ("cli_check_zones", "10"),
    "--generate-report": ("cli_drill_report", "10"),
    "--report-path": ("cli_drill_report", "10"),
    "--generate-tenting": ("cli_drill_tenting", "10"),
    "--bg-color": ("cli_pdf_bg_color", "10"),
    "--no-property-popups": ("cli_pdf_no_property_popups", "10"),
    "--no-extra-pad-thickness": ("cli_no_extra_pad_thickness", "10"),
    "--bom-rev": ("cli_ipc2581_bom_rev", "10"),
    ("pcb export pdf", "--scale"): ("cli_pdf_scale", "10"),
    ("pcb export svg", "--scale"): ("cli_svg_scale", "10"),
    ("pcb export dxf", "--scale"): ("cli_dxf_scale", "10"),
    "pcb export ps": ("cli_pcb_export_ps", "10"),
    "pcb export stats": ("cli_pcb_export_stats", "10"),
    "sch upgrade": ("cli_sch_upgrade", "10"),
}
# Flags that are listed in --help but do not work, checked by running 9.0.6 and 10.0.6.
# (command, flag) -> major version -> what happens.
_BROKEN: dict[tuple[str, str], dict[int, str]] = {
    ("sch export bom", "--sort-asc"): {
        9: "takes no value, so it cannot ask for descending order",
        10: "makes kicad-cli crash",
    },
    ("sch export bom", "--include-excluded-from-bom"): {10: "no longer has any effect"},
    ("sch export svg", "--pages"): {
        9: "is ignored and only the root page is plotted",
        10: "is ignored and only the root page is plotted",
    },
}


# --- Capability probe ----------------------------------------------------------------------


@dataclass(frozen=True)
class CommandHelp:
    subcommands: frozenset[str]
    flags: frozenset[str]


def parse_help(text: str) -> CommandHelp:
    subcommands: set[str] = set()
    flags: set[str] = set()
    section = ""
    description_column = 0
    for line in text.splitlines():
        if line and not line[0].isspace():
            section = line.split(":", 1)[0].strip().lower()
            description_column = 0
            continue
        if section == "subcommands" and (match := re.match(r"  ([\w-]+)(?:\s|$)", line)):
            subcommands.add(match[1])
            continue
        # KiCad indents options by two or three spaces. A line that starts where the descriptions
        # do continues the description above it.
        if description_column and len(line) - len(line.lstrip()) >= description_column:
            continue
        if match := re.match(r" {2,}(-{1,2}[A-Za-z][\w-]*(?:,\s*-{1,2}[A-Za-z][\w-]*)*)", line):
            flags.update(part.strip() for part in match[1].split(","))
            if not description_column and (
                words := re.match(r" {2,}\S+(?: \S+)* {2,}(?=\S)", line)
            ):
                description_column = words.end()
    return CommandHelp(frozenset(subcommands), frozenset(flags))


class CliProbe:
    """Version, subcommands and flags of one executable.

    Results are cached for the process by real path and modification time. Probes always use a
    private environment: with the user's one, KiCad 10 may scan every add-on library first.
    """

    _cache: ClassVar[dict[tuple[str, int], dict[str, Any]]] = {}

    def __init__(self, path: str | Path, *, timeout_s: float = PROBE_TIMEOUT_S) -> None:
        self.path = str(path)
        self.timeout_s = timeout_s
        self._runner = CliRunner(path, concurrency=1)

    def _facts(self) -> dict[str, Any]:
        real = os.path.realpath(self.path)
        try:
            stamp = Path(real).stat().st_mtime_ns
        except OSError as exc:
            raise OkmError(
                ErrorKind.EXTERNAL_TOOL_FAILED,
                "kicad-cli was not found",
                reason="kicad_cli_not_found",
                tool="kicad-cli",
                searched=[self.path],
            ) from exc
        return self._cache.setdefault((real, stamp), {})

    async def _text(self, *args: str) -> str:
        facts = self._facts()
        key = " ".join(args)
        if key not in facts:
            with temporary_private_env() as env:
                result = await self._runner.run(args, timeout_s=self.timeout_s, env=env)
            facts[key] = result.stdout
        return facts[key]

    async def version(self) -> str:
        text = (await self._text("version")).strip()
        if not text:
            raise OkmError(
                ErrorKind.EXTERNAL_TOOL_FAILED, "kicad-cli reported no version", tool="kicad-cli"
            )
        return text.splitlines()[0]

    async def major(self) -> int:
        match = re.match(r"(\d+)\.", await self.version())
        if match is None:
            raise OkmError(
                ErrorKind.EXTERNAL_TOOL_FAILED,
                "kicad-cli reported an unreadable version",
                tool="kicad-cli",
            )
        return int(match[1])

    async def help_text(self, command: str) -> str:
        """The ``--help`` text of a command, as kicad-cli prints it."""
        return await self._text(*command.split(), "--help")

    async def command_help(self, command: str) -> CommandHelp:
        return parse_help(await self._text(*command.split(), "--help"))

    async def has_subcommand(self, command: str) -> bool:
        # Walk from the root: `--help` of an unknown command prints its parent's help.
        parts = command.split()
        for depth, part in enumerate(parts):
            if part not in (await self.command_help(" ".join(parts[:depth]))).subcommands:
                return False
        return bool(parts)

    async def has_flag(self, command: str, flag: str) -> bool:
        return (
            await self.has_subcommand(command) and flag in (await self.command_help(command)).flags
        )

    async def require(self, command: str, *flags: str) -> None:
        """Raise ``unsupported_capability`` unless the command and all flags exist."""
        missing = None if await self.has_subcommand(command) else command
        if missing is None:
            for flag in flags:
                if not await self.has_flag(command, flag):
                    missing = flag
                    break
                problem = _BROKEN.get((command, flag), {}).get(await self.major())
                if problem is not None:
                    raise OkmError(
                        ErrorKind.UNSUPPORTED_CAPABILITY,
                        f"`{command} {flag}` {problem} in this kicad-cli",
                        capability=f"kicad-cli {command} {flag}",
                        detected=await self.version(),
                    )
        if missing is not None:
            name = command if missing == command else f"{command} {missing}"
            capability, first = _ADDED.get(
                (command, missing), _ADDED.get(missing, (f"kicad-cli {name}", None))
            )
            raise OkmError(
                ErrorKind.UNSUPPORTED_CAPABILITY,
                f"This kicad-cli does not support `{name}`",
                capability=capability,
                required_version=first,
                detected=await self.version(),
            )


# --- ERC and DRC reports -------------------------------------------------------------------


@dataclass(frozen=True)
class Position:
    x: float
    y: float


@dataclass(frozen=True)
class ReportItem:
    description: str
    uuid: str | None
    pos: Position | None
    kicad_reported_pos: Position | None


@dataclass(frozen=True)
class Violation:
    rule: str
    severity: str
    description: str
    items: tuple[ReportItem, ...]
    excluded: bool = False
    comment: str | None = None
    sheet_path: str | None = None
    sheet_uuid_path: str | None = None

    @property
    def pos(self) -> Position | None:
        return self.items[0].pos if self.items else None

    @property
    def kicad_reported_pos(self) -> Position | None:
        return self.items[0].kicad_reported_pos if self.items else None


@dataclass(frozen=True)
class CoordinateStatus:
    status: Literal["corrected", "verbatim", "withheld"]
    scale_applied: int | None
    reason: str


@dataclass(frozen=True)
class ErcReport:
    kicad_version: str | None
    units: str
    violations: tuple[Violation, ...]
    coordinates: CoordinateStatus
    ignored_checks: tuple[dict[str, Any], ...] | None
    source: str | None = None
    #: KiCad 10 can list excluded violations. KiCad 9 leaves them out even when asked.
    lists_exclusions: bool = False


@dataclass(frozen=True)
class DrcReport:
    """``None`` for a section means the report does not contain it, which is not zero."""

    kicad_version: str | None
    units: str
    violations: tuple[Violation, ...] | None
    unconnected_items: tuple[Violation, ...] | None
    schematic_parity: tuple[Violation, ...] | None
    ignored_checks: tuple[dict[str, Any], ...] | None
    source: str | None = None


def erc_coordinate_status(version: str | None) -> CoordinateStatus:
    """A-VER-02: releases before 10.0.7 write ERC positions 100 times too small."""
    match = re.fullmatch(r"(\d+)\.(\d+)\.(\d+)", version or "")
    if match is None:
        return CoordinateStatus("withheld", None, "The report has no release version stamp")
    stamp = tuple(int(part) for part in match.groups())
    if stamp[1] == 99:
        return CoordinateStatus("withheld", None, "The report comes from a development build")
    if stamp < (10, 0, 7):
        return CoordinateStatus("corrected", 100, "KiCad before 10.0.7 writes 1/100 of the value")
    return CoordinateStatus("verbatim", 1, "KiCad 10.0.7 and later write correct positions")


def _load_report(data: bytes | str, what: str) -> dict[str, Any]:
    try:
        parsed = json.loads(data)
    except ValueError as exc:
        raise _bad_report(what, "not valid JSON") from exc
    if not isinstance(parsed, dict):
        raise _bad_report(what, "not a JSON object")
    return parsed


def _bad_report(what: str, detail: str) -> OkmError:
    return OkmError(
        ErrorKind.EXTERNAL_TOOL_FAILED,
        f"The kicad-cli {what} report is unusable: {detail}",
        reason="unrecognised_report",
        tool="kicad-cli",
    )


def _position(raw: Any) -> Position | None:
    return None if raw is None else Position(float(raw["x"]), float(raw["y"]))


def _violation(raw: dict[str, Any], scale: int | None, sheet: dict[str, Any]) -> Violation:
    items: list[ReportItem] = []
    for item in raw.get("items", []):
        reported = _position(item.get("pos"))
        pos = None
        if reported is not None and scale is not None:
            # Rounded to a tenth of a nanometre, to drop floating-point noise only.
            pos = Position(round(reported.x * scale, 7), round(reported.y * scale, 7))
        items.append(ReportItem(item.get("description", ""), item.get("uuid"), pos, reported))
    return Violation(
        rule=raw["type"],
        severity=raw["severity"],
        description=raw.get("description", ""),
        items=tuple(items),
        excluded=bool(raw.get("excluded", False)),
        comment=raw.get("comment"),
        sheet_path=sheet.get("path"),
        sheet_uuid_path=sheet.get("uuid_path"),
    )


def _ignored(raw: dict[str, Any]) -> tuple[dict[str, Any], ...] | None:
    return None if raw.get("ignored_checks") is None else tuple(raw["ignored_checks"])


def parse_erc_report(data: bytes | str) -> ErcReport:
    raw = _load_report(data, "ERC")
    coordinates = erc_coordinate_status(raw.get("kicad_version"))
    try:
        return ErcReport(
            kicad_version=raw.get("kicad_version"),
            units=raw.get("coordinate_units", "mm"),
            violations=tuple(
                _violation(v, coordinates.scale_applied, sheet)
                for sheet in raw["sheets"]
                for v in sheet["violations"]
            ),
            coordinates=coordinates,
            ignored_checks=_ignored(raw),
            source=raw.get("source"),
            lists_exclusions="exclusion" in (raw.get("included_severities") or ()),
        )
    except (KeyError, TypeError, ValueError, AttributeError) as exc:
        raise _bad_report("ERC", f"unexpected structure ({exc!r})") from exc


def parse_drc_report(data: bytes | str) -> DrcReport:
    raw = _load_report(data, "DRC")

    def section(name: str) -> tuple[Violation, ...] | None:
        return None if raw.get(name) is None else tuple(_violation(v, 1, {}) for v in raw[name])

    if "violations" not in raw:
        raise _bad_report("DRC", "no violations section")
    try:
        return DrcReport(
            kicad_version=raw.get("kicad_version"),
            units=raw.get("coordinate_units", "mm"),
            violations=section("violations"),
            unconnected_items=section("unconnected_items"),
            schematic_parity=section("schematic_parity"),
            ignored_checks=_ignored(raw),
            source=raw.get("source"),
        )
    except (KeyError, TypeError, ValueError, AttributeError) as exc:
        raise _bad_report("DRC", f"unexpected structure ({exc!r})") from exc


async def run_erc(
    runner: CliRunner,
    schematic: Path,
    *,
    extra_args: Sequence[str] = (),
    publish_to: Path | None = None,
    timeout_s: float | None = None,
) -> tuple[ErcReport, CliResult]:
    report = Output("erc.json")
    args = ["sch", "erc", "--format", "json", "--units", "mm", *extra_args, "-o", report, schematic]
    result = await runner.run(args, timeout_s=timeout_s)
    parsed = parse_erc_report(result.contents[report.name])
    _publish_report(result.contents[report.name], publish_to)
    return parsed, result


async def run_drc(
    runner: CliRunner,
    board: Path,
    *,
    schematic_parity: bool = False,
    extra_args: Sequence[str] = (),
    publish_to: Path | None = None,
    timeout_s: float | None = None,
    guard: bool = True,
) -> tuple[DrcReport, CliResult]:
    """Run DRC. ``schematic_parity`` in the result is ``None`` when it was not requested.

    Only ``drc`` turns ``guard`` off, for boards that it has made itself.
    """
    if guard:
        from .drc import refuse_creepage_crash

        await refuse_creepage_crash(runner, board, extra_args)
    report = Output("drc.json")
    parity = ["--schematic-parity"] if schematic_parity else []
    args = ["pcb", "drc", "--format", "json", "--units", "mm", *parity, *extra_args]
    result = await runner.run([*args, "-o", report, board], timeout_s=timeout_s)
    parsed = parse_drc_report(result.contents[report.name])
    if not schematic_parity and "--schematic-parity" not in extra_args:
        # KiCad writes an empty list for a check it did not run.
        parsed = DrcReport(**{**parsed.__dict__, "schematic_parity": None})
    _publish_report(result.contents[report.name], publish_to)
    return parsed, result


def _publish_report(data: bytes, publish_to: Path | None) -> None:
    if publish_to is not None:
        publish_data(data, publish_to)
