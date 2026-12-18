# SPDX-License-Identifier: Apache-2.0
"""Exclusions in the project file and the violations that they hide (A-VER-03, A-INV-VER-02).

KiCad 9 and 10 store ``rule|x|y|item|other item`` in a pair with a comment. ERC entries go on with
three sheet paths: of the marker, of the item and of the other item, which may be empty.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any, Literal

from pydantic import Field

from open_kicad_mcp.kicad import cli
from open_kicad_mcp.toolsets import Record

NO_ITEM = "00000000-0000-0000-0000-000000000000"
_UUID = re.compile(r"[0-9a-fA-F]{8}(-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}")

HiddenStatus = Literal["accepted", "missing_reason", "unverified"]


class ExclusionEntry(Record):
    status: Literal["accepted", "missing_reason", "stale", "unrecognized", "unverified"]
    rule: str | None
    comment: str | None
    matched_violation_index: int | None = Field(description="Index in hidden_violations.")


@dataclass(frozen=True)
class StoredEntry:
    text: str
    comment: str
    rule: str
    x: int | None
    y: int | None
    uuids: tuple[str, str]
    sheet: str

    @property
    def items(self) -> frozenset[str]:
        return frozenset(self.uuids) - {NO_ITEM}


def parse_entry(entry: Any) -> StoredEntry | None:
    """One stored entry, or None when it is not an exclusion as KiCad writes it."""
    text, comment = entry, ""
    if isinstance(entry, list) and len(entry) == 2:  # pyright: ignore[reportUnknownArgumentType]
        text, comment = entry  # pyright: ignore[reportUnknownVariableType]
    if not isinstance(text, str) or not isinstance(comment, str):
        return None
    parts = text.split("|")
    if len(parts) < 5 or not parts[0] or not all(_UUID.fullmatch(p) for p in parts[3:5]):
        return None
    x, y = (int(p) if re.fullmatch(r"-?\d+", p) else None for p in parts[1:3])
    sheet = parts[5] if len(parts) > 5 else ""
    uuids = (parts[3].lower(), parts[4].lower())
    return StoredEntry(text, comment, parts[0], x, y, uuids, sheet)


def uuids_of(violation: cli.Violation) -> frozenset[str]:
    return frozenset((item.uuid or "").lower() for item in violation.items)


@dataclass(frozen=True)
class Judged:
    entries: list[ExclusionEntry]
    statuses: list[HiddenStatus]
    #: Whether every entry and every hidden violation could be matched or ruled out.
    complete: bool


def judge(hidden: Sequence[cli.Violation], stored: list[Any] | None, listed: bool) -> Judged:
    """Match stored entries with the violations they hide.

    ``stored`` is None when the project cannot be read. ``listed`` says whether the report shows
    hidden violations at all; without that a missing one does not make its entry stale.
    """
    entries: list[ExclusionEntry] = []
    status: dict[int, HiddenStatus] = {}
    for raw in stored or []:
        parsed = parse_entry(raw)
        if parsed is None:
            entry = ExclusionEntry(
                status="unrecognized", rule=None, comment=None, matched_violation_index=None
            )
            entries.append(entry)
            continue
        fits = [
            i
            for i, v in enumerate(hidden)
            if i not in status and v.rule == parsed.rule and uuids_of(v) == parsed.items
        ]
        # A sheet that is used twice has the same items in both uses.
        sheet = parsed.sheet
        fits.sort(key=lambda i: (hidden[i].sheet_uuid_path or "") != sheet)
        index = fits[0] if fits else None
        if index is not None:
            status[index] = "accepted" if parsed.comment.strip() else "missing_reason"
        entries.append(
            ExclusionEntry(
                status=status[index] if index is not None else "stale" if listed else "unverified",
                rule=parsed.rule,
                comment=parsed.comment,
                matched_violation_index=index,
            )
        )
    statuses: list[HiddenStatus] = [status.get(i, "unverified") for i in range(len(hidden))]
    unverified = "unverified" in statuses or any(e.status == "unverified" for e in entries)
    return Judged(entries, statuses, stored is not None and not unverified)
