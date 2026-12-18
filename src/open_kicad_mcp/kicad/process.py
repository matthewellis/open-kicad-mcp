# SPDX-License-Identifier: Apache-2.0
"""Ends child processes without ever waiting for one for ever.

A kicad-cli that crashes can get stuck inside the operating system. Then even SIGKILL does not end
it, and only a restart of the computer does. Such a process is given up, so the server goes on.
"""

from __future__ import annotations

import contextlib
import logging
import os
import shutil
import signal
import subprocess
import sys
import tempfile
from collections.abc import Iterator, Mapping, Sequence
from pathlib import Path

logger = logging.getLogger(__name__)


@contextlib.contextmanager
def scratch_dir(prefix: str) -> Iterator[str]:
    """A private temporary folder; one left behind because it cannot be removed is no error.

    It is for folders that a given-up process may still hold. ``TemporaryDirectory`` with
    ``ignore_cleanup_errors=True`` can still raise on Linux when a folder inside refuses to go:
    CPython retries the folder with ``unlink``, gets IsADirectoryError, and may recurse until
    RecursionError.
    """
    path = tempfile.mkdtemp(prefix=prefix)
    try:
        yield path
    finally:
        shutil.rmtree(path, ignore_errors=True)


#: How long a killed process may take to disappear.
KILL_WAIT_S = 5.0


def kill_tree(process: subprocess.Popen[bytes]) -> bool:
    """Kill a process started in its own session, with all its children, and reap it.

    Returns False when the process is still there after ``KILL_WAIT_S``.
    """
    if sys.platform == "win32":
        with contextlib.suppress(subprocess.TimeoutExpired):
            subprocess.run(
                ["taskkill", "/PID", str(process.pid), "/T", "/F"],
                capture_output=True,
                check=False,
                timeout=KILL_WAIT_S,
            )
    else:
        # The child leads its own group, and its pid cannot be reused before it is reaped here.
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.killpg(process.pid, signal.SIGKILL)
    if process.poll() is None:
        process.kill()
    try:
        process.wait(KILL_WAIT_S)
    except subprocess.TimeoutExpired:
        name = Path(os.fsdecode(_program(process))).name
        logger.error("process %d (%s) cannot be killed and was given up", process.pid, name)
        return False
    return True


def _program(process: subprocess.Popen[bytes]) -> str | bytes | os.PathLike[str]:
    args = process.args
    return args if isinstance(args, str | bytes | os.PathLike) else next(iter(args), "")  # pyright: ignore


def program_output(
    command: Sequence[str], *, env: Mapping[str, str], timeout_s: float
) -> str | None:
    """What a short command prints, or None when it fails or takes too long.

    ``subprocess.run`` would wait for ever for a process that cannot be killed.
    """
    with tempfile.TemporaryFile() as out:  # a pipe could be held open by a surviving child
        try:
            process = subprocess.Popen(
                command,
                stdin=subprocess.DEVNULL,
                stdout=out,
                stderr=subprocess.DEVNULL,
                env=env,
                start_new_session=True,
            )
        except OSError:
            return None
        try:
            code = process.wait(timeout_s)
        except subprocess.TimeoutExpired:
            kill_tree(process)
            return None
        except BaseException:
            kill_tree(process)
            raise
        out.seek(0)
        return out.read().decode("utf-8", "replace") if code == 0 else None
