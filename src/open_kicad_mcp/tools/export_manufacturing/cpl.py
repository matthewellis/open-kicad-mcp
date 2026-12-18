# SPDX-License-Identifier: Apache-2.0
"""JLCPCB placement files, their correction policy, and the BOM cross-check (A-EXP-12, -13)."""

from __future__ import annotations

import csv
import io
import json
import math
import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

from open_kicad_mcp.errors import ErrorKind, OkmError
from open_kicad_mcp.kicad.netlist import natural_key

MAX_POLICY_BYTES = 1 << 20
Match = Literal["designator_override", "project_footprint_rule", "built_in_footprint_rule"]


@dataclass(frozen=True)
class Rule:
    rule_id: str
    rotate_deg: float
    shift_x_mm: float
    shift_y_mm: float
    designator: str | None = None
    footprint_starts_with: str | None = None


@dataclass(frozen=True)
class Policy:
    id: str
    origin: Literal["built_in", "project"]
    path: str | None
    by_designator: tuple[Rule, ...] = ()
    by_footprint: tuple[Rule, ...] = ()


#: Built-in rules, version 1: observed differences between KiCad 10 and the JLCPCB preview.
BUILT_IN = Policy(
    id="okm.builtin.v1",
    origin="built_in",
    path=None,
    by_footprint=(
        Rule("builtin.soic8", 270, 0, 0, footprint_starts_with="SOIC-8_3.9x4.9mm_P1.27mm"),
        Rule(
            "builtin.hro_typec_31_m_12",
            180,
            0,
            0,
            footprint_starts_with="USB_C_Receptacle_HRO_TYPE-C-31-M-12",
        ),
    ),
)


# The policy file --------------------------------------------------------------------------------


def _bad(pointer: str, message: str) -> OkmError:
    return OkmError(
        ErrorKind.INVALID_ARGUMENT,
        f"The CPL correction policy is invalid at {pointer or '/'}: {message}",
        field="cpl_corrections",
        reason=f"{pointer or '/'}: {message}",
        pointer=pointer or "/",
    )


