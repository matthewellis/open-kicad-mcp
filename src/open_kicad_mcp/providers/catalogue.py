# SPDX-License-Identifier: Apache-2.0
"""The local parts catalogue: schema, opening, and queries (A-PRT-01, A-PRT-04, A-PRT-06)."""

from __future__ import annotations

import json
import re
import sqlite3
from collections.abc import Generator, Iterable, Sequence
from contextlib import closing, contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from functools import cached_property
from pathlib import Path
from typing import Any, NamedTuple

from ..errors import ErrorKind, OkmError
from .packages import Package, parse_package
from .values import AGREEMENT, Quantity, Ratings, parse_description

APPLICATION_ID = 0x4F4B4D4A
SCHEMA = "okm-jlcpcb-catalogue"
SCHEMA_VERSION = 1
TIERS = ("basic", "preferred", "extended")
TOTAL_CAP = 10_000
#: Separates the fields in ``search_text``. A query token cannot hold it: it counts as whitespace.
SEPARATOR = "\x1f"

_COLUMNS = {
    "meta": {"key": "TEXT PRIMARY KEY", "value": "TEXT"},
    "part": {
        "lcsc_num": "INTEGER PRIMARY KEY",
        "mpn": "TEXT",
        "manufacturer": "TEXT",
        "package": "TEXT",
        "package_key": "TEXT",
        "category": "TEXT",
        "subcategory": "TEXT",
        "tier": "INTEGER",
        "description": "TEXT",
        "datasheet_url": "TEXT",
        "stock": "INTEGER",
        "unit_price": "REAL",
        "price_tiers": "TEXT",
        "solder_joints": "INTEGER",
        "value_si": "REAL",
        "value_unit": "TEXT",
        "search_text": "TEXT",
    },
}
PART_COLUMNS = tuple(_COLUMNS["part"])
_INDEXES = {
    "part_mpn": "mpn COLLATE NOCASE",
    "part_package": "package_key",
    "part_category": "category, subcategory",
    "part_tier": "tier, stock",
    "part_value": "value_unit, value_si",
}


class PriceTier(NamedTuple):
    min_qty: int
    unit_price: float


@dataclass(frozen=True)
class Part:
    number: int
    mpn: str
    manufacturer: str
    package: str
    category: str
    subcategory: str
    tier: int
    description: str
    datasheet_url: str | None
    stock: int
    unit_price: float | None
    solder_joints: int | None
    prices: tuple[PriceTier, ...]

    @property
    def lcsc(self) -> str:
        return f"C{self.number}"

    @property
    def library_tier(self) -> str:
        return TIERS[self.tier]

    @cached_property
    def package_key(self) -> Package | None:
        return parse_package(self.package)

    @cached_property
    def ratings(self) -> Ratings:
        return parse_description(self.description, f"{self.category} {self.subcategory}")

    def price_at(self, quantity: int) -> PriceTier | None:
        """The highest tier that ``quantity`` reaches."""
        return next((t for t in reversed(self.prices) if t.min_qty <= quantity), None)

    def row(self) -> tuple[Any, ...]:
        """The stored columns, in the order of ``PART_COLUMNS``."""
        texts = (
            self.lcsc,
            self.mpn,
            self.manufacturer,
            self.package,
            self.category,
            self.subcategory,
            self.description,
        )
        value = self.ratings.value
        return (
            self.number,
            self.mpn,
            self.manufacturer,
            self.package,
            self.package_key.key if self.package_key else None,
            self.category,
            self.subcategory,
            self.tier,
            self.description,
            self.datasheet_url,
            self.stock,
            self.unit_price,
            json.dumps(self.prices, separators=(",", ":")),
            self.solder_joints,
            value.magnitude if value else None,
            value.unit if value else None,
            SEPARATOR.join(texts).lower(),
        )


def normalise_lcsc(raw: str, field: str = "lcsc") -> int:
    """The number in ``C123``, ``c123`` or ``123``."""
    text = raw.strip()
    if text[:1] in ("C", "c"):
        text = text[1:]
    if not re.fullmatch(r"[0-9]{1,10}", text) or int(text) == 0:
        raise OkmError(
            ErrorKind.INVALID_ARGUMENT,
            "An LCSC number is C followed by 1 to 10 digits.",
            reason="lcsc_number",
            field=field,
        )
    return int(text)


# Creating ---------------------------------------------------------------------------------------


def create_tables(connection: sqlite3.Connection) -> None:
    connection.execute(f"PRAGMA application_id = {APPLICATION_ID}")
    connection.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
    for table, columns in _COLUMNS.items():
        body = ", ".join(f"{name} {kind}" for name, kind in columns.items())
        connection.execute(f"CREATE TABLE {table} ({body})")


