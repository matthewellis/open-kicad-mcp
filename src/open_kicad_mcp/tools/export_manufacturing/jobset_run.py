# SPDX-License-Identifier: Apache-2.0
"""``run_jobset``: run a jobset with kicad-cli and report each job (A-INV-EXP-05).

KiCad runs a private copy of the jobset. The copy holds only the jobs that are wanted, and its
destinations lead to a staging folder, so a failed run leaves nothing in the real ones. When a
board job runs and KiCad has the board open, the jobset runs on a copy of that board and its
project (verification convention 8); schematic jobs then read the saved schematic, linked beside it.
"""

from __future__ import annotations

import contextlib
import glob
import os
import re
import shutil
import zipfile
from collections.abc import Iterator, Mapping
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Literal

from pydantic import Field

from open_kicad_mcp.errors import ErrorKind, OkmError
from open_kicad_mcp.handles import file_revision
from open_kicad_mcp.kicad.cli import CliProbe, CliResult, publish_files
from open_kicad_mcp.kicad.drc import refuse_creepage_crash
from open_kicad_mcp.kicad.export import (
    DESIGN_NAMES,
    DESIGN_SUFFIXES,
    Options,
    input_path,
    output_path,
)
from open_kicad_mcp.kicad.ipc import sandbox_active
from open_kicad_mcp.kicad.jobset import (
    JOB_TYPES,
    describe_job,
    job_type,
    read_jobset,
    relative_output,
    to_bytes,
)
from open_kicad_mcp.kicad.live_copy import CheckedBoard, board_for_check
from open_kicad_mcp.kicad.safety import kicad_lock_path
from open_kicad_mcp.kicad.schematic.hierarchy import load_project
from open_kicad_mcp.server import ToolContext
from open_kicad_mcp.settings import resolve_path
from open_kicad_mcp.toolsets import Record, ToolInput, ToolOutput

from ...kicad.process import scratch_dir
from .boards import invalid
from .common import CHECKED_SOURCE, CheckedSource, CliRun, SourceFile, WrittenFile
from .jobset_commands import command_problem, safe_command

JobStatus = Literal["ok", "failed", "skipped", "not_run"]
_VARIABLE = re.compile(r"\$\{([^{}]*)\}")
#: KiCad's keys that name something a job writes. Some are not offered by ``manage_jobset``.
_WRITES = re.compile(r"(^|_|\.)(dir|path|filename|dest)$")
_SECRET = re.compile(r"^OKM_|KEY|TOKEN|SECRET|PASSW|CREDENTIAL|AUTH", re.IGNORECASE)
#: What a command gets of the environment, less anything that sounds like a secret (E12).
_PASSED_ON = re.compile(
    r"^(PATH|HOME|USER|LOGNAME|LANG|LC_.*|TZ|TMPDIR|TMP|TEMP|CFFIXED_USER_HOME|KICAD.*|XDG_.*"
    r"|DISPLAY|WAYLAND_DISPLAY|SYSTEMROOT|COMSPEC|PATHEXT|USERPROFILE|(LOCAL)?APPDATA)$",
    re.IGNORECASE,
)
_COLOUR = re.compile(r"\x1b\[[0-9;]*m")
_STARTED = re.compile(r"Running job \d+: okm-(\d+)\s*$")
_DESTINATION = re.compile(r"Running jobs for destination (\S+)")


class RunJobsetInput(ToolInput):
    project: str = Field(description="The .kicad_pro.")
    jobset: str = Field(description="The .kicad_jobset, absolute or relative to the project.")
    destination: str | None = Field(None, description="Destination id. Default: all of them.")
    stop_on_error: bool = Field(False, description="Stop at the first failed job.")
    define_vars: dict[str, str] | None = Field(
        None, description="Text variables for this run. KiCad 9 and 10 use them in paths only."
    )
    timeout_seconds: int = Field(1800, ge=1, description="For the whole run.")


class RunDestination(Record):
    id: str
    type: str
    output_path: str
    status: Literal["ok", "failed", "skipped"]
    files: list[WrittenFile]


