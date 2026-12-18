# SPDX-License-Identifier: Apache-2.0
"""assign_footprints: KiCad's footprint assignment tool without the window (A-INV-SCH-03)."""

from __future__ import annotations

import fnmatch
import re
from collections.abc import Iterable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Annotated, Literal

import anyio
from pydantic import Field

from open_kicad_mcp.errors import ErrorKind, OkmError
from open_kicad_mcp.handles import plan_revision
from open_kicad_mcp.kicad.libraries import (
    Kind,
    Libraries,
    find_paths,
    footprint_names,
    read_text,
    split_lib_id,
)
from open_kicad_mcp.kicad.schematic.edit import DesignEdit, edit_design, sheet_path
from open_kicad_mcp.kicad.schematic.embedding import embedded, find_property, new_property
from open_kicad_mcp.kicad.schematic.hierarchy import Hierarchy, find_hierarchy, node_property
from open_kicad_mcp.kicad.schematic.instances import instance_entries
from open_kicad_mcp.kicad.schematic.symbols import read_definitions
from open_kicad_mcp.kicad.sexpr import Node
from open_kicad_mcp.server import ToolContext
from open_kicad_mcp.settings import resolve_path
from open_kicad_mcp.toolsets import Record, ToolInput, ToolOutput

from ..analysis.common import expect_plan

Source = Literal["equ_files", "footprint_filters", "pin_count", "library"]
SCORES = {"equ_match": 100, "filter_match": 40, "pad_count_match": 30, "library_match": 10}


@dataclass
class Part:
    """One designator: the placed units that carry it, wherever they are."""

    reference: str
    value: str
    lib_id: str
    footprint: str
    filters: list[str]
    pin_count: int
    #: (file, symbol uuid) of each unit.
    units: list[tuple[Path, str]] = field(default_factory=list[tuple[Path, str]])
    #: Symbol paths, ``<sheet uuid path>/<symbol uuid>``.
    paths: list[str] = field(default_factory=list[str])
    #: Other designators that the same symbols have in other uses of their sheet.
    shared_with: set[str] = field(default_factory=set[str])


def read_parts(design: Hierarchy) -> dict[str, Part]:
    parts: dict[str, Part] = {}
    project = design.project_name
    for use in design.instances:
        definitions = read_definitions(use.root)
        for symbol in use.root.find_all("symbol"):
            entries = dict(instance_entries(symbol, project))
            entry = entries.get(use.uuid_path)
            reference = (entry.value_of("reference") if entry is not None else None) or (
                node_property(symbol, "Reference")
            )
            if reference.startswith("#"):
                continue
            uuid = symbol.value_of("uuid") or ""
            lib_id = symbol.value_of("lib_id") or ""
            definition = definitions.get(lib_id)
            part = parts.get(reference)
            if part is None:
                filters = _filters(use.root, lib_id)
                pins = {p.number for p in definition.pins} if definition is not None else set()
                part = Part(
                    reference,
                    node_property(symbol, "Value"),
                    lib_id,
                    node_property(symbol, "Footprint"),
                    filters,
                    len(pins),
                )
                parts[reference] = part
            if (use.path, uuid) not in part.units:
                part.units.append((use.path, uuid))
            part.paths.append(f"{use.uuid_path}/{uuid}")
            others = {
                e.value_of("reference") or "" for p, e in entries.items() if p != use.uuid_path
            }
            part.shared_with |= {o for o in others if o and o != reference}
    return parts


def _filters(sheet: Node, lib_id: str) -> list[str]:
    definition = embedded(sheet, lib_id)
    if definition is None:
        return []
    for prop in definition.find_all("property"):
        if prop.get(0) == "ki_fp_filters":
            return (prop.get(1) or "").split()
    return []


# Files -----------------------------------------------------------------------------------------

_EQU = re.compile(r"^\s*'([^']*)'\s+'([^']*)'\s*$")