def create_indexes(connection: sqlite3.Connection) -> None:
    for name, columns in _INDEXES.items():
        connection.execute(f"CREATE INDEX {name} ON part ({columns})")


def insert_parts(connection: sqlite3.Connection, parts: Iterable[Part]) -> None:
    marks = ", ".join("?" * len(PART_COLUMNS))
    connection.executemany(
        f"INSERT OR IGNORE INTO part ({', '.join(PART_COLUMNS)}) VALUES ({marks})",
        (part.row() for part in parts),
    )


# Reading ----------------------------------------------------------------------------------------


@dataclass(frozen=True)
class Filters:
    tokens: tuple[str, ...] = ()
    #: The whole query, for an exact part number.
    query: str = ""
    category: str | None = None
    package: str | None = None
    manufacturer: str | None = None
    tiers: tuple[int, ...] | None = None
    min_stock: int = 0
    max_unit_price: float | None = None


@dataclass(frozen=True)
class CatalogueStats:
    part_count: int
    tier_counts: dict[str, int]
    in_stock_count: int


def age_in_days(observed_at: str | None, now: datetime | None = None) -> float | None:
    try:
        then = datetime.fromisoformat(observed_at or "")
    except ValueError:
        return None
    seconds = ((now or datetime.now(UTC)) - then).total_seconds()
    return round(max(seconds, 0) / 86_400, 1)


class Catalogue:
    """An open catalogue. Made by :func:`open_catalogue`."""

    def __init__(self, connection: sqlite3.Connection) -> None:
        self._db = connection
        self.meta: dict[str, str] = dict(connection.execute("SELECT key, value FROM meta"))

    @property
    def observed_at(self) -> str | None:
        return self.meta.get("snapshot_observed_at") or None

    def stats(self) -> CatalogueStats:
        counts = dict(self._db.execute("SELECT tier, COUNT(*) FROM part GROUP BY tier"))
        stocked = self._db.execute("SELECT COUNT(*) FROM part WHERE stock > 0").fetchone()[0]
        tiers = {name: counts.get(i, 0) for i, name in enumerate(TIERS)}
        return CatalogueStats(sum(counts.values()), tiers, stocked)

    def get(self, number: int) -> Part | None:
        return next(iter(self._parts("WHERE lcsc_num = ?", [number])), None)

    def by_mpn(self, mpn: str) -> Part | None:
        """The best match for a manufacturer's number: with a datasheet, cheap to fit, in stock."""
        order = "ORDER BY datasheet_url IS NULL, tier, stock DESC, lcsc_num LIMIT 1"
        return next(iter(self._parts(f"WHERE mpn = ? COLLATE NOCASE {order}", [mpn])), None)

    def search(self, filters: Filters, limit: int) -> tuple[list[Part], int]:
        """The best matches, and how many there are, counted up to ``TOTAL_CAP`` + 1."""
        where, values = ["stock >= ?"], [filters.min_stock]
        bound: list[Any] = values
        if filters.tiers is not None:
            where.append(f"tier IN ({_marks(filters.tiers)})")
            bound += filters.tiers
        if filters.max_unit_price is not None:
            where.append("unit_price <= ?")
            bound.append(filters.max_unit_price)
        for token in filters.tokens:
            # instr, unlike LIKE, has no wildcards.
            where.append("instr(search_text, ?)")
            bound.append(token.lower())
        for column, text in (
            ("package", filters.package),
            ("manufacturer", filters.manufacturer),
            (f"category || '{SEPARATOR}' || subcategory", filters.category),
        ):
            if text:
                where.append(f"instr(okm_lower({column}), ?)")
                bound.append(text.lower())
        clause = "WHERE " + " AND ".join(where)
        total = self._db.execute(
            f"SELECT COUNT(*) FROM (SELECT 1 FROM part {clause} LIMIT {TOTAL_CAP + 1})", bound
        ).fetchone()[0]
        exact = [int(t[1:]) for t in filters.tokens if re.fullmatch(r"[cC][1-9][0-9]{0,9}", t)]
        order = (
            f"ORDER BY (lcsc_num IN ({_marks(exact)}) OR mpn = ? COLLATE NOCASE) DESC, "
            "tier, stock DESC, lcsc_num LIMIT ?"
        )
        return self._parts(
            f"{clause} {order}", [*bound, *exact, filters.query or None, limit]
        ), total

    def packages_like(self, wanted: Package) -> dict[str, list[str]]:
        """Catalogue package names by key, for every key that does not contradict ``wanted``."""
        rows = self._db.execute(
            "SELECT DISTINCT package_key, package FROM part WHERE package_key GLOB ?",
            [f"{wanted.family}*"],
        )
        found: dict[str, list[str]] = {}
        for key, name in rows:
            package = parse_package(key)
            if package and package.compare(wanted) != "different":
                found.setdefault(key, []).append(name)
        return found

    def alternatives(
        self,
        package_keys: Sequence[str],
        value: Quantity | None,
        group: tuple[str, str] | None,
        exclude: int,
    ) -> Generator[Part, None, None]:
        """Parts in these packages, best first. ``group`` is a column and the text it must hold."""
        where = [f"package_key IN ({_marks(package_keys)})", "lcsc_num != ?"]
        bound: list[Any] = [*package_keys, exclude]
        if value:
            low, high = sorted(value.magnitude * (1 + s * AGREEMENT) for s in (-1, 1))
            where.append("value_unit = ? AND value_si BETWEEN ? AND ?")
            bound += [value.unit, low, high]
        if group:
            where.append(f"{group[0]} = ?")
            bound.append(group[1])
        yield from self._parts_iter(
            f"WHERE {' AND '.join(where)} "
            "ORDER BY tier, unit_price IS NULL, unit_price, stock DESC, lcsc_num",
            bound,
        )

    def _parts(self, rest: str, bound: Sequence[Any]) -> list[Part]:
        return list(self._parts_iter(rest, bound))

    def _parts_iter(self, rest: str, bound: Sequence[Any]) -> Generator[Part, None, None]:
        rows = self._db.execute(
            "SELECT lcsc_num, mpn, manufacturer, package, category, subcategory, tier, "
            "description, datasheet_url, stock, unit_price, solder_joints, price_tiers "
            f"FROM part {rest}",
            bound,
        )
        for row in rows:
            yield Part(*row[:-1], prices=tuple(PriceTier(*tier) for tier in json.loads(row[-1])))


