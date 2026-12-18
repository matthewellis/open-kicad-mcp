# SPDX-License-Identifier: Apache-2.0
"""expand_text (A-INV-PRJ-02)."""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Annotated, Any

from pydantic import Field

from open_kicad_mcp.errors import ErrorKind, OkmError
from open_kicad_mcp.kicad import text_variables as tv
from open_kicad_mcp.kicad.git import Git
from open_kicad_mcp.kicad.json_file import get_at, read_json
from open_kicad_mcp.kicad.schematic import Hierarchy, SheetInstance, read_symbols, walk_hierarchy
from open_kicad_mcp.kicad.schematic.hierarchy import node_property
from open_kicad_mcp.kicad.sexpr import Node, parse_file
from open_kicad_mcp.projects import ProjectFiles, resolve_project
from open_kicad_mcp.server import ToolContext
from open_kicad_mcp.settings import resolve_path
from open_kicad_mcp.toolsets import Record, ToolInput, ToolOutput

from .common import ProjectPath, invalid, not_found, project_major

MAX_TEXT_BYTES = 16 << 10
MAX_TOTAL_LENGTH = 8 << 20


class TextContext(Record):
    schematic: Annotated[
        str | None, Field(description="A sheet file. Its title block and sheet name then count.")
    ] = None
    sheet_instance_path: Annotated[
        str | None,
        Field(description="Which use of the sheet, e.g. /Power/ or its UUID path; the first."),
    ] = None
    board: Annotated[str | None, Field(description="A .kicad_pcb, instead of a schematic.")] = None
    reference: Annotated[
        str | None, Field(description="A part whose own fields can be used, e.g. ${VALUE}.")
    ] = None


class TextItem(Record):
    text: str
    context: TextContext | None = None


class ExpandTextInput(ToolInput):
    project: ProjectPath
    text: str | None = None
    items: Annotated[list[TextItem] | None, Field(min_length=1, max_length=500)] = None
    context: Annotated[
        TextContext | None, Field(description="Where the text is; the root sheet if unset.")
    ] = None
    variant: Annotated[str | None, Field(description="Design variant (KiCad 10).")] = None
    overrides: Annotated[
        dict[str, str] | None, Field(description="Values that replace project variables.")
    ] = None
    evaluate_expressions: Annotated[
        bool, Field(description="Evaluate @{...} expressions (KiCad 10).")
    ] = True


class ExpandedText(Record):
    input: str
    expanded: str
    unresolved: list[str]
    expression_errors: Annotated[
        list[dict[str, str]],
        Field(description="Expressions, and variables that refer to themselves, left as text."),
    ]
    sources: list[dict[str, str]]


class ExpandTextOutput(ToolOutput):
    results: list[ExpandedText]


@dataclass
class _Project:
    """What the texts of one call can refer to. Files are read once, when first needed."""

    files: ProjectFiles
    ctx: ToolContext
    major: int
    git: Git | None
    first: list[tv.Lookup]
    last: list[tv.Lookup]
    #: The detected KiCad's release, whose expression rules apply; None when none is known.
    release: tuple[int, ...] | None = None
    boards: dict[Path, Node] = field(default_factory=dict[Path, Node])
    _design: Hierarchy | None = None
    _symbols: dict[str, tv.Lookup] | None = None

    @property
    def design(self) -> Hierarchy:
        if self._design is None:
            root = self.files.roles["root_schematic"]
            if not root.is_file():
                raise not_found("root_schematic", root)
            self._design = walk_hierarchy(
                root,
                project_file=self.files.project_file,
                allowed_roots=self.ctx.settings.allowed_roots,
            )
            for problem in self._design.problems:
                self.ctx.warn(problem.kind, problem.message)
        return self._design

    def symbol(self, reference: str) -> tv.Lookup | None:
        """The first symbol with a reference, in page order."""
        if self._symbols is None:
            self._symbols = {}
            for use in self.design.instances:
                library = use.root.find("lib_symbols")
                definitions = {s.get(0): s for s in library.find_all("symbol")} if library else {}
                for symbol in read_symbols(use.root):
                    name = symbol.reference(self.design.project_name, use.uuid_path)
                    if name in self._symbols:
                        continue
                    self._symbols[name] = tv.part(
                        symbol.node,
                        reference=name,
                        unit=symbol.instance_unit(self.design.project_name, use.uuid_path),
                        library=definitions.get(symbol.node.value_of("lib_name") or symbol.lib_id),
                    )
        return self._symbols.get(reference)

    def expander(self, where: TextContext | None, expressions: bool) -> tv.Expander:
        where = where or TextContext()
        if where.board is not None:
            if where.schematic is not None or where.sheet_instance_path is not None:
                raise invalid("context", "Give a schematic or a board.", "mutually_exclusive")
            path = resolve_path(where.board, self.ctx.settings)
            if not path.is_file():
                raise not_found("board", path)
            if path not in self.boards:
                self.boards[path] = parse_file(path).root
            board = self.boards[path]

            def part(reference: str) -> tv.Lookup | None:
                for node in board.find_all("footprint"):
                    if node_property(node, "Reference") == reference:
                        return tv.part(node, reference=reference)
                return None

            context = [tv.title_block(board)]
        else:
            part = self.symbol
            path = self.files.roles["root_schematic"]
            # Without a context the project's own variables must work, also without a schematic.
            context: list[tv.Lookup] = []
            if path.is_file() or where.schematic is not None:
                use = self._use(where)
                name = self.files.name if self.major >= 10 else ""
                context = [tv.sheet(use, len(self.design.instances), name)]
                context.append(tv.title_block(use.root))
        if where.reference is not None:
            own = part(where.reference)
            if own is None:
                raise not_found("reference", where.reference)
            context.insert(0, own)
        document = tv.document(path, self.files.name, self.git)
        return tv.Expander(
            [*self.first, *context, document, *self.last],
            part,
            expressions,
            self.git,
            self.release,
        )

    def _use(self, where: TextContext) -> SheetInstance:
        uses: Sequence[SheetInstance] = self.design.instances
        if where.schematic is not None:
            path = resolve_path(where.schematic, self.ctx.settings)
            uses = self.design.uses(path)
            if not uses:
                raise not_found("schematic", path)
        if (wanted := where.sheet_instance_path) is not None:
            uses = [u for u in uses if wanted.rstrip("/") in (u.sheet_path[:-1], u.uuid_path)]
            if not uses:
                raise not_found("sheet_instance_path", wanted)
        return uses[0]


