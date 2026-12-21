# SPDX-License-Identifier: Apache-2.0
"""Rules shared by every export: options, output guards, running and judging (A-EXP-01 to 03).

An exporter checks its output with ``output_path``, collects its flags in ``Options`` and calls
``export``. A tool that needs several runs passes them to ``export_all``, which publishes the files
of every run together or none at all.
"""

from __future__ import annotations

import re
import shutil
import tempfile
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import TYPE_CHECKING, Any

from ..errors import ErrorKind, OkmError
from ..handles import file_revision
from ..settings import Settings, resolve_path
from . import formats
from .cli import (
    CliProbe,
    CliResult,
    CliRunner,
    Output,
    OutputKind,
    publish_files,
    refuse_git_folder,
)
from .safety import kicad_lock_path
from .sexpr import read_bytes

if TYPE_CHECKING:
    from .live_copy import CheckedBoard, Source

DESIGN_SUFFIXES = frozenset(
    {
        ".kicad_pcb",
        ".kicad_sch",
        ".kicad_pro",
        ".kicad_prl",
        ".kicad_dru",
        ".kicad_sym",
        ".kicad_mod",
        ".kicad_wks",
        ".kicad_jobset",
    }
)
DESIGN_NAMES = frozenset({"fp-lib-table", "sym-lib-table"})
EXPORT_TIMEOUT_S = 300.0
MODEL_TIMEOUT_S = 600.0

_VARIABLE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")


def _invalid(field: str, message: str, reason: str) -> OkmError:
    return OkmError(ErrorKind.INVALID_ARGUMENT, message, field=field, reason=reason)


def input_path(raw: str, field: str, suffix: str, settings: Settings) -> Path:
    """An existing design file of the expected type."""
    path = resolve_path(raw, settings)
    if path.suffix.lower() != suffix:
        raise _invalid(field, f"Expected a {suffix} file.", "unsupported_extension")
    if not path.is_file():
        raise OkmError(ErrorKind.NOT_FOUND, f"No such file: {path}", field=field, path=str(path))
    return path


def output_path(
    raw: str,
    settings: Settings,
    *,
    kind: OutputKind = "file",
    overwrite: bool = True,
    field: str = "output",
) -> Path:
    """Where an export may write. Refuses links and design files before anything runs."""
    path = resolve_path(raw, settings)
    refuse_git_folder(path)
    if (
        Path(raw).expanduser().is_symlink()
        or path.suffix.lower() in DESIGN_SUFFIXES
        or path.name in DESIGN_NAMES
    ):
        raise _invalid(
            field,
            "The output is a symbolic link or a KiCad design file, which exports never write.",
            "output_is_design_file",
        )
    if path.exists() and path.is_dir() != (kind == "directory"):
        raise _invalid(field, f"The output must be a {kind}.", f"output_is_not_a_{kind}")
    if kind == "file" and not overwrite and path.exists():
        raise OkmError(
            ErrorKind.CONFLICT,
            "The output already exists.",
            reason="output_exists",
            paths=[str(path)],
        )
    return path


class Options:
    """Builds kicad-cli flags. Options that were not given add nothing, so KiCad's defaults hold."""

    def __init__(self) -> None:
        self.args: list[str | Path] = []
        self.flags: list[str] = []

    def switch(self, flag: str, on: bool) -> Options:
        if on:
            self.flags.append(flag)
            self.args.append(flag)
        return self

    def value(self, flag: str, value: str | Path | None, *, field: str) -> Options:
        """``None`` means not given. An empty string is passed on."""
        if value is None:
            return self
        if isinstance(value, str) and len(value) > 1 and value.startswith("-"):
            # kicad-cli reads such a value as another option, whichever way it is passed.
            raise _invalid(field, "kicad-cli cannot take a value that starts with '-'.", "dash")
        self.flags.append(flag)
        self.args += [flag, value]
        return self

    def number(self, flag: str, value: float | None) -> Options:
        """Numbers may be negative: kicad-cli tells those from options."""
        if value is not None:
            self.flags.append(flag)
            self.args += [flag, f"{value:.6f}".rstrip("0").rstrip(".")]
        return self

    def joined(self, flag: str, values: Sequence[str] | None, *, field: str) -> Options:
        if any("," in v for v in values or ()):
            raise _invalid(field, "An entry must not contain a comma.", "comma_in_list")
        return self.value(flag, None if values is None else ",".join(values), field=field)

    def variables(self, values: Mapping[str, str] | None) -> Options:
        for name, value in (values or {}).items():
            if not _VARIABLE.fullmatch(name):
                raise _invalid("define_vars", f"{name!r} is not a variable name.", "variable_name")
            self.value("--define-var", f"{name}={value}", field="define_vars")
        return self


