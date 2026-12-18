# SPDX-License-Identifier: Apache-2.0
"""set_part_selection: check a part, write its numbers on the symbol, keep evidence (A-PRT-09)."""

from __future__ import annotations

import os
from dataclasses import dataclass
from datetime import UTC, datetime
from functools import partial
from pathlib import Path
from typing import Annotated, Any, Self

import anyio.to_thread
from pydantic import Field, StringConstraints, model_validator

from open_kicad_mcp.errors import ErrorKind, OkmError
from open_kicad_mcp.kicad.documents import new_uuid
from open_kicad_mcp.kicad.libraries import MPN_KEYS, PLACEHOLDERS, SUPPLIER_KEYS, normal_key
from open_kicad_mcp.kicad.schematic import (
    Hierarchy,
    PlacedSymbol,
    SheetFile,
    mm,
    read_symbols,
    walk_hierarchy,
)
from open_kicad_mcp.kicad.schematic.edit import DesignEdit, SheetEdit, edit_design, sheet_path
from open_kicad_mcp.kicad.schematic.embedding import new_property, property_name
from open_kicad_mcp.kicad.sexpr import Node
from open_kicad_mcp.providers.catalogue import Part, normalise_lcsc, open_catalogue
from open_kicad_mcp.providers.packages import footprint_unit, parse_package
from open_kicad_mcp.providers.values import parse_value
from open_kicad_mcp.server import ToolContext
from open_kicad_mcp.toolsets import ToolInput, ToolOutput

from .common import LcscNumber, part_not_found
from .evidence import append_evidence, evidence_path, read_evidence
from .fields import (
    properties_named,
    property_text,
    set_property_text,
    symbols_by_uuid,
    warn_partial,
)
from .qualify import Check, check_exists, check_package, check_stock, check_value

LCSC_KEYS = ("LCSC", "LCSCPARTNUMBER")
OTHER_SUPPLIER_KEYS = tuple(key for key in SUPPLIER_KEYS if key not in LCSC_KEYS)
KICAD_FIELDS = frozenset({"REFERENCE", "VALUE", "FOOTPRINT", "DATASHEET", "DESCRIPTION"})
#: Failed check -> the code in ``plan_blocked``.
CODES = {
    "stock": "insufficient_stock",
    "package": "package_mismatch",
    "value": "value_mismatch",
    "mpn": "mpn_mismatch",
    "manufacturer": "mpn_mismatch",
    "existing_part_numbers": "existing_part_numbers_differ",
}
FieldName = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]


class PropertyNames(ToolInput):
    mpn: FieldName = "MPN"
    manufacturer: FieldName = "Manufacturer"
    lcsc: FieldName = "LCSC"

    @model_validator(mode="after")
    def usable(self) -> Self:
        names = [self.mpn, self.manufacturer, self.lcsc]
        if len(set(names)) < 3 or any(n.upper() in KICAD_FIELDS for n in names):
            raise ValueError("the names must differ, and not be KiCad's own fields")
        return self


class SelectionInput(ToolInput):
    schematic: Annotated[str, Field(description="Root .kicad_sch of the project.")]
    reference: Annotated[str, Field(min_length=1, description="Designator, such as C12.")]
    lcsc: LcscNumber
    mpn: Annotated[str | None, Field(description="Must match the catalogue when given.")] = None
    manufacturer: Annotated[
        str | None, Field(description="Must match the catalogue when given.")
    ] = None
    quantity: Annotated[
        int | None, Field(ge=1, description="Stock needed. Default: the uses of the symbol.")
    ] = None
    check_value: Annotated[
        bool, Field(description="Compare the symbol's value with the part's when both are known.")
    ] = True
    replace_existing: Annotated[
        bool, Field(description="Allow replacing other part numbers on the symbol.")
    ] = False
    allow_shared_sheet: Annotated[
        bool, Field(description="Allow when the sheet is used more than once; all uses change.")
    ] = False
    record_only: Annotated[
        bool, Field(description="Only record the evidence; works while KiCad has the file open.")
    ] = False
    property_names: PropertyNames = PropertyNames()
    note: Annotated[str | None, Field(description="Kept with the evidence.")] = None
    expected_revision: Annotated[
        str | None, Field(description="Of the sheet that holds the symbol.")
    ] = None


class SelectionOutput(ToolOutput):
    reference: str
    sheet: str
    units_written: int
    fields: Annotated[dict[str, str], Field(description="Read back from the file.")]
    checks: list[Check]
    evidence_path: str
    evidence_id: str
    revision: str
    changed: bool


@dataclass(frozen=True)
class _Unit:
    file: SheetFile
    symbol: PlacedSymbol

    def text(self, name: str) -> str:
        found = properties_named(self.symbol.node, name)
        return property_text(found[0]) if found else ""


