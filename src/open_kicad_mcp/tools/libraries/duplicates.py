# SPDX-License-Identifier: Apache-2.0
"""Duplicate symbols in one library, and how often each is placed (A-LIB-12)."""

from __future__ import annotations

import hashlib
import os
import re
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from typing import Annotated, Literal

from pydantic import Field

from open_kicad_mcp.errors import OkmError
from open_kicad_mcp.kicad.libraries import (
    MPN_KEYS,
    PLACEHOLDERS,
    SUPPLIER_KEYS,
    Kind,
    Libraries,
    Symbol,
    SymbolLibrary,
    first_property,
    load_symbols,
)
from open_kicad_mcp.kicad.sexpr import Node, parse_file
from open_kicad_mcp.server import ToolContext
from open_kicad_mcp.settings import resolve_path
from open_kicad_mcp.toolsets import Record, ToolInput, ToolOutput

from .common import ProjectPath, SymbolLibraryArg, library_tool, locate, same_path

Strategy = Literal["mpn", "supplier", "value_footprint", "graphics", "name"]
MAX_STEPS = 100_000


class FindDuplicatesInput(ToolInput):
    library: SymbolLibraryArg
    project: ProjectPath = None
    match_by: Annotated[
        list[Strategy], Field(min_length=1, description="What makes two symbols the same part.")
    ] = ["mpn", "value_footprint"]
    schematics: Annotated[
        list[str] | None,
        Field(description="Schematics, or directories of them, in which to count placements."),
    ] = None
    library_nicknames: Annotated[
        list[str] | None,
        Field(description="Nicknames that mean this library in those schematics."),
    ] = None
    min_group_size: Annotated[int, Field(description="Values below 2 count as 2.")] = 2
    ignore_case: bool = True


class Evidence(Record):
    strategy: Strategy
    key: str
    members: list[str]


class Member(Record):
    name: str
    value: str
    footprint: str
    datasheet: str
    description: str
    mpn: str
    mpn_property: str | None
    extends: str | None
    pin_count: int
    usage_count: int
    used_in: list[str]


class DuplicateGroup(Record):
    size: int
    matched_by: list[Strategy]
    evidence: list[Evidence]
    suggested_keep: str
    keep_reason: Literal["only_one_in_use", "most_used", "none_used_most_complete"]
    unused_members: list[str]
    members: list[Member]


class FindDuplicatesOutput(ToolOutput):
    library: str
    symbol_count: int
    sheets_scanned: list[str]
    missing_paths: list[str]
    library_nicknames: list[str]
    nicknames_seen: list[str]
    sheet_instances: dict[str, int]
    match_by: list[Strategy]
    group_count: int
    duplicate_symbol_count: int
    groups: list[DuplicateGroup]


# Keys


def _placeholder(text: str) -> bool:
    return text.strip().upper() in PLACEHOLDERS


def _text_key(library: SymbolLibrary, name: str, strategy: Strategy) -> str | None:
    if strategy == "name":
        return re.sub(r"[\s_-]", "", name) or None
    if strategy == "value_footprint":
        fields = library.fields(name)
        if _placeholder(fields.value) or _placeholder(fields.footprint):
            return None
        return f"{fields.value} @ {fields.footprint}"
    keys = MPN_KEYS if strategy == "mpn" else SUPPLIER_KEYS
    found = first_property(library.properties(name), keys)
    return found[1] if found else None


def _tokens(node: Node) -> str:
    parts = [_tokens(child) if isinstance(child, Node) else child.raw for child in node.children]
    return f"({' '.join(parts)})"


def _fingerprint(symbol: Symbol) -> str | None:
    """A hash of the units, the same for identical bodies under different names."""
    blocks: list[str] = []
    for node in symbol.nodes[0].find_all("symbol"):
        unit = (node.get(0) or "").removeprefix(symbol.name)
        body = [c for c in node.children[2:] if isinstance(c, Node)]
        blocks.append(unit + "".join(map(_tokens, body)))
    return hashlib.sha256("\n".join(sorted(blocks)).encode()).hexdigest()[:16] if blocks else None


