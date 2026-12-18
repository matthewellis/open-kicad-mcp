# SPDX-License-Identifier: Apache-2.0
"""download_jlcpcb_database and get_jlcpcb_database_stats against a loopback feed."""

from __future__ import annotations

import json
import logging
import sqlite3
import stat
import zipfile
from pathlib import Path
from typing import Any

import pytest

from open_kicad_mcp.kicad.safety import document_lock
from open_kicad_mcp.providers import feed, http, jlcpcb_api
from open_kicad_mcp.providers.catalogue import APPLICATION_ID, PART_COLUMNS
from tests.helpers import Tools

from .feeds import COLUMNS, THREE, FeedServer, database, feed_files, row, zipped

FIRST = f"/{feed.ARCHIVE_NAME}.001"
SECOND = f"/{feed.ARCHIVE_NAME}.002"
COUNT = f"/{feed.CHUNK_COUNT_NAME}"
JLCPCB = frozenset({"jlcpcb"})


def default_path(root: Path) -> Path:
    return root / "data" / "jlcpcb" / "catalogue.sqlite"


def leftovers(root: Path) -> list[str]:
    """Every file beside the catalogue."""
    folder = root / "data" / "jlcpcb"
    return [p.name for p in folder.rglob("*") if p.is_file() and p.name != "catalogue.sqlite"]


def chunk_bytes(server: FeedServer) -> int:
    return sum(len(d) for p, d in server.files.items() if p != COUNT)


async def test_a_switched_off_provider_makes_no_request(tmp_path: Path, server: FeedServer) -> None:
    server.publish(tmp_path, THREE)
    tools = Tools(tmp_path, jlcpcb_feed_url=server.url, jlcpcb_sqlite_url=server.url + "/x")
    for source in ("community_feed", "community_sqlite", "jlcpcb_api"):
        error = await tools.fail("download_jlcpcb_database", source=source)
        assert (error["kind"], error["reason"]) == ("not_permitted", "provider_disabled")
        assert error["config_key"] == "OKM_ENABLE_JLCPCB"
    assert server.requests == []
    assert not default_path(tmp_path).exists()


async def test_the_official_source_needs_credentials(online: Tools, server: FeedServer) -> None:
    error = await online.fail("download_jlcpcb_database", source="jlcpcb_api")
    assert error["kind"] == "credentials_missing"
    assert error["missing"] == list(jlcpcb_api.CREDENTIALS)
    assert server.requests == []


async def test_offline_mode_makes_no_request(tmp_path: Path, server: FeedServer) -> None:
    tools = Tools(tmp_path, providers=JLCPCB, jlcpcb_feed_url=server.url, offline=True)
    error = await tools.fail("download_jlcpcb_database")
    assert (error["kind"], error["reason"]) == ("network_error", "offline_mode")
    assert server.requests == []


async def test_scn_sc_prt_001(tmp_path: Path) -> None:
    body = await Tools(tmp_path).ok("get_jlcpcb_database_stats")
    assert body["exists"] is False
    assert body["path"] == str(default_path(tmp_path))
    chosen = tmp_path / "elsewhere.sqlite"
    body = await Tools(tmp_path, jlcpcb_db_path=chosen).ok("get_jlcpcb_database_stats")
    assert body["exists"] is False
    assert body["path"] == str(chosen)


async def test_scn_sc_prt_002(tmp_path: Path, online: Tools, server: FeedServer) -> None:
    server.publish(tmp_path, THREE)
    await online.ok("download_jlcpcb_database")
    before = default_path(tmp_path).read_bytes()
    server.requests.clear()
    body = await online.ok("download_jlcpcb_database")
    assert body["status"] == "already_exists"
    assert body["part_count"] == 3
    assert server.requests == []
    assert default_path(tmp_path).read_bytes() == before
    assert (await online.ok("download_jlcpcb_database", force=True))["status"] == "built"
    assert server.requests


