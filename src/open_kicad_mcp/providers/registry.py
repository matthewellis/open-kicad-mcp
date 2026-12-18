# SPDX-License-Identifier: Apache-2.0
"""Client for an open parts registry, and the rules for files taken from it (A-PRT-10).

Everything the registry sends is untrusted: JSON is size-capped and shape-checked, file
addresses must be on the registry's own host or an allowed one, and the name of a file written
to disk comes from a fixed list of extensions.
"""

from __future__ import annotations

import os
import re
import shutil
import tempfile
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal, cast
from urllib.parse import quote, urlsplit

from ..errors import ErrorKind, OkmError
from ..settings import Settings, is_loopback
from .http import HttpClient, check_url, public_url

JSON_LIMIT = 20 << 20
FILE_LIMIT = 50 << 20
INDEX_SECONDS = 600
SETTING = "OKM_PARTS_REGISTRY_URL"
HOSTS_SETTING = "OKM_PARTS_REGISTRY_ASSET_HOSTS"

Format = Literal["kicad_mod", "kicad_sym", "step"]
#: format -> (key under ``files``, allowed extensions; the first is the default)
FORMATS: dict[Format, tuple[str, tuple[str, ...]]] = {
    "kicad_mod": ("footprint", (".kicad_mod",)),
    "kicad_sym": ("symbol", (".kicad_sym",)),
    "step": ("model_3d", (".step", ".stp", ".stpz", ".wrl", ".glb")),
}

_index_lock = threading.Lock()
_index_cache: dict[str, tuple[float, list[dict[str, Any]]]] = {}


def base_url(settings: Settings) -> str:
    raw = (settings.parts_registry_url or "").strip().rstrip("/")
    if not raw:
        raise OkmError(
            ErrorKind.CREDENTIALS_MISSING,
            f"No parts registry is configured: set {SETTING} to its address.",
            reason="missing",
            hint="There is no default registry; choose one you trust.",
            missing=[SETTING],
        )
    return check_url(raw, SETTING)


def client(
    settings: Settings, checkpoint: Callable[[], None], check: Callable[[str], None] | None = None
) -> HttpClient:
    return HttpClient(
        settings,
        SETTING,
        checkpoint=checkpoint,
        redirect_check=check,
        size_reason="file_too_large",
        size_field="id",
    )


def _bad_shape(what: str) -> OkmError:
    return OkmError(
        ErrorKind.INVALID_ARGUMENT,
        f"The registry's {what} is not in the expected shape.",
        reason="registry_shape",
        field="registry",
    )


def _json(http: HttpClient, url: str, what: str) -> tuple[int, Any]:
    reply = http.send("GET", url, JSON_LIMIT, headers={"Accept": "application/json"})
    if reply.status == 404:
        return 404, None
    if reply.status != 200:
        raise OkmError(
            ErrorKind.NETWORK_ERROR,
            f"{http.shown(url)} answered HTTP {reply.status}.",
            service=SETTING,
            status=reply.status,
            url=http.shown(url),
        )
    try:
        return 200, reply.json()
    except (ValueError, RecursionError):
        raise _bad_shape(what) from None


def index(http: HttpClient, base: str) -> list[dict[str, Any]]:
    """The registry's part list, kept for ten minutes per address."""
    now = time.monotonic()
    with _index_lock:
        cached = _index_cache.get(base)
        if cached and now - cached[0] < INDEX_SECONDS:
            return cached[1]
    status, data = _json(http, f"{base}/parts.json", "index")
    parts = data.get("parts") if isinstance(data, dict) else None
    if status == 404 or not isinstance(parts, list):
        raise _bad_shape("index")
    entries = [
        cast("dict[str, Any]", p)
        for p in cast("list[Any]", parts)
        if isinstance(p, dict) and isinstance(cast("dict[str, Any]", p).get("id"), str)
    ]
    with _index_lock:
        _index_cache[base] = (now, entries)
    return entries


def record(http: HttpClient, base: str, part_id: str) -> dict[str, Any]:
    status, data = _json(http, f"{base}/parts/{quote(part_id, safe='')}.json", "part record")
    if status == 404:
        raise OkmError(
            ErrorKind.NOT_FOUND,
            f"The registry has no part {part_id}.",
            what="registry_part",
            name=part_id,
        )
    if not isinstance(data, dict):
        raise _bad_shape("part record")
    return cast("dict[str, Any]", data)


