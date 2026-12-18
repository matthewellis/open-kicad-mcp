# SPDX-License-Identifier: Apache-2.0
"""HTTPS requests with time limits, retries and resumable downloads (A-PRT-02).

The calls block. Run them in a worker thread and pass ``checkpoint`` to allow cancellation.
"""

from __future__ import annotations

import http.client
import json
import re
import ssl
import time
import urllib.error
import urllib.request
from collections.abc import Callable, Generator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from functools import partial
from pathlib import Path
from typing import Any, BinaryIO, NoReturn, TypeVar
from urllib.parse import urlsplit, urlunsplit

from ..errors import ErrorKind, OkmError
from ..settings import Settings, is_loopback
from .gate import scrub

CONNECT_TIMEOUT_S = 15
READ_TIMEOUT_S = 60
ATTEMPTS = 3
BACKOFF_S = 0.3
MAX_RETRY_AFTER_S = 30
BLOCK = 1 << 18
T = TypeVar("T")
USER_AGENT = "Mozilla/5.0 (compatible; parts-catalogue-client)"


def public_url(url: str) -> str:
    """The URL without the parts that can hold a secret."""
    parts = urlsplit(url)
    host = parts.netloc.rpartition("@")[2]
    return urlunsplit((parts.scheme, host, parts.path, "", ""))


def check_url(url: str, setting: str) -> str:
    """Accept HTTPS, or HTTP on this machine, which the tests use."""
    try:
        parts = urlsplit(url)
    except ValueError:
        parts = urlsplit("")
    host = parts.hostname or ""
    secure = parts.scheme == "https" or (parts.scheme == "http" and is_loopback(host))
    if not secure or not host or "@" in parts.netloc:
        raise OkmError(
            ErrorKind.INVALID_CONFIGURATION,
            f"{setting} must be an https URL without a user name or password.",
            reason="url",
            field=setting,
        )
    return url