async def test_scn_sc_prt_003(tmp_path: Path, online: Tools, server: FeedServer) -> None:
    server.publish(tmp_path, THREE)
    body = await online.ok("download_jlcpcb_database")
    assert body["status"] == "built"
    assert body["source"] == "community_feed"
    assert body["part_count"] == 3
    assert body["in_stock_count"] == 2
    assert body["tier_counts"] == {"basic": 1, "preferred": 1, "extended": 1}
    assert body["downloaded_chunks"] == 2
    assert body["downloaded_bytes"] == chunk_bytes(server)
    assert body["stale"] is False
    assert body["warnings"] == []
    part = (await online.ok("get_jlcpcb_part", lcsc="1525"))["part"]
    assert part["lcsc"] == "C1525"
    assert part["library_tier"] == "basic"
    assert part["price_tiers"] == [
        {"min_qty": 1, "unit_price": 0.02},
        {"min_qty": 10, "unit_price": 0.015},
    ]
    assert part["unit_price"] == 0.02
    assert part["datasheet_url"] is None
    assert part["category"] == "Capacitors"
    assert part["subcategory"].startswith("Multilayer")
    assert leftovers(tmp_path) == []
    assert {headers["User-Agent"] for _, headers in server.requests} == {http.USER_AGENT}


async def test_scn_sc_prt_004(tmp_path: Path, online: Tools, server: FeedServer) -> None:
    server.publish(tmp_path, THREE)
    server.failures[FIRST] = [(503, {}), (503, {"Retry-After": "0"})]
    assert (await online.ok("download_jlcpcb_database"))["part_count"] == 3
    assert server.paths().count(FIRST) == 3
    before = default_path(tmp_path).read_bytes()
    server.requests.clear()
    server.failures[FIRST] = [(503, {})] * 3
    error = await online.fail("download_jlcpcb_database", force=True)
    assert error["kind"] == "network_error"
    assert error["status"] == 503
    assert error["url"] == server.url + FIRST
    assert server.paths().count(FIRST) == 3
    assert default_path(tmp_path).read_bytes() == before
    assert leftovers(tmp_path) == []


async def test_a_missing_file_is_not_retried(online: Tools, server: FeedServer) -> None:
    error = await online.fail("download_jlcpcb_database")
    assert error["kind"] == "network_error"
    assert error["status"] == 404
    assert server.paths() == [COUNT]


async def test_a_broken_connection_continues_where_it_stopped(
    tmp_path: Path, online: Tools, server: FeedServer
) -> None:
    server.publish(tmp_path, THREE)
    server.cut.add(FIRST)
    body = await online.ok("download_jlcpcb_database")
    half = len(server.files[FIRST]) // 2
    assert [h.get("Range") for p, h in server.requests if p == FIRST] == [None, f"bytes={half}-"]
    assert body["part_count"] == 3
    assert body["downloaded_bytes"] == chunk_bytes(server)


async def test_a_later_call_reuses_what_an_interrupted_one_left(
    tmp_path: Path, online: Tools, server: FeedServer
) -> None:
    server.publish(tmp_path, THREE)
    server.failures[SECOND] = [(500, {})] * 3
    await online.fail("download_jlcpcb_database")
    assert FIRST[1:] in leftovers(tmp_path)
    body = await online.ok("download_jlcpcb_database")
    assert body["downloaded_bytes"] == len(server.files[SECOND])
    assert body["snapshot_observed_at"] is not None
    assert leftovers(tmp_path) == []


async def test_a_changed_file_is_not_joined_to_an_old_part(
    tmp_path: Path, online: Tools, server: FeedServer
) -> None:
    server.publish(tmp_path, THREE, days=3)
    server.failures[SECOND] = [(500, {})] * 3
    await online.fail("download_jlcpcb_database")
    server.publish(tmp_path, [*THREE, row(99)], days=1)
    body = await online.ok("download_jlcpcb_database")
    assert body["part_count"] == 4
    assert round(body["age_days"]) == 1


