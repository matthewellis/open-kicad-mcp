# SPDX-License-Identifier: Apache-2.0
"""enrich_datasheets: fill the Datasheet field of symbols that carry an LCSC number (A-PRT-08)."""

from __future__ import annotations

import re
from collections import Counter
from collections.abc import Mapping
from pathlib import Path
from typing import Annotated, Literal

import anyio.to_thread
from pydantic import Field

from open_kicad_mcp.errors import ErrorKind, OkmError
from open_kicad_mcp.handles import plan_revision
from open_kicad_mcp.kicad.libraries import PLACEHOLDERS
from open_kicad_mcp.kicad.schematic import (
    Hierarchy,
    PlacedSymbol,
    SheetFile,
    read_symbols,
    walk_hierarchy,
)
from open_kicad_mcp.kicad.schematic.design import project_variables
from open_kicad_mcp.kicad.schematic.edit import DesignEdit, edit_design, sheet_path
from open_kicad_mcp.kicad.sexpr import Node
from open_kicad_mcp.providers.catalogue import normalise_lcsc
from open_kicad_mcp.server import ToolContext
from open_kicad_mcp.toolsets import Record, ToolInput, ToolOutput

from .common import invalid
from .datasheets import DEFAULT_SOURCES, Lookup, Source, Sources, check_sources, find_datasheet
from .fields import (
    properties_named,
    property_text,
    set_property_text,
    symbols_by_uuid,
    warn_partial,
)

Reason = Literal["already_set", "invalid_lcsc", "no_datasheet_field", "lookup_miss"]


class EnrichInput(ToolInput):
    schematic: Annotated[str, Field(description="Root .kicad_sch of the design.")]
    include_subsheets: bool = True
    overwrite_existing: Annotated[
        bool, Field(description="Also replace datasheets that are already filled in.")
    ] = False
    lcsc_property: Annotated[
        str, Field(min_length=1, description="Name of the field with the LCSC number.")
    ] = "LCSC"
    sources: Sources = DEFAULT_SOURCES
    dry_run: Annotated[bool, Field(description="Only report what would change.")] = True
    expected_plan_revision: Annotated[
        str | None, Field(description="plan_revision of the dry run. Needed to apply.")
    ] = None


class EnrichCounts(Record):
    updated: Annotated[int | None, Field(description="Null in a dry run.")]
    would_update: Annotated[int | None, Field(description="Null when applying.")]
    already_set: int
    no_lcsc: int
    invalid_lcsc: int
    no_datasheet_field: int
    lookup_miss: int


class EnrichItem(Record):
    sheet: str
    reference: str
    unit: int
    uuid: str
    lcsc: str
    old_value: str | None
    new_value: str | None
    source: Source | None
    action: Literal["update", "skip"]
    reason: Reason | None


class EnrichOutput(ToolOutput):
    schematic: str
    sheets: list[str]
    dry_run: bool
    plan_revision: str
    counts: EnrichCounts
    items: Annotated[
        list[EnrichItem], Field(description="Symbols with an LCSC number; the others are counted.")
    ]
    lcsc_ids_found: int
    datasheets_enriched: Annotated[int, Field(description="Read back after writing.")]
    revisions: dict[str, str]
    changed: bool


class _Planner:
    def __init__(
        self,
        args: EnrichInput,
        ctx: ToolContext,
        hierarchy: Hierarchy,
        lookups: dict[int, Lookup],
    ) -> None:
        self.args, self.ctx, self.hierarchy = args, ctx, hierarchy
        self.variables = project_variables(hierarchy)
        #: Shared between the survey before the lock and the plan under it.
        self.lookups = lookups
        self.without_lcsc = 0

    def item(self, file: SheetFile, symbol: PlacedSymbol) -> EnrichItem | None:
        numbers = properties_named(symbol.node, self.args.lcsc_property)
        if not any(property_text(p).strip().upper() not in PLACEHOLDERS for p in numbers):
            # Power symbols and the like are not components, so they are not counted either.
            self.without_lcsc += not symbol.is_power
            if len(numbers) < 2:
                return None
        use = self.hierarchy.uses(file.path)[0]
        project, path = self.hierarchy.project_name, use.uuid_path
        reference = symbol.reference(project, path)
        datasheets = properties_named(symbol.node, "Datasheet")
        for problem, code in (
            (len(numbers) > 1, f"more than one {self.args.lcsc_property} field"),
            (len(datasheets) > 1, "more than one Datasheet field"),
            (not symbol.uuid, "no UUID"),
        ):
            if problem:
                raise OkmError(
                    ErrorKind.STALE_TARGET,
                    f"{reference} in {file.path.name} has {code}. Nothing was written.",
                    reason="ambiguous_symbol",
                    target=reference,
                    path=str(file.path),
                )
        raw = property_text(numbers[0]).strip()
        old = property_text(datasheets[0]) if datasheets else None
        lcsc, new, source, reason = self._decide(raw, old)
        return EnrichItem(
            sheet=str(file.path),
            reference=reference,
            unit=symbol.instance_unit(project, path),
            uuid=symbol.uuid,
            lcsc=lcsc,
            old_value=old,
            new_value=new if reason is None else None,
            source=source if reason is None else None,
            action="skip" if reason else "update",
            reason=reason,
        )

    def _decide(
        self, raw: str, old: str | None
    ) -> tuple[str, str | None, Source | None, Reason | None]:
        try:
            number = normalise_lcsc(raw)
        except OkmError:
            return raw, None, None, "invalid_lcsc"
        lcsc = f"C{number}"
        if old is None:
            return lcsc, None, None, "no_datasheet_field"
        if not self._is_placeholder(old) and not self.args.overwrite_existing:
            return lcsc, None, None, "already_set"
        if number not in self.lookups:
            self.lookups[number] = find_datasheet(number, None, self.args.sources, self.ctx)
        found = self.lookups[number]
        if found.url is None:
            return lcsc, None, None, "lookup_miss"
        return lcsc, found.url, found.source, "already_set" if found.url == old else None

    def _is_placeholder(self, text: str) -> bool:
        variable = re.fullmatch(r"\$\{([^{}]*)\}", text.strip())
        if variable:
            return variable[1] not in self.variables
        return text.strip() in ("", "~")


