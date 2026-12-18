# SPDX-License-Identifier: Apache-2.0
"""Structural validation of schematic and symbol library files."""

from __future__ import annotations

import tempfile
from pathlib import Path
from typing import Annotated, Any

from pydantic import Field

from open_kicad_mcp.errors import ErrorKind, OkmError
from open_kicad_mcp.kicad import formats
from open_kicad_mcp.kicad.cli import CliProbe
from open_kicad_mcp.kicad.lint import Lint, check_schematic, check_symbol_library
from open_kicad_mcp.kicad.schematic import find_hierarchy
from open_kicad_mcp.kicad.sexpr import read_bytes
from open_kicad_mcp.server import ToolContext
from open_kicad_mcp.settings import resolve_path
from open_kicad_mcp.toolsets import Record, ToolInput, ToolOutput

MAX_PROBE_BYTES = 64 << 20

RunCli = Annotated[bool, Field(description="Also let kicad-cli load a private copy of the file.")]
Timeout = Annotated[int, Field(ge=10, le=1800, description="Limit for kicad-cli.")]


class ValidateSchematicInput(ToolInput):
    schematic: Annotated[str, Field(description="The .kicad_sch file to check.")]
    run_kicad_cli: RunCli = True
    timeout_seconds: Timeout = 180


class ValidateLibraryInput(ToolInput):
    library: Annotated[str, Field(description="The .kicad_sym file to check.")]
    run_kicad_cli: RunCli = True
    timeout_seconds: Timeout = 180


class IssueRecord(Record):
    severity: str
    code: str
    message: str
    line: int
    column: int


class CliCheck(Record):
    ran: bool
    reason: str | None = None
    ok: bool | None = None
    exit_code: int | None = None
    output: str | None = None


class ValidationOutput(ToolOutput):
    path: str
    valid: bool
    error_count: int
    warning_count: int
    issues: list[IssueRecord]
    semantic_checks_ran: bool
    kicad_cli: CliCheck
    summary: str


class ValidateSchematicOutput(ValidationOutput):
    component_count: int | None = Field(description="Placed symbols. Null if the structure failed.")


class ValidateLibraryOutput(ValidationOutput):
    symbol_count: int | None = Field(description="Top-level symbols. Null if the structure failed.")


def _load(raw: str, root: str, ctx: ToolContext) -> tuple[Path, Lint]:
    path = resolve_path(raw, ctx.settings)
    try:
        text = read_bytes(path).decode("utf-8")
    except UnicodeDecodeError as exc:
        raise OkmError(
            ErrorKind.INVALID_ARGUMENT, "The file is not UTF-8 text.", reason="not_utf8"
        ) from exc
    # Universal newlines, so that columns are right in files with Windows line ends.
    return path, Lint(text.replace("\r\n", "\n"), root)


async def _ask_kicad(path: Path, command: str, timeout_s: int, ctx: ToolContext) -> CliCheck:
    """Load a copy with KiCad's own upgrade command. Not being able to is a result."""
    if path.stat().st_size > MAX_PROBE_BYTES:
        return CliCheck(ran=False, reason="The file is larger than 64 MiB.")
    try:
        runner = ctx.kicad.cli_runner()
        probe = CliProbe(runner.path)
        await probe.require(command)
        major = (
            formats.inspect_file(path).major if formats.detect_file_type(read_bytes(path)) else None
        )
        if major is not None and major > await probe.major():
            reason = f"The file was saved by KiCad {major}, which this kicad-cli cannot read."
            return CliCheck(ran=False, reason=reason)
    except OkmError as exc:
        return CliCheck(ran=False, reason=exc.message)
    with tempfile.TemporaryDirectory(prefix="okm-lint-", ignore_cleanup_errors=True) as tmp:
        copy = Path(tmp) / path.name
        copy.write_bytes(path.read_bytes())
        try:
            result = await runner.run([*command.split(), copy], timeout_s=timeout_s)
        except OkmError as exc:
            code = exc.fields.get("exit_code")
            if not isinstance(code, int):
                return CliCheck(ran=False, reason=exc.message)
            output = str(exc.fields.get("stderr_tail") or "").strip()[:2000]
            return CliCheck(ran=True, ok=False, exit_code=code, output=output)
    output = f"{result.stdout}{result.stderr_tail}".strip()[:2000]
    return CliCheck(ran=True, ok=True, exit_code=0, output=output)


async def _report(
    path: Path, lint: Lint, command: str, run: bool, timeout_s: int, ctx: ToolContext
) -> dict[str, Any]:
    check = CliCheck(ran=False, reason="run_kicad_cli is false.")
    if run:
        check = await _ask_kicad(path, command, timeout_s, ctx)
    if check.ok is False and all(i.severity != "error" for i in lint.issues):
        message = f"KiCad cannot load this file: {check.output}"
        lint.add("error", "kicad_cli_rejected", message)
    issues = sorted(lint.issues, key=lambda i: (i.line, i.column))
    errors = sum(i.severity == "error" for i in issues)
    warnings = len(issues) - errors
    confirmed = "KiCad loads it" if check.ok else "not confirmed by KiCad"
    summary = f"{errors} errors, {warnings} warnings"
    if not errors:
        summary += f"; {confirmed}"
    return {
        "path": str(path),
        "valid": errors == 0,
        "error_count": errors,
        "warning_count": warnings,
        "issues": [IssueRecord(**vars(i)) for i in issues],
        "semantic_checks_ran": lint.structure_ok,
        "kicad_cli": check,
        "summary": summary,
    }


async def validate_schematic_file(
    args: ValidateSchematicInput, ctx: ToolContext
) -> ValidateSchematicOutput:
    path, lint = _load(args.schematic, "kicad_sch", ctx)
    count = None
    if lint.structure_ok:
        reachable: dict[str, set[str]] = {}
        try:
            design = find_hierarchy(path, allowed_roots=ctx.settings.allowed_roots)
            reachable[design.project_name] = {i.uuid_path for i in design.uses(path)}
        except OkmError as exc:
            ctx.warn("references_not_checked", exc.message)
        count = check_schematic(lint, reachable)
    facts = await _report(path, lint, "sch upgrade", args.run_kicad_cli, args.timeout_seconds, ctx)
    return ValidateSchematicOutput(component_count=count, **facts)


async def validate_symbol_library_file(
    args: ValidateLibraryInput, ctx: ToolContext
) -> ValidateLibraryOutput:
    path, lint = _load(args.library, "kicad_symbol_lib", ctx)
    count = check_symbol_library(lint) if lint.structure_ok else None
    facts = await _report(path, lint, "sym upgrade", args.run_kicad_cli, args.timeout_seconds, ctx)
    return ValidateLibraryOutput(symbol_count=count, **facts)
