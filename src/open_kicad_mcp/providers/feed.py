# SPDX-License-Identifier: Apache-2.0
"""Builds the parts catalogue from a published SQLite database (A-PRT-02).

Two sources: the community feed, a zip split into numbered chunks, and a single SQLite file.
Everything downloaded is untrusted: sizes are capped, the archive must hold one plain file, and
its database is opened read-only with the functions of its own schema switched off.
"""

from __future__ import annotations

import json
import math
import os
import re
import shutil
import sqlite3
import stat
import tempfile
import zipfile
import zlib
from collections.abc import Callable, Generator, Iterator
from contextlib import closing
from dataclasses import dataclass
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from itertools import islice
from pathlib import Path
from typing import Any, Literal, cast

from ..errors import ErrorKind, OkmError
from . import jlcpcb_api
from .catalogue import (
    SCHEMA,
    SCHEMA_VERSION,
    Part,
    PriceTier,
    create_indexes,
    create_tables,
    insert_parts,
)
from .http import HttpClient, check_url

# The public community feed. The spec describes its layout but not these names.
FEED_URL = "https://bouni.github.io/kicad-jlcpcb-tools/"
CHUNK_COUNT_NAME = "chunk_num_fts5.txt"
ARCHIVE_NAME = "parts-fts5.db.zip"

MAX_CHUNKS = 64
MAX_ARCHIVE = 1 << 30
MAX_DATABASE = 8 << 30
MIN_SINGLE_FILE = 1_000_000
BATCH = 10_000
_BLOCK = 1 << 20

FileSource = Literal["community_feed", "community_sqlite", "jlcpcb_api"]

#: Our field -> the feed's column name, then other names for it, without case and punctuation.
_ALIASES: dict[str, tuple[str, ...]] = {
    "lcsc": ("LCSC Part", "lcsc"),
    "category": ("First Category", "category"),
    "subcategory": ("Second Category", "subcategory"),
    "mpn": ("MFR.Part", "mfr", "mpn"),
    "package": ("Package",),
    "manufacturer": ("Manufacturer",),
    "description": ("Description",),
    "datasheet": ("Datasheet",),
    "price": ("Price",),
    "stock": ("Stock",),
    "type": ("Library Type",),
    "joints": ("Solder Joint", "solderjoints", "joints"),
    "basic": ("basic", "isbasic"),
    "preferred": ("preferred", "ispreferred"),
}
_OPTIONAL = ("joints", "basic", "preferred")
_TABLES: dict[FileSource, tuple[str, ...]] = {
    "community_feed": ("parts",),
    "community_sqlite": ("v_components", "components", "parts"),
    "jlcpcb_api": ("parts",),
}


@dataclass(frozen=True)
class Build:
    downloaded_bytes: int
    downloaded_chunks: int
    skipped_rows: int
    #: Why an API listing stopped before its end; what was fetched was kept.
    partial: str | None = None


def bad_feed(message: str, **fields: Any) -> OkmError:
    return OkmError(
        ErrorKind.INVALID_ARGUMENT,
        f"The parts feed was refused: {message}.",
        reason="feed_integrity",
        field="source",
        **fields,
    )


def build_catalogue(
    source: FileSource,
    url: str | None,
    destination: Path,
    cache: Path,
    client: HttpClient,
) -> Build:
    """Download, convert and install. On any failure the old catalogue stays as it was."""
    setting = client.service
    if source == "community_sqlite" and not url:
        raise OkmError(
            ErrorKind.INVALID_ARGUMENT,
            f"The source community_sqlite needs the address of a database in {setting}.",
            reason="source_url_missing",
            field="source",
        )
    base = url or FEED_URL if source != "jlcpcb_api" else url or jlcpcb_api.API_URL
    base = check_url(base, setting)
    cache.mkdir(parents=True, exist_ok=True)
    destination.parent.mkdir(parents=True, exist_ok=True)
    work = Path(tempfile.mkdtemp(prefix=".catalogue-build-", dir=destination.parent))
    try:
        fetch = {"community_feed": _fetch_feed, "community_sqlite": _fetch_file}.get(source)
        partial = None
        try:
            if fetch is None:
                pages = jlcpcb_api.fetch_pages(base, work, client)
                database, received, chunks = pages.database, pages.received, pages.pages
                observed = datetime.now(UTC).isoformat(timespec="seconds")
                partial = pages.stopped
            else:
                database, observed, received, chunks = fetch(base, cache, work, client)
            built = work / "catalogue.sqlite"
            skipped = _convert(
                database, source, client.shown(base), observed, built, client.checkpoint
            )
        except OkmError as exc:
            if exc.reason == "feed_integrity":
                # A bad file must not be picked up again by the next call.
                shutil.rmtree(cache, ignore_errors=True)
            raise
        built.replace(destination)
        shutil.rmtree(cache, ignore_errors=True)
        return Build(received, chunks, skipped, partial)
    finally:
        shutil.rmtree(work, ignore_errors=True)