def read_equ(path: Path) -> dict[str, list[str]]:
    """``'value' 'Library:Footprint'`` lines, by value in lower case."""
    found: dict[str, list[str]] = {}
    for number, line in enumerate(read_text(path).splitlines(), 1):
        text = line.strip()
        if not text or text.startswith("#"):
            continue
        match = _EQU.match(text)
        if match is None or split_lib_id(match[2]) is None:
            raise OkmError(
                ErrorKind.INVALID_ARGUMENT,
                f"Line {number} of {path.name} is not 'value' 'Library:Footprint'.",
                field="equ_files",
                reason="equ_parse_failed",
                path=str(path),
                line=number,
            )
        found.setdefault(match[1].lower(), []).append(match[2])
    return found


@dataclass(frozen=True)
class CmpEntry:
    timestamp: str
    reference: str
    value: str
    footprint: str


def read_cmp(path: Path) -> list[CmpEntry]:
    lines = [line.strip() for line in read_text(path).splitlines()]
    if not lines or not lines[0].startswith("Cmp-Mod V01"):
        raise _cmp_error(path, "It does not start with Cmp-Mod V01.")
    entries: list[CmpEntry] = []
    block: dict[str, str] | None = None
    for number, line in enumerate(lines[1:], 2):
        if not line or line == "EndListe":
            continue
        if line == "BeginCmp":
            if block is not None:
                raise _cmp_error(path, f"Line {number}: BeginCmp inside a block.")
            block = {}
        elif line == "EndCmp":
            if block is None or "Reference" not in block:
                raise _cmp_error(path, f"Line {number}: a block without Reference.")
            entries.append(
                CmpEntry(
                    block.get("TimeStamp", ""),
                    block["Reference"],
                    block.get("ValeurCmp", ""),
                    block.get("IdModule", ""),
                )
            )
            block = None
        elif block is not None and "=" in line:
            key, _, value = line.partition("=")
            block[key.strip()] = value.strip().removesuffix(";").strip()
        else:
            raise _cmp_error(path, f"Line {number} is not understood: {line[:40]}")
    if block is not None:
        raise _cmp_error(path, "The last block has no EndCmp.")
    return entries


def _cmp_error(path: Path, message: str) -> OkmError:
    return OkmError(
        ErrorKind.INVALID_ARGUMENT,
        f"{path.name} is not a footprint association file. {message}",
        field="cmp_file",
        reason="cmp_parse_failed",
        path=str(path),
    )


_PAD = re.compile(r'\(pad\s+("(?:[^"\\]|\\.)*"|[^\s()]+)\s+([^\s()]+)')


def pad_count(file: Path) -> int:
    """Distinct pad numbers, leaving out unnumbered and non-plated holes."""
    numbers = {
        name.strip('"')
        for name, kind in _PAD.findall(read_text(file))
        if kind != "np_thru_hole" and name.strip('"')
    }
    return len(numbers)


# Suggestions -----------------------------------------------------------------------------------


@dataclass
class Catalogue:
    """The footprints the resolver can see, read only as far as needed."""

    libraries: Libraries
    only: str | None
    _names: dict[str, list[str]] | None = None
    _pads: dict[str, int] = field(default_factory=dict[str, int])

    def names(self) -> dict[str, list[str]]:
        if self._names is None:
            found: dict[str, list[str]] = {}
            for entry in self.libraries.effective(Kind.FOOTPRINT):
                if self.only is not None and entry.nickname != self.only:
                    continue
                row = entry.row
                if row.path is None or not row.exists or not row.is_kicad:
                    continue
                try:
                    found[entry.nickname] = footprint_names(row.path)
                except OkmError as exc:
                    self.libraries.warn("library_skipped", exc.message)
            if self.only is not None and self.only not in found:
                found[self.only] = footprint_names(
                    self.libraries.library_path(Kind.FOOTPRINT, self.only)
                )
            self._names = found
        return self._names

    def exists(self, lib_id: str) -> bool:
        try:
            self.libraries.footprint_file(lib_id)
        except OkmError:
            return False
        return True

    def pads(self, lib_id: str) -> int | None:
        if lib_id not in self._pads:
            try:
                self._pads[lib_id] = pad_count(self.libraries.footprint_file(lib_id))
            except OkmError:
                return None
        return self._pads[lib_id]


