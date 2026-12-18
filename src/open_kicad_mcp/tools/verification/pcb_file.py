# SPDX-License-Identifier: Apache-2.0
"""``validate_pcb_file``: damage in a board or footprint file, and a repaired copy."""

from __future__ import annotations

import tempfile
from pathlib import Path
from typing import Annotated, Literal

from pydantic import Field

from open_kicad_mcp.errors import ErrorKind, OkmError
from open_kicad_mcp.handles import file_revision
from open_kicad_mcp.kicad.board import BoardDoc
from open_kicad_mcp.kicad.board_lint import REPAIRS, SAFE_REPAIRS, BoardLint, Finding, repair
from open_kicad_mcp.kicad.cli import CliProbe
from open_kicad_mcp.kicad.formats import inspect_file
from open_kicad_mcp.kicad.lint import Lint
from open_kicad_mcp.kicad.safety import write_document
from open_kicad_mcp.kicad.sexpr import parse, read_bytes
from open_kicad_mcp.server import ToolContext
from open_kicad_mcp.settings import resolve_path
from open_kicad_mcp.toolsets import Record, ToolInput, ToolOutput

from .validate import MAX_PROBE_BYTES

CheckName = Literal[
    "structure",
    "duplicate_uuids",
    "dangling_net_references",
    "footprint_lib_links",
    "zero_size_pads",
    "unknown_layers",
    "unclosed_outline",
    "orphan_group_members",
    "invalid_padstack",
    "duplicate_pad_numbers",
]
RepairName = Literal[
    "regenerate_duplicate_uuids",
    "remove_dangling_net_refs",
    "remove_orphan_group_members",
    "drop_zero_size_pads",
    "normalise_layer_names",
]


class ValidatePcbFileInput(ToolInput):
    file: str = Field(description="A .kicad_pcb or .kicad_mod file. It is never changed.")
    checks: Annotated[list[CheckName], Field(min_length=1)] | None = Field(
        None, description="Only these checks. Damaged structure is always reported."
    )
    run_kicad_cli: bool = Field(True, description="Also let kicad-cli load a private copy.")
    repair_output: str | None = Field(None, description="Write a repaired copy to this new file.")
    repairs: list[RepairName] | None = Field(
        None, description="Default: all but drop_zero_size_pads."
    )
    timeout_seconds: Annotated[int, Field(ge=10, le=1800)] = 180


class FileFacts(Record):
    path: str
    kind: Literal["board", "footprint"]
    format_version: int | None


class IssueObject(Record):
    kind: str
    uuid: str | None
    reference: str | None


class PcbIssue(Record):
    code: str
    severity: Literal["error", "warning"]
    line: int
    column: int
    message: str
    object: IssueObject | None = None
    repairable: bool = False


class LoadCheck(Record):
    ran: bool
    reason: str | None = None
    ok: bool | None = None
    exit_code: int | None = None
    output_head: str | None = None


class AppliedRepair(Record):
    code: str
    count: int


class SkippedRepair(Record):
    code: str
    reason: str


class RepairResult(Record):
    output: str
    applied: list[AppliedRepair]
    skipped: list[SkippedRepair]
    revision: str
    valid: bool = Field(description="Whether the same checks find no error in the copy.")


class ValidatePcbFileOutput(ToolOutput):
    file: FileFacts
    valid: bool
    error_count: int
    warning_count: int
    issues: list[PcbIssue]
    semantic_checks_ran: bool
    kicad_cli: LoadCheck
    repair: RepairResult | None = None


def _bad(field: str, message: str, reason: str) -> OkmError:
    return OkmError(ErrorKind.INVALID_ARGUMENT, message, field=field, reason=reason)