Fetched = tuple[Path, str | None, int, int]


def _fetch_feed(base: str, cache: Path, work: Path, client: HttpClient) -> Fetched:
    base = base.rstrip("/") + "/"
    text = client.get_text(base + CHUNK_COUNT_NAME, 1024).strip()
    count = int(text) if re.fullmatch(r"[0-9]{1,4}", text) else 0
    if not 1 <= count <= MAX_CHUNKS:
        raise bad_feed(f"it must have 1 to {MAX_CHUNKS} chunks")
    archive, received, modified, total = work / "feed.zip", 0, None, 0
    with archive.open("wb") as joined:
        for number in range(1, count + 1):
            name = f"{ARCHIVE_NAME}.{number:03}"
            chunk = cache / name
            download = client.download(base + name, chunk, MAX_ARCHIVE - total)
            received += download.received
            modified = modified or download.last_modified
            total += chunk.stat().st_size
            with chunk.open("rb") as stream:
                shutil.copyfileobj(stream, joined, _BLOCK)
    database = work / "feed.sqlite"
    _extract(archive, database, client.checkpoint)
    archive.unlink()
    return database, _iso(modified), received, count


def _fetch_file(url: str, cache: Path, work: Path, client: HttpClient) -> Fetched:
    cached = cache / "single.sqlite"
    download = client.download(url, cached, MAX_DATABASE)
    if cached.stat().st_size < MIN_SINGLE_FILE:
        raise bad_feed("the file is too small to be a parts database")
    return cached, _iso(download.last_modified), download.received, 1


def _iso(http_date: str | None) -> str | None:
    try:
        return parsedate_to_datetime(http_date or "").astimezone(UTC).isoformat()
    except ValueError:
        return None


def _extract(archive: Path, target: Path, checkpoint: Callable[[], None]) -> None:
    try:
        with zipfile.ZipFile(archive) as bundle:
            members = bundle.infolist()
            if len(members) != 1:
                raise bad_feed(f"the archive holds {len(members)} files instead of one")
            member = members[0]
            name, mode = member.orig_filename, member.external_attr >> 16
            if (
                re.search(r"[/\\:\0]", name)
                or name in ("", ".", "..")
                or stat.S_IFMT(mode) not in (0, stat.S_IFREG)
                or member.compress_type not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED)
            ):
                raise bad_feed("the archive's file is not a plain file")
            if member.file_size > MAX_DATABASE:
                raise bad_feed("the database is too large")
            size = 0
            with bundle.open(member) as packed, target.open("wb") as stream:
                while block := packed.read(_BLOCK):
                    checkpoint()
                    size += len(block)
                    if size > MAX_DATABASE:
                        raise bad_feed("the database is too large")
                    stream.write(block)
    except (zipfile.BadZipFile, zlib.error, EOFError, NotImplementedError, RuntimeError) as exc:
        raise bad_feed(f"the archive cannot be read ({exc})") from exc


# Conversion -------------------------------------------------------------------------------------


def _convert(
    database: Path,
    source: FileSource,
    source_url: str,
    observed: str | None,
    target: Path,
    checkpoint: Callable[[], None],
) -> int:
    skipped = 0

    def parts(rows: Iterator[dict[str, Any]]) -> Iterator[Part]:
        nonlocal skipped
        for row in rows:
            part = _part(row)
            if part is None:
                skipped += 1
            else:
                yield part

    with (
        closing(_open_untrusted(database)) as feed,
        closing(sqlite3.connect(target, isolation_level=None)) as out,
    ):
        # The file is thrown away if anything fails, so no journal is needed.
        out.execute("PRAGMA journal_mode = OFF")
        out.execute("PRAGMA synchronous = OFF")
        create_tables(out)
        out.execute("BEGIN")
        converted = parts(_rows(feed, source))
        while batch := list(islice(converted, BATCH)):
            checkpoint()
            insert_parts(out, batch)
        out.execute("COMMIT")
        count = out.execute("SELECT COUNT(*) FROM part").fetchone()[0]
        if not count:
            raise bad_feed("it has no usable parts")
        create_indexes(out)
        out.executemany(
            "INSERT INTO meta VALUES (?, ?)",
            {
                "schema": SCHEMA,
                "schema_version": str(SCHEMA_VERSION),
                "source": source,
                "source_url": source_url,
                "snapshot_observed_at": observed or "",
                "downloaded_at": datetime.now(UTC).isoformat(timespec="seconds"),
                "part_count": str(count),
            }.items(),
        )
        if (verdict := out.execute("PRAGMA integrity_check").fetchone()[0]) != "ok":
            raise OkmError(
                ErrorKind.INTERNAL_ERROR,
                f"The new catalogue failed its integrity check: {verdict}.",
                reason="integrity_check",
            )
    with target.open("rb+") as stream:
        os.fsync(stream.fileno())
    return skipped