async def test_scn_sc_prt_005(tmp_path: Path, online: Tools, server: FeedServer) -> None:
    server.publish(tmp_path, THREE)
    await online.ok("download_jlcpcb_database")
    before = default_path(tmp_path).read_bytes()
    good = database(tmp_path / "good.db", THREE)

    def holding(rows: list[dict[str, Any]], **options: Any) -> dict[str, bytes]:
        return feed_files(zipped(("p.db", database(tmp_path / "bad.db", rows, **options))))

    link = zipfile.ZipInfo("parts.db")
    link.external_attr = (stat.S_IFLNK | 0o777) << 16
    bad = [
        ("Stock", holding(THREE, columns=tuple(c for c in COLUMNS if c != "Stock"))),
        ("2 files", feed_files(zipped(("a.db", good), ("b.db", good)))),
        ("plain file", feed_files(zipped(("../x", good)))),
        ("plain file", feed_files(zipped((link, b"/etc/passwd")))),
        ("1 to 64", {**server.files, COUNT: b"65"}),
        ("1 to 64", {**server.files, COUNT: b"<html>"}),
        ("archive cannot be read", feed_files(b"not a zip" * 50)),
        ("database cannot be read", feed_files(zipped(("p.db", b"not a database" * 99)))),
        ("no table parts", holding(THREE, table="other")),
        ("no usable parts", holding([row("not a number")])),
    ]
    for expected, files in bad:
        server.files = files
        error = await online.fail("download_jlcpcb_database", force=True)
        assert error["kind"] == "invalid_argument", expected
        assert error["reason"] == "feed_integrity", error
        assert expected in error["message"], error
        assert default_path(tmp_path).read_bytes() == before
        assert leftovers(tmp_path) == []


