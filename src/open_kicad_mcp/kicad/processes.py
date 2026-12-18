# SPDX-License-Identifier: Apache-2.0
"""Running KiCad programs. Everything here only lists processes and never contacts them."""

from __future__ import annotations

import os
import sys
from pathlib import Path
from typing import Any

import psutil

from ..errors import OkmError
from .cli import CliProbe
from .discovery import bundle_version
from .libraries import config_base

KICAD_PROGRAMS = frozenset(
    {
        "bitmap2component",
        "cvpcb",
        "eeschema",
        "gerbview",
        "kicad",
        "pcb_calculator",
        "pcbnew",
        "pl_editor",
    }
)


def kicad_processes() -> list[dict[str, Any]]:
    found: list[dict[str, Any]] = []
    for process in psutil.process_iter(["pid", "name", "exe", "ppid"]):
        info: dict[str, Any] = process.info  # pyright: ignore[reportUnknownMemberType,reportAttributeAccessIssue]
        name = str(info["name"] or "").lower().removesuffix(".exe")
        if name in KICAD_PROGRAMS and os.getpid() not in (info["pid"], info["ppid"]):
            found.append({"pid": info["pid"], "name": info["name"], "executable": info["exe"]})
    return found


async def program_major(executable: str | None) -> int | None:
    """The KiCad release that a program belongs to, or None when that cannot be told."""
    if not executable:
        return None
    program = Path(os.path.realpath(executable))
    for folder in program.parents:
        if folder.suffix == ".app" and (version := bundle_version(folder)):
            head = version.split(".")[0]
            return int(head) if head.isdigit() else None
    cli = program.with_name("kicad-cli" + program.suffix)
    try:
        return await CliProbe(cli).major() if cli.is_file() else None
    except OkmError:
        return None


def config_base_of(pid: int) -> Path:
    """The config base folder (holding ``<major>.0``) that a running KiCad program uses.

    It is worked out from the program's own environment. When that cannot be read, the
    program is taken to use the current user's default folder, as a KiCad started from the
    desktop does.
    """
    try:
        env: dict[str, str] = psutil.Process(pid).environ()
    except (psutil.Error, OSError):
        env = {}
    home = Path(env.get("HOME") or env.get("USERPROFILE") or Path.home())
    return config_base(env, sys.platform, home)


def same_folder(a: Path, b: Path) -> bool:
    """Whether two paths name the same folder, after links and case folding."""
    return os.path.normcase(os.path.realpath(a)) == os.path.normcase(os.path.realpath(b))
