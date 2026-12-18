# SPDX-License-Identifier: Apache-2.0
"""Freerouting as an external program: finding it and its Java, and running one job (A-RTE-13/14).

Freerouting is GPL and never bundled. It runs only through its command line, from a private
staging folder, with a reduced environment, a home folder of its own, a hard time limit, and
Java's network access pointed at a closed port on this machine.
"""

from __future__ import annotations

import contextlib
import math
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import zipfile
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from ..errors import ErrorKind, OkmError
from ..settings import Settings
from .ipc import sandbox_active
from .process import kill_tree
from .specctra import SpecctraError, parse_specctra

PROBE_TIMEOUT_S = 10
MAX_SES_BYTES = 512 * 1024 * 1024
MIN_JAVA = 21
_KICADVERSIONS = ("10.0", "9.0", "8.0")
VERSION = re.compile(r"(\d+)\.(\d+)(?:\.(\d+))?")
_SETTING_KEY = re.compile(r"^[a-z][a-z0-9_]*(\.[a-z][a-z0-9_]*)*$")
#: Settings that have their own arguments.
_DEDICATED = ("job_timeout", "max_passes", "maxpasses")
#: What a child gets of our environment, less anything that sounds like a secret.
_PASSED_ON = re.compile(r"^(PATH|LANG|LC_.*|TZ|SYSTEMROOT|COMSPEC|PATHEXT)$", re.IGNORECASE)
_SECRET = re.compile(r"^OKM_|KEY|TOKEN|SECRET|PASSW|CREDENTIAL|AUTH", re.IGNORECASE)
#: Java sends every connection to a port on this machine where nothing listens.
_NO_NETWORK = (
    "-Djava.awt.headless=true",
    "-Djava.net.useSystemProxies=false",
    "-DsocksProxyHost=127.0.0.1",
    "-DsocksProxyPort=9",
    "-Dhttp.proxyHost=127.0.0.1",
    "-Dhttp.proxyPort=9",
    "-Dhttps.proxyHost=127.0.0.1",
    "-Dhttps.proxyPort=9",
    "-Dhttp.nonProxyHosts=",
)
_ANALYTICS_OFF = "--usage_and_diagnostic_data.disable_analytics=true"
_GUI_OFF = "--gui.enabled=false"


# Running programs ------------------------------------------------------------------------------


@dataclass
class Ran:
    code: int | None
    stdout: bytes
    stderr: bytes
    timed_out: bool = False
    elapsed: float = 0.0


Launch = Callable[[Sequence[str], Mapping[str, str], Path, float], Ran]


def launch(command: Sequence[str], env: Mapping[str, str], cwd: Path, timeout_s: float) -> Ran:
    """Run a program and wait at most ``timeout_s``; then kill it with all its children."""
    if sandbox_active():
        raise OkmError(
            ErrorKind.NOT_PERMITTED,
            "In test sandbox mode no program other than kicad-cli may run.",
            reason="test_sandbox",
        )
    started = time.monotonic()
    with tempfile.TemporaryFile() as out, tempfile.TemporaryFile() as err:
        try:
            process = subprocess.Popen(
                list(command),
                cwd=cwd,
                env=dict(env),
                stdin=subprocess.DEVNULL,
                stdout=out,
                stderr=err,
                start_new_session=True,
            )
        except OSError as exc:
            return Ran(None, b"", str(exc).encode(), elapsed=time.monotonic() - started)
        timed_out = False
        try:
            code: int | None = process.wait(timeout_s)
        except subprocess.TimeoutExpired:
            timed_out, code = True, None
            kill_tree(process)
        except BaseException:
            kill_tree(process)
            raise
        else:
            kill_tree(process)  # nothing it started may outlive it
        out.seek(0)
        err.seek(0)
        return Ran(code, out.read(), err.read(), timed_out, time.monotonic() - started)


#: Replaced in tests, which may not start Java.
LAUNCH: list[Launch] = [launch]


def run(command: Sequence[str], env: Mapping[str, str], cwd: Path, timeout_s: float) -> Ran:
    return LAUNCH[0](command, env, cwd, timeout_s)