class RunJob(Record):
    id: str
    type: str
    description: str
    status: JobStatus = Field(
        description="skipped: no chosen destination uses the job. not_run: KiCad never reached it."
    )
    message: str | None = None


class FailedJob(Record):
    index: int = Field(description="Position in jobs.")
    kind: str
    message: str


class RunOutcome(Record):
    status: Literal["complete", "partial"]
    failed_items: list[FailedJob]


class RunJobsetOutput(ToolOutput):
    project: str
    jobset: SourceFile
    destinations: list[RunDestination] = Field(
        description="Files reach a destination only when all its jobs succeeded."
    )
    jobs: list[RunJob]
    run_log: str | None = Field(default=None, description="KiCad's run log. Null: it wrote none.")
    status_source: Literal["inferred"] = Field(
        default="inferred", description="Job statuses come from what kicad-cli printed."
    )
    outcome: RunOutcome
    kicad_cli: CliRun
    checked_source: CheckedSource | None = Field(
        default=None,
        description="For the board, when a board job ran. " + CHECKED_SOURCE.split(". ")[0] + ".",
    )


@dataclass
class _Plan:
    """One destination of the run."""

    row: dict[str, Any]
    target: Path
    #: Positions in the jobset.
    jobs: list[int]
    staged: Path = Path()
    status: dict[int, tuple[JobStatus, str]] = field(
        default_factory=dict[int, tuple[JobStatus, str]]
    )

    @property
    def ok(self) -> bool:
        return all(self.status.get(i, ("not_run", ""))[0] == "ok" for i in self.jobs)