@dataclass(frozen=True)
class Step:
    """One kicad-cli run of an export."""

    command: str
    output: Output
    options: Options = field(default_factory=Options)
    #: A flag that takes the path of a second output, and that output.
    extra: tuple[str, Output] | None = None


@dataclass(frozen=True)
class Exported:
    """The facts every export result reports (spec E6)."""

    files: tuple[Path, ...]
    source: dict[str, Any]
    #: One entry for each kicad-cli run.
    runs: tuple[dict[str, Any], ...]
    contents: Mapping[str, bytes]
    warnings: tuple[dict[str, Any], ...]
    #: What kicad-cli printed, for tools that look for messages in it.
    log: str = ""
    #: For a board: whether kicad-cli read a copy of the board open in KiCad or the saved file.
    checked_source: Source | None = None

    @property
    def kicad_cli(self) -> dict[str, Any]:
        return self.runs[0]

    @property
    def listing(self) -> list[dict[str, Any]]:
        return [{"path": str(p), "bytes": p.stat().st_size} for p in sorted(self.files)]


async def export(
    runner: CliRunner,
    command: str,
    source: Path,
    output: Output,
    options: Options | None = None,
    *,
    overwrite: bool = True,
    timeout_s: float = EXPORT_TIMEOUT_S,
    checked: CheckedBoard | None = None,
) -> Exported:
    """Run one export. Unsupported commands and flags fail before kicad-cli starts.

    ``checked`` is the board to read for ``source`` (:func:`.live_copy.board_for_check`).
    """
    step = Step(command, output, options or Options())
    if checked is not None and checked.live:
        # Held back, so that paths of the copy can be taken out before the files are published.
        return await export_all(
            runner, [step], source, overwrite=overwrite, timeout_s=timeout_s, checked=checked
        )
    probe = CliProbe(runner.path)
    await probe.require(command, *step.options.flags)
    data = _content(source)
    result = await _run(runner, probe, step, source, overwrite, timeout_s)
    return _exported(
        runner, await probe.version(), source, data, [result], result.files, checked=checked
    )


async def export_all(
    runner: CliRunner,
    steps: Sequence[Step],
    source: Path,
    *,
    overwrite: bool = True,
    timeout_s: float = EXPORT_TIMEOUT_S,
    read_as: Path | None = None,
    skip: Callable[[Step, OkmError], None] | None = None,
    checked: CheckedBoard | None = None,
) -> Exported:
    """Run several exports of one source and publish all their files, or nothing if one fails.

    ``read_as`` is a copy of the source for kicad-cli to read. With ``skip``, a run that kicad-cli
    refuses is passed to it and left out, unless every run is refused. ``checked`` is the board to
    read (:func:`.live_copy.board_for_check`): paths of a copy are taken out of the files, the
    errors and the result.
    """
    if checked is None:
        return await _export_all(runner, steps, source, overwrite, timeout_s, read_as, skip, None)
    try:
        return await _export_all(
            runner, steps, source, overwrite, timeout_s, checked.board, skip, checked
        )
    except OkmError as exc:
        raise checked.shown_error(exc) from None


async def _export_all(
    runner: CliRunner,
    steps: Sequence[Step],
    source: Path,
    overwrite: bool,
    timeout_s: float,
    read_as: Path | None,
    skip: Callable[[Step, OkmError], None] | None,
    checked: CheckedBoard | None,
) -> Exported:
    probe = CliProbe(runner.path)
    for step in steps:
        await probe.require(step.command, *step.options.flags, *(step.extra or ())[:1])
    data = _content(read_as if checked is not None and read_as is not None else source)
    results: list[CliResult] = []
    pairs: list[tuple[Path, Path]] = []
    with tempfile.TemporaryDirectory(prefix="okm-export-") as tmp:
        for number, step in enumerate(steps):
            held = replace(step, output=_held(step.output, Path(tmp, str(number)), pairs))
            if step.extra is not None:
                flag, output = step.extra
                held = replace(held, extra=(flag, _held(output, Path(tmp, f"{number}x"), pairs)))
            try:
                results.append(
                    await _run(runner, probe, held, read_as or source, overwrite, timeout_s)
                )
            except OkmError as exc:
                refused = exc.kind is ErrorKind.EXTERNAL_TOOL_FAILED and "exit_code" in exc.fields
                if skip is None or not refused or (number == len(steps) - 1 and not results):
                    raise
                skip(step, exc)
        targets = [target for _, target in pairs]
        if len(set(targets)) != len(targets):
            raise OkmError(
                ErrorKind.EXTERNAL_TOOL_FAILED,
                "kicad-cli gave two outputs the same file name, so one would replace the other.",
                reason="file_name_clash",
                tool="kicad-cli",
                paths=sorted({str(t) for t in targets if targets.count(t) > 1}),
            )
        if checked is not None and checked.live:
            for held_file, _ in pairs:
                content = held_file.read_bytes()
                if (shown := checked.shown_bytes(content)) != content:
                    held_file.write_bytes(shown)
        files = publish_files(pairs, overwrite)
    return _exported(runner, await probe.version(), source, data, results, files, checked=checked)


