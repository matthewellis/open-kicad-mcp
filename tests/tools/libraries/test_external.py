# SPDX-License-Identifier: Apache-2.0
"""Database and HTTP library definitions."""

from __future__ import annotations

import json
import sqlite3
import threading
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, ClassVar

import pytest

from open_kicad_mcp.kicad.sexpr import parse_file
from tests.helpers import Tools

from .conftest import World

TOKEN = "tok-very-secret-123"


def database(folder: Path) -> Path:
    path = folder / "parts.sqlite"
    with sqlite3.connect(path) as db:
        db.execute("CREATE TABLE resistors (part_id TEXT, value TEXT, symbol TEXT, footprint TEXT)")
        rows = [("R1", "10k", "Device:R", "R_0603"), ("R2", "1k", "Device:R", "R_0603")]
        db.executemany("INSERT INTO resistors VALUES (?, ?, ?, ?)", rows)
    db.close()
    return path


def db_config(**source: Any) -> dict[str, Any]:
    return {
        "name": "Parts",
        "source": {"type": "odbc", "connection_string": "Database=parts.sqlite", **source},
        "libraries": [
            {
                "name": "Resistors",
                "table": "resistors",
                "key": "part_id",
                "symbols": "symbol",
                "footprints": "footprint",
                "fields": [{"column": "value", "name": "Value", "visible_on_add": True}],
            }
        ],
    }


async def test_scn_sc_inv_lib_021(tools: Tools, world: World) -> None:
    database(world.project)
    path = world.project / "parts.kicad_dbl"
    args: dict[str, Any] = {"kind": "database", "path": str(path), "action": "create"}
    result = await tools.ok(
        "set_external_library",
        **args,
        config=db_config(password_env="DB_PASSWORD"),
        register={"project": str(world.project)},
        test=True,
    )
    written = json.loads(path.read_text())
    assert written["source"]["password"] == "${DB_PASSWORD}"
    assert written["libraries"][0]["fields"][0] == {
        "column": "value",
        "name": "Value",
        "visible_on_add": True,
    }
    assert result["registered"]["nickname"] == "parts"
    assert result["test"] == {
        "ok": True,
        "libraries": [{"name": "Resistors", "rows": 2, "error": None}],
        "categories": None,
        "error": None,
    }
    row = parse_file(world.project / "sym-lib-table").root.find("lib")
    assert row is not None
    assert row.value_of("type") == "Database"
    assert row.value_of("uri") == "${KIPRJMOD}/parts.kicad_dbl"
    listed = await tools.ok("list_library_table", table_type="symbol", project=str(world.project))
    assert listed["entries"][0]["exists"] is True
    search = {"query": "10k", "project": str(world.project), "include_external": True}
    found = await tools.ok("search_symbols", **search)
    assert [(r["lib_id"], r["source"], r["value"]) for r in found["results"]] == [
        ("parts:R1", "database", "10k")
    ]
    assert found["results"][0]["footprint"] == "R_0603"
    assert (await tools.ok("search_symbols", **{**search, "query": "1%"}))["results"] == []
    before = path.read_bytes()
    bad = db_config(password="x")
    error = await tools.fail("set_external_library", **{**args, "action": "update"}, config=bad)
    assert (error["kind"], error["reason"]) == ("invalid_argument", "credential_value")
    inline = db_config(connection_string="Driver=X;PWD=hunter2")
    error = await tools.fail("set_external_library", **{**args, "action": "update"}, config=inline)
    assert error["reason"] == "credential_value"
    assert "hunter2" not in str(error)
    assert path.read_bytes() == before


async def test_update_merges(tools: Tools, world: World) -> None:
    database(world.project)
    path = world.project / "parts.kicad_dbl"
    args: dict[str, Any] = {"kind": "database", "path": str(path)}
    await tools.ok("set_external_library", **args, action="create", config=db_config())
    error = await tools.fail("set_external_library", **args, action="create", config=db_config())
    assert (error["kind"], error["reason"]) == ("conflict", "exists")
    more = {"cache": {"max_age": 20}, "libraries": [{"name": "Caps", "table": "c", "key": "id"}]}
    result = await tools.ok("set_external_library", **args, action="update", config=more)
    data = json.loads(path.read_text())
    assert [lib["name"] for lib in data["libraries"]] == ["Resistors", "Caps"]
    assert data["cache"] == {"max_age": 20}
    assert data["name"] == "Parts"
    assert result["changed"] is True
    again = await tools.ok("set_external_library", **args, action="update", config=more, test=True)
    assert again["changed"] is False
    assert again["test"]["ok"] is False
    assert again["test"]["libraries"][1]["rows"] is None
    error = await tools.fail("set_external_library", **args, action="update", config={"x": 1})
    assert (error["reason"], error["field"]) == ("unknown_key", "config.x")
    error = await tools.fail(
        "set_external_library",
        kind="database",
        path=str(world.project / "x.json"),
        action="create",
        config=db_config(),
    )
    assert error["reason"] == "unsupported_extension"


