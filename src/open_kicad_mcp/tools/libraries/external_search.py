# SPDX-License-Identifier: Apache-2.0
"""Searching database and HTTP libraries for ``search_symbols include_external`` (A-INV-LIB-09)."""

from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal
from urllib.parse import quote

from open_kicad_mcp.errors import OkmError
from open_kicad_mcp.kicad.json_file import read_json
from open_kicad_mcp.kicad.libraries import Library
from open_kicad_mcp.server import ToolContext

from .external import http_get_json, sqlite_file

ROWS_PER_TABLE = 200
MAX_CATEGORIES = 50


@dataclass(frozen=True)
class ExternalPart:
    """One part found in an external library, with its properties as a symbol would have them."""

    name: str
    properties: dict[str, str]
    source: Literal["database", "http"]


def _quoted(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def search_database(path: Path, query: str, ctx: ToolContext) -> Iterator[ExternalPart]:
    """Parts whose key, description, keywords or mapped fields contain ``query``."""
    data = read_json(path)
    source = data.get("source") if isinstance(data.get("source"), dict) else {}
    assert isinstance(source, dict)
    database = sqlite_file(str(source.get("connection_string") or ""), path.parent, ctx)  # pyright: ignore[reportUnknownMemberType, reportUnknownArgumentType]
    if database is None:
        ctx.warn(
            "odbc_driver_missing",
            f"{path.name}: only SQLite files can be searched; ODBC sources are skipped.",
        )
        return
    if not database.is_file():
        ctx.warn("library_missing", f"{database} does not exist.")
        return
    connection = sqlite3.connect(database.as_uri() + "?mode=ro", uri=True, timeout=2)
    try:
        for library in data.get("libraries", []):
            if isinstance(library, dict):
                yield from _search_table(connection, library, query, path, ctx)  # pyright: ignore[reportUnknownArgumentType]
    finally:
        connection.close()


def _search_table(
    connection: sqlite3.Connection,
    library: dict[str, Any],
    query: str,
    path: Path,
    ctx: ToolContext,
) -> Iterator[ExternalPart]:
    key = str(library.get("key", ""))
    properties = library.get("properties") if isinstance(library.get("properties"), dict) else {}
    assert isinstance(properties, dict)
    fields = [f for f in library.get("fields", []) if isinstance(f, dict)]
    mapped: dict[str, str] = {str(f.get("name")): str(f.get("column")) for f in fields}  # pyright: ignore[reportUnknownMemberType, reportUnknownArgumentType, reportUnknownVariableType]
    for name in ("description", "keywords"):
        if isinstance(column := properties.get(name), str):  # pyright: ignore[reportUnknownMemberType]
            mapped[name] = column
    columns = list(dict.fromkeys([key, *mapped.values()]))
    where = " OR ".join(f"{_quoted(c)} LIKE ? ESCAPE '\\'" for c in columns)
    escaped = query.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    sql = f"SELECT * FROM {_quoted(str(library.get('table', '')))} WHERE {where} LIMIT ?"
    try:
        cursor = connection.execute(sql, [f"%{escaped}%"] * len(columns) + [ROWS_PER_TABLE])
        names = [d[0] for d in cursor.description]
        rows = cursor.fetchall()
    except sqlite3.Error as exc:
        ctx.warn("external_library_failed", f"{path.name}: {library.get('name')}: {exc}")
        return
    for row in rows:
        record = {n: "" if v is None else str(v) for n, v in zip(names, row, strict=True)}
        found: dict[str, str] = {
            label: record.get(column, "")
            for label, column in mapped.items()
            if label not in ("description", "keywords")
        }
        found.setdefault("Value", record.get(key, ""))
        found["Description"] = record.get(mapped.get("description", ""), "")
        found["ki_keywords"] = record.get(mapped.get("keywords", ""), "")
        if isinstance(footprints := library.get("footprints"), str):
            found["Footprint"] = record.get(footprints, "")
        yield ExternalPart(record.get(key, ""), found, "database")


def search_http(path: Path, query: str, ctx: ToolContext) -> Iterator[ExternalPart]:
    """Parts of every category whose name or description contains ``query``."""
    data = read_json(path)
    source = data.get("source")
    if not isinstance(source, dict):
        return
    try:
        categories = http_get_json(source, "categories.json", ctx)  # pyright: ignore[reportUnknownArgumentType]
        if not isinstance(categories, list):
            return
        for category in categories[:MAX_CATEGORIES]:  # pyright: ignore[reportUnknownVariableType]
            if not isinstance(category, dict) or "id" not in category:
                continue
            ident = quote(str(category["id"]), safe="")  # pyright: ignore[reportUnknownArgumentType]
            parts = http_get_json(source, f"parts/category/{ident}.json", ctx)  # pyright: ignore[reportUnknownArgumentType]
            for part in parts if isinstance(parts, list) else []:  # pyright: ignore[reportUnknownVariableType]
                if not isinstance(part, dict):
                    continue
                name = str(part.get("name", part.get("id", "")))  # pyright: ignore[reportUnknownMemberType, reportUnknownArgumentType]
                description = str(part.get("description", ""))  # pyright: ignore[reportUnknownMemberType, reportUnknownArgumentType]
                if query in name.lower() or query in description.lower():
                    properties = {"Value": name, "Description": description}
                    properties["CATEGORY"] = str(category.get("name", ""))  # pyright: ignore[reportUnknownMemberType, reportUnknownArgumentType]
                    yield ExternalPart(name, properties, "http")
    except OkmError as exc:
        ctx.warn("external_library_failed", f"{path.name}: {exc.message}")


def search_external(entry: Library, query: str, ctx: ToolContext) -> Iterator[ExternalPart]:
    http = entry.row.type.lower() == "http"
    if http and "http_libraries" not in ctx.settings.providers:
        ctx.warn(
            "provider_disabled",
            f"{entry.nickname}: searching HTTP libraries needs OKM_ENABLE_HTTP_LIBRARIES=1.",
        )
        return
    path = entry.row.path
    if path is None or not path.is_file():
        ctx.warn("library_missing", f"{entry.nickname}: the definition file is missing.")
        return
    yield from (search_http if http else search_database)(path, query, ctx)
