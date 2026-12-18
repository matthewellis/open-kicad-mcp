# SPDX-License-Identifier: Apache-2.0
"""Database (.kicad_dbl) and HTTP (.kicad_httplib) library definitions (A-INV-LIB-09)."""

from __future__ import annotations

import json
import os
import re
import sqlite3
from pathlib import Path
from typing import Annotated, Any, Literal

import anyio.from_thread
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from open_kicad_mcp.errors import ErrorKind, OkmError
from open_kicad_mcp.kicad.json_file import dump_json, parse_json
from open_kicad_mcp.kicad.libraries import Kind, Libraries
from open_kicad_mcp.kicad.library_edit import check_revision
from open_kicad_mcp.kicad.safety import FileChange, file_revision
from open_kicad_mcp.kicad.sexpr import read_bytes
from open_kicad_mcp.providers.gate import require_provider
from open_kicad_mcp.providers.http import HttpClient, check_url
from open_kicad_mcp.server import ToolContext
from open_kicad_mcp.settings import resolve_path
from open_kicad_mcp.toolsets import Record, ToolInput, ToolOutput, ToolSpec

from .authoring import ExpectedRevision, commit
from .authoring_tables import RegisterSymbolLibraryInput, Scope, _register
from .common import library_tool, project_directory

SUFFIX = {"database": ".kicad_dbl", "http": ".kicad_httplib"}
ROW_TYPE: dict[str, Literal["Database", "HTTP"]] = {"database": "Database", "http": "HTTP"}
ENV_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
#: A password inside an ODBC connection string, unless it is a ${VARIABLE}.
INLINE_PASSWORD = re.compile(r"(?i)(?:^|;)\s*(?:pwd|password)\s*=\s*(?!\$\{)[^;\s]")
SQLITE_SUFFIXES = (".db", ".sqlite", ".sqlite3")
MAX_TEST_TABLES = 200
MAX_CATEGORIES_BYTES = 4 << 20


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class DbField(_Strict):
    column: str
    name: str
    visible_on_add: bool | None = None
    visible_in_chooser: bool | None = None
    show_name: bool | None = None
    inherit_properties: bool | None = None


class DbProperties(_Strict):
    description: str | None = None
    footprint_filters: str | None = None
    keywords: str | None = None
    exclude_from_bom: str | None = None
    exclude_from_board: str | None = None
    exclude_from_sim: str | None = None


class DbLibrary(_Strict):
    name: str
    table: str
    key: str
    symbols: str | None = None
    footprints: str | None = None
    fields: list[DbField] | None = None
    properties: DbProperties | None = None


class DbSource(_Strict):
    type: Literal["odbc"] = "odbc"
    dsn: str | None = None
    connection_string: str | None = None
    username_env: str | None = None
    password_env: str | None = None
    timeout_seconds: int | None = Field(default=None, ge=1, le=600)
    # Refused: credentials are given only as names of environment variables.
    username: str | None = None
    password: str | None = None


class DbCache(_Strict):
    max_size: int | None = Field(default=None, ge=0)
    max_age: int | None = Field(default=None, ge=0)


class DatabaseConfig(_Strict):
    name: str | None = None
    description: str | None = None
    source: DbSource | None = None
    cache: DbCache | None = None
    libraries: list[DbLibrary] | None = None


class HttpSource(_Strict):
    type: Literal["REST_API"] = "REST_API"
    root_url: str | None = None
    api_version: str | None = None
    token_env: str | None = None
    timeout_parts_seconds: int | None = Field(default=None, ge=1, le=3600)
    timeout_categories_seconds: int | None = Field(default=None, ge=1, le=36000)
    token: str | None = None  # refused, as above


class HttpConfig(_Strict):
    name: str | None = None
    description: str | None = None
    source: HttpSource | None = None


class Registration(_Strict):
    nickname: str | None = None
    scope: Scope = "project"
    project: str | None = None