def _find_units(hierarchy: Hierarchy, args: SelectionInput) -> tuple[list[_Unit], int]:
    """The units of the symbol, and how often the design uses it."""
    project = hierarchy.project_name
    found: dict[tuple[Path, str], _Unit] = {}
    seen: dict[tuple[str, int], tuple[Path, str]] = {}
    clash = False
    for use in hierarchy.instances:
        for symbol in read_symbols(use.root):
            if symbol.reference(project, use.uuid_path) != args.reference:
                continue
            key = (use.path, symbol.uuid)
            found[key] = _Unit(use.file, symbol)
            unit = symbol.instance_unit(project, use.uuid_path)
            # One component has one library symbol, and places each of its units once.
            clash |= seen.setdefault((symbol.lib_id, unit), key) != key
            clash |= any(lib_id != symbol.lib_id for lib_id, _ in seen)
    units = list(found.values())
    if not units:
        raise OkmError(
            ErrorKind.NOT_FOUND,
            f"The design has no symbol {args.reference}.",
            what="reference",
            name=args.reference,
        )
    if clash:
        raise OkmError(
            ErrorKind.AMBIGUOUS_TARGET,
            f"{args.reference} names several symbols.",
            reason="duplicate_reference",
            target=args.reference,
            candidates=[f"{u.symbol.uuid} in {u.file.path.name}" for u in units],
        )
    uses = max(len(hierarchy.uses(u.file.path)) for u in units)
    if uses > 1 and not args.allow_shared_sheet:
        raise OkmError(
            ErrorKind.AMBIGUOUS_TARGET,
            f"{args.reference} is on a sheet that the design uses {uses} times, and its fields "
            "are the same in each.",
            reason="shared_sheet",
            hint="Set allow_shared_sheet to change all of them.",
            target=args.reference,
            candidates=[i.sheet_path for u in units for i in hierarchy.uses(u.file.path)],
        )
    return units, uses


def _same(a: str, b: str) -> bool:
    return a.strip().casefold() == b.strip().casefold()


def _existing_numbers(units: list[_Unit], wanted: dict[str, str], part: Part) -> dict[str, str]:
    """Part-number fields on the symbol that hold something else than this part."""
    expected = {
        **dict.fromkeys(MPN_KEYS, part.mpn),
        **dict.fromkeys(LCSC_KEYS, part.lcsc),
        **dict.fromkeys(OTHER_SUPPLIER_KEYS, ""),
        **{normal_key(name): text for name, text in wanted.items()},
    }
    differ: dict[str, str] = {}
    for unit in units:
        for node in unit.symbol.node.find_all("property"):
            name, text = property_name(node), property_text(node)
            new = expected.get(normal_key(name))
            if new is None or text.strip().upper() in PLACEHOLDERS or _same(text, new):
                continue
            if new == part.lcsc and _same(f"C{text.strip()}", new):
                continue
            differ[name] = text
    return differ


def _checks(
    args: SelectionInput, units: list[_Unit], part: Part, needed: int, differ: dict[str, str]
) -> list[Check]:
    footprint = next((t for u in units if (t := u.text("Footprint").strip())), "")
    package = parse_package(footprint)
    if package:
        fit = check_package(package, part)
    else:
        why = f"{footprint} (not recognised)" if footprint else "no footprint"
        fit = Check(check="package", outcome="fail", expected=why, actual=part.package)
    checks = [check_exists(part.lcsc, part), check_stock(needed, part), fit]
    if args.check_value:
        value = parse_value(units[0].symbol.stored_value, footprint_unit(footprint))
        if value:
            checks.append(check_value(value, part))
    for name, given, known in (
        ("mpn", args.mpn, part.mpn),
        ("manufacturer", args.manufacturer, part.manufacturer),
    ):
        if given is not None:
            outcome = "pass" if _same(given, known) else "fail"
            checks.append(Check(check=name, outcome=outcome, expected=given, actual=known))
    checks.append(
        Check(
            check="existing_part_numbers",
            outcome="pass" if not differ or args.replace_existing else "fail",
            expected="replaceable" if args.replace_existing else "empty or the same part",
            actual=", ".join(f"{k}={v}" for k, v in differ.items()) or "no other numbers",
        )
    )
    return checks


def _require(checks: list[Check], reference: str) -> None:
    # A value that only one side states is no contradiction; an unproven package is.
    blocked = [
        c
        for c in checks
        if c.outcome == "fail" or (c.outcome == "unknown" and c.check == "package")
    ]
    if blocked:
        reasons = [
            {
                "code": CODES[c.check],
                "message": f"{c.check}: the symbol or request has {c.expected}, the part "
                f"{c.actual}."
                + (" One of them leaves out a detail." if c.outcome == "unknown" else ""),
                "items": [reference],
            }
            for c in blocked
        ]
        raise OkmError(
            ErrorKind.PLAN_BLOCKED,
            f"The part does not suit {reference}. Nothing was written.",
            reason=CODES[blocked[0].check],
            operation="set_part_selection",
            reasons=reasons,
        )