def _marks(values: Sequence[object]) -> str:
    return ", ".join("?" * len(values))


def foreign(path: Path, message: str, missing: str | None = None) -> OkmError:
    return OkmError(
        ErrorKind.INVALID_ARGUMENT,
        f"{path} is not an open-kicad-mcp parts catalogue: {message}.",
        reason="foreign_catalogue_schema",
        hint="Point OKM_JLCPCB_DB elsewhere, or rebuild with download_jlcpcb_database and force.",
        path=str(path),
        missing=missing,
    )


def _check_schema(path: Path, connection: sqlite3.Connection) -> None:
    for table, columns in _COLUMNS.items():
        present = {row[1] for row in connection.execute(f"PRAGMA table_info({table})")}
        if not present:
            raise foreign(path, f"it has no table {table}", table)
        if missing := next((c for c in columns if c not in present), None):
            raise foreign(path, f"{table} has no column {missing}", f"{table}.{missing}")
    application = connection.execute("PRAGMA application_id").fetchone()[0]
    if application != APPLICATION_ID:
        raise foreign(path, f"its application_id is {application:#x}, not {APPLICATION_ID:#x}")
    meta = dict(connection.execute("SELECT key, value FROM meta"))
    if meta.get("schema") != SCHEMA:
        raise foreign(path, "meta.schema is missing or different", "meta.schema")
    if meta.get("schema_version") != str(SCHEMA_VERSION):
        raise foreign(path, f"its schema version is {meta.get('schema_version')}")


@contextmanager
def open_catalogue(path: Path) -> Generator[Catalogue, None, None]:
    """Open the catalogue for reading, or say why it cannot be used."""
    if not path.exists():
        raise OkmError(
            ErrorKind.NOT_FOUND,
            f"There is no parts catalogue at {path}.",
            what="jlcpcb_catalogue",
            name=str(path),
            hint="Build one with download_jlcpcb_database (needs OKM_ENABLE_JLCPCB=1).",
        )
    uri = f"{path.resolve().as_uri()}?mode=ro"
    with closing(sqlite3.connect(uri, uri=True)) as connection:
        connection.create_function("okm_lower", 1, str.lower, deterministic=True)
        try:
            _check_schema(path, connection)
        except sqlite3.OperationalError as exc:
            raise OkmError(
                ErrorKind.INTERNAL_ERROR,
                f"{path} cannot be opened: {exc}.",
                reason="catalogue_unreadable",
            ) from exc
        except sqlite3.DatabaseError as exc:
            raise foreign(path, "it is not an SQLite database") from exc
        yield Catalogue(connection)
