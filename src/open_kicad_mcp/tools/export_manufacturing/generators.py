# SPDX-License-Identifier: Apache-2.0
"""Running a configured BOM or netlist generator (A-INV-EXP-06, spec E12).

The program comes only from the server's own config. Caller input reaches its arguments only as
the output's base name, which must be a plain file name.
"""

from __future__ import annotations

import asyncio
import importlib
import importlib.util
import os
import re
import subprocess
import sys
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlparse

from open_kicad_mcp.errors import ErrorKind, OkmError
from open_kicad_mcp.kicad.process import kill_tree
from open_kicad_mcp.settings import NetlistGenerator

TAIL_BYTES = 4096
#: What a generator gets of the environment (A-INV-EXP-06 step 4), less anything secret.
_PASSED_ON = re.compile(r"^(PATH|HOME|LANG|LC_ALL|LC_CTYPE|TMPDIR|KICAD.*)$")
_SECRET = re.compile(r"KEY|TOKEN|SECRET|PASSW|CREDENTIAL|AUTH", re.IGNORECASE)
_PLACEHOLDER = re.compile(r"%([IOBP%])")


@dataclass(frozen=True)
class Places:
    intermediate: Path  # %I
    out_dir: Path  # %O is out_dir / base
    base: str  # %B
    project: Path  # %P

    def expand(self, text: str) -> str:
        values = {
            "I": str(self.intermediate),
            "O": str(self.out_dir / self.base),
            "B": self.base,
            "P": str(self.project),
            "%": "%",
        }
        return _PLACEHOLDER.sub(lambda m: values[m[1]], text)


@dataclass(frozen=True)
class Ran:
    argv: list[str]
    exit_code: int
    duration_ms: int
    stdout_tail: str
    stderr_tail: str


def generator_env(environ: Mapping[str, str] | None = None) -> dict[str, str]:
    environ = os.environ if environ is None else environ
    return {k: v for k, v in environ.items() if _PASSED_ON.match(k) and not _SECRET.search(k)}


def _failed(generator: NetlistGenerator, message: str, **fields: Any) -> OkmError:
    return OkmError(ErrorKind.EXTERNAL_TOOL_FAILED, message, tool=generator.name, **fields)


# Programs ---------------------------------------------------------------------------------------


def argv_for(generator: NetlistGenerator, places: Places) -> list[str]:
    args = [places.expand(a) for a in generator.args]
    if generator.kind == "python":
        return [sys.executable, "-I", str(generator.path), *args]
    return [str(generator.path), *args]


def _tail(path: Path) -> str:
    with path.open("rb") as handle:
        size = handle.seek(0, os.SEEK_END)
        handle.seek(max(0, size - TAIL_BYTES))
        return handle.read().decode("utf-8", "replace")


async def run_program(
    generator: NetlistGenerator, places: Places, private: Path, timeout_s: float
) -> Ran:
    """Run a python or command generator: an argument vector, never a shell."""
    argv = argv_for(generator, places)
    stdout_path, stderr_path = private / "stdout", private / "stderr"
    started = time.monotonic()
    with stdout_path.open("wb") as out, stderr_path.open("wb") as err:
        try:
            process = subprocess.Popen(
                argv,
                stdin=subprocess.DEVNULL,
                stdout=out,
                stderr=err,
                cwd=places.project,
                env=generator_env(),
                start_new_session=True,
            )
        except OSError as exc:
            raise _failed(
                generator,
                f"{generator.name} could not be started: {exc.strerror}",
                reason="start_failed",
            ) from exc
    delay = 0.01
    try:
        while process.poll() is None:
            if time.monotonic() - started > timeout_s:
                ended = await asyncio.to_thread(kill_tree, process)
                raise _failed(
                    generator,
                    f"{generator.name} did not finish within {timeout_s:g} s and was stopped.",
                    reason="timeout",
                    stderr_tail=_tail(stderr_path),
                    stuck_pid=None if ended else process.pid,
                )
            await asyncio.sleep(delay)
            delay = min(delay * 1.5, 0.1)
    except OkmError:
        raise
    except BaseException:  # cancelled
        if process.returncode is None:
            kill_tree(process)
        raise
    return Ran(
        argv=argv,
        exit_code=process.returncode,
        duration_ms=round((time.monotonic() - started) * 1000),
        stdout_tail=_tail(stdout_path),
        stderr_tail=_tail(stderr_path),
    )


# XSLT -------------------------------------------------------------------------------------------


def lxml_available() -> bool:
    return importlib.util.find_spec("lxml") is not None


def transform(generator: NetlistGenerator, places: Places, readable: Sequence[Path]) -> Ran:
    """Apply an XSLT stylesheet in this process, with no network, no writes and no entities.

    ``document()`` and ``xsl:import`` may read only below ``readable``: lxml's access control
    allows all files or none, so a resolver refuses the rest. ``args[0]``, when given, names the
    result file (default ``%O``); every later ``name=value`` argument is a string parameter.
    """
    # Compiled, with no type information: used as Any.
    etree: Any = importlib.import_module("lxml.etree")

    folders = [Path(os.path.realpath(f)) for f in readable]

    class Guard(etree.Resolver):
        def resolve(self, system_url: str, public_id: str, context: object) -> Any:
            url = urlparse(system_url)
            if url.scheme in ("", "file") and not url.netloc:
                path = Path(os.path.realpath(unquote(url.path)))
                if any(path.is_relative_to(f) for f in folders):
                    return self.resolve_filename(str(path), context)
            raise etree.XSLTApplyError(f"reading {system_url} is not allowed")

    def parser() -> Any:
        made = etree.XMLParser(
            resolve_entities=False, no_network=True, load_dtd=False, huge_tree=False
        )
        made.resolvers.add(Guard())
        return made

    started = time.monotonic()
    argv = ["xslt", str(generator.path), *[places.expand(a) for a in generator.args]]
    target = Path(places.expand(generator.args[0] if generator.args else "%O"))
    if not target.is_absolute():
        target = places.out_dir / target
    if Path(os.path.realpath(target)).parent != Path(os.path.realpath(places.out_dir)):
        raise _failed(
            generator,
            "The stylesheet's result must be named with %O or %B, in the output folder.",
            reason="result_outside_output",
        )
    params: dict[str, Any] = {}
    for item in generator.args[1:]:
        name, sep, value = places.expand(item).partition("=")
        if sep and re.fullmatch(r"[A-Za-z_][\w.-]*", name):
            params[name] = etree.XSLT.strparam(value)
    access = etree.XSLTAccessControl(
        read_file=True, write_file=False, create_dir=False, read_network=False, write_network=False
    )
    try:
        style = etree.parse(str(generator.path), parser())
        xslt = etree.XSLT(style, access_control=access)
        document = etree.parse(str(places.intermediate), parser())
        result = xslt(document, **params)
    except (etree.XSLTError, etree.XMLSyntaxError, OSError) as exc:
        raise _failed(
            generator, f"The stylesheet failed: {exc}", reason="xslt_failed", stderr_tail=str(exc)
        ) from exc
    data = bytes(result)
    if data:
        target.write_bytes(data)
    log = "\n".join(str(e) for e in xslt.error_log)
    return Ran(
        argv=argv,
        exit_code=0,
        duration_ms=round((time.monotonic() - started) * 1000),
        stdout_tail="",
        stderr_tail=log[-TAIL_BYTES:],
    )