async def expand_text(args: ExpandTextInput, ctx: ToolContext) -> ExpandTextOutput:
    if (args.text is None) == (args.items is None):
        raise invalid("text", "Give either text or items.", "mutually_exclusive")
    items = args.items or [TextItem(text=args.text or "")]
    for index, item in enumerate(items):
        if len(item.text.encode()) > MAX_TEXT_BYTES:
            name = "text" if args.items is None else f"items[{index}].text"
            raise invalid(name, "The text is longer than 16 KiB.", "too_long")
    files = resolve_project(args.project, ctx.settings)
    major = project_major(files)
    body = read_json(files.project_file)
    stored = get_at(body, ("text_variables",))
    variables = {k: v for k, v in stored.items() if isinstance(v, str)} if stored else {}
    first = [tv.mapping(args.overrides or {}, "override")]
    if major >= 10:
        first.append(tv.mapping(_variant(args.variant, body), "variant"))
    elif args.variant is not None:
        raise OkmError(
            ErrorKind.UNSUPPORTED_CAPABILITY,
            "Design variants need a KiCad 10 project.",
            capability="design_variants",
            required_version="10",
        )
    project = _Project(
        files=files,
        ctx=ctx,
        major=major,
        git=Git(files.directory) if major >= 10 else None,
        first=first,
        last=[tv.mapping(variables, "project")],
    )
    evaluates = args.evaluate_expressions and major >= 10
    if evaluates and any("@{" in i.text for i in items):
        project.release = _release(await ctx.kicad.cli_version())
    if args.evaluate_expressions and not evaluates and any("@{" in i.text for i in items):
        ctx.warn(
            "expressions_not_supported_in_kicad9",
            "Text expressions need KiCad 10, so KiCad shows them as they are.",
        )
    results: list[ExpandedText] = []
    total = 0
    for item in items:
        found = project.expander(item.context or args.context, evaluates).expand(item.text)
        total += len(found.expanded)
        if total > MAX_TOTAL_LENGTH:
            raise invalid("items", "The expanded texts are too long; send fewer.", "too_long")
        results.append(
            ExpandedText(
                input=item.text,
                expanded=found.expanded,
                unresolved=list(found.unresolved),
                expression_errors=found.errors,
                sources=[{"name": n, "source": s} for n, s in found.sources.items()],
            )
        )
    return ExpandTextOutput(results=results)


def _release(version: str | None) -> tuple[int, ...] | None:
    """``(10, 0, 6)`` from a kicad-cli version; None for none or a development build."""
    found = re.match(r"(\d+)\.(\d+)\.(\d+)", version or "")
    if found is None or found[2] == "99":
        return None
    return tuple(int(n) for n in found.groups())


def _variant(name: str | None, project: dict[str, Any]) -> dict[str, str]:
    if name is None:
        return {"VARIANT": "", "VARIANT_DESC": ""}
    listed = get_at(project, ("schematic", "variants"))
    variants = {v.get("name"): v for v in listed} if isinstance(listed, list) else {}  # pyright: ignore
    if name not in variants:
        raise OkmError(
            ErrorKind.INVALID_ARGUMENT,
            f"The project has no variant named {name!r}.",
            field="variant",
            reason="unknown_variant",
            registered=list(variants),  # pyright: ignore[reportUnknownArgumentType]
        )
    return {"VARIANT": name, "VARIANT_DESC": str(variants[name].get("description") or "")}  # pyright: ignore