def matches(patterns: Iterable[str], lib_id: str) -> bool:
    name = lib_id.partition(":")[2]
    for pattern in patterns:
        text = lib_id if ":" in pattern else name
        if fnmatch.fnmatchcase(text.lower(), pattern.lower()):
            return True
    return False


def suggest(
    part: Part,
    catalogue: Catalogue,
    equ: dict[str, list[str]],
    sources: set[str],
    limit: int,
) -> list[dict[str, object]]:
    pool: dict[str, set[str]] = {}
    if "equ_files" in sources:
        for lib_id in equ.get(part.value.lower(), []):
            if catalogue.only is None or lib_id.partition(":")[0] == catalogue.only:
                pool.setdefault(lib_id, set()).add("equ_match")
    if "footprint_filters" in sources and part.filters:
        for nickname, names in catalogue.names().items():
            for name in names:
                if matches(part.filters, f"{nickname}:{name}"):
                    pool.setdefault(f"{nickname}:{name}", set()).add("filter_match")
    if not pool and "pin_count" in sources and catalogue.only is not None:
        for name in catalogue.names().get(catalogue.only, []):
            pool.setdefault(f"{catalogue.only}:{name}", set())
    symbol_library = part.lib_id.partition(":")[0]
    scored: list[tuple[int, str, list[str]]] = []
    for lib_id, reasons in pool.items():
        if "equ_match" in reasons and not catalogue.exists(lib_id):
            reasons.discard("equ_match")
            if not reasons:
                continue
        if "pin_count" in sources and part.pin_count and catalogue.pads(lib_id) == part.pin_count:
            reasons.add("pad_count_match")
        nickname = lib_id.partition(":")[0]
        if "library" in sources and nickname in {catalogue.only, symbol_library}:
            reasons.add("library_match")
        if not reasons:
            continue
        ordered = [r for r in SCORES if r in reasons]
        scored.append((sum(SCORES[r] for r in ordered), lib_id, ordered))
    scored.sort(key=lambda s: (-s[0], s[1].lower(), s[1]))
    return [{"footprint": f, "score": s, "reasons": r} for s, f, r in scored[:limit]]


# The tool --------------------------------------------------------------------------------------


class Assignment(Record):
    reference: str
    footprint: Annotated[str, Field(description="Library:Footprint.")]


class AssignInput(ToolInput):
    action: Literal["suggest", "apply", "import_cmp"]
    schematic: Annotated[str, Field(description="Any sheet; the whole design is used.")]
    project: str | None = None
    references: Annotated[
        list[str] | None,
        Field(description="suggest: which parts; default every part without a footprint."),
    ] = None
    sources: Annotated[
        list[Source] | None,
        Field(description="suggest: which of KiCad's four filters to use; default all."),
    ] = None
    equ_files: Annotated[
        list[str] | None, Field(description=".equ files: 'value' 'Library:Footprint' lines.")
    ] = None
    library: Annotated[
        str | None, Field(description="Only footprints of this library nickname.")
    ] = None
    limit: Annotated[int, Field(ge=1, le=200)] = 10
    assignments: list[Assignment] | None = None
    cmp_file: Annotated[str | None, Field(description="import_cmp: a Cmp-Mod V01 file.")] = None
    overwrite: Annotated[bool, Field(description="Replace footprints that are set already.")] = (
        False
    )
    dry_run: bool = False
    expected_plan_revision: str | None = None


class Candidate(Record):
    footprint: str
    score: int
    reasons: list[Literal["equ_match", "filter_match", "pad_count_match", "library_match"]]


class Suggestion(Record):
    reference: str
    value: str
    lib_id: str
    pin_count: int
    candidates: list[Candidate]


class Assigned(Record):
    reference: str
    from_: Annotated[str, Field(alias="from")]
    to: str
    schematic: str


class Skipped(Record):
    reference: str
    reason: Literal["not_found", "non_empty", "unknown_footprint"]
    footprint: str | None = None