async def run_jobset(args: RunJobsetInput, ctx: ToolContext) -> RunJobsetOutput:
    project = input_path(args.project, "project", ".kicad_pro", ctx.settings)
    path = resolve_path(args.jobset, ctx.settings, base=project.parent)
    if path.suffix != ".kicad_jobset":
        raise invalid("jobset", "Expected a .kicad_jobset file.", "unsupported_extension")
    if not path.is_file():
        raise OkmError(
            ErrorKind.NOT_FOUND, f"No such jobset: {path}", what="jobset", path=str(path)
        )
    data, raw = read_jobset(path)
    options = Options().switch("--stop-on-error", args.stop_on_error)
    variables = _variables(project, args.define_vars or {})
    plans = _plan(data, args.destination, project, variables, ctx)
    runner = ctx.kicad.cli_runner()
    probe = CliProbe(runner.path)
    if not await probe.has_subcommand("jobset run"):
        raise OkmError(
            ErrorKind.UNSUPPORTED_CAPABILITY,
            "This kicad-cli cannot run jobsets.",
            capability="cli_jobset_run",
            required_version="9",
            detected=await probe.version(),
        )
    given = Options().variables(args.define_vars)
    if given.flags and await probe.has_flag("jobset run", "--define-var"):
        options.args += given.args
    elif given.flags:
        ctx.warn(
            "define_vars_in_paths_only",
            "This kicad-cli takes no variables for a jobset. define_vars was used for output and "
            "source paths, but drawings show the values that the project stores.",
        )
    await probe.require("jobset run", "--file", *options.flags)
    jobs = _check_jobs(data, plans, project, variables, await probe.major(), ctx)

    runs_command = any(data["jobs"][index]["type"] == "special_execute" for index in jobs)
    async with contextlib.AsyncExitStack() as stack:
        board = project.with_suffix(".kicad_pcb")
        checked: CheckedBoard | None = None
        if board.is_file() and any(str(data["jobs"][i]["type"]).startswith("pcb_") for i in jobs):
            # A command may use the project's folder, so it gets the saved files.
            found = board_for_check(ctx, board, live=not runs_command)
            checked = await stack.enter_async_context(found)
        try:
            if any(data["jobs"][index]["type"] == "pcb_drc" for index in jobs):
                await refuse_creepage_crash(runner, board if checked is None else checked.board)
        except OkmError as exc:
            drc = next(i for i in jobs if data["jobs"][i]["type"] == "pcb_drc")
            exc.fields.update(job=data["jobs"][drc]["id"], job_index=drc)
            raise exc if checked is None else checked.shown_error(exc) from None
        work = Path(stack.enter_context(scratch_dir("okm-jobset-")))
        copy = work / path.name
        copy.write_bytes(to_bytes(_private_copy(data, jobs, plans, work)))
        try:
            result = await runner.run(
                ["jobset", "run", "--file", copy, *options.args, _project_of(project, checked)],
                timeout_s=args.timeout_seconds,
                env=_command_env() if runs_command else None,
                check=False,
            )
        except OkmError as exc:
            raise exc if checked is None else checked.shown_error(exc) from None
        if checked is not None:
            result = _shown(result, checked)
        _read_statuses(result, plans)
        if result.exit_code != 0 and not any(plan.status for plan in plans):
            raise OkmError(
                ErrorKind.EXTERNAL_TOOL_FAILED,
                f"kicad-cli could not run the jobset (exit code {result.exit_code}).",
                tool="kicad-cli",
                command="jobset run",
                exit_code=result.exit_code,
                stderr_tail=result.stderr_tail,
            )
        staged = {plan.row["id"]: _staged(plan) for plan in plans}
        records = _job_records(data, plans)
        failed = [
            FailedJob(
                index=i, kind="external_tool_failed", message=job.message or "The job failed."
            )
            for i, job in enumerate(records)
            if job.status == "failed"
        ]
        complete = all(plan.ok and staged[plan.row["id"]] is not None for plan in plans)
        outcome = RunOutcome(status="complete" if complete else "partial", failed_items=failed)
        done = [plan for plan in plans if plan.ok and staged[plan.row["id"]] is not None]
        if not complete and (args.stop_on_error or not done):
            names = ", ".join(records[f.index].description or records[f.index].type for f in failed)
            raise OkmError(
                ErrorKind.EXTERNAL_TOOL_FAILED,
                f"The jobset failed. Failed jobs: {names or 'none was reported'}. "
                "Nothing was written to its destinations.",
                reason="job_failed",
                tool="kicad-cli",
                command="jobset run",
                exit_code=result.exit_code,
                stderr_tail=result.stderr_tail,
                outcome=outcome.model_dump(mode="json"),
                jobs=[job.model_dump(mode="json") for job in records],
            )
        if checked is not None:
            for plan in done:
                for held, _ in staged[plan.row["id"]] or ():
                    show_in_file(held, checked)
        _publish(done, staged)

    _warn(project, path, complete, result, checked, ctx)
    return RunJobsetOutput(
        project=str(project),
        jobset=SourceFile(path=str(path), revision=file_revision(raw)),
        destinations=[
            RunDestination(
                id=plan.row["id"],
                type=plan.row["type"],
                output_path=str(plan.target),
                status="ok" if plan in done else "failed" if plan.status else "skipped",
                files=[
                    WrittenFile(path=str(to), bytes=to.stat().st_size)
                    for _, to in (staged[plan.row["id"]] or ())
                ]
                if plan in done
                else [],
            )
            for plan in plans
        ],
        jobs=records,
        outcome=outcome,
        kicad_cli=CliRun(
            path=runner.path,
            version=await probe.version(),
            argv=list(result.argv),
            exit_code=result.exit_code,
            duration_ms=round(result.duration_s * 1000),
        ),
        checked_source=None if checked is None else checked.source,
    )


def _project_of(project: Path, checked: CheckedBoard | None) -> Path:
    """The project for kicad-cli: beside the copy of the board when there is one."""
    if checked is None or not checked.live:
        return project
    copied = checked.board.with_suffix(".kicad_pro")
    if not copied.is_file():  # KiCad writes it with the copy; the saved one is next best
        shutil.copyfile(project, copied)
    return copied


def _shown(result: CliResult, checked: CheckedBoard) -> CliResult:
    """The run as the user would see it: paths name the user's folder, not the copy's."""
    return replace(
        result,
        stdout=checked.shown(result.stdout),
        stderr_tail=checked.shown(result.stderr_tail),
        argv=tuple(checked.shown(arg) for arg in result.argv),
        warnings=tuple({**w, "message": checked.shown(str(w["message"]))} for w in result.warnings),
    )