def _no_duplicates(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    seen: dict[str, Any] = {}
    for key, value in pairs:
        if key in seen:
            raise ValueError(f"duplicate key {key!r}")
        seen[key] = value
    return seen


def _finite(text: str) -> float:
    number = float(text)
    if not math.isfinite(number):
        raise ValueError(f"the number {text} is not finite")
    return number


def _number(entry: Mapping[str, Any], key: str, pointer: str) -> float:
    value = entry.get(key)
    if isinstance(value, bool) or not isinstance(value, int | float):
        raise _bad(f"{pointer}/{key}", "a finite number is required")
    if not math.isfinite(value):
        raise _bad(f"{pointer}/{key}", "the number is not finite")
    return float(value)


def _text(entry: Mapping[str, Any], key: str, pointer: str) -> str:
    value = entry.get(key)
    if not isinstance(value, str) or not value.strip():
        raise _bad(f"{pointer}/{key}", "a non-empty string is required")
    return value


def _keys(entry: Any, allowed: set[str], pointer: str) -> Mapping[str, Any]:
    if not isinstance(entry, dict):
        raise _bad(pointer, "an object is required")
    for key in entry:  # pyright: ignore[reportUnknownVariableType]
        if key not in allowed:
            raise _bad(f"{pointer}/{_escape(str(key))}", "unknown key")  # pyright: ignore[reportUnknownArgumentType]
    return entry  # pyright: ignore[reportUnknownVariableType]


def _escape(key: str) -> str:
    return key.replace("~", "~0").replace("/", "~1")


def read_policy(path: Path) -> Policy:
    """Parse an OKM correction policy, version 1. The first violation is the error."""
    try:
        if path.stat().st_size > MAX_POLICY_BYTES:
            raise _bad("", "the file is larger than 1 MiB")
        text = path.read_text("utf-8")
    except OSError as exc:
        raise OkmError(
            ErrorKind.NOT_FOUND, f"Cannot read {path}: {exc.strerror}", field="cpl_corrections"
        ) from exc
    try:
        data = json.loads(
            text,
            object_pairs_hook=_no_duplicates,
            parse_float=_finite,
            parse_constant=_finite,
        )
    except ValueError as exc:
        raise _bad("", str(exc)) from exc
    top = _keys(data, {"okm_cpl_corrections", "id", "source", "by_designator", "by_footprint"}, "")
    version = top.get("okm_cpl_corrections")
    if isinstance(version, bool) or version != 1:
        raise _bad("/okm_cpl_corrections", "must be 1")
    policy_id = _text(top, "id", "")
    _text(top, "source", "")
    rule_ids: set[str] = set()
    designators: set[str] = set()
    lists: dict[str, list[Rule]] = {"by_designator": [], "by_footprint": []}
    for name, key in (("by_designator", "designator"), ("by_footprint", "footprint_starts_with")):
        entries = top.get(name, [])
        if not isinstance(entries, list):
            raise _bad(f"/{name}", "an array is required")
        for index, raw in enumerate(entries):  # pyright: ignore[reportUnknownVariableType, reportUnknownArgumentType]
            pointer = f"/{name}/{index}"
            allowed = {"rule_id", key, "rotate_deg", "shift_x_mm", "shift_y_mm"}
            entry = _keys(raw, allowed, pointer)
            rule_id = _text(entry, "rule_id", pointer)
            if rule_id in rule_ids:
                raise _bad(f"{pointer}/rule_id", f"the rule_id {rule_id!r} is used twice")
            rule_ids.add(rule_id)
            target = _text(entry, key, pointer)
            if key == "designator":
                if target in designators:
                    raise _bad(f"{pointer}/designator", f"{target} has two rules")
                designators.add(target)
            rule = Rule(
                rule_id,
                _number(entry, "rotate_deg", pointer),
                _number(entry, "shift_x_mm", pointer),
                _number(entry, "shift_y_mm", pointer),
                designator=target if key == "designator" else None,
                footprint_starts_with=target if key != "designator" else None,
            )
            lists[name].append(rule)
    return Policy(
        id=policy_id,
        origin="project",
        path=str(path),
        by_designator=tuple(lists["by_designator"]),
        by_footprint=tuple(lists["by_footprint"]),
    )


# Rows -------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class Placement:
    """One part to place: board-frame anchor and centroid in mm (Y down), KiCad's rotation."""

    designator: str
    footprint: str
    bottom: bool
    rotation: float
    anchor: tuple[float, float]
    centroid: tuple[float, float]
    method: Literal["pad_bbox_union", "anchor_no_pads"]


@dataclass
class Applied:
    designator: str
    footprint: str
    match: Match
    rule_id: str
    rotation_before: float
    rotation_after: float
    x_before: float
    y_before: float
    x_after: float
    y_after: float


@dataclass
class Cpl:
    text: str
    rows: int
    applied: list[Applied] = field(default_factory=list[Applied])
    unmatched: list[str] = field(default_factory=list[str])


def _turn(value: float) -> float:
    turned = value % 360.0
    return 0.0 if math.isclose(turned, 360.0) or abs(turned) < 1e-9 else round(turned, 6)


def base_rotation(rotation: float, bottom: bool) -> float:
    return _turn(180.0 - rotation if bottom else rotation)


def corrected_rotation(rotation: float, bottom: bool, rotate: float) -> float:
    return _turn(180.0 - (rotation - rotate) if bottom else rotation + rotate)


def footprint_name(lib_id: str) -> str:
    return lib_id.rpartition(":")[2]


def _rule_for(part: Placement, policies: Sequence[Policy]) -> tuple[Match, Rule] | None:
    project = [p for p in policies if p.origin == "project"]
    for policy in project:
        for rule in policy.by_designator:
            if rule.designator == part.designator:
                return "designator_override", rule
    name = footprint_name(part.footprint)
    for policy in project:
        for rule in policy.by_footprint:
            if name.startswith(rule.footprint_starts_with or "\0"):
                return "project_footprint_rule", rule
    for policy in policies:
        if policy.origin == "built_in":
            for rule in policy.by_footprint:
                if name.startswith(rule.footprint_starts_with or "\0"):
                    return "built_in_footprint_rule", rule
    return None


def _mm(value: float) -> str:
    text = f"{value:.6f}"
    return "0.000000" if text == "-0.000000" else text


def write_cpl(parts: Iterable[Placement], policies: Sequence[Policy]) -> Cpl:
    """Rows in natural designator order, in CPL axes: X right, Y up (A-EXP-11 step 7)."""
    ordered = sorted(parts, key=lambda p: natural_key(p.designator))
    names = [p.designator for p in ordered]
    if not ordered:
        raise OkmError(
            ErrorKind.PLAN_BLOCKED,
            "No part is to be placed, so the CPL would be empty.",
            reasons=["empty_cpl"],
        )
    if len(set(names)) != len(names):
        twice = sorted({n for n in names if names.count(n) > 1}, key=natural_key)
        raise OkmError(
            ErrorKind.PLAN_BLOCKED,
            "Two parts to place have the same designator: " + ", ".join(twice),
            reasons=["duplicate_designators"],
            designators=twice,
        )
    out = io.StringIO()
    writer = csv.writer(out, lineterminator="\n")
    writer.writerow(["Designator", "Mid X", "Mid Y", "Layer", "Rotation"])
    cpl = Cpl("", len(ordered))
    for part in ordered:
        x, y = part.centroid[0], -part.centroid[1]
        rotation = base_rotation(part.rotation, part.bottom)
        found = _rule_for(part, policies)
        if found is None:
            cpl.unmatched.append(part.designator)
        else:
            match, rule = found
            after = corrected_rotation(part.rotation, part.bottom, rule.rotate_deg)
            new_x, new_y = x + rule.shift_x_mm, y + rule.shift_y_mm
            cpl.applied.append(
                Applied(
                    part.designator,
                    part.footprint,
                    match,
                    rule.rule_id,
                    rotation,
                    after,
                    round(x, 6),
                    round(y, 6),
                    round(new_x, 6),
                    round(new_y, 6),
                )
            )
            rotation, x, y = after, new_x, new_y
        layer = "bottom" if part.bottom else "top"
        writer.writerow([part.designator, _mm(x), _mm(y), layer, f"{rotation:g}"])
    cpl.text = out.getvalue()
    return cpl


def check_cpl(text: str) -> list[str]:
    """The designators of a CPL, after the checks that refuse a broken one."""
    rows = list(csv.reader(io.StringIO(text)))
    if not rows or rows[0] != ["Designator", "Mid X", "Mid Y", "Layer", "Rotation"]:
        raise ValueError("the CPL header is wrong")
    names: list[str] = []
    for row in rows[1:]:
        designator, x, y, layer, rotation = row
        for number in (x, y, rotation):
            if not math.isfinite(float(number)):
                raise ValueError(f"{designator}: a number is not finite")
        if layer not in ("top", "bottom"):
            raise ValueError(f"{designator}: invalid side {layer!r}")
        names.append(designator)
    if not names or len(set(names)) != len(names):
        raise ValueError("the CPL has no rows or a repeated designator")
    return names


# The BOM and placement cross-check (A-EXP-13) ----------------------------------------------------

_RANGE = re.compile(r"^[A-Za-z_#]+\d+\s*[-–]\s*[A-Za-z_#]*\d+$")
DESIGNATOR_COLUMNS = ("Designator", "Reference", "References", "Refs", "Ref")


@dataclass
class DesignatorCheck:
    bom_only: list[str]
    placement_only_excluded_from_bom: list[str]
    matched: int


def bom_designators(text: str, label: str | None, delimiter: str) -> tuple[list[str], int]:
    """Every designator of a CSV BOM, and its row count. Refuses ranges, blanks and repeats."""
    rows = [r for r in csv.reader(io.StringIO(text.lstrip("﻿"))) if r]
    if not rows:
        raise _blocked(["bom_empty"], "The BOM is empty.")
    header = rows[0]
    wanted = ([label] if label else []) + list(DESIGNATOR_COLUMNS)
    column = next((header.index(n) for n in wanted if n in header), None)
    if column is None:
        raise _blocked(["bom_no_designator_column"], "The BOM has no designator column.")
    found: list[str] = []
    problems: list[str] = []
    for row in rows[1:]:
        cell = row[column] if column < len(row) else ""
        for item in cell.split(delimiter or ","):
            name = item.strip()
            if not name:
                problems.append("bom_empty_designator")
            elif _RANGE.match(name):
                problems.append(f"bom_range:{name}")
            else:
                found.append(name)
    twice = sorted({n for n in found if found.count(n) > 1}, key=natural_key)
    problems += [f"bom_duplicate:{n}" for n in twice]
    if problems:
        raise _blocked(sorted(set(problems)), "The BOM cannot be checked against the placement.")
    return found, len(rows) - 1


def cross_check(
    bom: Sequence[str], placed: Sequence[str], excluded_from_bom: set[str]
) -> DesignatorCheck:
    bom_set, placed_set = set(bom), set(placed)
    bom_only = sorted(bom_set - placed_set, key=natural_key)
    extra = sorted(placed_set - bom_set, key=natural_key)
    allowed = [d for d in extra if d in excluded_from_bom]
    refused = [d for d in extra if d not in excluded_from_bom]
    if bom_only or refused:
        raise OkmError(
            ErrorKind.PLAN_BLOCKED,
            "The BOM and the placement file list different parts. "
            + (f"Bought but never placed: {', '.join(bom_only)}. " if bom_only else "")
            + (f"Placed but not in the BOM: {', '.join(refused)}." if refused else ""),
            reasons=[f"bom_only:{d}" for d in bom_only] + [f"placement_only:{d}" for d in refused],
            bom_only=bom_only,
            placement_only=refused,
        )
    return DesignatorCheck([], allowed, len(bom_set & placed_set))


def _blocked(reasons: list[str], message: str) -> OkmError:
    return OkmError(ErrorKind.PLAN_BLOCKED, message, reasons=reasons)
