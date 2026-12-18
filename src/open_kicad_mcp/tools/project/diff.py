# SPDX-License-Identifier: Apache-2.0
"""diff_design_files (A-INV-PRJ-07)."""

from __future__ import annotations

import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Annotated, Any, Literal

from pydantic import Field

from open_kicad_mcp.errors import ErrorKind, OkmError
from open_kicad_mcp.kicad import design_diff
from open_kicad_mcp.kicad.git import Git
from open_kicad_mcp.kicad.netlist import export_netlist
from open_kicad_mcp.server import ToolContext
from open_kicad_mcp.settings import resolve_path
from open_kicad_mcp.toolsets import Record, ToolInput, ToolOutput

from .common import invalid, not_found

GIT_PREFIX = "git:"
#: Files that kicad-cli needs beside a schematic to export its netlist.
_NETLIST_FILES = (".kicad_sch", ".kicad_pro", ".kicad_sym", "sym-lib-table")

SourceText = Annotated[
    str,
    Field(
        description="A file path, or git:<rev>:<path> for the file as committed. A relative git "
        "path is taken from the other file's folder."
    ),
]


class DiffInput(ToolInput):
    a: SourceText
    b: SourceText
    kind: Literal["auto", "sch", "pcb", "sym", "fp", "pro"] = "auto"
    tolerance: Annotated[float, Field(gt=0, le=1, description="Position tolerance, mm.")] = 0.001
    include_netlist: Annotated[
        bool, Field(description="Schematics: also compare the netlists that kicad-cli exports.")
    ] = False
    limit: Annotated[int, Field(ge=1, le=10000, description="Most changes returned.")] = 500


class SideInfo(Record):
    source: str
    format_version: str | None


class FieldChange(Record):
    name: str
    a: str | None
    b: str | None
    object: str | None = None


class Change(Record):
    type: str
    identity: str
    change: Literal["added", "removed", "changed"]
    fields: list[FieldChange]


class DiffOutput(ToolOutput):
    kind: str
    a: SideInfo
    b: SideInfo
    summary: dict[str, dict[str, int]]
    changes: list[Change]
    netlist_delta: dict[str, Any] | None = None
    truncated: bool


@dataclass
class Source:
    text: str
    path: Path  #: the file, or where it was when committed
    data: bytes
    #: For a committed file: the repository and the revision.
    git: Git | None = None
    rev: str = ""
    top: Path | None = None


def _git_failed(message: str, code: int, stderr: bytes = b"") -> OkmError:
    return OkmError(
        ErrorKind.EXTERNAL_TOOL_FAILED,
        message,
        tool="git",
        exit_code=code,
        stderr_tail=stderr.decode("utf-8", "replace")[-1000:] or None,
    )


def _read_git(git: Git, *args: str) -> tuple[int, bytes]:
    try:
        return git.read(*args)
    except FileNotFoundError as exc:
        raise OkmError(
            ErrorKind.EXTERNAL_TOOL_FAILED,
            "git is not installed or not on the PATH.",
            reason="git_not_found",
            tool="git",
        ) from exc
    except subprocess.TimeoutExpired as exc:
        raise OkmError(
            ErrorKind.EXTERNAL_TOOL_FAILED, "git did not answer in time.", reason="timeout"
        ) from exc


def _plain(raw: str, field: str, ctx: ToolContext) -> Path:
    path = resolve_path(raw, ctx.settings)
    if not path.is_file():
        raise not_found("file", path)
    return path