async def enrich_datasheets(args: EnrichInput, ctx: ToolContext) -> EnrichOutput:
    root = sheet_path(ctx, args.schematic)
    check_sources(args.sources, ctx)
    if not args.dry_run and args.expected_plan_revision is None:
        raise invalid(
            "Applying needs the plan_revision of a dry run.", "expected_plan_revision", "missing"
        )

    lookups: dict[int, Lookup] = {}

    def survey(warn: bool) -> tuple[Mapping[Path, SheetFile], _Planner, list[EnrichItem]]:
        hierarchy = walk_hierarchy(root, allowed_roots=ctx.settings.allowed_roots)
        if args.include_subsheets:
            files: Mapping[Path, SheetFile] = hierarchy.files
            if warn:
                warn_partial(hierarchy, ctx)
        else:
            files = {hierarchy.root.path: hierarchy.root}
        planner = _Planner(args, ctx, hierarchy, lookups)
        items = [
            item
            for file in files.values()
            for symbol in read_symbols(file.root)
            if (item := planner.item(file, symbol))
        ]
        return files, planner, items

    # The lookups can use the network, so they happen before the design lock is taken.
    looked_at = {
        path: f.revision for path, f in (await anyio.to_thread.run_sync(survey, False))[0].items()
    }

    def plan(design: DesignEdit) -> EnrichOutput:
        files, planner, items = survey(True)
        changed = [str(p) for p, f in files.items() if looked_at.get(p) != f.revision]
        if changed:
            raise OkmError(
                ErrorKind.CONFLICT,
                "The schematic changed while its datasheets were being looked up.",
                reason="revision_mismatch",
                hint="Run the call again.",
                paths=changed,
            )
        updates = [i for i in items if i.action == "update"]
        revisions = {str(path): file.revision for path, file in files.items()}
        current = plan_revision(
            "enrich_datasheets",
            args.model_dump(exclude={"dry_run", "expected_plan_revision"}),
            revisions,
            [i.model_dump() for i in updates],
        )
        if not args.dry_run:
            if args.expected_plan_revision != current:
                raise OkmError(
                    ErrorKind.STALE_TARGET,
                    "The schematic, the catalogue or the request changed since the dry run.",
                    reason="plan_revision_mismatch",
                    hint="Run the dry run again.",
                    target=str(root),
                    expected_plan_revision=args.expected_plan_revision,
                    plan_revision=current,
                )
            _apply(design, updates, files)
        reasons = Counter(i.reason for i in items)
        return EnrichOutput(
            schematic=str(root),
            sheets=[str(path) for path in files],
            dry_run=args.dry_run,
            plan_revision=current,
            counts=EnrichCounts(
                updated=None if args.dry_run else len(updates),
                would_update=len(updates) if args.dry_run else None,
                already_set=reasons["already_set"],
                no_lcsc=planner.without_lcsc,
                invalid_lcsc=reasons["invalid_lcsc"],
                no_datasheet_field=reasons["no_datasheet_field"],
                lookup_miss=reasons["lookup_miss"],
            ),
            items=items,
            lcsc_ids_found=len({i.lcsc for i in items if i.reason != "invalid_lcsc"}),
            datasheets_enriched=0,
            revisions=revisions,
            changed=False,
        )

    result = await edit_design(ctx, plan, dry_run=args.dry_run)
    output = result.value
    if result.changed:
        written = {path: symbols_by_uuid(sheet.root) for path, sheet in result.changed.items()}
        output.datasheets_enriched = sum(
            _datasheet(written[Path(i.sheet)], i.uuid) == i.new_value
            for i in output.items
            if i.action == "update"
        )
        output.revisions.update({str(p): s.revision for p, s in result.changed.items()})
        output.changed = True
    return output


def _apply(design: DesignEdit, updates: list[EnrichItem], files: Mapping[Path, SheetFile]) -> None:
    for item in updates:
        path = Path(item.sheet)
        sheet = design.sheet(path, files[path].revision)
        symbol = symbols_by_uuid(sheet.root)[item.uuid]
        assert item.new_value is not None
        set_property_text(properties_named(symbol, "Datasheet")[0], item.new_value)


def _datasheet(symbols: Mapping[str, Node], uuid: str) -> str:
    return property_text(properties_named(symbols[uuid], "Datasheet")[0])
