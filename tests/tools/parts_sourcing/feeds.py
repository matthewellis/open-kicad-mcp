# SPDX-License-Identifier: Apache-2.0
"""Small made-up parts feeds, and a loopback server that serves them and can misbehave."""

from __future__ import annotations

import io
import sqlite3
import threading
import zipfile
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from email.utils import format_datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from open_kicad_mcp.providers.feed import ARCHIVE_NAME, CHUNK_COUNT_NAME

COLUMNS = (
    "LCSC Part",
    "First Category",
    "Second Category",
    "MFR.Part",
    "Package",
    "Solder Joint",
    "Manufacturer",
    "Library Type",
    "Description",
    "Datasheet",
    "Price",
    "Stock",
)
Row = dict[str, Any]


def row(lcsc: int | str, mpn: str = "", **fields: Any) -> Row:
    """A feed row. Keywords are lower-case short names: tier, text, package, price, ..."""
    names = {
        "category": "First Category",
        "subcategory": "Second Category",
        "maker": "Manufacturer",
        "tier": "Library Type",
        "text": "Description",
        "package": "Package",
        "datasheet": "Datasheet",
        "price": "Price",
        "stock": "Stock",
    }
    defaults: Row = {
        "LCSC Part": lcsc,
        "First Category": "Capacitors",
        "Second Category": "Multilayer Ceramic Capacitors MLCC - SMD/SMT",
        "MFR.Part": mpn or f"MPN-{lcsc}",
        "Package": "0402",
        "Solder Joint": 2,
        "Manufacturer": "Example Parts",
        "Library Type": "Extended",
        "Description": "",
        "Datasheet": "",
        "Price": "1-9:0.02,10-:0.015",
        "Stock": 1000,
    }
    return {**defaults, **{names[k]: v for k, v in fields.items()}}


THREE = [
    row(1525, "CAP-1", tier="Basic", text="16V 100nF X7R 0402"),
    row("C1526", "CAP-2", tier="Preferred"),
    row("1527", "CAP-3", stock=0),
]


def database(
    path: Path, rows: list[Row], table: str = "parts", columns: tuple[str, ...] = COLUMNS
) -> bytes:
    path.unlink(missing_ok=True)
    connection = sqlite3.connect(path)
    names = ", ".join(f'"{c}"' for c in columns)
    connection.execute(f"CREATE TABLE {table} ({names})")
    marks = ", ".join("?" * len(columns))
    connection.executemany(
        f"INSERT INTO {table} VALUES ({marks})", [[r.get(c) for c in columns] for r in rows]
    )
    connection.commit()
    connection.close()
    return path.read_bytes()


def zipped(*members: tuple[str | zipfile.ZipInfo, bytes]) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as bundle:
        for name, data in members:
            bundle.writestr(name, data)
    return buffer.getvalue()


def feed_files(archive: bytes, chunks: int = 2) -> dict[str, bytes]:
    size = len(archive) // chunks + 1
    files = {
        f"/{ARCHIVE_NAME}.{i + 1:03}": archive[i * size : (i + 1) * size] for i in range(chunks)
    }
    return {f"/{CHUNK_COUNT_NAME}": str(chunks).encode(), **files}


class FeedServer:
    """Serves ``files``. Every request is kept in ``requests``."""

    def __init__(self) -> None:
        self.files: dict[str, bytes] = {}
        #: Per path, the (status, headers) to answer before the real file.
        self.failures: dict[str, list[tuple[int, dict[str, str]]]] = {}
        #: Paths whose next answer stops half way.
        self.cut: set[str] = set()
        self.modified = datetime.now(UTC)
        self.requests: list[tuple[str, dict[str, str]]] = []
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                outer.answer(self)

            def log_message(self, format: str, *args: Any) -> None: ...

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def publish(self, work: Path, rows: list[Row], **age: float) -> None:
        self.modified = datetime.now(UTC) - timedelta(**age)
        self.files = feed_files(zipped(("parts.db", database(work / "feed.db", rows))))

    def paths(self) -> list[str]:
        return [path for path, _ in self.requests]

    def answer(self, request: BaseHTTPRequestHandler) -> None:
        self.requests.append((request.path, dict(request.headers)))
        if self.failures.get(request.path):
            self._send(request, *self.failures[request.path].pop(0))
            return
        data = self.files.get(request.path)
        if data is None:
            self._send(request, 404, {})
            return
        modified = format_datetime(self.modified, usegmt=True)
        headers = {"Last-Modified": modified}
        start, status = 0, 200
        wanted = request.headers.get("Range")
        if wanted and request.headers.get("If-Range") == modified:
            start, status = int(wanted.removeprefix("bytes=").rstrip("-")), 206
            if start >= len(data):
                self._send(request, 416, {"Content-Range": f"bytes */{len(data)}"})
                return
            headers["Content-Range"] = f"bytes {start}-{len(data) - 1}/{len(data)}"
        body = data[start:]
        headers["Content-Length"] = str(len(body))
        if request.path in self.cut:
            self.cut.discard(request.path)
            body = body[: len(body) // 2]
        self._send(request, status, headers, body)

    def _send(
        self,
        request: BaseHTTPRequestHandler,
        status: int,
        headers: dict[str, str],
        body: bytes = b"",
    ) -> None:
        request.send_response(status)
        for name, value in {"Content-Length": "0", **headers}.items():
            request.send_header(name, value)
        request.end_headers()
        request.wfile.write(body)


@contextmanager
def feed_server() -> Iterator[FeedServer]:
    server = FeedServer()
    try:
        yield server
    finally:
        server.server.shutdown()
        server.server.server_close()