class ExternalLibraryInput(ToolInput):
    kind: Literal["database", "http"]
    path: Annotated[str, Field(description="The .kicad_dbl or .kicad_httplib file.")]
    action: Annotated[
        Literal["create", "update"],
        Field(description="update merges the given keys into the file; libraries by name."),
    ]
    config: Annotated[
        dict[str, Any],
        Field(
            description="Database: {name, description, source {type: odbc, dsn, "
            "connection_string, username_env, password_env, timeout_seconds}, cache {max_size, "
            "max_age}, libraries [{name, table, key, symbols, footprints, fields [{column, name, "
            "visible_on_add, visible_in_chooser, show_name, inherit_properties}], properties "
            "{description, footprint_filters, keywords, exclude_from_bom, exclude_from_board, "
            "exclude_from_sim}}]}. HTTP: {name, description, source {type: REST_API, root_url, "
            "api_version, token_env, timeout_parts_seconds, timeout_categories_seconds}}. "
            "Credentials only as environment variable names (*_env)."
        ),
    ]
    registration: Annotated[
        Registration | None,
        Field(alias="register", description="Add a row for it to a symbol library table."),
    ] = None
    test: Annotated[
        bool,
        Field(
            description="Database: open it and count the rows of each table (SQLite files, or "
            "ODBC with pyodbc). HTTP: fetch the categories; needs OKM_ENABLE_HTTP_LIBRARIES=1."
        ),
    ] = False
    expected_revision: ExpectedRevision = None


class Registered(Record):
    nickname: str
    table: str


class TableCount(Record):
    name: str
    rows: int | None
    error: str | None = None


class TestResult(Record):
    ok: bool
    libraries: list[TableCount] | None = None
    categories: list[str] | None = None
    error: str | None = None


class ExternalLibraryOutput(ToolOutput):
    path: str
    kind: Literal["database", "http"]
    config: dict[str, Any]
    registered: Registered | None
    test: TestResult | None
    revision: str
    changed: bool


# Checking the input


def _invalid(message: str, reason: str, field: str = "config", **more: Any) -> OkmError:
    return OkmError(ErrorKind.INVALID_ARGUMENT, message, reason=reason, field=field, **more)


def _validated(kind: str, config: dict[str, Any]) -> DatabaseConfig | HttpConfig:
    model = DatabaseConfig if kind == "database" else HttpConfig
    try:
        parsed = model.model_validate(config)
    except ValidationError as exc:
        problem = exc.errors()[0]
        where = ".".join(str(part) for part in problem["loc"])
        unknown = problem["type"] == "extra_forbidden"
        raise _invalid(
            f"config.{where}: {'unknown key' if unknown else problem['msg']}.",
            "unknown_key" if unknown else "schema",
            field=f"config.{where}",
        ) from None
    source = parsed.source
    literal = [
        name
        for name in ("username", "password", "token")
        if source is not None and getattr(source, name, None) is not None
    ]
    connection = getattr(source, "connection_string", None) or ""
    if INLINE_PASSWORD.search(connection):
        literal.append("connection_string")
    if literal:
        raise _invalid(
            "Credentials cannot be given as values. Put them in environment variables and give "
            "their names (username_env, password_env, token_env).",
            "credential_value",
            field=f"config.source.{literal[0]}",
        )
    for name in ("username_env", "password_env", "token_env"):
        value = getattr(source, name, None)
        if value is not None and not ENV_NAME.fullmatch(value):
            raise _invalid(f"{value!r} is not an environment variable name.", "schema", name)
    return parsed


# The file content


def _file_form(kind: str, parsed: DatabaseConfig | HttpConfig) -> dict[str, Any]:
    """The given keys in the file's form: credentials become ${VARIABLE} references."""
    data = parsed.model_dump(exclude_none=True)
    source: dict[str, Any] = data.get("source", {})
    for name in ("username", "password", "token"):
        variable = source.pop(f"{name}_env", None)
        if variable is not None:
            source[name] = "${" + variable + "}"
    if "source" in data and kind == "http":
        source.setdefault("type", "REST_API")
    return data


def _merge(old: dict[str, Any], new: dict[str, Any]) -> dict[str, Any]:
    result = dict(old)
    for key, value in new.items():
        before = result.get(key)
        if isinstance(value, dict) and isinstance(before, dict):
            result[key] = _merge(before, value)  # pyright: ignore[reportUnknownArgumentType]
        elif key == "libraries" and isinstance(before, list):
            merged = [dict(item) for item in before if isinstance(item, dict)]  # pyright: ignore[reportUnknownArgumentType, reportUnknownVariableType]
            for library in value:
                match = next((m for m in merged if m.get("name") == library["name"]), None)
                if match is None:
                    merged.append(library)
                else:
                    merged[merged.index(match)] = _merge(match, library)
            result[key] = merged
        else:
            result[key] = value
    return result


def _complete(kind: str, data: dict[str, Any]) -> None:
    """A new definition needs what KiCad cannot do without."""
    need = ["name", "source"] + (["libraries"] if kind == "database" else [])
    missing = [key for key in need if not data.get(key)]
    source = data.get("source", {})
    if kind == "database" and source and not (source.get("dsn") or source.get("connection_string")):
        missing.append("source.dsn or source.connection_string")
    if kind == "http" and source and not source.get("root_url"):
        missing.append("source.root_url")
    if missing:
        raise _invalid(f"A new definition needs {', '.join(missing)}.", "missing")