def child_env(home: Path) -> dict[str, str]:
    """A reduced environment with a home folder of its own."""
    env = {k: v for k, v in os.environ.items() if _PASSED_ON.match(k) and not _SECRET.search(k)}
    for name in ("HOME", "USERPROFILE", "TMPDIR", "TMP", "TEMP"):
        env[name] = str(home)
    return env


def java_options(home: Path) -> list[str]:
    return [f"-Duser.home={home}", f"-Djava.io.tmpdir={home}", *_NO_NETWORK]


# Finding Freerouting ----------------------------------------------------------------------------


@dataclass(frozen=True)
class Found:
    path: Path | None
    source: str | None  # argument, env, config, search


def search_roots(
    env: Mapping[str, str] | None = None, home: Path | None = None
) -> list[tuple[Path, int]]:
    """Folders to look in, with how deep (A-RTE-13). The working folder is left out on purpose."""
    env = os.environ if env is None else env
    home = home or Path.home()
    roots: list[tuple[Path, int]] = []
    roots += [
        (Path(value), 5)
        for major in ("10", "9", "8")
        if (value := env.get(f"KICAD{major}_3RD_PARTY"))
    ]
    documents = [Path(env["KICAD_DOCUMENTS_HOME"])] if env.get("KICAD_DOCUMENTS_HOME") else []
    if sys.platform == "darwin" or sys.platform == "win32":
        documents.append(home / "Documents" / "KiCad")
    else:
        data = Path(env.get("XDG_DATA_HOME") or home / ".local" / "share")
        documents += [data / "kicad", home / "Documents" / "KiCad"]
    roots += [
        (base / version / "3rdparty" / "plugins", 5)
        for version in _KICADVERSIONS
        for base in documents
    ]
    if sys.platform != "win32":
        roots += [(Path("/usr/local/lib/freerouting"), 3), (Path("/opt/freerouting"), 3)]
    # Only absolute PATH entries: a relative one would search the working folder.
    # os.path.isabs keeps its pre-3.13 meaning on Windows.
    roots += [(Path(p), 1) for p in env.get("PATH", "").split(os.pathsep) if os.path.isabs(p)]  # noqa: PTH117
    return roots


def _walk(folder: Path, depth: int) -> Iterator[Path]:
    try:
        entries = sorted(folder.iterdir(), key=lambda p: p.name)
    except OSError:
        return
    files = [p for p in entries if p.is_file()]
    yield from (p for p in files if _is_freerouting(p))
    if depth > 0:
        for sub in entries:
            if sub.is_dir() and not sub.is_symlink():
                yield from _walk(sub, depth - 1)


def _is_freerouting(path: Path) -> bool:
    return path.suffix.lower() == ".jar" and "freerouting" in path.name.lower()


def _version_key(path: Path) -> tuple[int, ...]:
    found = VERSION.search(path.name)
    return tuple(int(g or 0) for g in found.groups()) if found else (-1,)


def search(roots: Sequence[tuple[Path, int]]) -> Path | None:
    found: list[Path] = []
    for folder, depth in roots:
        found += list(_walk(folder, depth))
    if not found:
        return None
    best = max(_version_key(p) for p in found)
    return next(p for p in found if _version_key(p) == best)


def check_jar_argument(raw: str) -> Path:
    path = Path(raw).expanduser()
    if path.suffix.lower() != ".jar":
        raise OkmError(
            ErrorKind.INVALID_ARGUMENT,
            "jar_path must name a .jar file.",
            field="jar_path",
            reason="not_a_jar",
        )
    return path


def locate(
    settings: Settings,
    jar_path: str | None,
    roots: Sequence[tuple[Path, int]] | None = None,
) -> Found:
    """The JAR to use. A JAR named in a call must be one the user configured or one that the
    search would find, because running it runs its code."""
    roots = search_roots() if roots is None else roots
    configured = settings.freerouting_jar
    if jar_path is not None:
        path = check_jar_argument(jar_path)
        if not path.is_file():
            return Found(None, "argument")
        real = path.resolve()
        allowed = configured is not None and real == configured.resolve()
        allowed = allowed or (
            _is_freerouting(real) and any(_under(real, folder, depth) for folder, depth in roots)
        )
        if not allowed:
            raise OkmError(
                ErrorKind.NOT_PERMITTED,
                f"{path} is not a Freerouting JAR that this server may run.",
                reason="jar_not_allowed",
                field="jar_path",
                hint="Set freerouting.jar_path in the server's config file or "
                "OKM_FREEROUTING_JAR, or install Freerouting where KiCad's plugin manager puts it.",
            )
        return Found(path, "argument")
    if configured is not None:
        source = "env" if settings.sources.get("freerouting_jar") == "environment" else "config"
        return Found(configured if configured.is_file() else None, source)
    found = search(roots)
    return Found(found, "search" if found else None)