class _HttpConnection(http.client.HTTPConnection):
    def __init__(self, *args: Any, read_timeout: float = READ_TIMEOUT_S, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.read_timeout = read_timeout

    def connect(self) -> None:
        super().connect()
        self.sock.settimeout(self.read_timeout)


class _HttpsConnection(http.client.HTTPSConnection):
    def __init__(self, *args: Any, read_timeout: float = READ_TIMEOUT_S, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.read_timeout = read_timeout

    def connect(self) -> None:
        super().connect()
        self.sock.settimeout(self.read_timeout)


class _HttpHandler(urllib.request.HTTPHandler):
    def __init__(self, read_timeout: float) -> None:
        super().__init__()
        self.read_timeout = read_timeout

    def http_open(self, req: urllib.request.Request) -> http.client.HTTPResponse:
        return self.do_open(partial(_HttpConnection, read_timeout=self.read_timeout), req)


class _HttpsHandler(urllib.request.HTTPSHandler):
    def __init__(self, read_timeout: float) -> None:
        super().__init__()
        self.read_timeout = read_timeout

    def https_open(self, req: urllib.request.Request) -> http.client.HTTPResponse:
        return self.do_open(
            partial(_HttpsConnection, read_timeout=self.read_timeout),
            req,
            context=ssl.create_default_context(),
        )


#: Headers that every request may carry anywhere; any other may hold a credential.
_PLAIN_HEADERS = frozenset({"user-agent", "range", "if-range", "accept", "connection", "host"})


def _origin(url: str) -> tuple[str, str, int | None]:
    parts = urlsplit(url)
    return parts.scheme, (parts.hostname or "").lower(), parts.port


class _Redirects(urllib.request.HTTPRedirectHandler):
    def __init__(self, check: Callable[[str], None] | None) -> None:
        self.check = check

    def redirect_request(
        self, req: urllib.request.Request, fp: Any, code: int, msg: str, headers: Any, newurl: str
    ) -> urllib.request.Request | None:
        old, new = urlsplit(req.full_url), urlsplit(newurl)
        local = old.scheme == "http" and new.scheme == "http" and is_loopback(new.hostname or "")
        if new.scheme != "https" and not local:
            raise urllib.error.URLError("the server redirected to an address without HTTPS")
        sent = {name.lower() for name in (*req.headers, *req.unredirected_hdrs)}
        if sent - _PLAIN_HEADERS and _origin(req.full_url) != _origin(newurl):
            # urllib would send the same headers, credentials included, to the new address.
            raise OkmError(
                ErrorKind.NETWORK_ERROR,
                f"{public_url(req.full_url)} redirected to another address, {public_url(newurl)}; "
                "the request carries credentials, so it was not followed.",
                reason="redirect_refused",
                url=public_url(newurl),
            )
        if self.check is not None:
            self.check(newurl)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _opener(
    url: str, check: Callable[[str], None] | None = None, read_timeout: float = READ_TIMEOUT_S
) -> urllib.request.OpenerDirector:
    # urllib's default handlers also open file:, ftp: and data: addresses; refuse them here.
    parts = urlsplit(url)
    if parts.scheme != "https" and not (
        parts.scheme == "http" and is_loopback(parts.hostname or "")
    ):
        raise urllib.error.URLError(f"{public_url(url)} is not an https address")
    handlers: list[urllib.request.BaseHandler] = [
        _HttpHandler(read_timeout),
        _HttpsHandler(read_timeout),
        _Redirects(check),
    ]
    if is_loopback(urlsplit(url).hostname or ""):
        handlers.append(urllib.request.ProxyHandler({}))
    return urllib.request.build_opener(*handlers)


@dataclass(frozen=True)
class Reply:
    status: int
    headers: Any
    body: bytes

    def json(self) -> Any:
        return json.loads(self.body.decode("utf-8"))


@dataclass(frozen=True)
class Download:
    #: Bytes received now, without those kept from an earlier try.
    received: int
    last_modified: str | None


class _RetryError(Exception):
    def __init__(self, message: str, status: int | None = None, wait: float | None = None) -> None:
        super().__init__(message)
        self.status = status
        self.wait = wait


def _nothing() -> None: ...


@dataclass
class HttpClient:
    settings: Settings
    #: The setting that holds the address, for messages.
    service: str
    checkpoint: Callable[[], None] = _nothing
    sleep: Callable[[float], None] = field(default=time.sleep)
    #: Called with each redirect target; raises to refuse it.
    redirect_check: Callable[[str], None] | None = None
    #: How a response over its size limit is refused.
    size_reason: str = "feed_integrity"
    size_field: str = "source"
    #: How long a reply may stay silent, in seconds; the services' own limits may be shorter.
    read_timeout: float = READ_TIMEOUT_S

    def shown(self, url: str) -> str:
        """The URL as a result, an error or a stored record may show it."""
        return scrub(public_url(url), self.settings)

    def get_text(self, url: str, limit: int, headers: Mapping[str, str] | None = None) -> str:
        """The body of ``url``. ``headers`` may hold secrets: errors never show their values."""

        def run() -> str:
            with self._open(url, dict(headers or {})) as response:
                data = response.read(limit + 1)
            if len(data) > limit:
                self._too_large(url, limit)
            return data.decode("utf-8", "replace")

        try:
            return self._with_retries(url, run)
        except OkmError as exc:
            # The whole value, and its words, such as the token after "Token " or "Bearer ".
            values = (headers or {}).values()
            secrets = [w for v in values for w in (v, *v.split()) if len(w) >= 6]
            if not secrets:
                raise
            raise _hidden(exc, secrets) from None

    def send(
        self,
        method: str,
        url: str,
        limit: int,
        *,
        body: bytes | None = None,
        headers: dict[str, str] | None = None,
        attempts: int = ATTEMPTS,
        busy_wait: float | None = None,
    ) -> Reply:
        """One request, retried on 429, 5xx and network errors. Other statuses are returned.

        ``busy_wait`` is the pause after a 429 without a usable Retry-After.
        """

        def run() -> Reply:
            request = urllib.request.Request(  # noqa: S310 - _opener allows https and loopback only
                url,
                data=body,
                method=method,
                headers={"User-Agent": USER_AGENT, **(headers or {})},
            )
            try:
                response = _opener(url, self.redirect_check, self.read_timeout).open(
                    request, timeout=CONNECT_TIMEOUT_S
                )
            except urllib.error.HTTPError as exc:
                response = exc
            with response:
                status = response.status or 0
                if status == 429 or status >= 500:
                    wait = retry_after(response.headers.get("Retry-After"))
                    if status == 429 and wait is None:
                        wait = busy_wait
                    raise _RetryError("the server is busy or failing", status, wait)
                declared = response.headers.get("Content-Length", "")
                if declared.isdigit() and int(declared) > limit:
                    self._too_large(url, limit)
                data = response.read(limit + 1)
            if len(data) > limit:
                self._too_large(url, limit)
            return Reply(status, response.headers, data)

        return self._with_retries(url, run, attempts)

    def download(self, url: str, target: Path, limit: int) -> Download:
        """Fetch ``url`` into ``target``, continuing a partial file from an earlier try.

        ``target`` is left in place on failure, so that a later call can continue.
        """
        received = 0

        def run() -> str | None:
            nonlocal received
            note = _Note.load(target)
            have = target.stat().st_size if target.exists() else 0
            headers = {}
            if have and note.validator:
                # Without If-Range, a file that changed since would be joined to the old part.
                headers = {"Range": f"bytes={have}-", "If-Range": note.validator}
            with self._open(url, headers) as response:
                status = response.status
                content_range = response.headers.get("Content-Range", "")
                if status == 416:
                    if content_range == f"bytes */{have}":
                        return note.last_modified
                    target.unlink()
                    raise _RetryError("the server refused to continue the download", status)
                if status == 206 and not content_range.startswith(f"bytes {have}-"):
                    target.unlink()
                    raise _RetryError("the server continued at the wrong place", status)
                if status != 206:
                    have = 0
                    note = _Note.of(response.headers)
                    note.save(target)
                expected = response.headers.get("Content-Length", "")
                end = have + int(expected) if expected.isdigit() else None
                if (end or 0) > limit:
                    self._too_large(url, limit)
                with target.open("ab" if have else "wb") as stream:
                    while block := response.read(BLOCK):
                        self.checkpoint()
                        have += len(block)
                        if have > limit:
                            self._too_large(url, limit)
                        _write(stream, block)
                        received += len(block)
                if end is not None and have < end:
                    raise _RetryError("the connection closed early", status)
                return note.last_modified

        return Download(last_modified=self._with_retries(url, run), received=received)

    def _with_retries(self, url: str, run: Callable[[], T], attempts: int = ATTEMPTS) -> T:
        if self.settings.offline:
            raise OkmError(
                ErrorKind.NETWORK_ERROR,
                "The server is in offline mode (OKM_OFFLINE).",
                reason="offline_mode",
                service=self.service,
            )
        attempts = max(1, min(attempts, ATTEMPTS))
        for attempt in range(1, attempts + 1):
            self.checkpoint()
            try:
                return run()
            except (_RetryError, urllib.error.URLError, http.client.HTTPException, OSError) as exc:
                if attempt == attempts:
                    self._fail(url, exc)
                wait = exc.wait if isinstance(exc, _RetryError) else None
                self.sleep(BACKOFF_S * 2 ** (attempt - 1) if wait is None else wait)
        raise AssertionError("unreachable")

    @contextmanager
    def _open(
        self, url: str, headers: dict[str, str]
    ) -> Generator[http.client.HTTPResponse, None, None]:
        # _opener allows https, and http on this machine, only.
        request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, **headers})  # noqa: S310
        try:
            response = _opener(url, self.redirect_check, self.read_timeout).open(
                request, timeout=CONNECT_TIMEOUT_S
            )
        except urllib.error.HTTPError as exc:
            status = exc.code
            if status == 429 or status >= 500:
                wait = retry_after(exc.headers.get("Retry-After"))
                exc.close()
                raise _RetryError("the server is busy or failing", status, wait) from None
            if status != 416:
                exc.close()
                self._fail(url, _RetryError("the server refused the request", status))
            response = exc
        with response:
            yield response  # pyright: ignore[reportReturnType]

    def _fail(self, url: str, exc: Exception) -> NoReturn:
        status = exc.status if isinstance(exc, _RetryError) else None
        cause = exc.reason if isinstance(exc, urllib.error.URLError) else exc
        text = f"{self.shown(url)} could not be fetched: {cause}"
        raise OkmError(
            ErrorKind.NETWORK_ERROR,
            scrub(text + (f" (HTTP {status})." if status else "."), self.settings),
            service=self.service,
            status=status,
            url=self.shown(url),
        ) from None

    def _too_large(self, url: str, limit: int) -> NoReturn:
        raise OkmError(
            ErrorKind.INVALID_ARGUMENT,
            f"{self.shown(url)} is larger than {limit} bytes.",
            reason=self.size_reason,
            field=self.size_field,
        )


