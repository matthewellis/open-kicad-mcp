# SPDX-License-Identifier: Apache-2.0
"""The fonts installed on this computer, by the names that KiCad gives in ``(face ...)``."""

from __future__ import annotations

import os
import struct
import sys
from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO

_FAMILY, _FULL_NAME, _TYPOGRAPHIC_FAMILY = 1, 4, 16
_MAX_TABLE = 1 << 20


@dataclass(frozen=True)
class Font:
    path: Path
    names: frozenset[str]  # in lower case
    bold: bool
    italic: bool
    #: False when the font's own licence bits forbid embedding.
    embeddable: bool


def font_folders(
    env: Mapping[str, str] | None = None, platform: str | None = None
) -> tuple[Path, ...]:
    environ = os.environ if env is None else env
    system = platform or sys.platform
    home = Path(environ.get("HOME") or environ.get("USERPROFILE") or Path.home())
    if system == "darwin":
        return home / "Library/Fonts", Path("/Library/Fonts"), Path("/System/Library/Fonts")
    if system == "win32":
        local = Path(environ.get("LOCALAPPDATA") or home / "AppData/Local")
        windows = Path(environ.get("WINDIR") or "C:/Windows")
        return local / "Microsoft/Windows/Fonts", windows / "Fonts"
    data = Path(environ.get("XDG_DATA_HOME") or home / ".local/share")
    folders = (data / "fonts", home / ".fonts", "/usr/local/share/fonts", "/usr/share/fonts")
    return tuple(Path(f) for f in folders)


def find_font(
    name: str, *, bold: bool, italic: bool, folders: tuple[Path, ...] | None = None
) -> Font | None:
    """The installed font of that name, in the nearest style."""
    found = [
        font
        for folder in (font_folders() if folders is None else folders)
        for path in sorted(folder.rglob("*"))
        if path.suffix.lower() in {".ttf", ".otf", ".ttc"}
        for font in read_fonts(path)
        if name.lower() in font.names
    ]
    return min(found, key=lambda f: (f.bold != bold) + (f.italic != italic), default=None)


def read_fonts(path: Path) -> list[Font]:
    """The fonts in a file; several in a collection. A file that is no font has none."""
    try:
        with path.open("rb") as file:
            return [_read_font(path, file, offset) for offset in _offsets(file)]
    except (OSError, struct.error):
        return []


def _read_at(file: BinaryIO, offset: int, size: int) -> bytes:
    file.seek(offset)
    return file.read(size)


def _take(file: BinaryIO, offset: int, layout: str) -> tuple[int, ...]:
    return struct.unpack(layout, _read_at(file, offset, struct.calcsize(layout)))


def _offsets(file: BinaryIO) -> list[int]:
    if _read_at(file, 0, 4) != b"ttcf":
        return [0]
    [count] = _take(file, 8, ">I")
    return list(_take(file, 12, f">{min(count, 256)}I"))


def _read_font(path: Path, file: BinaryIO, offset: int) -> Font:
    tables: dict[bytes, tuple[int, int]] = {}
    [count] = _take(file, offset + 4, ">H")
    for i in range(count):
        tag, _, start, size = struct.unpack(">4sIII", _read_at(file, offset + 12 + 16 * i, 16))
        tables[tag] = start, size
    names = frozenset(_names(file, *tables[b"name"])) if b"name" in tables else frozenset[str]()
    style = _take(file, tables[b"head"][0] + 44, ">H")[0] if b"head" in tables else 0
    rights = _take(file, tables[b"OS/2"][0] + 8, ">H")[0] if b"OS/2" in tables else 0
    return Font(path, names, bool(style & 1), bool(style & 2), rights & 0xF != 2)


def _names(file: BinaryIO, start: int, size: int) -> Iterator[str]:
    table = _read_at(file, start, min(size, _MAX_TABLE))
    _, count, strings = struct.unpack_from(">HHH", table)
    for i in range(count):
        platform, _, _, name, length, offset = struct.unpack_from(">6H", table, 6 + 12 * i)
        if name in {_FAMILY, _FULL_NAME, _TYPOGRAPHIC_FAMILY}:
            raw = table[strings + offset : strings + offset + length]
            yield raw.decode("mac_roman" if platform == 1 else "utf-16-be", "replace").lower()
