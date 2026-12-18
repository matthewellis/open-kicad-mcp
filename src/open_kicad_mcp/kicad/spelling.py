# SPDX-License-Identifier: Apache-2.0
"""Paths as the disk spells them.

macOS and Windows open ``Amp.kicad_sch`` when asked for ``amp.kicad_sch``. Two spellings of one
file would otherwise look like two files: two sheets in a hierarchy, two locks, two revisions.
"""

from __future__ import annotations

import unicodedata
from pathlib import Path


def on_disk(path: Path) -> Path:
    """``path`` with each existing component spelled as the folder lists it.

    Components that do not exist keep their spelling. The path is not resolved: pass a resolved
    one where symbolic links matter.
    """
    if not path.is_absolute():
        return path
    real = Path(path.anchor)
    parts = path.parts[1:]
    for i, part in enumerate(parts):
        if part in ("", ".", ".."):
            real = real / part
            continue
        spelled = _spelling(real, part)
        if spelled is None:
            return real.joinpath(*parts[i:])
        real = real / spelled
    return real


def _spelling(folder: Path, name: str) -> str | None:
    """The listed name of ``name`` in ``folder``; None when there is no such entry."""
    try:
        names = [entry.name for entry in folder.iterdir()]
    except OSError:
        return None
    if name in names:
        return name
    wanted = plain(name)
    return next((n for n in names if plain(n) == wanted), None)


def plain(name: str) -> str:
    """A name as a case-insensitive, normalising file system compares it."""
    return unicodedata.normalize("NFC", name).casefold()


def same_file(a: Path, b: Path) -> bool:
    """Whether both names lead to one file, also by a hard link or another spelling."""
    try:
        return a == b or Path(a).samefile(b)
    except OSError:
        return plain(str(a)) == plain(str(b))