def _group(
    library: SymbolLibrary, args: FindDuplicatesInput
) -> tuple[list[list[str]], list[Evidence]]:
    """Symbols joined by every shared key, and the keys they share."""
    evidence: list[Evidence] = []
    parent = {name: name for name in library.names}

    def find(name: str) -> str:
        while parent[name] != name:
            parent[name] = name = parent[parent[name]]
        return name

    for strategy in dict.fromkeys(args.match_by):
        buckets: dict[str, list[str]] = {}
        if strategy == "graphics":
            own = [name for name in library.names if library.extends(name) is None]
            keys = {name: _fingerprint(s) for name, s in library.symbols(own).items()}
        else:
            keys = {name: _text_key(library, name, strategy) for name in library.names}
        for name, key in keys.items():
            if key is not None:
                exact = strategy == "graphics" or not args.ignore_case
                buckets.setdefault(key if exact else key.upper(), []).append(name)
        for key, members in buckets.items():
            if len(members) >= max(2, args.min_group_size):
                evidence.append(Evidence(strategy=strategy, key=key, members=members))
                for other in members[1:]:
                    parent[find(other)] = find(members[0])
    groups: dict[str, list[str]] = {}
    for name in library.names:
        groups.setdefault(find(name), []).append(name)
    return [sorted(members) for members in groups.values() if len(members) > 1], evidence


# Usage


@dataclass
class _Sheet:
    lib_ids: Counter[str] = field(default_factory=Counter[str])
    children: Counter[Path] = field(default_factory=Counter[Path])


@dataclass
class _Usage:
    sheets: dict[Path, _Sheet] = field(default_factory=dict[Path, _Sheet])
    missing: list[str] = field(default_factory=list[str])
    instances: dict[Path, int] = field(default_factory=dict[Path, int])
    counts: Counter[str] = field(default_factory=Counter[str])
    used_in: dict[str, list[str]] = field(default_factory=dict[str, list[str]])
    nicknames_seen: set[str] = field(default_factory=set[str])


def _schematic_files(folder: Path) -> list[Path]:
    """Schematics below a folder, without autosaves, dot-directories and KiCad's backups."""
    found: list[Path] = []
    for parent, folders, files in os.walk(folder):
        folders[:] = sorted(
            f for f in folders if not f.startswith(".") and not f.endswith("-backups")
        )
        found += [
            Path(parent, name)
            for name in sorted(files)
            if name.endswith(".kicad_sch") and not name.startswith(("_autosave", "~", "."))
        ]
    return found


def _read_sheets(raw_paths: list[str], ctx: ToolContext, libs: Libraries) -> _Usage:
    usage = _Usage()
    files: list[Path] = []
    for raw in raw_paths:
        # A path that is nowhere is reported, not refused, even outside the allowed roots.
        # os.path.isabs keeps its pre-3.13 meaning on Windows.
        if os.path.isabs(raw) and not os.path.lexists(raw):  # noqa: PTH117
            usage.missing.append(raw)
            continue
        path = resolve_path(raw, ctx.settings, base=libs.project_dir)
        if path.is_dir():
            files += _schematic_files(path)
        elif path.is_file():
            files.append(path)
        else:
            usage.missing.append(raw)
    for file in dict.fromkeys(Path(os.path.realpath(f)) for f in files):
        try:
            root = parse_file(file).root
        except OkmError as exc:
            ctx.warn("sheet_unreadable", f"{file.name}: {exc.message}")
            continue
        sheet = usage.sheets[file] = _Sheet()
        for placed in root.find_all("symbol"):
            if name := placed.value_of("lib_id"):
                sheet.lib_ids[name] += 1
        for block in root.find_all("sheet"):
            for prop in block.find_all("property"):
                if prop.get(0) in {"Sheetfile", "Sheet file"} and (target := prop.get(1)):
                    child = file.parent / target.replace("\\", "/")
                    sheet.children[Path(os.path.realpath(child))] += 1
    return usage


def _count_instances(sheets: dict[Path, _Sheet]) -> dict[Path, int]:
    """How many times each sheet occurs: its distinct paths from sheets nothing refers to."""
    referenced = {child for path, s in sheets.items() for child in s.children if child != path}
    counts = Counter[Path]()
    steps = 0
    stack: list[tuple[Path, tuple[Path, ...], int]] = [
        (path, (), 1) for path in sheets if path not in referenced
    ]
    while stack:
        path, above, times = stack.pop()
        steps += 1
        if steps > MAX_STEPS:
            return dict.fromkeys(sheets, 1)
        counts[path] += times
        for child, repeats in sheets[path].children.items():
            if child in sheets and child != path and child not in above:
                stack.append((child, (*above, path), times * repeats))
    return {path: counts[path] or 1 for path in sheets}


def _nicknames(
    args: FindDuplicatesInput, path: Path, nickname: str | None, usage: _Usage, libs: Libraries
) -> list[str]:
    if args.library_nicknames is not None:
        return list(dict.fromkeys(args.library_nicknames))
    names = {path.stem: None, nickname or path.stem: None}
    for folder in dict.fromkeys(sheet.parent for sheet in usage.sheets):
        beside = Libraries(libs.paths, folder, lambda code, message: None)
        if beside.project_table(Kind.SYMBOL) is None:
            continue
        for entry in beside.listing(Kind.SYMBOL, "project", strict=False):
            if entry.row.path is not None and same_path(entry.row.path, path):
                names[entry.nickname] = None
    return list(names)


