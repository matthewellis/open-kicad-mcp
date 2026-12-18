# SPDX-License-Identifier: Apache-2.0
"""LCSC's public product-detail lookup, for datasheet addresses (A-PRT-08)."""

from __future__ import annotations

from typing import Any
from urllib.parse import quote

from ..errors import ErrorKind, OkmError
from .http import HttpClient, check_url

API_URL = "https://wmsc.lcsc.com"
#: Not confirmed against the live service.
DETAIL_PATH = "/ftps/wm/product/detail"
LIMIT = 2 << 20
#: A-PRT-08: the lookup gives up after 15 s of silence.
READ_TIMEOUT_S = 15


def datasheet_url(client: HttpClient, base: str | None, number: int) -> str | None:
    """The datasheet address LCSC gives for C<number>, or None when it gives none."""
    root = check_url((base or API_URL).rstrip("/"), "OKM_LCSC_API_URL")
    reply = client.send("GET", f"{root}{DETAIL_PATH}?productCode={quote(f'C{number}')}", LIMIT)
    if reply.status == 404:
        return None
    try:
        answer: Any = reply.json()
    except (ValueError, RecursionError):
        answer = None
    if reply.status != 200 or not isinstance(answer, dict):
        raise OkmError(
            ErrorKind.NETWORK_ERROR,
            f"LCSC answered HTTP {reply.status} without a product record.",
            service="OKM_LCSC_API_URL",
            status=reply.status,
        )
    result = answer.get("result")
    if not isinstance(result, dict):
        return None
    for key in ("pdfUrl", "datasheetUrl", "datasheet"):
        value = result.get(key)
        if isinstance(value, str) and value.strip().startswith(("https://", "http://")):
            return value.strip()
    return None
