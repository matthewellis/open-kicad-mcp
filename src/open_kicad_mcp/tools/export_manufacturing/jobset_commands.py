# SPDX-License-Identifier: Apache-2.0
"""Which commands a jobset may run (spec E12).

KiCad hands the command of an ``execute_command`` job to a shell, or (KiCad 9.0.9 on Linux) splits
it with shell quoting and runs the first word itself. A project may come from anyone,
so a command runs only when the person who runs this server allowed its program, and it is passed
on as a program with literal arguments.
"""

from __future__ import annotations

import os
import re
import shlex
import shutil
from pathlib import Path

from open_kicad_mcp.settings import Settings

#: Never allowed, quoted or not: KiCad itself replaces ${...} and @{...} inside the text.
_EXPANDED = re.compile(r"[$`\n\r\0]|@\{")
_QUOTED = re.compile(r"'[^']*'|\"[^\"]*\"|\\.")
_SHELL = re.compile(r"[|&;<>(){}*?\[\]~#!]")


def command_problem(command: str, settings: Settings, project: Path | None) -> str | None:
    """Why this command will not run, or None."""
    problem, _ = _parse(command, settings, project)
    return problem


def safe_command(command: str, settings: Settings, project: Path) -> str:
    """The command as a line that runs exactly the allowed program, in the project folder.

    Handed to sh -c as one quoted word, so a shell and KiCad's own splitting agree on it.
    """
    problem, argv = _parse(command, settings, project)
    if problem is not None:
        raise ValueError(problem)
    line = f"cd {shlex.quote(str(project))} && exec {shlex.join(argv)}"
    return shlex.join(["/bin/sh", "-c", line])


def _parse(command: str, settings: Settings, project: Path | None) -> tuple[str | None, list[str]]:
    if os.name != "posix":  # the quoting below means nothing to cmd.exe
        return "commands in jobsets run only on macOS and Linux.", []
    if _EXPANDED.search(command):
        return "the command uses variables or line breaks, which are not passed on.", []
    if _SHELL.search(_QUOTED.sub("", command)):
        return "the command uses shell syntax. Only a program and its arguments can run.", []
    try:
        argv = shlex.split(command)
    except ValueError:
        return "the quotes in the command do not match.", []
    if not argv:
        return "the command is empty.", []
    allowed = settings.jobset_commands
    if within(settings.config_path, project):  # a project must not bring its own permissions
        allowed = ()
    program = argv[0]
    path = _locate(program)
    if path is None or path not in {_locate(entry) for entry in allowed}:
        return f"{program} is not in the server's jobset_commands.", []
    if within(path, project) and path not in allowed:
        return f"{program} is a file of the project.", []
    return None, [path, *argv[1:]]


def _locate(program: str) -> str | None:
    """The absolute path of a bare name on PATH, or of an absolute path."""
    # A command as the user wrote it, with os.path string semantics.
    if os.path.dirname(program) and not os.path.isabs(program):  # noqa: PTH117, PTH120
        return None
    found = shutil.which(program)
    # os.path.isabs keeps its pre-3.13 meaning on Windows.
    return found if found is not None and os.path.isabs(found) else None  # noqa: PTH117


def within(path: str | Path | None, folder: Path | None) -> bool:
    if path is None or folder is None:
        return False
    return Path(os.path.realpath(path)).is_relative_to(folder.resolve())