async def test_literal_secret_in_file_is_not_shown(tools: Tools, world: World) -> None:
    path = world.project / "old.kicad_dbl"
    path.write_text(json.dumps({"name": "o", "source": {"type": "odbc", "password": "hunter2"}}))
    result = await tools.ok(
        "set_external_library",
        kind="database",
        path=str(path),
        action="update",
        config={"description": "d"},
    )
    assert result["config"]["source"]["password"] == "***"
    assert [w["code"] for w in result["warnings"]] == ["secret_in_file"]


async def test_odbc_without_driver(tools: Tools, world: World) -> None:
    pytest.importorskip("sqlite3")
    try:
        import pyodbc  # pyright: ignore[reportMissingImports, reportUnusedImport]  # noqa: F401

        pytest.skip("pyodbc is installed")
    except ImportError:
        pass
    config = db_config(connection_string="DSN=parts")
    error = await tools.fail(
        "set_external_library",
        kind="database",
        path=str(world.project / "o.kicad_dbl"),
        action="create",
        config=config,
        test=True,
    )
    assert (error["kind"], error["reason"]) == ("external_tool_failed", "odbc_driver_missing")


class _Stub(BaseHTTPRequestHandler):
    auth: ClassVar[list[str | None]] = []

    def do_GET(self) -> None:
        _Stub.auth.append(self.headers.get("Authorization"))
        answers = {
            "/api/v1/categories.json": [{"id": "1", "name": "Resistors"}, {"id": "2", "name": "C"}],
            "/api/v1/parts/category/1.json": [{"id": "9", "name": "RES-10K", "description": "10k"}],
            "/api/v1/parts/category/2.json": [{"id": "8", "name": "CAP-1U", "description": "1u"}],
        }
        if self.path in answers:
            body = json.dumps(answers[self.path])
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body.encode())
        else:
            self.send_response(404)
            self.end_headers()

    def log_message(self, format: str, *args: object) -> None:
        pass


@pytest.fixture
def stub() -> Iterator[str]:
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Stub)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_address[1]}/api"
    server.shutdown()
    server.server_close()


async def test_scn_sc_inv_lib_022(
    tools: Tools, world: World, stub: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = world.project / "web.kicad_httplib"
    config = {"name": "Web", "source": {"root_url": stub, "token_env": "WEB_TOKEN"}}
    args: dict[str, Any] = {"kind": "http", "path": str(path), "config": config}
    error = await tools.fail("set_external_library", **args, action="create", test=True)
    assert (error["reason"], error["config_key"]) == (
        "provider_disabled",
        "OKM_ENABLE_HTTP_LIBRARIES",
    )
    assert not path.exists()
    monkeypatch.setenv("WEB_TOKEN", TOKEN)
    enabled = Tools(
        tmp_path, kicad_cli=str(tmp_path / "none"), providers=frozenset({"http_libraries"})
    )
    _Stub.auth.clear()
    result = await enabled.ok("set_external_library", **args, action="create", test=True)
    assert result["test"]["categories"] == ["Resistors", "C"]
    assert _Stub.auth == [f"Token {TOKEN}"]
    search: dict[str, Any] = {"query": "10k", "project": str(world.project)}
    await enabled.ok(
        "register_symbol_library",
        library_path=str(path),
        library_type="HTTP",
        project=str(world.project),
    )
    found = await enabled.ok("search_symbols", **search, include_external=True)
    assert [(r["lib_id"], r["source"]) for r in found["results"]] == [("web:RES-10K", "http")]
    found = await tools.ok("search_symbols", **search, include_external=True)
    assert found["results"] == []
    assert [w["code"] for w in found["warnings"]] == ["provider_disabled"]
    assert (await enabled.ok("search_symbols", **search))["results"] == []
    data = json.loads(path.read_text())
    assert data["source"] == {"type": "REST_API", "root_url": stub, "token": "${WEB_TOKEN}"}
    assert TOKEN not in path.read_text()
    assert TOKEN not in json.dumps(result)
    error = await tools.fail(
        "set_external_library", **{**args, "config": {"source": {"token": TOKEN}}}, action="update"
    )
    assert error["reason"] == "credential_value"
    assert TOKEN not in json.dumps(error)
