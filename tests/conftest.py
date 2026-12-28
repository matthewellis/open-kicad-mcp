# SPDX-License-Identifier: Apache-2.0
"""Shared fixtures. No test may reach a KiCad that the test suite did not launch."""

from __future__ import annotations

import os
import re
import shutil
import tempfile
import time
from collections.abc import Iterator
from pathlib import Path
from typing import NoReturn

import pytest

from open_kicad_mcp.kicad.sandbox import (
    KiCadSandbox,
    SandboxInstall,
    SandboxUnavailable,
    find_sandbox_installs,
)

EMPTY_BOARD = """(kicad_pcb
\t(version 20241229)
\t(generator "open_kicad_mcp")
\t(generator_version "9.0")
\t(general (thickness 1.6))
\t(paper "A4")
\t(layers (0 "F.Cu" signal) (2 "B.Cu" signal) (25 "Edge.Cuts" user))
\t(setup (pad_to_mask_clearance 0))
\t(net 0 "")
)
"""


# Test log ------------------------------------------------------------------------------------
# With OKM_TEST_LOG=<file>, every test start and result is appended to that file as it happens,
# one line each, from every xdist worker: `tail -f` it to watch a run, and a START without a
# result names a test that is still running (or hung). `make test` sets it.

_LOG = os.environ.get("OKM_TEST_LOG")
_WORKER = os.environ.get("PYTEST_XDIST_WORKER", "main")
SLOW_S = 5.0
#: True in the xdist controller, which runs no tests itself and must not log them twice.
_controller = [False]


def _active() -> bool:
    return bool(_LOG) and not _controller[0]


def _log(line: str) -> None:
    assert _LOG is not None
    stamp = time.strftime("%H:%M:%S")
    # One short append per line, so lines from several workers do not mix.
    with Path(_LOG).open("a", encoding="utf-8") as log:
        log.write(f"{stamp} {_WORKER:>5} {line}\n")


def pytest_configure(config: pytest.Config) -> None:
    _controller[0] = _WORKER == "main" and bool(getattr(config.option, "numprocesses", None))
    if _LOG and _WORKER == "main":
        Path(_LOG).parent.mkdir(parents=True, exist_ok=True)
        _log("RUN    started " + ("in parallel" if _controller[0] else "in one process"))


def pytest_runtest_logstart(nodeid: str, location: tuple[str, int | None, str]) -> None:
    del location
    if _active():
        _log(f"START  {nodeid}")


def pytest_runtest_logreport(report: pytest.TestReport) -> None:
    if not _active():
        return
    if report.when == "call" or (report.when == "setup" and not report.passed):
        outcome = "SKIP" if report.skipped else report.outcome.upper()
        slow = "  SLOW" if report.duration >= SLOW_S else ""
        _log(f"{outcome:<6} {report.duration:7.2f}s {report.nodeid}{slow}")


def pytest_unconfigure(config: pytest.Config) -> None:
    del config
    if _LOG and _WORKER == "main":
        _log("RUN    finished")