def _scan(data: bytes, path: Path, checks: list[str] | None) -> tuple[Lint, list[Finding]]:
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise _bad("file", "The file is not UTF-8 text.", "not_utf8") from exc
    is_board = path.suffix == ".kicad_pcb"
    lint = Lint(text.replace("\r\n", "\n"), "kicad_pcb" if is_board else "footprint")
    if lint.root is not None and lint.root.name == "module" and not is_board:
        # Footprints from before KiCad 6.
        lint.issues = [i for i in lint.issues if i.code != "wrong_root"]
        lint.structure_ok = not any(i.code != "indent_depth_mismatch" for i in lint.issues)
    if any(i.code == "wrong_root" for i in lint.issues):
        message = next(i.message for i in lint.issues if i.code == "wrong_root")
        raise _bad("file", message, "wrong_root")
    if not lint.structure_ok:
        return lint, []
    board = BoardDoc.parse(data, file_revision, path=str(path)) if is_board else None
    checker = BoardLint(lint, board)
    return lint, checker.run(checks if checks is not None else list(CheckName.__args__))


def _issues(lint: Lint, findings: list[Finding]) -> list[PcbIssue]:
    rows = [
        PcbIssue(code=i.code, severity=i.severity, line=i.line, column=i.column, message=i.message)
        for i in lint.issues
    ]
    for f in findings:
        line, column = lint.place(f.form.offset)
        rows.append(
            PcbIssue(
                code=f.check,
                severity=f.severity,
                line=line,
                column=column,
                message=f.message,
                object=IssueObject(kind=f.kind or f.form.name, uuid=f.uuid, reference=f.reference),
                repairable=f.repairable,
            )
        )
    return sorted(rows, key=lambda r: (r.line, r.column))


async def _load(
    path: Path, data: bytes, sound: bool, timeout_s: int, ctx: ToolContext
) -> LoadCheck:
    """Let KiCad load a copy. Not being able to ask is a result, not an error.

    The board command is an export: ``pcb upgrade`` of KiCad 10.0.6 crashes on a board that it
    cannot load, in a process that nothing can stop.
    """
    if not sound:
        return LoadCheck(ran=False, reason="The structure is damaged, so KiCad cannot load it.")
    if len(data) > MAX_PROBE_BYTES:
        return LoadCheck(ran=False, reason="The file is larger than 64 MiB.")
    is_board = path.suffix == ".kicad_pcb"
    try:
        runner = ctx.kicad.cli_runner()
        probe = CliProbe(runner.path)
        await probe.require("pcb export svg" if is_board else "fp upgrade")
        major = inspect_file(path).major
        if major is not None and major > await probe.major():
            reason = f"The file was saved by KiCad {major}, which this kicad-cli cannot read."
            return LoadCheck(ran=False, reason=reason)
    except OkmError as exc:
        return LoadCheck(ran=False, reason=exc.message)
    with tempfile.TemporaryDirectory(prefix="okm-lint-", ignore_cleanup_errors=True) as folder:
        if is_board:
            copy, made = Path(folder) / "copy.kicad_pcb", Path(folder) / "copy.svg"
            command = ["pcb", "export", "svg", "--mode-single", "-l", "Edge.Cuts", "-o", made, copy]
        else:
            library, result = Path(folder) / "copy.pretty", Path(folder) / "new.pretty"
            library.mkdir()
            copy, made = library / path.name, result / path.name
            command = ["fp", "upgrade", "--force", "-o", result, library]
        copy.write_bytes(data)
        try:
            run = await runner.run(command, timeout_s=timeout_s)
        except OkmError as exc:
            code = exc.fields.get("exit_code")
            if not isinstance(code, int):
                return LoadCheck(ran=False, reason=exc.message)
            head = str(exc.fields.get("stderr_tail") or "").strip()[:2000]
            return LoadCheck(ran=True, ok=False, exit_code=code, output_head=head)
        head = f"{run.stdout}{run.stderr_tail}".strip()[:2000]
        # The footprint command skips what it cannot read and still reports success.
        ok = made.exists() or any(made.parent.glob("*.kicad_mod"))
        return LoadCheck(ran=True, ok=ok, exit_code=run.exit_code, output_head=head)