def show_in_file(path: Path, checked: CheckedBoard) -> None:
    """Take the copy's folder out of a file the run wrote, or out of the files of an archive."""
    data = path.read_bytes()
    if not zipfile.is_zipfile(path):
        if (shown := checked.shown_bytes(data)) != data:
            path.write_bytes(shown)
        return
    with zipfile.ZipFile(path) as archive:
        members = [(info, archive.read(info)) for info in archive.infolist()]
    if all(checked.shown_bytes(content) == content for _, content in members):
        return
    with zipfile.ZipFile(path, "w") as archive:
        for info, content in members:
            archive.writestr(info, checked.shown_bytes(content))


def _warn(
    project: Path,
    jobset: Path,
    complete: bool,
    result: CliResult,
    checked: CheckedBoard | None,
    ctx: ToolContext,
) -> None:
    for warning in result.warnings:
        ctx.warn(warning["code"], warning["message"])
    board = project.with_suffix(".kicad_pcb")
    held = [
        p.name for p in (project.with_suffix(".kicad_sch"), jobset) if kicad_lock_path(p).exists()
    ]
    if checked is not None and (message := checked.open_in_kicad("used")):
        ctx.warn("open_in_kicad", message)
    elif checked is None and kicad_lock_path(board).exists():
        held.insert(0, board.name)
    if held:
        ctx.warn(
            "open_in_kicad",
            f"KiCad has {' and '.join(held)} open. The saved files were used, without any "
            "unsaved changes. Save first to include them.",
        )
    if not complete:
        ctx.warn("jobset_partly_failed", "Destinations with a failed job were not written.")


# Before the run ---------------------------------------------------------------------------------


def _variables(project: Path, given: Mapping[str, str]) -> dict[str, str]:
    stored: Any = load_project(project).get("text_variables")
    known = {str(k): str(v) for k, v in stored.items()} if isinstance(stored, dict) else {}  # pyright: ignore
    return {**known, "PROJECTNAME": project.stem, **given}


def _command_env() -> dict[str, str]:
    return {
        name: value
        for name, value in os.environ.items()
        if _PASSED_ON.match(name) and not _SECRET.search(name)
    }


def _expand(text: str, variables: Mapping[str, str], field: str) -> str:
    """Replace text variables. One that stays could make KiCad write somewhere unexpected."""
    for _ in range(10):  # a variable may hold another one
        before, text = text, _VARIABLE.sub(lambda m: variables.get(m[1], m[0]), text)
        if text == before or len(text) > 4096:
            break
    if "${" in text or "@{" in text:
        raise OkmError(
            ErrorKind.INVALID_ARGUMENT,
            f"The path {text!r} has a variable without a value.",
            field=field,
            reason="unresolved_variable",
            hint="Give its value in define_vars.",
        )
    return text


def _plan(
    data: dict[str, Any],
    wanted: str | None,
    project: Path,
    variables: Mapping[str, str],
    ctx: ToolContext,
) -> list[_Plan]:
    rows = [row for row in data["outputs"] if wanted in (None, row["id"])]
    if not rows:
        if wanted is None:
            raise invalid("jobset", "The jobset has no destination.", "no_destination")
        raise OkmError(
            ErrorKind.NOT_FOUND,
            f"The jobset has no destination {wanted}.",
            what="destination",
            name=wanted,
            known=[row["id"] for row in data["outputs"]],
        )
    plans: list[_Plan] = []
    for row in rows:
        if row["type"] not in ("folder", "archive"):
            raise OkmError(
                ErrorKind.UNSUPPORTED_CAPABILITY,
                f"Destination {row['id']} has the unknown type {row['type']}.",
                capability="fmt_jobset_destination",
            )
        text = str((row.get("settings") or {}).get("output_path") or "")
        if not text.strip():
            raise invalid("jobset", f"Destination {row['id']} has no output path.", "output_path")
        text = _expand(text.replace("\\", "/"), variables, "output_path")
        target = output_path(
            str(project.parent / Path(text).expanduser()),
            ctx.settings,
            kind="directory" if row["type"] == "folder" else "file",
            field="output_path",
        )
        only = row.get("only") or []
        jobs = [i for i, job in enumerate(data["jobs"]) if not only or job["id"] in only]
        if not jobs:
            raise invalid("jobset", f"Destination {row['id']} has no jobs to run.", "no_jobs")
        plans.append(_Plan(row, target, jobs))
    return plans