def _count_usage(usage: _Usage, library: SymbolLibrary, nicknames: list[str]) -> set[str]:
    """Count placements; return nicknames of same-named symbols that were not counted."""
    accepted = {n.lower() for n in nicknames}
    ignored: set[str] = set()
    usage.instances = _count_instances(usage.sheets)
    for path, sheet in usage.sheets.items():
        for identifier, times in sheet.lib_ids.items():
            nickname, colon, name = identifier.rpartition(":")
            if colon:
                usage.nicknames_seen.add(nickname)
            if name not in library:
                continue
            if colon and nickname.lower() not in accepted:
                ignored.add(nickname)
                continue
            usage.counts[name] += times * usage.instances[path]
            usage.used_in.setdefault(name, []).append(str(path))
    return ignored


# Report


def _keep(members: list[Member]) -> tuple[str, str]:
    def rank(member: Member) -> tuple[int, int, int, list[int]]:
        filled = sum(
            not _placeholder(text) for text in (member.mpn, member.datasheet, member.description)
        )
        # Negated characters, so the alphabetically first name wins a tie.
        return member.usage_count, filled, -len(member.name), [-ord(c) for c in member.name]

    used = sum(member.usage_count > 0 for member in members)
    reason = {0: "none_used_most_complete", 1: "only_one_in_use"}.get(used, "most_used")
    return max(members, key=rank).name, reason


@library_tool
def find_duplicate_symbols(
    args: FindDuplicatesInput, ctx: ToolContext, libs: Libraries
) -> FindDuplicatesOutput:
    nickname, path = locate(args.library, Kind.SYMBOL, ctx, libs)
    library = load_symbols(path)
    usage = _read_sheets(args.schematics or [], ctx, libs)
    nicknames = _nicknames(args, path, nickname, usage, libs)
    ignored = _count_usage(usage, library, nicknames)
    if usage.missing:
        ctx.warn(
            "missing_paths",
            f"Not found: {', '.join(usage.missing)}. Usage counts are incomplete, so do not "
            "retire symbols on the strength of this report.",
        )
    unread = {c.name for s in usage.sheets.values() for c in s.children if c not in usage.sheets}
    if unread:
        ctx.warn(
            "sheets_not_scanned",
            f"Sheets in use but not scanned, so not counted: {', '.join(sorted(unread))}.",
        )
    if ignored:
        ctx.warn(
            "nickname_mismatch",
            f"Symbols with the same names are placed from {', '.join(sorted(ignored))}, which "
            "were not counted. If that is this library, pass `library_nicknames`.",
        )
    grouped, evidence = _group(library, args)
    parsed = library.symbols(name for members in grouped for name in members)
    groups: list[DuplicateGroup] = []
    for names in grouped:
        members: list[Member] = []
        for name in names:
            fields = library.fields(name)
            mpn = first_property(library.properties(name), MPN_KEYS)
            members.append(
                Member(
                    name=name,
                    value=fields.value,
                    footprint=fields.footprint,
                    datasheet=fields.datasheet,
                    description=fields.description,
                    mpn=mpn[1] if mpn else "",
                    mpn_property=mpn[0] if mpn else None,
                    extends=library.extends(name),
                    pin_count=len(parsed[name].pins()),
                    usage_count=usage.counts[name],
                    used_in=usage.used_in.get(name, []),
                )
            )
        shared = [e for e in evidence if e.members[0] in names]
        keep, reason = _keep(members)
        groups.append(
            DuplicateGroup.model_validate(
                {
                    "size": len(members),
                    "matched_by": list(dict.fromkeys(e.strategy for e in shared)),
                    "evidence": shared,
                    "suggested_keep": keep,
                    "keep_reason": reason,
                    "unused_members": [m.name for m in members if not m.usage_count],
                    "members": members,
                }
            )
        )
    groups.sort(key=lambda g: (-g.size, g.members[0].name))
    folder = os.path.commonpath([p.parent for p in usage.sheets]) if usage.sheets else ""
    return FindDuplicatesOutput(
        library=str(path),
        symbol_count=len(library),
        sheets_scanned=[str(sheet) for sheet in usage.sheets],
        missing_paths=usage.missing,
        library_nicknames=nicknames,
        nicknames_seen=sorted(usage.nicknames_seen),
        sheet_instances={
            Path(os.path.relpath(sheet, folder)).as_posix(): count
            for sheet, count in usage.instances.items()
            if count > 1
        },
        match_by=list(dict.fromkeys(args.match_by)),
        group_count=len(groups),
        duplicate_symbol_count=sum(g.size - 1 for g in groups),
        groups=groups,
    )
