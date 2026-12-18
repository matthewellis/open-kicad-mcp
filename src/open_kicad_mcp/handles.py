# SPDX-License-Identifier: Apache-2.0
"""Explicit, opaque state handles (docs/spec/00-architecture.md section 6)."""

from __future__ import annotations

import base64
import hashlib
import json
from collections.abc import Iterable
from typing import Any

from .errors import ErrorKind, OkmError

_PROFILE_PREFIX = "tp1."


def file_revision(data: bytes) -> str:
    return "r1:" + hashlib.sha256(data).hexdigest()[:32]


def live_revision(data: bytes) -> str:
    return "l1:" + hashlib.sha256(data).hexdigest()[:32]


def plan_revision(tool: str, inputs: Any, revisions: dict[str, str], plan: Any) -> str:
    canonical = json.dumps(
        [tool, inputs, revisions, plan], sort_keys=True, separators=(",", ":"), ensure_ascii=False
    )
    return "p1:" + hashlib.sha256(canonical.encode()).hexdigest()[:32]


def encode_profile(toolsets: Iterable[str]) -> str:
    # load order is kept, because get_active_toolsets reports it
    payload = ",".join(dict.fromkeys(toolsets)).encode()
    check = hashlib.sha256(payload).digest()[:4]
    return _PROFILE_PREFIX + base64.urlsafe_b64encode(check + payload).decode().rstrip("=")


def decode_profile(handle: str) -> tuple[str, ...]:
    """Return the toolset names in ``handle``; names this build lacks are not checked here."""
    try:
        if not handle.startswith(_PROFILE_PREFIX):
            raise ValueError("unknown prefix")
        body = handle[len(_PROFILE_PREFIX) :]
        raw = base64.b64decode(body + "=" * (-len(body) % 4), altchars=b"-_", validate=True)
        check, payload = raw[:4], raw[4:]
        if len(check) != 4 or hashlib.sha256(payload).digest()[:4] != check:
            raise ValueError("bad checksum")
        return tuple(n for n in payload.decode().split(",") if n)
    except ValueError as exc:
        raise OkmError(
            ErrorKind.INVALID_ARGUMENT,
            "The toolset profile handle is not valid.",
            reason="malformed_profile",
            field="toolset_profile",
        ) from exc