def _under(path: Path, folder: Path, depth: int) -> bool:
    try:
        relative = path.relative_to(folder.resolve())
    except (ValueError, OSError):
        return False
    return len(relative.parts) - 1 <= depth


# Java --------------------------------------------------------------------------------------------


def required_java(jar: Path) -> int:
    """The Java release that the JAR's main class needs, at least 21."""
    try:
        with zipfile.ZipFile(jar) as archive:
            manifest = archive.read("META-INF/MANIFEST.MF").decode("utf-8", "replace")
            main = re.search(r"^Main-Class:\s*(\S+)", manifest, re.MULTILINE)
            if main is None:
                return MIN_JAVA
            header = archive.read(main[1].replace(".", "/") + ".class")[:8]
    except (OSError, KeyError, zipfile.BadZipFile):
        return MIN_JAVA
    if len(header) < 8 or header[:4] != b"\xca\xfe\xba\xbe":
        return MIN_JAVA
    return max(MIN_JAVA, int.from_bytes(header[6:8], "big") - 44)


def java_major(text: str) -> int | None:
    found = re.search(r'version "(\d+)(?:\.(\d+))?', text)
    if found is None:
        return None
    major = int(found[1])
    return int(found[2] or 0) if major == 1 else major


def java_candidates(settings: Settings, env: Mapping[str, str] | None = None) -> list[Path]:
    env = os.environ if env is None else env
    found: list[Path] = []
    if settings.java is not None:
        return [settings.java]
    # os.path.isabs keeps its pre-3.13 meaning on Windows.
    if env.get("JAVA_HOME") and os.path.isabs(env["JAVA_HOME"]):  # noqa: PTH117
        found.append(Path(env["JAVA_HOME"]) / "bin" / "java")
    # os.path.isabs keeps its pre-3.13 meaning on Windows.
    path = os.pathsep.join(p for p in env.get("PATH", "").split(os.pathsep) if os.path.isabs(p))  # noqa: PTH117
    if path and (on_path := shutil.which("java", path=path)):
        found.append(Path(on_path))
    if sys.platform == "darwin":
        found += sorted(Path("/Library/Java/JavaVirtualMachines").glob("*/Contents/Home/bin/java"))
        found += sorted(Path("/opt/homebrew/opt").glob("openjdk*/bin/java"))
    elif sys.platform.startswith("linux"):
        found += sorted(Path("/usr/lib/jvm").glob("*/bin/java"))
    return list(dict.fromkeys(p for p in found if p.is_file()))


@dataclass
class Java:
    found: bool = False
    path: str | None = None
    version: str | None = None
    required_major: int = MIN_JAVA
    version_ok: bool = False


def find_java(settings: Settings, required: int, work: Path) -> tuple[Java, list[str]]:
    """The first Java that is new enough, and what was seen on the way."""
    notes: list[str] = []
    seen = Java(required_major=required)
    for candidate in java_candidates(settings):
        ran = run([str(candidate), "-version"], child_env(work), work, PROBE_TIMEOUT_S)
        text = (ran.stderr + ran.stdout).decode("utf-8", "replace")
        major = java_major(text) if ran.code == 0 else None
        if major is None:
            notes.append(f"{candidate}: no usable version answer")
            continue
        first = text.strip().splitlines()[0] if text.strip() else ""
        if not seen.found:
            seen = Java(True, str(candidate), first, required, major >= required)
        if major >= required:
            return Java(True, str(candidate), first, required, True), notes
        notes.append(f"{candidate}: Java {major} is older than the {required} that the JAR needs")
    return seen, notes