def _held(output: Output, folder: Path, pairs: list[tuple[Path, Path]]) -> Output:
    """The same output, whose files are kept in ``folder`` until every run has succeeded."""
    if output.publish_to is None:  # kept in memory
        return output

    def keep(staged: Mapping[str, Path]) -> dict[str, Path]:
        held: dict[str, Path] = {}
        for name, path in staged.items():
            held[name] = folder / name
            held[name].parent.mkdir(parents=True, exist_ok=True)
            shutil.move(path, held[name])
        pairs.extend((held[name], to) for name, to in _places(output, held).items())
        return {}

    return replace(output, publish_to=keep)


def _content(source: Path) -> bytes:
    """What the revision of a source is made from: the file, or the files of a library folder."""
    if not source.is_dir():
        return read_bytes(source)
    files = sorted(p for p in source.iterdir() if p.is_file() and p.suffix.startswith(".kicad_"))
    return b"".join(p.name.encode() + b"\0" + read_bytes(p) for p in files)


def _places(output: Output, staged: Mapping[str, Path]) -> Mapping[str, Path]:
    target = output.publish_to
    if target is None:
        return {}
    if callable(target):
        return target(staged)
    return {name: target if output.kind == "file" else target / name for name in staged}


async def _run(
    runner: CliRunner,
    probe: CliProbe,
    step: Step,
    source: Path,
    overwrite: bool,
    timeout_s: float,
) -> CliResult:
    try:
        return await runner.run(
            [
                *step.command.split(),
                *("--output", step.output),
                *(step.extra or ()),
                *step.options.args,
                source,
            ],
            timeout_s=max(timeout_s, runner.timeout_s),
            overwrite=overwrite,
        )
    except OkmError as exc:
        if exc.kind is ErrorKind.EXTERNAL_TOOL_FAILED:
            exc.fields.setdefault("command", step.command)
        await explain_newer_format(exc, source, probe)
        raise


def _exported(
    runner: CliRunner,
    version: str,
    source: Path,
    data: bytes,
    results: Sequence[CliResult],
    files: tuple[Path, ...],
    *,
    checked: CheckedBoard | None = None,
) -> Exported:
    warnings = [w for result in results for w in result.warnings]
    message = None
    if checked is not None:
        message = checked.open_in_kicad()
        shown = checked.shown
        warnings = [{**w, "message": shown(str(w["message"]))} for w in warnings]
    elif kicad_lock_path(source).exists():
        hint = " with save_board" if source.suffix == ".kicad_pcb" else ""
        message = (
            f"KiCad has {source.name} open. The saved file was exported, without any unsaved "
            f"changes. Save{hint} first to include them."
        )
    if message is not None:
        warnings.insert(0, {"code": "open_in_kicad", "message": message})

    def show(text: str) -> str:
        return text if checked is None else checked.shown(text)

    return Exported(
        files=files,
        source={"path": str(source), "revision": file_revision(data)},
        runs=tuple(
            {
                "path": runner.path,
                "version": version,
                "argv": [show(arg) for arg in result.argv],
                "exit_code": result.exit_code,
                "duration_ms": round(result.duration_s * 1000),
            }
            for result in results
        ),
        contents={
            name: data if checked is None else checked.shown_bytes(data)
            for result in results
            for name, data in result.contents.items()
        },
        warnings=tuple(warnings),
        log=show("\n".join(part for r in results for part in (r.stdout, r.stderr_tail))),
        checked_source=None if checked is None else checked.source,
    )


async def explain_newer_format(exc: OkmError, path: Path, probe: CliProbe) -> None:
    """kicad-cli only says "failed to load" for a file from a later KiCad, so compare formats."""
    if exc.kind is not ErrorKind.EXTERNAL_TOOL_FAILED or "exit_code" not in exc.fields:
        return
    if not path.is_file():
        return
    major = formats.inspect_file(path).major
    if major is not None and major > await probe.major():
        raise OkmError(
            ErrorKind.UNSUPPORTED_CAPABILITY,
            f"{path.name} was saved by KiCad {major}, which this kicad-cli cannot read.",
            capability="file_format",
            required_version=str(major),
            detected=await probe.version(),
        ) from exc
