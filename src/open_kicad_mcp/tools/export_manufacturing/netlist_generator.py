# SPDX-License-Identifier: Apache-2.0
"""``run_netlist_generator``: a configured BOM or netlist generator on KiCad's XML netlist."""

from __future__ import annotations

import asyncio
import os
import shutil
import tempfile
import uuid
from pathlib import Path

from pydantic import Field

from open_kicad_mcp.errors import ErrorKind, OkmError
from open_kicad_mcp.kicad.cli import CliProbe, Output, publish_files
from open_kicad_mcp.kicad.export import Options, export, output_path
from open_kicad_mcp.kicad.ipc import sandbox_active
from open_kicad_mcp.server import ToolContext
from open_kicad_mcp.settings import NetlistGenerator
from open_kicad_mcp.toolsets import Record, ToolInput

from .boards import invalid
from .common import CliRun, ExportResult, SourceFile, WrittenFile, read_design
from .generators import Places, Ran, lxml_available, run_program, transform
from .jobset_commands import within
from .variants import apply_variant, require_registered


class NetlistGeneratorInput(ToolInput):
    schematic: str = Field(description="The root .kicad_sch.")
    generator: str = Field(description="The name of a generator in the server's config.")
    output: str = Field(
        description="The output file. Its name without the extension is %B, and the generator's "
        "files that start with it are written beside it."
    )
    variant: str | None = Field(None, description="Design variant. KiCad 10 only.")
    timeout_seconds: int = Field(120, ge=1, le=3600)
    overwrite: bool = True


class GeneratorFacts(Record):
    name: str
    kind: str


class ProcessFacts(Record):
    argv: list[str]
    exit_code: int
    duration_ms: int
    stdout_tail: str
    stderr_tail: str


class NetlistGeneratorOutput(ExportResult):
    kicad_cli: CliRun
    generator: GeneratorFacts
    intermediate_xml: str | None = Field(
        description="The kept intermediate netlist, when keep_intermediate is set in the config."
    )
    process: ProcessFacts


def _generator(name: str, ctx: ToolContext, project: Path) -> NetlistGenerator:
    configured = ctx.settings.netlist_generators
    if within(ctx.settings.config_path, project):  # a project must not bring its own programs
        configured = ()
    found = next((g for g in configured if g.name == name), None)
    if found is None:
        raise OkmError(
            ErrorKind.NOT_PERMITTED,
            f"{name!r} is not a generator in the server's config.",
            reason="generator_not_allowlisted",
            field="generator",
            configured=[g.name for g in configured],
            hint="Only the person who runs this server can add a generator, with "
            "netlist_generators in the server's own config file.",
        )
    if found.kind != "xslt" and (ctx.settings.test_sandbox or sandbox_active()):
        raise OkmError(
            ErrorKind.NOT_PERMITTED,
            "In test sandbox mode no program other than kicad-cli may run.",
            reason="test_sandbox",
        )
    if found.kind == "xslt" and not lxml_available():
        raise OkmError(
            ErrorKind.UNSUPPORTED_CAPABILITY,
            "XSLT generators need lxml, which is not installed.",
            capability="xslt",
            hint="Install the server with its xslt extra: open-kicad-mcp[xslt].",
        )
    if not found.path.is_file() or (found.kind == "command" and not os.access(found.path, os.X_OK)):
        raise OkmError(
            ErrorKind.NOT_FOUND,
            f"The program of generator {name!r} is missing: {found.path}",
            path=str(found.path),
        )
    return found


def _base(target: Path) -> str:
    base = target.name[: -len(target.suffix)] if target.suffix else target.name
    if not base or base.startswith(("-", ".")) or "%" in base:
        raise invalid(
            "output",
            "The output's name must not start with '-' or '.', nor contain '%'.",
            "unsafe_output_name",
        )
    return base


async def run_netlist_generator(
    args: NetlistGeneratorInput, ctx: ToolContext
) -> NetlistGeneratorOutput:
    target = output_path(args.output, ctx.settings, overwrite=args.overwrite)
    base = _base(target)
    design = read_design(args.schematic, ctx)
    project = design.root.path.parent
    generator = _generator(args.generator, ctx, project)
    options = Options()
    command = "sch export netlist"
    if args.variant is not None:
        await CliProbe(ctx.kicad.cli_runner().path).require(command, "--variant")
        require_registered(args.variant, design.project_file)
        options.value("--variant", args.variant, field="variant")
    options.value("--format", "kicadxml", field="format")
    done = await export(
        ctx.kicad.cli_runner(), command, design.root.path, Output("netlist", None), options
    )
    netlist = done.contents["netlist"]
    if args.variant is not None:
        netlist = apply_variant(netlist, args.variant)

    with tempfile.TemporaryDirectory(prefix="okm-generator-") as folder:
        private = Path(os.path.realpath(folder))
        (private / "in").mkdir()
        out_dir = private / "out"
        out_dir.mkdir()
        intermediate = private / "in" / f"{base}.xml"
        intermediate.write_bytes(netlist)
        places = Places(intermediate, out_dir, base, project)
        ran: Ran
        if generator.kind == "xslt":
            readable = (project, generator.path.parent, intermediate.parent)
            try:
                ran = await asyncio.wait_for(
                    asyncio.to_thread(transform, generator, places, readable),
                    args.timeout_seconds,
                )
            except TimeoutError as exc:
                # A transform cannot be stopped from outside; its thread ends on its own.
                raise OkmError(
                    ErrorKind.EXTERNAL_TOOL_FAILED,
                    f"{generator.name} did not finish within {args.timeout_seconds} s.",
                    reason="timeout",
                    tool=generator.name,
                ) from exc
        else:
            ran = await run_program(generator, places, private, args.timeout_seconds)
        if ran.exit_code != 0:
            raise OkmError(
                ErrorKind.EXTERNAL_TOOL_FAILED,
                f"{generator.name} failed (exit code {ran.exit_code}).",
                tool=generator.name,
                exit_code=ran.exit_code,
                stderr_tail=ran.stderr_tail,
            )
        made = sorted(
            p
            for p in out_dir.iterdir()
            if p.is_file() and not p.is_symlink() and p.name.startswith(base)
        )
        if not any(p.stat().st_size for p in made):
            raise OkmError(
                ErrorKind.EXTERNAL_TOOL_FAILED,
                f"{generator.name} wrote no file whose name starts with {base!r}.",
                reason="no_output",
                tool=generator.name,
                exit_code=ran.exit_code,
                stderr_tail=ran.stderr_tail,
            )
        if others := [p.name for p in out_dir.iterdir() if p not in made]:
            ctx.warn("outputs_ignored", "Not published: " + ", ".join(sorted(others)))
        pairs = [(p, output_path(str(target.parent / p.name), ctx.settings)) for p in made]
        written = publish_files(pairs, args.overwrite)
        kept = None
        if ctx.settings.keep_intermediate:
            keep = ctx.settings.data_dir / "netlist-intermediate"
            keep.mkdir(parents=True, exist_ok=True)
            kept = keep / f"{base}-{uuid.uuid4().hex[:8]}.xml"
            shutil.copyfile(intermediate, kept)

    return NetlistGeneratorOutput(
        output=str(target),
        files=[WrittenFile(path=str(p), bytes=p.stat().st_size) for p in written],
        source=SourceFile(**done.source),
        kicad_cli=CliRun(**done.kicad_cli),
        generator=GeneratorFacts(name=generator.name, kind=generator.kind),
        intermediate_xml=None if kept is None else str(kept),
        process=ProcessFacts(**ran.__dict__),
    )