class AssignOutput(ToolOutput):
    suggestions: list[Suggestion] | None = None
    assigned: list[Assigned] | None = None
    skipped: list[Skipped] | None = None
    plan_revision: str | None = None
    revisions: dict[str, str] = Field(default_factory=dict[str, str])
    changed: bool = False


async def assign_footprints(args: AssignInput, ctx: ToolContext) -> AssignOutput:
    _check(args)
    path = sheet_path(ctx, args.schematic, project=args.project)
    version = (await ctx.kicad.cli_version() or "").partition(".")[0]
    cli = ctx.kicad.cli().path

    def open_design() -> tuple[Hierarchy, Libraries]:
        design = find_hierarchy(path, allowed_roots=ctx.settings.allowed_roots)
        folder = (design.project_file or design.root.path).parent
        paths = find_paths(cli, int(version) if version.isdigit() else None)
        return design, Libraries(paths, folder, ctx.warn)

    if args.action == "suggest":

        def work() -> AssignOutput:
            design, libraries = open_design()
            return _suggest(args, ctx, design, libraries)

        return await anyio.to_thread.run_sync(work)

    plan_box: dict[str, object] = {}

    def plan(edit: DesignEdit) -> None:
        design, libraries = open_design()
        parts = read_parts(design)
        wanted = _wanted(args, ctx, parts)
        catalogue = Catalogue(libraries, None)
        assigned: list[Assigned] = []
        skipped: list[Skipped] = []
        changes: list[tuple[Part, str]] = []
        for reference, footprint in wanted:
            part = parts.get(reference)
            if part is None:
                skipped.append(Skipped(reference=reference, reason="not_found"))
            elif not catalogue.exists(footprint):
                skipped.append(
                    Skipped(reference=reference, reason="unknown_footprint", footprint=footprint)
                )
            elif part.footprint == footprint:
                continue
            elif part.footprint and not args.overwrite:
                skipped.append(
                    Skipped(reference=reference, reason="non_empty", footprint=footprint)
                )
            else:
                changes.append((part, footprint))
        for part, footprint in changes:
            files = sorted({str(f) for f, _ in part.units})
            assigned.append(
                Assigned.model_validate(
                    {
                        "reference": part.reference,
                        "from": part.footprint,
                        "to": footprint,
                        "schematic": files[0],
                    }
                )
            )
            if part.shared_with:
                ctx.warn(
                    "shared_symbol",
                    f"{part.reference} is also {', '.join(sorted(part.shared_with))} in other "
                    "uses of its sheet, which get the same footprint.",
                )
        revisions = {str(p): f.revision for p, f in design.files.items()}
        revision = plan_revision(
            "assign_footprints",
            args.model_dump(exclude={"dry_run", "expected_plan_revision"}),
            revisions,
            [a.model_dump(by_alias=True) for a in assigned],
        )
        if not args.dry_run and args.expected_plan_revision is not None:
            expect_plan(args.expected_plan_revision, revision)
        for part, footprint in changes:
            for file, uuid in part.units:
                sheet = edit.sheet(file)
                symbol = next(
                    s for s in sheet.root.find_all("symbol") if s.value_of("uuid") == uuid
                )
                prop = find_property(symbol, "Footprint")
                if prop is None:
                    at = symbol.find("at")
                    x, y = (
                        (at.get_float(0, 0.0) or 0.0, at.get_float(1, 0.0) or 0.0)
                        if at
                        else (0.0, 0.0)
                    )
                    footprint_field = new_property(
                        "Footprint", footprint, (x, y, 0), sheet.info, hidden=True
                    )
                    last = list(symbol.find_all("property"))
                    if last:
                        symbol.insert_after(last[-1], footprint_field)
                    else:
                        symbol.append(footprint_field)
                else:
                    prop.set(1, footprint)
        plan_box.update(assigned=assigned, skipped=skipped, revision=revision)

    result = await edit_design(ctx, plan, dry_run=args.dry_run)
    return AssignOutput(
        assigned=plan_box["assigned"],  # type: ignore[arg-type]
        skipped=plan_box["skipped"],  # type: ignore[arg-type]
        plan_revision=plan_box["revision"],  # type: ignore[arg-type]
        revisions={str(p): f.revision for p, f in result.changed.items()}
        if not args.dry_run
        else {},
        changed=bool(result.changed) and not args.dry_run,
    )