def _write(sheet: SheetEdit, symbol: PlacedSymbol, wanted: dict[str, str]) -> None:
    node = symbols_by_uuid(sheet.root)[symbol.uuid]
    for name, text in wanted.items():
        existing = properties_named(node, name)
        if len(existing) > 1:
            raise OkmError(
                ErrorKind.STALE_TARGET,
                f"The symbol has more than one {name} field. Nothing was written.",
                reason="ambiguous_symbol",
                target=symbol.uuid,
            )
        if not existing:
            at = (mm(symbol.at[0]), mm(symbol.at[1]), 0)
            added = new_property(name, text, at, sheet.info, hidden=True)
            node.insert_after(list(node.find_all("property"))[-1], added)
        elif property_text(existing[0]) != text:
            set_property_text(existing[0], text)


def _fields(symbol: Node, names: PropertyNames) -> dict[str, str]:
    return {
        name: property_text(found[0])
        for name in (names.mpn, names.manufacturer, names.lcsc)
        if (found := properties_named(symbol, name))
    }


@dataclass(frozen=True)
class _Plan:
    units: list[_Unit]
    checks: list[Check]
    evidence: Path
    record: dict[str, Any]


def _plan(args: SelectionInput, ctx: ToolContext, root: Path, design: DesignEdit) -> _Plan:
    number = normalise_lcsc(args.lcsc)
    hierarchy = walk_hierarchy(root, allowed_roots=ctx.settings.allowed_roots)
    warn_partial(hierarchy, ctx)
    units, uses = _find_units(hierarchy, args)
    first = units[0]
    if args.expected_revision not in (None, first.file.revision):
        raise OkmError(
            ErrorKind.CONFLICT,
            f"{first.file.path.name} changed since it was read.",
            reason="revision_mismatch",
            paths=[str(first.file.path)],
            expected_revision=args.expected_revision,
            current_revision=first.file.revision,
        )
    with open_catalogue(ctx.settings.jlcpcb_catalogue) as catalogue:
        part = catalogue.get(number)
        if part is None:
            raise part_not_found(f"C{number}")
        snapshot = {
            "source": catalogue.meta.get("source"),
            "snapshot_observed_at": catalogue.observed_at,
        }
    names = args.property_names
    wanted = {names.mpn: part.mpn, names.manufacturer: part.manufacturer, names.lcsc: part.lcsc}
    wanted = {name: text for name, text in wanted.items() if text}
    differ = _existing_numbers(units, wanted, part)
    needed = args.quantity or uses
    checks = _checks(args, units, part, needed, differ)
    _require(checks, args.reference)
    project_dir = (hierarchy.project_file or hierarchy.root.path).parent
    evidence = evidence_path(project_dir, ctx.settings)
    read_evidence(evidence)
    if not args.record_only:
        if left := differ.keys() - wanted.keys():
            ctx.warn(
                "other_part_numbers_kept",
                f"These fields still hold other part numbers: {', '.join(sorted(left))}.",
            )
        for unit in units:
            _write(design.sheet(unit.file.path, unit.file.revision), unit.symbol, wanted)
    record = {
        "id": new_uuid(),
        "recorded_at": datetime.now(UTC).isoformat(timespec="seconds"),
        "reference": args.reference,
        "symbol_uuid": first.symbol.uuid,
        "sheet": Path(os.path.relpath(first.file.path, project_dir)).as_posix(),
        "lib_id": first.symbol.lib_id,
        "footprint": first.text("Footprint"),
        "part": {
            "lcsc": part.lcsc,
            "mpn": part.mpn,
            "manufacturer": part.manufacturer,
            "package": part.package,
            "library_tier": part.library_tier,
            "unit_price": part.unit_price,
            "stock": part.stock,
        },
        "catalogue": snapshot,
        "quantity": needed,
        "checks": [c.model_dump() for c in checks],
        "fields_written": not args.record_only,
        "note": args.note,
        "tool": "set_part_selection",
    }
    return _Plan(units, checks, evidence, record)


async def set_part_selection(args: SelectionInput, ctx: ToolContext) -> SelectionOutput:
    root = sheet_path(ctx, args.schematic)
    result = await edit_design(ctx, partial(_plan, args, ctx, root))
    plan = result.value
    try:
        await anyio.to_thread.run_sync(append_evidence, plan.evidence, plan.record, ctx.settings)
    except (OkmError, OSError) as exc:
        if not result.changed:
            raise
        raise OkmError(
            ErrorKind.OUTCOME_UNCERTAIN,
            "The fields were written, but the evidence could not be recorded.",
            reason="evidence_not_recorded",
            hint="Correct the cause, then call again with record_only.",
            operation="set_part_selection",
            retry_safe=False,
            paths=[str(plan.evidence)],
        ) from exc
    first = plan.units[0]
    sheet = result.changed.get(first.file.path, first.file)
    return SelectionOutput(
        reference=args.reference,
        sheet=str(sheet.path),
        units_written=0 if args.record_only else len(plan.units),
        fields=_fields(symbols_by_uuid(sheet.root)[first.symbol.uuid], args.property_names),
        checks=plan.checks,
        evidence_path=str(plan.evidence),
        evidence_id=plan.record["id"],
        revision=sheet.revision,
        changed=bool(result.changed),
    )