def _check_jobs(
    data: dict[str, Any],
    plans: list[_Plan],
    project: Path,
    variables: Mapping[str, str],
    major: int,
    ctx: ToolContext,
) -> dict[int, dict[str, Any]]:
    """The settings to run each job with. Refuses jobs that this server does not let KiCad run."""
    checked: dict[int, dict[str, Any]] = {}
    for index in sorted({i for plan in plans for i in plan.jobs}):
        row = data["jobs"][index]
        try:
            checked[index] = _check_job(row, project, variables, major, ctx)
        except OkmError as exc:
            exc.fields.setdefault("job", row["id"])
            exc.fields.setdefault("job_index", index)
            raise
    return checked


def _check_job(
    row: dict[str, Any], project: Path, variables: Mapping[str, str], major: int, ctx: ToolContext
) -> dict[str, Any]:
    settings: dict[str, Any] = dict(row.get("settings") or {})
    name, *_ = describe_job(row)
    if "format" not in settings:  # KiCad then uses its default
        name = next((n for n, known in JOB_TYPES.items() if known.kicad == row["type"]), name)
    if name not in JOB_TYPES:
        # KiCad 9 hangs on a job type that it does not know, and nothing can end it.
        raise OkmError(
            ErrorKind.UNSUPPORTED_CAPABILITY,
            f"This server does not know the job type or format of this {row['type']} job, so it "
            "does not run it.",
            capability=f"fmt_jobset_job_{row['type']}",
            detected=str(major),
        )
    job_type(name, major)
    if row["type"] == "special_execute":
        settings["command"] = _command(settings, project, ctx)
    if settings.get("save_board"):
        raise OkmError(
            ErrorKind.NOT_PERMITTED,
            "This job saves the board. An export never changes a design file.",
            reason="job_changes_design",
        )
    # KiCad lets a job write anywhere, whatever its destination is.
    inside = {**variables, "JOBSET_OUTPUT_WORK_PATH": "."}
    for key, value in settings.items():
        if isinstance(value, str) and value and _WRITES.search(key):
            text = _expand(value, inside, key)
            settings[key] = relative_output(text, key) + ("/" if text.endswith("/") else "")
    if row["type"] == "special_copyfiles":
        settings["source"] = _source(str(settings.get("source") or ""), project, variables, ctx)
    return settings


def _command(settings: dict[str, Any], project: Path, ctx: ToolContext) -> str:
    command = str(settings.get("command") or "")
    if problem := command_problem(command, ctx.settings, project.parent):
        raise OkmError(
            ErrorKind.NOT_PERMITTED,
            f"The jobset runs {command!r}, but {problem}",
            reason="command_not_allowlisted",
            hint="Only the person who runs this server can allow a program, with jobset_commands "
            "in the server's own config file.",
        )
    if ctx.settings.test_sandbox or sandbox_active():
        raise OkmError(
            ErrorKind.NOT_PERMITTED,
            "In test sandbox mode no program other than kicad-cli may run.",
            reason="test_sandbox",
        )
    return safe_command(command, ctx.settings, project.parent)


def _source(text: str, project: Path, variables: Mapping[str, str], ctx: ToolContext) -> str:
    """What a copy job reads must be allowed, behind links as well."""
    # A glob pattern is a string, so it is built as one.
    pattern = os.path.join(project.parent, os.path.expanduser(_expand(text, variables, "source")))  # noqa: PTH111, PTH118
    folder = re.split(r"[*?\[]", pattern)[0]
    # Taken from the pattern string.
    resolve_path(folder if folder == pattern else os.path.dirname(folder), ctx.settings)  # noqa: PTH120
    # Path.glob takes no absolute pattern.
    for found in glob.iglob(pattern):  # noqa: PTH207
        resolve_path(found, ctx.settings)
        for inner in _links(Path(found)):
            resolve_path(str(inner), ctx.settings)
    return pattern


def _links(folder: Path) -> Iterator[Path]:
    for parent, folders, files in os.walk(folder):
        yield from (p for n in (*folders, *files) if (p := Path(parent, n)).is_symlink())


