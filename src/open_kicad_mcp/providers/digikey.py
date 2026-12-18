# SPDX-License-Identifier: Apache-2.0
"""Digi-Key Product Information v4 client: token, keyword search, flattening (A-PRT-11).

Endpoint paths and field names come from Digi-Key's public API documentation and have not been
checked against the live service.
"""

from __future__ import annotations

import hashlib
import json
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any, cast
from urllib.parse import urlencode

from ..errors import ErrorKind, OkmError
from ..settings import Settings
from .http import HttpClient, check_url

API_URL = "https://api.digikey.com"
TOKEN_PATH = "/v1/oauth2/token"
SEARCH_PATH = "/products/v4/search/keyword"
SETTING = "OKM_DIGIKEY_API_URL"
CREDENTIALS = ("OKM_DIGIKEY_CLIENT_ID", "OKM_DIGIKEY_CLIENT_SECRET")
DEFAULT_LOCALE = ("US", "en", "USD")
LIMIT = 8 << 20
THROTTLE_S = 0.25
TOKEN_MARGIN_S = 60
BUSY_WAIT_S = 5.0
#: Packaging names per preference, lower case. CT includes localised cut-tape names.
PACKAGING = {
    "TR": ("tape & reel", "tape and reel", "(tr)"),
    "CT": ("cut tape", "(ct)", "ruban coupé", "gurtabschnitt", "cinta cortada", "nastro tagliato"),
    "DKR": ("digi-reel", "digireel"),
}
REJECTED_HINT = (
    "Digi-Key refused the client id and secret. They must belong to a production app with "
    "access to Product Information v4."
)


def pause(seconds: float) -> None:
    """Waits between requests; tests replace it."""
    time.sleep(seconds)


@dataclass(frozen=True)
class Locale:
    site: str
    language: str
    currency: str

    def headers(self) -> dict[str, str]:
        return {
            "X-DIGIKEY-Locale-Site": self.site,
            "X-DIGIKEY-Locale-Language": self.language,
            "X-DIGIKEY-Locale-Currency": self.currency,
        }

    def as_dict(self) -> dict[str, str]:
        return {"site": self.site, "language": self.language, "currency": self.currency}


def locale(settings: Settings, given: dict[str, str | None] | None) -> Locale:
    given = given or {}
    configured = (
        settings.digikey_locale_site,
        settings.digikey_locale_language,
        settings.digikey_locale_currency,
    )
    names = ("site", "language", "currency")
    values = [given.get(name) or configured[i] or DEFAULT_LOCALE[i] for i, name in enumerate(names)]
    return Locale(*values)


def credentials(settings: Settings) -> tuple[str, str]:
    """The client id and secret, refused before any request when missing or too short."""
    found = [settings.credentials.get(name, "") for name in CREDENTIALS]
    missing = [name for name, value in zip(CREDENTIALS, found, strict=True) if not value]
    short = [name for name, value in zip(CREDENTIALS, found, strict=True) if 0 < len(value) < 4]
    if missing or short:
        raise OkmError(
            ErrorKind.CREDENTIALS_MISSING,
            f"Digi-Key needs {', '.join(missing or short)} in the server's environment"
            + (" (the value is too short to be real)." if short and not missing else "."),
            reason="missing" if missing else "too_short",
            hint="Set them in the environment that starts the server, then restart it.",
            missing=missing or short,
        )
    return found[0], found[1]