def _shown(data: dict[str, Any], ctx: ToolContext) -> dict[str, Any]:
    """The definition as a result may show it: credentials only as variable references."""
    shown = json.loads(json.dumps(data))
    source = shown.get("source")
    if isinstance(source, dict):
        for name in ("username", "password", "token"):
            value = source.get(name)  # pyright: ignore[reportUnknownMemberType, reportUnknownVariableType]
            if isinstance(value, str) and value and not re.fullmatch(r"\$\{\w+\}", value):
                source[name] = "***"
                ctx.warn("secret_in_file", f"The file holds a literal {name}; it is not shown.")
        connection = source.get("connection_string")  # pyright: ignore[reportUnknownMemberType, reportUnknownVariableType]
        if isinstance(connection, str) and INLINE_PASSWORD.search(connection):
            source["connection_string"] = re.sub(
                r"(?i)((?:pwd|password)\s*=)[^;]*", r"\1***", connection
            )
            ctx.warn("secret_in_file", "The connection string holds a password; it is hidden.")
    return shown  # pyright: ignore[reportUnknownVariableType]


# Testing


def _expand(text: str) -> str:
    return re.sub(r"\$\{(\w+)\}", lambda m: os.environ.get(m[1], ""), text)


def sqlite_file(connection: str, base: Path, ctx: ToolContext) -> Path | None:
    """The SQLite file a connection string names, if it names one."""
    parts = {
        key.strip().lower(): value.strip()
        for key, _, value in (part.partition("=") for part in connection.split(";"))
        if value
    }
    raw = parts.get("database") or parts.get("dbq") or connection.strip()
    if not raw.lower().endswith(SQLITE_SUFFIXES):
        return None
    return resolve_path(_expand(raw), ctx.settings, base=base)


def _test_database(data: dict[str, Any], path: Path, ctx: ToolContext) -> TestResult:
    source = data.get("source", {})
    tables = [lib for lib in data.get("libraries", []) if isinstance(lib, dict)][:MAX_TEST_TABLES]
    timeout = float(source.get("timeout_seconds") or 2)
    database = sqlite_file(source.get("connection_string") or "", path.parent, ctx)
    if database is not None:
        if not database.is_file():
            return TestResult(ok=False, error=f"{database.name} does not exist.")
        uri = database.as_uri() + "?mode=ro"
        connection: Any = sqlite3.connect(uri, uri=True, timeout=timeout)
    else:
        try:
            import pyodbc  # pyright: ignore[reportMissingImports]
        except ImportError:
            raise OkmError(
                ErrorKind.EXTERNAL_TOOL_FAILED,
                "Testing an ODBC database needs the optional pyodbc package.",
                reason="odbc_driver_missing",
                hint="Install pyodbc, or test with a SQLite file in the connection string.",
            ) from None
        text = _expand(source.get("connection_string") or f"DSN={source.get('dsn', '')}")
        for name, key in (("username", "UID"), ("password", "PWD")):
            if source.get(name) and "connection_string" not in source:
                text += f";{key}={_expand(source[name])}"
        try:
            connection = pyodbc.connect(text, timeout=int(timeout), readonly=True)  # pyright: ignore[reportUnknownMemberType]
        except Exception as exc:  # noqa: BLE001 - ODBC drivers raise their own types
            return TestResult(ok=False, error=_scrubbed(str(exc), source))
    counts: list[TableCount] = []
    try:
        for library in tables:
            table = str(library.get("table", ""))
            quoted = '"' + table.replace('"', '""') + '"'
            try:
                row = connection.execute(f"SELECT COUNT(*) FROM {quoted}").fetchone()
                counts.append(TableCount(name=str(library.get("name", table)), rows=int(row[0])))
            # A missing table, or an error of the ODBC driver's own type.
            except Exception as exc:  # noqa: BLE001
                text = _scrubbed(str(exc), source)
                counts.append(
                    TableCount(name=str(library.get("name", table)), rows=None, error=text)
                )
    finally:
        connection.close()
    ok = all(count.error is None for count in counts)
    return TestResult(ok=ok, libraries=counts, error=None if ok else "Some tables failed.")


def _scrubbed(text: str, source: dict[str, Any]) -> str:
    for name in ("username", "password"):
        value = _expand(str(source.get(name) or ""))
        if len(value) >= 3:
            text = text.replace(value, "***")
    return text


