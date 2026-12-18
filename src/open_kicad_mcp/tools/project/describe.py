# SPDX-License-Identifier: Apache-2.0
"""Reads project facts from saved files: headers, hierarchy, title blocks and counts."""

from __future__ import annotations

import json
from collections import Counter, deque
from collections.abc import Callable
from dataclasses import dataclass, field
from graphlib import CycleError, TopologicalSorter
from pathlib import Path
from typing import Any, cast

from open_kicad_mcp.errors import ErrorKind, OkmError
from open_kicad_mcp.handles import file_revision
from open_kicad_mcp.kicad import formats
from open_kicad_mcp.kicad.safety import kicad_lock_path
from open_kicad_mcp.kicad.sexpr import Node, parse
from open_kicad_mcp.settings import Settings, resolve_path

Json = dict[str, Any]
Warn = Callable[[str, str], None]


def locked(path: Path) -> bool:
    lock = kicad_lock_path(path)
    return lock.exists() or lock.is_symlink()


def load_project_json(path: Path) -> Json:
    try:
        data: Any = json.loads(path.read_bytes().decode("utf-8-sig"))
    except (ValueError, RecursionError) as exc:
        raise OkmError(
            ErrorKind.INVALID_ARGUMENT,
            "The project file is not valid JSON.",
            reason=f"malformed_project_file: {exc}",
            path=str(path),
        ) from exc
    if not isinstance(data, dict):
        raise OkmError(
            ErrorKind.INVALID_ARGUMENT,
            "The project file does not hold a JSON object.",
            reason="malformed_project_file: not an object",
            path=str(path),
        )
    return cast(Json, data)


def json_object(data: Json, key: str) -> Json:
    value = data.get(key)
    return cast(Json, value) if isinstance(value, dict) else {}


def describe_file(path: Path, warn: Warn) -> Json:
    """Facts about one file. A file that cannot be understood is a warning, not a failure."""
    facts: Json = {
        "path": str(path),
        "exists": False,
        "revision": None,
        "size_bytes": None,
        "modified_ms": None,
        "format_version": None,
        "generator": None,
        "generator_version": None,
        "kicad_major": None,
        "newer_than_supported": False,
        "lock_present": locked(path),
    }
    try:
        stat = path.stat()
        data = path.read_bytes()
    except FileNotFoundError:
        return facts
    except OSError as exc:
        warn("file_unreadable", f"{path.name}: {exc.strerror}")
        return {**facts, "exists": True}
    facts.update(
        exists=True,
        revision=file_revision(data),
        size_bytes=len(data),
        modified_ms=stat.st_mtime_ns // 1_000_000,
    )
    if path.suffix == ".kicad_dru":
        return facts
    try:
        if path.suffix in {".kicad_pro", ".kicad_prl"}:
            meta = json_object(load_project_json(path), "meta")
            facts["format_version"] = meta.get("version")
        else:
            info = formats.inspect(data, path=path)
            facts.update(
                format_version=info.version,
                generator=info.generator,
                generator_version=info.generator_version,
                kicad_major=info.major,
                newer_than_supported=info.newer_than_known,
            )
    except OkmError as exc:
        warn("file_not_understood", f"{path.name}: {exc.message}")
    return facts


@dataclass
class Sheet:
    path: Path
    root: Node | None
    references: Counter[Path] = field(default_factory=Counter[Path])
    instances: int = 0


def sheet_property(sheet: Node, *names: str) -> str | None:
    for prop in sheet.find_all("property"):
        if prop.get(0) in names:
            return prop.get(1)
    return None


def walk_sheets(root: Path, settings: Settings, warn: Warn) -> list[Sheet]:
    """Every schematic file reachable from ``root``, breadth first, with its instance count."""
    sheets: dict[Path, Sheet] = {}
    queue = deque([root])
    while queue:
        path = queue.popleft()
        if path in sheets:
            continue
        sheet = sheets[path] = Sheet(path, None)
        try:
            sheet.root = parse(path.read_bytes(), path=path).root
        except FileNotFoundError:
            continue
        except OSError as exc:
            warn("file_unreadable", f"{path.name}: {exc.strerror}")
            continue
        except OkmError as exc:
            warn("parse_failed", f"{path.name}: {exc.message}")
            continue
        for block in sheet.root.find_all("sheet"):
            name = sheet_property(block, "Sheetfile", "Sheet file")
            if not name:
                warn("sheet_without_file", f"A sheet in {path.name} names no file.")
                continue
            try:
                child = resolve_path(name.replace("\\", "/"), settings, base=path.parent)
            except OkmError:
                warn("sheet_path_not_allowed", f"{name} is outside the allowed roots.")
                continue
            sheet.references[child] += 1
            queue.append(child)
    parents: dict[Path, set[Path]] = {path: set() for path in sheets}
    for sheet in sheets.values():
        for child in sheet.references:
            parents[child].add(sheet.path)
    sheets[root].instances = 1
    try:
        for path in TopologicalSorter(parents).static_order():
            for parent in parents[path]:
                sheets[path].instances += sheets[parent].instances * sheets[parent].references[path]
    except CycleError:
        warn("sheet_cycle", "A sheet contains itself, so instance counts are direct references.")
        for path, sheet in sheets.items():
            direct = sum(other.references[path] for other in sheets.values())
            sheet.instances = direct + (path == root)
    return list(sheets.values())


def title_block(root: Node) -> Json:
    block = root.find("title_block")
    comments = [""] * 9
    if block is not None:
        for comment in block.find_all("comment"):
            number = comment.get(0) or ""
            if number.isdigit() and 1 <= int(number) <= 9:
                comments[int(number) - 1] = comment.get(1) or ""

    def text(head: str) -> str:
        return (block.value_of(head) if block is not None else None) or ""

    return {
        "title": text("title"),
        "date": text("date"),
        "revision": text("rev"),
        "company": text("company"),
        "comments": comments,
    }


def count_nets(root: Node) -> int:
    """Named nets: from the net table when there is one, else from the items that use them."""
    if any(True for _ in root.find_all("net")):
        return sum(1 for net in root.find_all("net") if net.get(1))
    return len({net.get(0) for net in root.walk() if net.head == "net" and net.get(0)})