def _hidden(exc: OkmError, secrets: list[str]) -> OkmError:
    """``exc`` with every secret value removed from its message and fields."""

    def clean(value: Any) -> Any:
        if not isinstance(value, str):
            return value
        for secret in sorted(secrets, key=len, reverse=True):
            value = value.replace(secret, "***")
        return value

    fields = {name: clean(value) for name, value in exc.fields.items()}
    return OkmError(exc.kind, clean(exc.message), reason=exc.reason, hint=clean(exc.hint), **fields)


def _write(stream: BinaryIO, block: bytes) -> None:
    try:
        stream.write(block)
    except OSError as exc:
        # Kept apart from network failures, which are also OSErrors.
        raise OkmError(
            ErrorKind.INTERNAL_ERROR,
            f"The download could not be saved: {exc.strerror}.",
            reason="disk_write_failed",
        ) from exc


def retry_after(value: str | None) -> float | None:
    if not value:
        return None
    if re.fullmatch(r"\d+", value.strip()):
        wait = float(value)
    else:
        try:
            when = parsedate_to_datetime(value)
            wait = (when - datetime.now(UTC)).total_seconds()
        except (TypeError, ValueError):
            return None
    return min(max(wait, 0), MAX_RETRY_AFTER_S)


@dataclass(frozen=True)
class _Note:
    """What the server said about a file, kept beside the partial download."""

    validator: str | None = None
    last_modified: str | None = None

    @staticmethod
    def of(headers: Any) -> _Note:
        etag, modified = headers.get("ETag"), headers.get("Last-Modified")
        strong = etag if etag and not etag.startswith("W/") else None
        return _Note(strong or modified, modified)

    @staticmethod
    def load(target: Path) -> _Note:
        try:
            data = json.loads(_note_path(target).read_text("utf-8"))
            return _Note(data["validator"], data["last_modified"])
        except (OSError, ValueError, KeyError, TypeError):
            return _Note()

    def save(self, target: Path) -> None:
        text = json.dumps({"validator": self.validator, "last_modified": self.last_modified})
        _note_path(target).write_text(text, "utf-8")


def _note_path(target: Path) -> Path:
    return target.with_name(target.name + ".json")
