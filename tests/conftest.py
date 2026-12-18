# SPDX-License-Identifier: Apache-2.0
"""Shared fixtures. No test may reach a KiCad that the test suite did not launch."""

from __future__ import annotations

import os
import re
import shutil
import tempfile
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


# The owner's ruling (2026-12-17): KiCad 10 first, KiCad 9 backported later. Set
# OKM_TEST_KICADS=all (or a list of majors such as "9,10") to test other installs too.
_MAJORS = os.environ.get("OKM_TEST_KICADS", "10").replace(" ", "")
INSTALLS = [
    install
    for install in find_sandbox_installs()
    if _MAJORS == "all" or install.version.split(".")[0] in _MAJORS.split(",")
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
    return named is None or _MAJORS == "all" or named.group(1) in _MAJORS.split(",")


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