def _private_copy(
    data: dict[str, Any], jobs: Mapping[int, dict[str, Any]], plans: list[_Plan], work: Path
) -> dict[str, Any]:
    """The jobset with the wanted jobs and destinations, writing below ``work``."""
    rows = [
        # The description is printed for each job, so a marker in it tells the jobs apart.
        {**data["jobs"][index], "description": f"okm-{index}", "settings": settings}
        for index, settings in jobs.items()
    ]
    outputs: list[dict[str, Any]] = []
    for number, plan in enumerate(plans):
        folder = work / "out" / str(number)
        folder.mkdir(parents=True)
        plan.staged = folder / "archive.zip" if plan.row["type"] == "archive" else folder
        outputs.append(
            {
                **plan.row,
                "settings": {
                    **(plan.row.get("settings") or {}),
                    "output_path": str(plan.staged),
                },
                "only": [data["jobs"][i]["id"] for i in plan.jobs],
            }
        )
    return {**data, "jobs": rows, "outputs": outputs}


# After the run ----------------------------------------------------------------------------------


def _read_statuses(result: CliResult, plans: list[_Plan]) -> None:
    by_id = {plan.row["id"]: plan for plan in plans}
    plan, job, lines = None, None, list[str]()
    for raw in _COLOUR.sub("", result.stdout).splitlines():
        line = raw.strip()
        if found := _DESTINATION.search(line):
            plan, job = by_id.get(found[1]), None
        elif found := _STARTED.search(line):
            job, lines = int(found[1]), []
            if plan is not None:  # stays when KiCad stops in the middle of the job
                plan.status[job] = ("failed", "The job did not finish.")
        elif plan is not None and job is not None:
            if line == "Job successful":
                plan.status[job] = ("ok", "")
                job = None
            elif line == "Job failed":
                plan.status[job] = ("failed", "\n".join(lines) or result.stderr_tail)
                job = None
            elif line.strip("|-"):
                lines.append(line)


def _job_records(data: dict[str, Any], plans: list[_Plan]) -> list[RunJob]:
    records: list[RunJob] = []
    for index, row in enumerate(data["jobs"]):
        seen = [p.status.get(index, ("not_run", "")) for p in plans if index in p.jobs]
        order = ("failed", "not_run", "ok")
        status, message = min(seen, key=lambda s: order.index(s[0])) if seen else ("skipped", "")
        name, *_ = describe_job(row)
        records.append(
            RunJob(
                id=row["id"],
                type=name,
                description=str(row.get("description") or ""),
                status=status,
                message=message[-2000:] or None,
            )
        )
    return records


def _staged(plan: _Plan) -> list[tuple[Path, Path]] | None:
    """Each file that the run made and where it belongs. None when an archive is missing."""
    if plan.row["type"] == "archive":
        return [(plan.staged, plan.target)] if plan.staged.is_file() else None
    files = [p for p in sorted(plan.staged.rglob("*")) if p.is_file() and not p.is_symlink()]
    return [(p, plan.target / p.relative_to(plan.staged)) for p in files]


def _publish(plans: list[_Plan], staged: Mapping[str, list[tuple[Path, Path]] | None]) -> None:
    places: dict[Path, Path] = {}
    for plan in plans:
        for source, target in staged[plan.row["id"]] or ():
            _check_place(source, target, plan.target)
            places[target] = source
    publish_files([(source, target) for target, source in places.items()], overwrite=True)


def _check_place(source: Path, target: Path, root: Path) -> None:
    """A copy job may bring design files, but must never replace other ones."""
    linked = [p for p in (target, *target.parents) if p.is_relative_to(root) and p.is_symlink()]
    design = target.suffix.lower() in DESIGN_SUFFIXES or target.name in DESIGN_NAMES
    if linked or (design and target.exists() and target.read_bytes() != source.read_bytes()):
        raise OkmError(
            ErrorKind.CONFLICT,
            f"{target} is a {'link' if linked else 'design file'}, which a jobset never replaces. "
            "Nothing was written.",
            reason="output_is_design_file",
            paths=[str(target)],
        )
