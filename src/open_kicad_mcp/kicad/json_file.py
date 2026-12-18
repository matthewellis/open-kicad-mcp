# SPDX-License-Identifier: Apache-2.0
"""KiCad's JSON files (.kicad_pro, .kicad_prl and the settings files), written as KiCad does."""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any, cast

from ..errors import ErrorKind, OkmError
from .sexpr import read_bytes

Json = dict[str, Any]
MISSING: Any = object()


def parse_json(data: bytes, path: Path, *, kind: ErrorKind = ErrorKind.INVALID_ARGUMENT) -> Json:
    """The object in ``data``. ``kind`` is the error for content that is not a JSON object."""
    try:
        value: Any = json.loads(data.decode("utf-8-sig"))
        if not isinstance(value, dict):
            raise ValueError("it does not hold an object")
    except (ValueError, RecursionError) as exc:
        raise OkmError(
            kind,
            f"{path.name} is not a valid KiCad JSON file: {exc}",
            reason="parse_failed",
            path=str(path),
        ) from exc
    return cast(Json, value)


def read_json(path: Path) -> Json:
    return parse_json(read_bytes(path), path)


def dump_json(value: Json, like: bytes = b"\n") -> bytes:
    """``value`` in KiCad's layout, with the byte order mark and line ends of ``like``."""
    text = json.dumps(value, indent=2, ensure_ascii=False)
    tail = re.search(rb"\s*\Z", like)
    data = text.encode() + (tail[0] if tail else b"")
    if b"\r\n" in like:
        data = data.replace(b"\r\n", b"\n").replace(b"\n", b"\r\n")
    return (b"\xef\xbb\xbf" if like.startswith(b"\xef\xbb\xbf") else b"") + data


def get_at(value: Any, path: tuple[str, ...]) -> Any:
    """The value below ``path``, or ``MISSING``. Numeric segments index arrays."""
    for part in path:
        if isinstance(value, dict) and part in value:
            value = cast(Json, value)[part]
        elif isinstance(value, list) and part.isdecimal() and int(part) < len(cast(Any, value)):
            value = cast("list[Any]", value)[int(part)]
        else:
            return MISSING
    return value


def set_at(value: Json, path: tuple[str, ...], new: Any) -> None:
    """Set the value below ``path``, adding objects on the way. ``MISSING`` deletes it."""
    node: Any = value
    for part in path[:-1]:
        child = get_at(node, (part,))
        if child is MISSING or child is None:
            if new is MISSING:
                return
            child = {}
            _put(node, part, child)
        node = child
    if new is not MISSING:
        _put(node, path[-1], new)
    elif get_at(node, path[-1:]) is not MISSING:
        del node[int(path[-1]) if isinstance(node, list) else path[-1]]


def _put(node: Any, key: str, value: Any) -> None:
    if isinstance(node, dict):
        node[key] = value
    elif isinstance(node, list) and key.isdecimal() and int(key) < len(cast(Any, node)):
        node[int(key)] = value
    else:
        raise OkmError(
            ErrorKind.INVALID_ARGUMENT,
            f"There is no place for {key!r} in the file.",
            reason="no_such_parent",
            field="key_path",
        )