def _open_untrusted(database: Path) -> sqlite3.Connection:
    connection = sqlite3.connect(f"{database.resolve().as_uri()}?mode=ro&immutable=1", uri=True)
    connection.text_factory = lambda data: data.decode("utf-8", "replace")
    connection.execute("PRAGMA trusted_schema = OFF")
    return connection


def _rows(feed: sqlite3.Connection, source: FileSource) -> Generator[dict[str, Any], None, None]:
    """The feed's rows under our own field names."""
    try:
        table, columns = _find_table(feed, source)
        names = ", ".join('"' + name.replace('"', '""') + '"' for name in columns.values())
        for row in feed.execute(f"SELECT {names} FROM {table}"):
            yield dict(zip(columns, row, strict=True))
    except sqlite3.Error as exc:
        raise bad_feed(f"its database cannot be read ({exc})") from exc


def _find_table(feed: sqlite3.Connection, source: FileSource) -> tuple[str, dict[str, str]]:
    first_missing: list[str] | None = None
    for table in _TABLES[source]:
        present = {_plain(r[1]): str(r[1]) for r in feed.execute(f"PRAGMA table_info({table})")}
        if not present:
            continue
        columns = {
            field: present[plain]
            for field, names in _ALIASES.items()
            if (plain := next((p for n in names if (p := _plain(n)) in present), None))
        }
        missing = [
            names[0]
            for field, names in _ALIASES.items()
            if field not in columns
            and field not in _OPTIONAL
            and not (field == "type" and "basic" in columns)
        ]
        if not missing:
            return table, columns
        first_missing = first_missing or missing
    if first_missing:
        names = ", ".join(first_missing)
        raise bad_feed(f"its parts table lacks the columns {names}", missing=first_missing)
    raise bad_feed(f"it has no table {_TABLES[source][0]}", missing=[_TABLES[source][0]])


def _plain(name: str) -> str:
    return re.sub(r"[^a-z0-9]", "", name.lower())


def _part(row: dict[str, Any]) -> Part | None:
    match = re.fullmatch(r"\s*[Cc]?([0-9]{1,10})\s*", str(row["lcsc"]))
    if match is None or not int(match[1]):
        return None
    prices = parse_prices(row["price"])
    return Part(
        number=int(match[1]),
        mpn=_text(row["mpn"]),
        manufacturer=_text(row["manufacturer"]),
        package=_text(row["package"]),
        category=_text(row["category"]),
        subcategory=_text(row["subcategory"]),
        tier=_tier(row),
        description=_text(row["description"]),
        datasheet_url=_text(row["datasheet"]) or None,
        stock=max(_whole(row["stock"]) or 0, 0),
        unit_price=prices[0].unit_price if prices else None,
        solder_joints=_whole(row.get("joints")),
        prices=prices,
    )


def _text(value: Any) -> str:
    return "" if value is None else str(value).strip()


def _whole(value: Any) -> int | None:
    try:
        return min(int(float(value)), 2**63 - 1)
    except (TypeError, ValueError, OverflowError):
        return None


def _tier(row: dict[str, Any]) -> int:
    kind = _text(row.get("type")).lower()
    if kind == "basic" or _flag(row.get("basic")):
        return 0
    return 1 if kind == "preferred" or _flag(row.get("preferred")) else 2


def _flag(value: Any) -> bool:
    return _text(value).lower() in ("1", "true", "yes")


def parse_prices(raw: Any) -> tuple[PriceTier, ...]:
    """``1-9:0.02,10-:0.015``, ``1:0.02,10:0.015``, a JSON list, or one number."""
    text = _text(raw)
    found: dict[int, float] = {}
    if text.startswith("["):
        try:
            items: Any = json.loads(text)
        except (ValueError, RecursionError):
            items = []
        for item in items:
            if isinstance(item, dict):
                entry = cast("dict[str, Any]", item)
                start = next((entry[k] for k in ("qFrom", "qty", "min_qty") if k in entry), None)
                _add_price(found, start, entry.get("price"))
    elif ":" in text:
        for segment in text.split(","):
            span, _, price = segment.partition(":")
            _add_price(found, span.partition("-")[0], price)
    else:
        _add_price(found, 1, text)
    return tuple(PriceTier(q, p) for q, p in sorted(found.items()))


def _add_price(found: dict[int, float], start: Any, price: Any) -> None:
    quantity = _whole(start)
    try:
        amount = float(price)
    except (TypeError, ValueError):
        return
    if quantity is not None and quantity >= 0 and 0 < amount < math.inf:
        found.setdefault(max(quantity, 1), amount)
