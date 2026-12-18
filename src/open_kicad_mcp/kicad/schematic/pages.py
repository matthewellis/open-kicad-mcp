# SPDX-License-Identifier: Apache-2.0
"""Which sheet each file is that ``kicad-cli sch export svg`` writes."""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Mapping
from pathlib import Path

from ...errors import ErrorKind, OkmError
from .hierarchy import Hierarchy, SheetInstance


def _file_key(name: str) -> str:
    # KiCad replaces characters that file names cannot hold, which differ by platform, and macOS
    # writes accents as separate characters.
    return re.sub(r"\W", "_", unicodedata.normalize("NFC", name))


def match_pages(
    design: Hierarchy, wanted: list[SheetInstance], staged: Mapping[str, Path]
) -> dict[str, SheetInstance]:
    """File name to sheet. KiCad names a file after the schematic and the sheet names."""
    stem = design.root.path.stem

    def key(sheet: SheetInstance) -> str:
        return _file_key("-".join([stem, *sheet.sheet_path.strip("/").split("/")]).rstrip("-"))

    files: dict[str, list[str]] = {}
    for name in staged:
        files.setdefault(_file_key(Path(name).stem), []).append(name)
    keys = [key(i) for i in design.instances]
    found: dict[str, SheetInstance] = {}
    for sheet in wanted:
        names = files.get(key(sheet), [])
        if len(names) != 1 or keys.count(key(sheet)) != 1:
            raise OkmError(
                ErrorKind.EXTERNAL_TOOL_FAILED,
                f"Page {sheet.page} ({sheet.sheet_path}) could not be found among the files "
                "that kicad-cli wrote.",
                reason="page_not_identified",
                tool="kicad-cli",
                produced=sorted(staged),
            )
        found[names[0]] = sheet
    return found