def freerouting_version(java: str, jar: Path, work: Path) -> tuple[str | None, Ran]:
    command = [java, *java_options(work), "-jar", str(jar), "--version"]
    ran = run(command, child_env(work), work, PROBE_TIMEOUT_S)
    if ran.code != 0:
        return None, ran
    text = (ran.stdout + ran.stderr).decode("utf-8", "replace")
    found = VERSION.search(text)
    return (found[0] if found else "unknown"), ran


# One routing job ---------------------------------------------------------------------------------


def time_budget(overall: float, explicit: int | None) -> float | None:
    """Seconds the router may take, leaving time to write the result (A-RTE-14)."""
    margin = min(max(overall / 10, 60), 120)
    ceiling = overall - margin
    if explicit is not None:
        budget = None if explicit == 0 else min(float(explicit), ceiling)
    else:
        budget = ceiling if ceiling >= margin else None
    return budget if budget is not None and budget >= 1 else None


def hms(seconds: float) -> str:
    total = int(seconds)
    return f"{total // 3600:02d}:{total % 3600 // 60:02d}:{total % 60:02d}"


def check_router_settings(settings: Mapping[str, Any], *, several_attempts: bool) -> list[str]:
    """``--router.<key>=<value>`` arguments, or ``invalid_argument`` for the first bad entry."""

    def bad(key: str, why: str) -> OkmError:
        return OkmError(
            ErrorKind.INVALID_ARGUMENT,
            f"router_settings[{key!r}] {why}.",
            field="router_settings",
            reason="bad_router_setting",
            key=key,
        )

    out: list[str] = []
    for key in sorted(settings):
        value = settings[key]
        if not _SETTING_KEY.match(key):
            raise bad(key, "is not a key of lower-case dotted words")
        if key.split(".")[-1] in _DEDICATED:
            raise bad(key, "has a parameter of its own")
        if several_attempts and "thread" in key:
            raise bad(key, "is set by the server when it runs several attempts")
        values = value if isinstance(value, list) else [value]
        if not values:
            raise bad(key, "is an empty list")
        for v in values:
            if not isinstance(v, str | int | float | bool) or (
                isinstance(v, float) and not math.isfinite(v)
            ):
                raise bad(key, "must be a number, text, true or false, or a list of them")
            if isinstance(v, str) and ("\n" in v or "\r" in v or not v):
                raise bad(key, "holds an empty text or a line break")
        text = ",".join(str(v).lower() if isinstance(v, bool) else str(v) for v in values)
        out.append(f"--router.{key}={text}")
    return out


def rules_file(
    stem: str,
    copper: Sequence[str],
    signal_layers: Sequence[str] | None,
    costs: Mapping[str, float] | None,
) -> str:
    """Freerouting rules that switch layers off and set their costs."""
    rows: list[str] = []
    for layer in copper:
        if signal_layers is not None and layer not in signal_layers:
            rows.append(f"    (layer_rule {layer}\n      (active off)\n    )")
        elif costs and layer in costs:
            k = costs[layer]
            rows.append(
                f"    (layer_rule {layer}\n      (active on)\n"
                f"      (preferred_direction_trace_costs {k})\n"
                f"      (against_preferred_direction_trace_costs {2 * k})\n    )"
            )
    body = "\n".join(rows)
    return f'(rules PCB "{stem}"\n  (autoroute_settings\n{body}\n  )\n)\n'


@dataclass
class Job:
    java: str
    jar: Path
    dsn: Path
    ses: Path
    overall_timeout_s: float
    budget_s: float | None = None
    max_passes: int | None = None
    threads: int | None = None
    optimizer_enabled: bool | None = None
    rules: str | None = None
    router_arguments: list[str] = field(default_factory=list[str])


@dataclass
class JobResult:
    ses_bytes: int
    elapsed: float
    time_budget_reached: bool | None
    rejected_settings: list[str]
    log: str
    stderr: bytes