def _source(raw: str, other: str, field: str, ctx: ToolContext) -> Source:
    if not raw.startswith(GIT_PREFIX):
        path = _plain(raw, field, ctx)
        return Source(raw, path, path.read_bytes())
    rev, sep, name = raw[len(GIT_PREFIX) :].partition(":")
    if not sep or not rev or not name or rev.startswith("-"):
        raise invalid(field, "Write a git source as git:<rev>:<path>.", "bad_git_source")
    base = None
    if not other.startswith(GIT_PREFIX):
        base = resolve_path(other, ctx.settings).parent
    elif not Path(name).is_absolute():
        raise invalid(field, "With two git sources, give absolute paths.", "relative_path")
    path = resolve_path(name, ctx.settings, base=base)
    folder = next((p for p in path.parents if p.is_dir()), None)
    if folder is None:
        raise not_found("file", path)
    git = Git(folder)
    code, out = _read_git(git, "rev-parse", "--show-toplevel")
    if code != 0:
        raise not_found("repository", folder)
    top = Path(out.decode().strip()).resolve()
    relative = path.relative_to(top).as_posix()
    code, commit = _read_git(git, "rev-parse", "--verify", "--quiet", f"{rev}^{{commit}}")
    if code != 0:
        raise OkmError(ErrorKind.NOT_FOUND, f"There is no commit {rev}.", what="commit", name=rev)
    sha = commit.decode().strip()
    code, data = _read_git(git, "cat-file", "blob", f"{sha}:{relative}")
    if code != 0:
        raise OkmError(
            ErrorKind.NOT_FOUND,
            f"{relative} is not in commit {rev}.",
            what="file",
            name=relative,
        )
    return Source(raw, path, data, git, sha, top)


async def _nets(source: Source, ctx: ToolContext) -> dict[str, set[tuple[str, str]]]:
    runner = ctx.kicad.cli_runner()
    if source.git is None:
        netlist = await export_netlist(runner, source.path)
    else:
        assert source.top is not None
        with tempfile.TemporaryDirectory(prefix="okm-diff-") as tmp:
            folder = source.path.parent.relative_to(source.top).as_posix()
            spec = ["--", folder] if folder != "." else []
            code, listing = _read_git(
                source.git, "ls-tree", "-r", "-z", "--full-name", "--name-only", source.rev, *spec
            )
            if code != 0:
                raise _git_failed("git ls-tree failed.", code)
            for name in listing.decode("utf-8", "replace").split("\0"):
                if not name.endswith(_NETLIST_FILES):
                    continue
                code, data = _read_git(source.git, "cat-file", "blob", f"{source.rev}:{name}")
                target = Path(tmp, name)
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(data)
            copy = Path(tmp, source.path.relative_to(source.top))
            netlist = await export_netlist(runner, copy)
    return {
        net.name: {(n.reference, n.pin) for n in net.nodes}
        for net in netlist.nets
        if not net.unconnected
    }


async def diff_design_files(args: DiffInput, ctx: ToolContext) -> DiffOutput:
    a = _source(args.a, args.b, "a", ctx)
    b = _source(args.b, args.a, "b", ctx)
    kinds: set[design_diff.Kind] = {design_diff.detect_kind(s.data, s.path.name) for s in (a, b)}
    if args.kind == "auto":
        if len(kinds) > 1:
            raise invalid("b", "The two files are of different kinds.", "kinds_differ")
        kind: design_diff.Kind = kinds.pop()
    else:
        kind = args.kind
    sides = [design_diff.read_side(s.data, s.text, kind, args.tolerance) for s in (a, b)]
    diff = design_diff.compare(*sides)
    for warning in diff.warnings:
        ctx.warn("ambiguous_identity", warning)
    delta = None
    if args.include_netlist:
        if kind != "sch":
            raise invalid("include_netlist", "Only schematics have a netlist.", "not_schematic")
        delta = design_diff.netlist_delta(await _nets(a, ctx), await _nets(b, ctx))
    changes = [Change.model_validate(c) for c in diff.changes[: args.limit]]
    return DiffOutput(
        kind=kind,
        a=SideInfo(source=a.text, format_version=sides[0].format_version),
        b=SideInfo(source=b.text, format_version=sides[1].format_version),
        summary=diff.summary,
        changes=changes,
        netlist_delta=delta,
        truncated=len(diff.changes) > args.limit,
    )
