# SPDX-License-Identifier: Apache-2.0
"""JLCPCB's official parts API as a catalogue source (A-PRT-03).

The pages are copied into a small SQLite table whose column names the feed converter already
knows, so prices, tiers and part numbers are read by the same code as the community feed.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import secrets
import sqlite3
import time
from collections.abc import Iterator
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
from typing import Any, cast
from urllib.parse import urlsplit

from ..errors import ErrorKind, OkmError
from .gate import require_credentials, scrub
from .http import HttpClient, check_url

API_URL = "https://open.jlcpcb.com"
#: The component listing of JLCPCB's open platform. Not confirmed against the live service.
LIST_PATH = "/overseas/openapi/component/getComponentInfos"
CREDENTIALS = ("OKM_JLCPCB_APP_ID", "OKM_JLCPCB_ACCESS_KEY", "OKM_JLCPCB_SECRET_KEY")
#: Fields of a component record, under the names the feed converter recognises.
FIELDS = (
    "lcscPart",
    "firstCategory",
    "secondCategory",
    "mfrPart",
    "package",
    "solderJoint",
    "manufacturer",
    "libraryType",
    "description",
    "datasheet",
    "price",
    "stock",
)
PAGE_LIMIT = 20 << 20
MAX_PAGES = 20_000
PAUSE_S = 0.5


@dataclass(frozen=True)
class Pages:
    database: Path
    pages: int
    received: int
    #: Why the listing stopped early, when it did.
    stopped: str | None


def check_credentials(client: HttpClient) -> None:
    require_credentials(client.settings, *CREDENTIALS, what="The JLCPCB API source")


def sign(method: str, path: str, body: bytes, keys: list[str], now: int, nonce: str) -> str:
    """The Authorization header: HMAC-SHA256 over method, path, time, nonce and body."""
    app_id, access_key, secret_key = keys
    text = f"{method}\n{path}\n{now}\n{nonce}\n".encode() + body + b"\n"
    digest = hmac.new(secret_key.encode(), text, hashlib.sha256).digest()
    signature = base64.b64encode(digest).decode()
    return (
        f'JOP appid="{app_id}",accesskey="{access_key}",timestamp="{now}",'
        f'nonce="{nonce}",signature="{signature}"'
    )


def fetch_pages(base: str | None, work: Path, client: HttpClient) -> Pages:
    """Every page of the listing, into ``work``/api.sqlite."""
    keys = require_credentials(client.settings, *CREDENTIALS, what="The JLCPCB API source")
    url = check_url((base or API_URL).rstrip("/"), "OKM_JLCPCB_API_URL") + LIST_PATH
    database = work / "api.sqlite"
    names = ", ".join(f'"{name}"' for name in FIELDS)
    pages = received = 0
    stopped: str | None = None
    with closing(sqlite3.connect(database, isolation_level=None)) as out:
        out.execute(f"CREATE TABLE parts ({names})")
        insert = f"INSERT INTO parts VALUES ({', '.join('?' * len(FIELDS))})"
        try:
            for items, size in _pages(url, keys, client):
                pages, received = pages + 1, received + size
                out.executemany(insert, ([_cell(item.get(f)) for f in FIELDS] for item in items))
        except OkmError as exc:
            if not pages:
                raise
            stopped = exc.message
    return Pages(database, pages, received, stopped)


def _pages(url: str, keys: list[str], client: HttpClient) -> Iterator[tuple[list[Any], int]]:
    path = urlsplit(url).path
    last_key: str | None = None
    for page in range(MAX_PAGES):
        if page:
            client.sleep(PAUSE_S)
        # Serialised once: the bytes that are signed are the bytes that are sent.
        body = json.dumps({"lastKey": last_key} if last_key else {}).encode()
        authorization = sign("POST", path, body, keys, int(time.time()), secrets.token_hex(16))
        reply = client.send(
            "POST",
            url,
            PAGE_LIMIT,
            body=body,
            headers={"Content-Type": "application/json", "Authorization": authorization},
        )
        data = _data(reply.status, reply.body, client)
        items = data.get("componentInfos")
        if not isinstance(items, list) or not items:
            return
        yield [i for i in cast("list[Any]", items) if isinstance(i, dict)], len(reply.body)
        next_key = data.get("lastKey")
        if not isinstance(next_key, str) or not next_key or next_key == last_key:
            return
        last_key = next_key


def _data(status: int, body: bytes, client: HttpClient) -> dict[str, Any]:
    try:
        answer: Any = json.loads(body)
    except (ValueError, RecursionError):
        answer = None
    code = answer.get("code") if isinstance(answer, dict) else None
    if status != 200 or code != 200:
        said = answer.get("message") if isinstance(answer, dict) else None
        text = f"The JLCPCB API refused the request (HTTP {status}, code {code})"
        text += f": {str(said)[:200]}." if said else "."
        raise OkmError(
            ErrorKind.NETWORK_ERROR,
            scrub(text, client.settings),
            service="OKM_JLCPCB_API_URL",
            status=status,
        )
    data = answer.get("data")
    return cast("dict[str, Any]", data) if isinstance(data, dict) else {}


def _cell(value: Any) -> Any:
    if isinstance(value, (list, dict)):
        return json.dumps(value)
    return value if value is None or isinstance(value, (str, int, float)) else str(value)