def http_get_json(source: dict[str, Any], endpoint: str, ctx: ToolContext) -> Any:
    """GET ``<root_url>/<api_version>/<endpoint>`` with the token from the environment."""
    require_provider(ctx.settings, "http_libraries")
    root = str(source.get("root_url") or "").rstrip("/")
    version = str(source.get("api_version") or "v1").strip("/")
    url = check_url(f"{root}/{version}/{endpoint}", "source.root_url")
    headers: dict[str, str] = {"Accept": "application/json"}
    token = source.get("token")
    match = re.fullmatch(r"\$\{(\w+)\}", token) if isinstance(token, str) else None
    if match and (value := os.environ.get(match[1])):
        headers["Authorization"] = f"Token {value}"
    client = HttpClient(
        ctx.settings, "source.root_url", checkpoint=anyio.from_thread.check_cancelled
    )
    text = client.get_text(url, MAX_CATEGORIES_BYTES, headers)
    try:
        return json.loads(text)
    except ValueError:
        return None


def _test_http(data: dict[str, Any], ctx: ToolContext) -> TestResult:
    value = http_get_json(data.get("source", {}), "categories.json", ctx)
    if not isinstance(value, list):
        return TestResult(ok=False, error="The categories are not a JSON array.")
    names = [
        str(item.get("name", item.get("id", ""))) if isinstance(item, dict) else str(item)  # pyright: ignore[reportUnknownMemberType, reportUnknownArgumentType]
        for item in value  # pyright: ignore[reportUnknownVariableType]
    ]
    return TestResult(ok=True, categories=names)


# The tool


@library_tool
def set_external_library(
    args: ExternalLibraryInput, ctx: ToolContext, libs: Libraries
) -> ExternalLibraryOutput:
    if args.test and args.kind == "http":  # refused before anything is written
        require_provider(ctx.settings, "http_libraries")
    suffix = SUFFIX[args.kind]
    if not args.path.endswith(suffix):
        raise _invalid(
            f"A {args.kind} library definition ends in {suffix}.", "unsupported_extension", "path"
        )
    base = libs.project_dir
    if args.registration is not None and args.registration.project is not None:
        base = project_directory(args.registration.project, ctx)
    path = resolve_path(args.path, ctx.settings, base=base)
    parsed = _validated(args.kind, args.config)
    given = _file_form(args.kind, parsed)
    exists = path.exists()
    old_bytes = read_bytes(path) if exists else None
    revision = file_revision(old_bytes) if old_bytes is not None else None
    check_revision(path, revision, args.expected_revision)
    if args.action == "create":
        if exists:
            raise OkmError(
                ErrorKind.CONFLICT,
                f"{path.name} already exists. Use action update.",
                reason="exists",
                paths=[str(path)],
            )
        data = {"meta": {"version": 1.0 if args.kind == "http" else 0}, **given}
        _complete(args.kind, data)
    else:
        if old_bytes is None:
            raise OkmError(
                ErrorKind.NOT_FOUND,
                f"There is no {path}.",
                what="library_definition",
                name=path.name,
                searched=[str(path)],
            )
        data = _merge(parse_json(old_bytes, path), given)
    new_bytes = dump_json(data, old_bytes or b"\n")
    changes = [] if new_bytes == old_bytes else [FileChange(path, revision, new_bytes)]
    changed = commit(ctx, path, changes, "set_external_library")

    registered: Registered | None = None
    if args.registration is not None:
        project = args.registration.project
        table_libs = libs if project is None else Libraries(libs.paths, base, ctx.warn)
        row = RegisterSymbolLibraryInput(
            library_path=str(path),
            nickname=args.registration.nickname,
            scope=args.registration.scope,
            project=project,
            library_type=ROW_TYPE[args.kind],
        )
        result = _register(row, Kind.SYMBOL, ctx, table_libs)
        registered = Registered(nickname=result.nickname, table=result.table)
        changed = changed or result.changed
    test: TestResult | None = None
    if args.test:
        test = _test_database(data, path, ctx) if args.kind == "database" else _test_http(data, ctx)
    return ExternalLibraryOutput(
        path=str(path),
        kind=args.kind,
        config=_shown(data, ctx),
        registered=registered,
        test=test,
        revision=file_revision(new_bytes),
        changed=changed,
    )


EXTERNAL_TOOL = ToolSpec(
    name="set_external_library",
    description="Create or update a database (.kicad_dbl) or HTTP (.kicad_httplib) library "
    "definition, optionally add it to a symbol library table, and optionally test it. "
    "Credentials are given only as environment variable names.",
    input=ExternalLibraryInput,
    output=ExternalLibraryOutput,
    handler=set_external_library,
    mode_class="write",
    access="write-file",
)