def text(value: Any) -> str:
    return value.strip() if isinstance(value, str) else ""


def files_of(entry: dict[str, Any]) -> dict[str, str]:
    files = entry.get("files")
    if not isinstance(files, dict):
        return {}
    return {
        str(k): v.strip()
        for k, v in cast("dict[str, Any]", files).items()
        if isinstance(v, str) and v.strip()
    }


# Search ------------------------------------------------------------------------------------------


def _keywords(entry: dict[str, Any]) -> str:
    raw = entry.get("keywords")
    if isinstance(raw, list):
        return " ".join(text(k) for k in cast("list[Any]", raw))
    return text(raw)


def matches(entry: dict[str, Any], tokens: list[str], category: str | None) -> bool:
    fields = ("name", "id", "family", "category", "manufacturer")
    haystack = " ".join([*(text(entry.get(f)) for f in fields), _keywords(entry)]).lower()
    if not all(token in haystack for token in tokens):
        return False
    if category:
        wanted = category.strip().lower()
        return any(wanted in text(entry.get(f)).lower() for f in ("category", "family"))
    return True


def rank(entry: dict[str, Any], query: str) -> tuple[int, int, str]:
    wanted = query.strip().lower()
    exact = wanted in (text(entry.get("id")).lower(), text(entry.get("name")).lower())
    return (not exact, entry.get("verified") is not True, text(entry.get("name")).lower())


# Files -------------------------------------------------------------------------------------------


def allowed_asset(url: str, base: str, extra_hosts: tuple[str, ...]) -> str | None:
    """Why the asset address is refused, or None when it may be fetched."""
    try:
        parts, home = urlsplit(url), urlsplit(base)
        host, home_host = (parts.hostname or "").lower(), (home.hostname or "").lower()
    except ValueError:
        return f"{url[:200]} is not a valid address"
    local = parts.scheme == "http" and is_loopback(host) and is_loopback(home_host)
    if parts.scheme != "https" and not local:
        return f"{public_url(url)} does not use HTTPS"
    if not host or "@" in parts.netloc:
        return f"{public_url(url)} has no plain host name"
    listed = {h.strip().lower() for h in extra_hosts}
    if host == home_host or host.endswith("." + home_host) or host in listed:
        return None
    return f"the host {host} is neither the registry's host nor listed in {HOSTS_SETTING}"


def blocked(reason: str) -> OkmError:
    return OkmError(
        ErrorKind.PLAN_BLOCKED,
        f"The file was not downloaded: {reason}.",
        reasons=[reason],
        hint=f"Add the host to {HOSTS_SETTING} if you trust it.",
    )


def file_name(url: str, part_id: str, extensions: tuple[str, ...]) -> str:
    """A safe name: the URL's own if its extension is allowed, else one made from the id."""
    # The last part of a URL path, empty for one that ends in /.
    base = os.path.basename(urlsplit(url).path)  # noqa: PTH119
    if not base.lower().endswith(extensions):
        base = part_id + extensions[0]
    name = re.sub(r"[^A-Za-z0-9._-]", "_", base).lstrip(".")
    if not name.lower().endswith(extensions) or name.lower() in extensions:
        name = "part" + extensions[0]
    return name


@dataclass(frozen=True)
class Saved:
    path: Path
    size: int


def save(http: HttpClient, url: str, target: Path, cache: Path, *, overwrite: bool) -> Saved:
    """Download into the cache, then move into place through a temporary sibling."""
    cache.mkdir(parents=True, exist_ok=True)
    work = Path(tempfile.mkdtemp(prefix="registry-", dir=cache))
    try:
        part = work / "download"
        http.download(url, part, FILE_LIMIT)
        handle, temporary = tempfile.mkstemp(prefix=".okm-", suffix=".part", dir=target.parent)
        os.close(handle)
        try:
            shutil.copyfile(part, temporary)
            if not overwrite and target.exists():
                raise exists(target)
            Path(temporary).replace(target)
        finally:
            Path(temporary).unlink(missing_ok=True)
        return Saved(target, target.stat().st_size)
    finally:
        shutil.rmtree(work, ignore_errors=True)


def exists(target: Path) -> OkmError:
    return OkmError(
        ErrorKind.CONFLICT,
        f"{target} already exists.",
        reason="target_exists",
        path=str(target),
        hint="Pass overwrite: true to replace it.",
    )