@dataclass
class Client:
    settings: Settings
    base: str
    locale: Locale
    client_id: str
    secret: str
    lock: threading.Lock = field(default_factory=threading.Lock)
    token: str | None = None
    expires_at: float = 0
    expires_in: int = 0
    last_request: float = 0
    clock: Callable[[], float] = time.monotonic

    # Messages -------------------------------------------------------------------------------

    def scrub(self, text: str) -> str:
        secrets = sorted(
            (s for s in (self.client_id, self.secret, self.token) if s), key=len, reverse=True
        )
        for value in secrets:
            text = text.replace(value, "***")
        return text

    def _fail(self, kind: ErrorKind, message: str, **fields: Any) -> OkmError:
        return OkmError(kind, self.scrub(message), service=SETTING, **fields)

    # Requests -------------------------------------------------------------------------------

    def _http(self, checkpoint: Callable[[], None]) -> HttpClient:
        return HttpClient(self.settings, SETTING, checkpoint=checkpoint, sleep=pause)

    def _wait_turn(self, http: HttpClient) -> None:
        pause = self.last_request + THROTTLE_S - self.clock()
        if pause > 0:
            http.sleep(pause)
        self.last_request = self.clock()

    def _token(self, http: HttpClient) -> str:
        if self.token and self.clock() < self.expires_at:
            return self.token
        self._wait_turn(http)
        form = urlencode(
            {
                "client_id": self.client_id,
                "client_secret": self.secret,
                "grant_type": "client_credentials",
            }
        ).encode()
        reply = http.send(
            "POST",
            self.base + TOKEN_PATH,
            LIMIT,
            body=form,
            headers={"Content-Type": "application/x-www-form-urlencoded"},
            attempts=2,
            busy_wait=BUSY_WAIT_S,
        )
        if reply.status in (400, 401, 403):
            raise OkmError(
                ErrorKind.CREDENTIALS_MISSING,
                f"Digi-Key refused the credentials (HTTP {reply.status}).",
                reason="rejected",
                hint=REJECTED_HINT,
                missing=list(CREDENTIALS),
            )
        data = self._json(reply.status, reply.body)
        token = data.get("access_token")
        if not isinstance(token, str) or not token:
            raise self._fail(
                ErrorKind.EXTERNAL_TOOL_FAILED, "Digi-Key's token answer had no access token."
            )
        expires = data.get("expires_in")
        self.expires_in = (
            int(expires) if isinstance(expires, (int, float)) and expires > 0 else 1800
        )
        self.token = token
        self.expires_at = self.clock() + max(self.expires_in - TOKEN_MARGIN_S, 0)
        return token

    def search(
        self, keywords: str, limit: int, offset: int, checkpoint: Callable[[], None]
    ) -> dict[str, Any]:
        http = self._http(checkpoint)
        body = json.dumps({"Keywords": keywords, "Limit": limit, "Offset": offset}).encode()
        with self.lock:
            for attempt in range(2):
                token = self._token(http)
                self._wait_turn(http)
                reply = http.send(
                    "POST",
                    self.base + SEARCH_PATH,
                    LIMIT,
                    body=body,
                    headers={
                        "Authorization": f"Bearer {token}",
                        "X-DIGIKEY-Client-Id": self.client_id,
                        "Content-Type": "application/json",
                        "Accept": "application/json",
                        **self.locale.headers(),
                    },
                    attempts=2,
                    busy_wait=BUSY_WAIT_S,
                )
                if reply.status == 401 and attempt == 0:
                    self.token = None
                    continue
                if reply.status == 401:
                    raise OkmError(
                        ErrorKind.CREDENTIALS_MISSING,
                        "Digi-Key refused the access token twice.",
                        reason="rejected",
                        hint=REJECTED_HINT,
                        missing=list(CREDENTIALS),
                    )
                if reply.status == 404:
                    shown = "/".join(self.locale.as_dict().values())
                    raise self._fail(
                        ErrorKind.EXTERNAL_TOOL_FAILED,
                        f"Digi-Key answered 404, which usually means it rejected the locale "
                        f"headers (site/language/currency {shown}).",
                        reason="locale_rejected",
                        locale=self.locale.as_dict(),
                    )
                return self._json(reply.status, reply.body)
        raise AssertionError("unreachable")

    def _json(self, status: int, body: bytes) -> dict[str, Any]:
        start = body[:200].decode("utf-8", "replace")
        if status != 200:
            raise self._fail(
                ErrorKind.EXTERNAL_TOOL_FAILED,
                f"Digi-Key answered HTTP {status}: {start}",
                status=status,
            )
        try:
            data: Any = json.loads(body)
        except (ValueError, RecursionError):
            data = None
        if not isinstance(data, dict):
            raise self._fail(
                ErrorKind.EXTERNAL_TOOL_FAILED, f"Digi-Key's answer was not a JSON object: {start}"
            )
        return cast("dict[str, Any]", data)