def _failed(message: str, reason: str, ran: Ran | None = None, **extra: Any) -> OkmError:
    tail = (ran.stderr[-4000:] if ran else b"").decode("utf-8", "replace") or None
    return OkmError(
        ErrorKind.EXTERNAL_TOOL_FAILED,
        message,
        reason=reason,
        tool="freerouting",
        exit_code=ran.code if ran else None,
        stderr_tail=tail,
        **extra,
    )


_REJECTED = re.compile(
    r"(?i)(?:unknown|unrecognized|unsupported|not applied|ignor\w*)[^\n]*?router\.([a-z0-9_.]+)"
)
_BUDGET = re.compile(r"(?i)completed with (?:a )?time ?out|job time ?limit (?:was )?reached")
_DONE = re.compile(r"(?i)(?:auto-?routing|routing|optimi[sz]ation)\b[^\n]*\b(?:completed|finished)")


def read_log(text: str) -> tuple[list[str], bool | None]:
    """Settings the engine says it did not apply, and whether its time budget ran out."""
    rejected = sorted(set(_REJECTED.findall(text)))
    if _BUDGET.search(text):
        return rejected, True
    return rejected, False if _DONE.search(text) else None


def check_ses(data: bytes) -> None:
    if not data:
        raise _failed("Freerouting wrote an empty session file.", "empty_output")
    if len(data) > MAX_SES_BYTES:
        raise _failed("Freerouting wrote a session file over 512 MiB.", "output_too_large")
    try:
        root = parse_specctra(data.decode("utf-8", "replace"))
    except SpecctraError as exc:
        raise _failed(f"The session file cannot be read: {exc}.", "bad_output") from exc
    if root.head != "session":
        raise _failed(f"The output is a {root.head}, not a Specctra session.", "bad_output")


def publish_new(data: bytes, target: Path) -> None:
    """Write ``target`` only if it does not exist, through a hidden file beside it."""
    handle, temporary = tempfile.mkstemp(
        prefix=f".{target.name}.", suffix=".tmp", dir=target.parent
    )
    try:
        with os.fdopen(handle, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        try:
            os.link(temporary, target)
        except FileExistsError:
            raise OkmError(
                ErrorKind.CONFLICT,
                f"{target.name} exists already.",
                reason="output_exists",
                paths=[str(target)],
            ) from None
    finally:
        with contextlib.suppress(OSError):
            Path(temporary).unlink()


def run_job(job: Job) -> JobResult:
    """Route one DSN into a new SES. Every temporary file is gone afterwards."""
    with tempfile.TemporaryDirectory(prefix="okm-freerouting-", ignore_cleanup_errors=True) as raw:
        work = Path(os.path.realpath(raw))
        home = work / "home"
        home.mkdir()
        dsn = work / job.dsn.name
        shutil.copyfile(job.dsn, dsn)
        out = work / (job.dsn.stem + ".ses")
        command = [job.java, *java_options(home), "-jar", str(job.jar)]
        command += ["-de", str(dsn), "-do", str(out), _GUI_OFF, _ANALYTICS_OFF]
        if job.max_passes is not None:
            command += ["-mp", str(job.max_passes)]
        if job.threads is not None:
            command += ["-mt", str(job.threads)]
        if job.rules is not None:
            rules = work / (job.dsn.stem + ".rules")
            rules.write_text(job.rules, "utf-8")
            command += ["-dr", str(rules)]
        if job.optimizer_enabled is not None:
            command.append(f"--router.optimizer.enabled={str(job.optimizer_enabled).lower()}")
        if job.budget_s is not None:
            command.append(f"--router.job_timeout={hms(job.budget_s)}")
        command += job.router_arguments
        ran = run(command, child_env(home), work, job.overall_timeout_s)
        log = (ran.stdout + ran.stderr).decode("utf-8", "replace")
        if ran.timed_out:
            raise _failed(
                f"Freerouting did not finish within {job.overall_timeout_s:g} s and was stopped.",
                "timeout",
                ran,
            )
        if ran.code != 0:
            raise _failed(f"Freerouting failed with exit code {ran.code}.", "exit_code", ran)
        try:
            data = out.read_bytes()
        except OSError:
            data = b""
        check_ses(data)
        publish_new(data, job.ses)
        rejected, budget = read_log(log)
        return JobResult(len(data), ran.elapsed, budget, rejected, log, ran.stderr)
