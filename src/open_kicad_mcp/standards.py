# SPDX-License-Identifier: Apache-2.0
"""The one loader for numeric tables transcribed from standards (``data/standards/``).

Each file covers one standard and opens with a ``source`` record (standard, edition, tables) and a
``verification`` record saying how the numbers were checked. A user file of the same name under
``<data_dir>/standards/`` replaces the packaged one.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, cast

from .errors import ErrorKind, OkmError
from .settings import Settings

PACKAGED = Path(__file__).parent / "data" / "standards"


def load_table(name: str, settings: Settings) -> dict[str, Any] | None:
    """Load ``<name>.json``, or return None when neither file exists."""
    for folder in (settings.data_dir / "standards", PACKAGED):
        path = folder / f"{name}.json"
        try:
            data: Any = json.loads(path.read_text("utf-8"))
        except FileNotFoundError:
            continue
        except OSError as exc:
            raise _unusable(path, "unreadable", str(exc)) from exc
        except ValueError as exc:
            raise _unusable(path, "malformed_json", str(exc)) from exc
        if not isinstance(data, dict):
            raise _unusable(path, "wrong_type", "expected a JSON object")
        return cast("dict[str, Any]", data)
    return None


def _unusable(path: Path, reason: str, detail: str) -> OkmError:
    return OkmError(
        ErrorKind.INVALID_CONFIGURATION,
        f"The standards table {path.name} cannot be used: {detail}",
        reason=reason,
        path=str(path),
    )
