# SPDX-License-Identifier: Apache-2.0
"""The project's part-evidence file, ``.okm/part_evidence.json`` (A-PRT-09)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, cast

from open_kicad_mcp.errors import ErrorKind, OkmError
from open_kicad_mcp.kicad.safety import atomic_write, document_lock, ensure_state_dir
from open_kicad_mcp.settings import Settings, resolve_path

FORMAT, VERSION = "okm-part-evidence", 1


def evidence_path(project_dir: Path, settings: Settings) -> Path:
    # A link must not lead the write outside the allowed roots.
    return resolve_path(str(project_dir / ".okm" / "part_evidence.json"), settings)


def read_evidence(path: Path) -> dict[str, Any]:
    """The file's content, or a new one. A file this version cannot extend is refused."""
    try:
        data: Any = json.loads(path.read_bytes())
    except FileNotFoundError:
        return {"format": FORMAT, "version": VERSION, "records": []}
    except (OSError, ValueError, RecursionError) as exc:
        raise _unusable(path, "it cannot be read") from exc
    if not isinstance(data, dict):
        raise _unusable(path, "it is not a JSON object")
    content = cast("dict[str, Any]", data)
    version = content.get("version")
    if content.get("format") != FORMAT:
        raise _unusable(path, f"its format is not {FORMAT}")
    if not isinstance(version, int) or version > VERSION:
        raise _unusable(path, f"its version is {version}, newer than {VERSION}")
    if not isinstance(content.get("records"), list):
        raise _unusable(path, "it has no list of records")
    return content


def append_evidence(path: Path, record: dict[str, Any], settings: Settings) -> None:
    ensure_state_dir(path.parent.parent)
    with document_lock(path, settings.lock_dir):
        content = read_evidence(path)
        content["records"].append(record)
        atomic_write(path, json.dumps(content, indent=2, ensure_ascii=False).encode() + b"\n")


def _unusable(path: Path, why: str) -> OkmError:
    return OkmError(
        ErrorKind.CONFLICT,
        f"The evidence file cannot be extended: {why}. Nothing was written.",
        reason="evidence_format",
        hint="Move the file away to start a new one.",
        paths=[str(path)],
    )