def _check(args: AssignInput) -> None:
    if args.action == "apply" and not args.assignments:
        raise _invalid("assignments", "apply needs assignments.", "missing_argument")
    if args.action == "import_cmp" and args.cmp_file is None:
        raise _invalid("cmp_file", "import_cmp needs cmp_file.", "missing_argument")
    if args.action != "apply" and args.assignments:
        raise _invalid("assignments", "assignments are for apply.", "conflicting_arguments")
    for item in args.assignments or []:
        if split_lib_id(item.footprint) is None:
            raise _invalid(
                "assignments.footprint", f"{item.footprint!r} is not Library:Name.", "bad_lib_id"
            )


def _invalid(name: str, message: str, reason: str) -> OkmError:
    return OkmError(ErrorKind.INVALID_ARGUMENT, message, field=name, reason=reason)


def _existing(raw: str, ctx: ToolContext, field_name: str) -> Path:
    path = resolve_path(raw, ctx.settings)
    if not path.is_file():
        raise OkmError(
            ErrorKind.NOT_FOUND,
            f"There is no file {path.name}.",
            what="file",
            name=path.name,
            field=field_name,
            path=str(path),
        )
    return path


def _wanted(args: AssignInput, ctx: ToolContext, parts: dict[str, Part]) -> list[tuple[str, str]]:
    if args.action == "apply":
        return [(a.reference, a.footprint) for a in args.assignments or []]
    assert args.cmp_file is not None
    entries = read_cmp(_existing(args.cmp_file, ctx, "cmp_file"))
    by_uuid = {path.rpartition("/")[2]: part for part in parts.values() for path in part.paths}
    found: list[tuple[str, str]] = []
    for entry in entries:
        if not entry.footprint:
            continue
        stamp = entry.timestamp.rstrip("/").rpartition("/")[2]
        part = by_uuid.get(stamp) if stamp else None
        found.append((part.reference if part is not None else entry.reference, entry.footprint))
    return found


def _suggest(
    args: AssignInput, ctx: ToolContext, design: Hierarchy, libraries: Libraries
) -> AssignOutput:
    parts = read_parts(design)
    equ: dict[str, list[str]] = {}
    for raw in args.equ_files or []:
        for value, footprints in read_equ(_existing(raw, ctx, "equ_files")).items():
            equ.setdefault(value, []).extend(footprints)
    sources: set[str] = set(
        args.sources or ("equ_files", "footprint_filters", "pin_count", "library")
    )
    if args.references is not None:
        missing = [r for r in args.references if r not in parts]
        if missing:
            raise OkmError(
                ErrorKind.NOT_FOUND,
                f"The design has no {missing[0]}.",
                what="symbol",
                name=missing[0],
            )
        chosen = [parts[r] for r in args.references]
    else:
        chosen = [p for p in parts.values() if not p.footprint]
    catalogue = Catalogue(libraries, args.library)
    if args.library is None and "pin_count" in sources and any(not p.filters for p in chosen):
        ctx.warn(
            "pin_count_needs_library",
            "Parts without footprint filters are matched by pad count only within one library; "
            "give library to search one.",
        )
    suggestions = [
        Suggestion(
            reference=p.reference,
            value=p.value,
            lib_id=p.lib_id,
            pin_count=p.pin_count,
            candidates=[
                Candidate.model_validate(c) for c in suggest(p, catalogue, equ, sources, args.limit)
            ],
        )
        for p in sorted(chosen, key=lambda p: _natural(p.reference))
    ]
    return AssignOutput(suggestions=suggestions)


def _natural(text: str) -> list[object]:
    return [int(t) if t.isdigit() else t for t in re.split(r"(\d+)", text)]