def _target(args: ValidatePcbFileInput, path: Path, ctx: ToolContext) -> Path | None:
    if args.repair_output is None:
        if args.repairs is not None:
            raise _bad("repairs", "repairs needs repair_output.", "wrong_for_action")
        return None
    target = resolve_path(args.repair_output, ctx.settings)
    if target == path:
        message = "The repaired copy cannot replace the file itself."
        raise _bad("repair_output", message, "output_is_input")
    if target.suffix != path.suffix:
        message = f"The repaired copy must be a {path.suffix} file."
        raise _bad("repair_output", message, "unsupported_extension")
    if target.exists():
        raise _bad("repair_output", "The output exists. Choose a new file.", "output_exists")
    if not target.parent.is_dir():
        raise _bad("repair_output", "The folder of the output does not exist.", "no_folder")
    return target


async def validate_pcb_file(args: ValidatePcbFileInput, ctx: ToolContext) -> ValidatePcbFileOutput:
    path = resolve_path(args.file, ctx.settings)
    if path.suffix not in (".kicad_pcb", ".kicad_mod"):
        message = "Expected a .kicad_pcb or .kicad_mod file."
        raise _bad("file", message, "unsupported_extension")
    if not path.is_file():
        raise OkmError(ErrorKind.NOT_FOUND, f"There is no file {path.name}.", path=str(path))
    target = _target(args, path, ctx)
    data = read_bytes(path)
    checks = None if args.checks is None else list[str](args.checks)
    lint, findings = _scan(data, path, checks)
    loaded = LoadCheck(ran=False, reason="run_kicad_cli is false.")
    if args.run_kicad_cli:
        loaded = await _load(path, data, lint.structure_ok, args.timeout_seconds, ctx)
    issues = _issues(lint, findings)
    if loaded.ok is False and all(i.severity != "error" for i in issues):
        message = f"KiCad cannot load this file: {loaded.output_head}"
        row = PcbIssue(
            code="kicad_cli_rejected", severity="error", line=1, column=1, message=message
        )
        issues.insert(0, row)

    version = lint.root.value("version") if lint.root is not None else None
    result = None
    if target is not None:
        if not lint.structure_ok:
            raise OkmError(
                ErrorKind.PLAN_BLOCKED,
                f"The structure is damaged and cannot be repaired here: {issues[0].message} "
                f"(line {issues[0].line}, column {issues[0].column}).",
                reason="structure_damaged",
                line=issues[0].line,
                column=issues[0].column,
            )
        result = _repair(args, data, path, target, findings, checks, ctx)
    errors = sum(i.severity == "error" for i in issues)
    return ValidatePcbFileOutput(
        file=FileFacts(
            path=str(path),
            kind="board" if path.suffix == ".kicad_pcb" else "footprint",
            format_version=int(version) if version and version.isdigit() else None,
        ),
        valid=errors == 0,
        error_count=errors,
        warning_count=len(issues) - errors,
        issues=issues,
        semantic_checks_ran=lint.structure_ok,
        kicad_cli=loaded,
        repair=result,
    )


def _repair(
    args: ValidatePcbFileInput,
    data: bytes,
    path: Path,
    target: Path,
    findings: list[Finding],
    checks: list[str] | None,
    ctx: ToolContext,
) -> RepairResult:
    board = BoardDoc.parse(data, file_revision) if path.suffix == ".kicad_pcb" else None
    document = board.document if board is not None else parse(data)
    wanted = args.repairs if args.repairs is not None else SAFE_REPAIRS
    applied: list[AppliedRepair] = []
    skipped: list[SkippedRepair] = []
    for name, check in REPAIRS.items():
        if name in wanted:
            if count := repair(document.root, name, board):
                applied.append(AppliedRepair(code=name, count=count))
            else:
                skipped.append(SkippedRepair(code=name, reason="There was nothing to repair."))
        elif any(f.check == check and f.repairable for f in findings):
            skipped.append(SkippedRepair(code=name, reason="It was not asked for."))
    new = document.to_bytes() if applied else data
    lint, left = _scan(new, path, checks)
    revision = write_document(target, new, lock_dir=ctx.settings.lock_dir, must_not_exist=True)
    rows = _issues(lint, left)
    return RepairResult(
        output=str(target),
        applied=applied,
        skipped=skipped,
        revision=revision,
        valid=all(r.severity != "error" for r in rows),
    )