_clients_lock = threading.Lock()
_clients: dict[tuple[str, Locale, str], Client] = {}


def client(settings: Settings, chosen: Locale) -> Client:
    """One client per address, locale and credentials, so a changed secret starts afresh."""
    client_id, secret = credentials(settings)
    base = check_url((settings.digikey_api_url or API_URL).rstrip("/"), SETTING)
    fingerprint = hashlib.sha256(f"{client_id}\0{secret}".encode()).hexdigest()
    with _clients_lock:
        key = (base, chosen, fingerprint)
        if key not in _clients:
            _clients[key] = Client(settings, base, chosen, client_id, secret)
        found = _clients[key]
        found.settings = settings
        return found


# Products ---------------------------------------------------------------------------------------


def _dict(value: Any) -> dict[str, Any]:
    return cast("dict[str, Any]", value) if isinstance(value, dict) else {}


def _list(value: Any) -> list[dict[str, Any]]:
    items = cast("list[Any]", value) if isinstance(value, list) else []
    return [cast("dict[str, Any]", i) for i in items if isinstance(i, dict)]


def _str(value: Any) -> str | None:
    return value if isinstance(value, str) and value else None


def _number(value: Any) -> float | None:
    return float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else None


def choose_variation(product: dict[str, Any], prefer: str | None) -> dict[str, Any] | None:
    variations = _list(product.get("ProductVariations"))
    if prefer:
        for variation in variations:
            name = (_str(_dict(variation.get("PackageType")).get("Name")) or "").lower()
            if any(word in name for word in PACKAGING[prefer]):
                return variation
    return variations[0] if variations else None


def flatten(product: dict[str, Any], prefer: str | None) -> dict[str, Any]:
    chosen = choose_variation(product, prefer)
    status = _dict(product.get("ProductStatus"))
    status_id = status.get("Id")
    status_id = status_id if isinstance(status_id, int) else None
    description = _dict(product.get("Description"))
    variations = [
        {
            "digikey_part_number": _str(v.get("DigiKeyProductNumber")),
            "packaging": _str(_dict(v.get("PackageType")).get("Name")),
            "minimum_order_quantity": _whole(v.get("MinimumOrderQuantity")),
            "pricing": [
                {
                    "quantity": _whole(p.get("BreakQuantity")),
                    "unit_price": _number(p.get("UnitPrice")),
                }
                for p in _list(v.get("StandardPricing"))
            ],
        }
        for v in _list(product.get("ProductVariations"))
    ]
    return {
        "mpn": _str(product.get("ManufacturerProductNumber")),
        "manufacturer": _str(_dict(product.get("Manufacturer")).get("Name")),
        "digikey_part_number": _str(chosen.get("DigiKeyProductNumber")) if chosen else None,
        "packaging": _str(_dict(chosen.get("PackageType")).get("Name")) if chosen else None,
        "description": _str(description.get("ProductDescription"))
        or _str(description.get("DetailedDescription")),
        "status_id": status_id,
        "status": _str(status.get("Status")),
        # Decided from the id, never the localised text. Id 0 as active is unverified.
        "active": status_id == 0,
        "quantity_available": _whole(product.get("QuantityAvailable")) or 0,
        "unit_price": _number(product.get("UnitPrice")),
        "marketplace": bool(chosen.get("MarketPlace")) if chosen else False,
        "datasheet_url": _str(product.get("DatasheetUrl")),
        "product_url": _str(product.get("ProductUrl")),
        "parameters": [
            {"name": _str(p.get("ParameterText")) or "", "value": _str(p.get("ValueText")) or ""}
            for p in _list(product.get("Parameters"))
        ],
        "variations": variations,
    }


def _whole(value: Any) -> int | None:
    number = _number(value)
    return int(number) if number is not None else None


def products(answer: dict[str, Any]) -> list[dict[str, Any]]:
    return _list(answer.get("Products"))