@pytest.fixture(autouse=True)
def _sandbox_mode(monkeypatch: pytest.MonkeyPatch) -> None:
    """Refuse every KiCad socket by default, including any the developer's shell names."""
    for name in ("KICAD_API_SOCKET", "KICAD_API_TOKEN", "OKM_IPC_ENDPOINT", "OKM_SANDBOX_SOCKETS"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("OKM_TEST_SANDBOX", "1")


@pytest.fixture
def short_dir() -> Iterator[Path]:
    # pytest's own directories are too long for a Unix socket path.
    path = Path(tempfile.mkdtemp(prefix="okm-t-", dir="/tmp"))
    yield path
    shutil.rmtree(path, ignore_errors=True)


# Every installed KiCad by default. OKM_TEST_KICADS picks majors, such as "10" or "9,10".
def shard_of(spec: str | None) -> tuple[int, int] | None:
    """``(index, count)`` from ``OKM_TEST_SHARD=i/n``, 1 <= i <= n; None when unset."""
    if not spec:
        return None
    found = re.fullmatch(r"(\d+)/(\d+)", spec.strip())
    if found is None or not 1 <= int(found[1]) <= int(found[2]):
        raise pytest.UsageError(f"OKM_TEST_SHARD must be i/n with 1 <= i <= n, not {spec!r}")
    return int(found[1]), int(found[2])


def share(sizes: dict[str, int], count: int) -> list[list[str]]:
    """Files dealt to ``count`` shards, largest first onto the lightest, so each file's
    module fixtures start once and the shards hold about as many tests."""
    shards: list[list[str]] = [[] for _ in range(count)]
    loads = [0] * count
    for name in sorted(sizes, key=lambda n: (-sizes[n], n)):
        lightest = loads.index(min(loads))
        shards[lightest].append(name)
        loads[lightest] += sizes[name]
    return shards


@pytest.hookimpl(trylast=True)
def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    """With OKM_TEST_SHARD=i/n (CI splits the KiCad tests over jobs), keep share i of n."""
    shard = shard_of(os.environ.get("OKM_TEST_SHARD"))
    if shard is None:
        return
    index, count = shard
    sizes: dict[str, int] = {}
    for item in items:
        name = item.nodeid.split("::", 1)[0]
        sizes[name] = sizes.get(name, 0) + 1
    mine = set(share(sizes, count)[index - 1])
    kept = [item for item in items if item.nodeid.split("::", 1)[0] in mine]
    if len(kept) != len(items):
        config.hook.pytest_deselected(items=[item for item in items if item not in kept])
        items[:] = kept


#: Majors ("9,10"), full versions ("9.0.9", for two installs of one major) or "all".
_MAJORS = os.environ.get("OKM_TEST_KICADS", "all").replace(" ", "")
_WANTED = _MAJORS.split(",")
INSTALLS = [
    install
    for install in find_sandbox_installs()
    if _MAJORS == "all" or str(install.series) in _WANTED or install.version in _WANTED
]


#: CI sets OKM_REQUIRE_KICAD=1: a missing KiCad or a sandbox that cannot start then fails the
#: run, so a broken install never shows as a green run of skipped tests.
REQUIRED = os.environ.get("OKM_REQUIRE_KICAD") == "1"


def unavailable(reason: str) -> NoReturn:
    """Skip, or fail when the run requires KiCad."""
    if REQUIRED:
        pytest.fail(f"OKM_REQUIRE_KICAD=1: {reason}", pytrace=False)
    pytest.skip(reason)


#: Skip reasons that mean "KiCad could not be used here", wherever a test raised them: the
#: sandbox's own refusals and the fixtures' "not installed".
_MISSING_KICAD = re.compile(
    r"KiCad exited|private API socket|no display is available|private KiCad is not supported"
    r"|sandbox-exec is missing|no KiCad (\d+ )?installed|KiCad \d+ is not installed|KiCad did not"
)


_NAMED_MAJOR = re.compile(r"KiCad (\d+)\b")


def _is_tested_major(reason: str) -> bool:
    """Whether a skip reason is about a KiCad major this run tests.

    A reason that names a major outside OKM_TEST_KICADS (such as "no KiCad 9 installed" when
    only KiCad 10 is tested) stays a skip; a reason that names no major counts.
    """
    named = _NAMED_MAJOR.search(reason)
    majors = {entry.split(".")[0] for entry in _WANTED}
    return named is None or _MAJORS == "all" or named.group(1) in majors


@pytest.hookimpl(hookwrapper=True)
def pytest_runtest_makereport(item: pytest.Item, call: pytest.CallInfo[None]) -> Iterator[None]:
    """With OKM_REQUIRE_KICAD=1, a KiCad test skipped for want of KiCad fails instead."""
    outcome = yield
    report: pytest.TestReport = outcome.get_result()  # pyright: ignore[reportAttributeAccessIssue]
    if not (REQUIRED and report.skipped and item.get_closest_marker("kicad")):
        return
    reason = str(report.longrepr[-1]) if isinstance(report.longrepr, tuple) else ""
    if _MISSING_KICAD.search(reason) and _is_tested_major(reason):
        report.outcome = "failed"
        report.longrepr = f"OKM_REQUIRE_KICAD=1, but KiCad was unavailable: {reason}"


@pytest.fixture(
    scope="session",
    params=INSTALLS or [pytest.param(None, id="none")],
    ids=lambda install: f"kicad-{install.version}" if install else "none",
)
def kicad_install(request: pytest.FixtureRequest) -> SandboxInstall:
    if request.param is None:
        unavailable(f"no KiCad installed (OKM_TEST_KICADS={_MAJORS})")
    return request.param


@pytest.fixture(scope="session")
def _running_kicad(
    kicad_install: SandboxInstall, tmp_path_factory: pytest.TempPathFactory
) -> Iterator[KiCadSandbox]:
    board = tmp_path_factory.mktemp("board") / "sandbox.kicad_pcb"
    board.write_text(EMPTY_BOARD, "utf-8")
    sandbox = KiCadSandbox(kicad_install, board)
    try:
        sandbox.start()
    except SandboxUnavailable as exc:
        sandbox.stop()
        unavailable(str(exc))
    try:
        yield sandbox
    finally:
        sandbox.stop()


@pytest.fixture
def kicad_sandbox(_running_kicad: KiCadSandbox, monkeypatch: pytest.MonkeyPatch) -> KiCadSandbox:
    """A private KiCad with an empty board open, as the only instance the code can reach.

    The instance is shared for the session, so a test that edits the board must clean up.
    """
    for name, value in _running_kicad.client_env.items():
        monkeypatch.setenv(name, value)
    return _running_kicad