async def test_size_limits(
    tmp_path: Path, online: Tools, server: FeedServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    server.publish(tmp_path, THREE)
    monkeypatch.setattr(feed, "MAX_ARCHIVE", chunk_bytes(server) - 1)
    error = await online.fail("download_jlcpcb_database")
    assert error["reason"] == "feed_integrity"
    assert "larger than" in error["message"]
    monkeypatch.setattr(feed, "MAX_ARCHIVE", chunk_bytes(server))
    monkeypatch.setattr(feed, "MAX_DATABASE", 4096)
    error = await online.fail("download_jlcpcb_database")
    assert "too large" in error["message"]
    assert leftovers(tmp_path) == []


async def test_a_bad_chunk_is_not_reused(tmp_path: Path, online: Tools, server: FeedServer) -> None:
    server.publish(tmp_path, THREE)
    good = dict(server.files)
    server.files[FIRST] = b"x" * len(good[FIRST])
    await online.fail("download_jlcpcb_database")
    server.files = good
    assert (await online.ok("download_jlcpcb_database"))["part_count"] == 3


async def test_scn_sc_prt_006(tmp_path: Path) -> None:
    path = default_path(tmp_path)
    path.parent.mkdir(parents=True)
    database(path, THREE, table="components")
    before = path.read_bytes()
    tools = Tools(tmp_path, providers=JLCPCB, jlcpcb_feed_url="http://127.0.0.1:1")
    calls: list[tuple[str, dict[str, Any]]] = [
        ("search_jlcpcb_parts", {"query": "x"}),
        ("get_jlcpcb_part", {"lcsc": "C1"}),
        ("suggest_jlcpcb_alternatives", {"lcsc": "C1"}),
        ("qualify_part", {"candidates": ["C1"], "package": "0402", "quantity": 1}),
        ("download_jlcpcb_database", {}),
    ]
    for name, arguments in calls:
        error = await tools.fail(name, **arguments)
        assert error["kind"] == "invalid_argument", name
        assert error["reason"] == "foreign_catalogue_schema"
        assert error["missing"] == "meta"
    stats = await tools.ok("get_jlcpcb_database_stats")
    assert stats["exists"] is True
    assert stats["valid"] is False
    assert path.read_bytes() == before
    path.write_bytes(b"just text, not a database" * 50)
    stats = await tools.ok("get_jlcpcb_database_stats")
    assert stats["valid"] is False
    assert "SQLite" in stats["note"]


async def test_another_application_id_is_foreign(
    tmp_path: Path, online: Tools, server: FeedServer
) -> None:
    server.publish(tmp_path, THREE)
    await online.ok("download_jlcpcb_database")
    with sqlite3.connect(default_path(tmp_path)) as connection:
        connection.execute("PRAGMA application_id = 7")
    error = await online.fail("get_jlcpcb_part", lcsc="C1525")
    assert error["reason"] == "foreign_catalogue_schema"
    assert "0x7" in error["message"]


async def test_scn_sc_prt_007(tmp_path: Path, online: Tools, server: FeedServer) -> None:
    server.publish(tmp_path, THREE)
    body = await online.ok("download_jlcpcb_database")
    assert body["path"] == str(default_path(tmp_path).resolve())
    with sqlite3.connect(default_path(tmp_path)) as connection:
        tables = {r[0] for r in connection.execute("SELECT name FROM sqlite_master")}
        assert {"meta", "part"} <= tables
        columns = [r[1] for r in connection.execute("PRAGMA table_info(part)")]
        assert columns == list(PART_COLUMNS)
        assert connection.execute("PRAGMA application_id").fetchone()[0] == APPLICATION_ID
        assert connection.execute("PRAGMA user_version").fetchone()[0] == 1
        meta = dict(connection.execute("SELECT key, value FROM meta"))
    assert meta["schema"] == "okm-jlcpcb-catalogue"
    assert meta["part_count"] == "3"


async def test_scn_sc_prt_008(tmp_path: Path, online: Tools, server: FeedServer) -> None:
    server.publish(tmp_path, THREE, days=20)
    body = await online.ok("download_jlcpcb_database")
    assert body["stale"] is True
    assert body["age_days"] == pytest.approx(20, abs=0.1)
    assert [w["code"] for w in body["warnings"]] == ["stale_snapshot"]
    server.publish(tmp_path, THREE, days=13)
    body = await online.ok("download_jlcpcb_database", force=True)
    assert body["stale"] is False
    assert body["warnings"] == []
    stats = await online.ok("get_jlcpcb_database_stats")
    assert stats["age_days"] == pytest.approx(13, abs=0.1)
    assert stats["schema_version"] == 1


async def test_only_one_build_at_a_time(tmp_path: Path, online: Tools, server: FeedServer) -> None:
    server.publish(tmp_path, THREE)
    with document_lock(default_path(tmp_path), online.server.settings.lock_dir):
        error = await online.fail("download_jlcpcb_database")
    assert error["kind"] == "conflict"
    assert server.requests == []


async def test_the_single_file_source(tmp_path: Path, server: FeedServer) -> None:
    names = {
        "LCSC Part": "lcsc",
        "First Category": "category",
        "Second Category": "subcategory",
        "MFR.Part": "mfr",
        "Library Type": "basic",
    }
    rows = [
        {**{names.get(k, k.lower()): v for k, v in r.items()}, "basic": 0, "preferred": 0}
        for r in [*THREE, *(row(n, text="x" * 2000) for n in range(2000, 2600))]
    ]
    rows[0]["basic"], rows[1]["preferred"] = 1, 1
    rows[0]["price"] = json.dumps([{"qFrom": 100, "price": "0.5"}, {"qFrom": 1, "price": 1}])
    source = {"source": "community_sqlite"}
    unset = await Tools(tmp_path, providers=JLCPCB).fail("download_jlcpcb_database", **source)
    assert (unset["kind"], unset["reason"]) == ("invalid_argument", "source_url_missing")
    address = "/parts.sqlite3?key=s3cret"
    tools = Tools(tmp_path, providers=JLCPCB, jlcpcb_sqlite_url=server.url + address)
    server.files = {address: database(tmp_path / "c.db", rows, "components", tuple(rows[0]))}
    body = await tools.ok("download_jlcpcb_database", **source)
    assert body["tier_counts"] == {"basic": 1, "preferred": 1, "extended": 601}
    assert body["source_url"] == server.url + "/parts.sqlite3"
    part = (await tools.ok("get_jlcpcb_part", lcsc="C1525"))["part"]
    assert [t["min_qty"] for t in part["price_tiers"]] == [1, 100]
    server.files = {address: database(tmp_path / "s.db", THREE)}
    error = await tools.fail("download_jlcpcb_database", **source, force=True)
    assert "too small" in error["message"]


@pytest.mark.parametrize(
    "url",
    [
        "http://example.invalid/feed",
        "ftp://127.0.0.1/",
        "https://user:hunter2@example.invalid/",
        "file:///etc/passwd",
        "https://[",
    ],
)
async def test_addresses_that_are_refused(tmp_path: Path, url: str) -> None:
    tools = Tools(tmp_path, providers=JLCPCB, jlcpcb_feed_url=url)
    error = await tools.fail("download_jlcpcb_database")
    assert error["kind"] == "invalid_configuration"
    assert error["field"] == "OKM_JLCPCB_FEED_URL"
    assert "hunter2" not in json.dumps(error)


async def test_redirects_must_stay_secure(online: Tools, server: FeedServer) -> None:
    server.failures[COUNT] = [(302, {"Location": "http://example.invalid/x"})] * 3
    error = await online.fail("download_jlcpcb_database")
    assert error["kind"] == "network_error"
    assert "without HTTPS" in error["message"]


async def test_credentials_never_appear(
    tmp_path: Path, server: FeedServer, caplog: pytest.LogCaptureFixture
) -> None:
    """Even when a secret is part of an address, or the server sends it back."""
    secrets = {"OKM_JLCPCB_SECRET_KEY": "sup3r-s3cret", "OKM_DIGIKEY_CLIENT_ID": "my-client-id"}
    calls = tmp_path / "calls.jsonl"
    folder = "/sup3r-s3cret"
    tools = Tools(
        tmp_path,
        providers=JLCPCB,
        jlcpcb_feed_url=server.url + folder,
        credentials=secrets,
        call_log=calls,
    )
    seen: list[Any] = []
    with caplog.at_level(logging.DEBUG):
        seen.append(await tools.fail("download_jlcpcb_database"))
        server.failures[folder + COUNT] = [(302, {"Location": "http://my-client-id.invalid"})] * 3
        seen.append(await tools.fail("download_jlcpcb_database"))
        server.publish(tmp_path, THREE)
        server.files = {folder + p: d for p, d in server.files.items()}
        seen.append(await tools.ok("download_jlcpcb_database"))
        seen.append(await tools.ok("get_jlcpcb_database_stats"))
        seen.append(await tools.fail("download_jlcpcb_database", secretKey="sup3r-s3cret"))
        seen.append(await tools.ok("get_server_info"))
    assert seen[0]["url"].endswith("/***" + COUNT)
    assert "***" in seen[2]["source_url"]
    assert seen[4]["reason"] == "credential_in_arguments"
    text = json.dumps(seen) + caplog.text + calls.read_text()
    for secret in secrets.values():
        assert secret not in text
        assert secret.encode() not in default_path(tmp_path).read_bytes()


def test_retry_after() -> None:
    assert http.retry_after("2") == 2
    assert http.retry_after("86400") == 30
    assert http.retry_after("Wed, 21 Oct 2015 07:28:00 GMT") == 0
    assert http.retry_after("soon") is None


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("1-9:0.02,10-:0.015", [(1, 0.02), (10, 0.015)]),
        ("10:0.5,1:1", [(1, 1.0), (10, 0.5)]),
        ('[{"qFrom": 1, "price": 0.1}, {"qty": 10, "price": "0.05"}]', [(1, 0.1), (10, 0.05)]),
        ("0.25", [(1, 0.25)]),
        (0, []),
        ("", []),
        (None, []),
        ("1-9:abc,10-:0.5,junk,:3", [(10, 0.5)]),
        ("[broken", []),
        ("1:nan,2:inf,3:-1", []),
    ],
)
def test_prices(raw: object, expected: list[tuple[int, float]]) -> None:
    assert list(feed.parse_prices(raw)) == expected


async def test_a_timeout_stops_the_download(tmp_path: Path, server: FeedServer) -> None:
    server.publish(tmp_path, THREE)
    server.failures[COUNT] = [(503, {"Retry-After": "1"})] * 2
    tools = Tools(tmp_path, providers=JLCPCB, jlcpcb_feed_url=server.url, tool_timeout_s=0.3)
    error = await tools.fail("download_jlcpcb_database")
    assert error["reason"] == "timeout"
    assert server.paths() == [COUNT]
    assert not default_path(tmp_path).exists()
    assert leftovers(tmp_path) == []
