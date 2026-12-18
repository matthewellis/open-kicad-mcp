# SPDX-License-Identifier: Apache-2.0
"""Shared setup for the ``real_world`` suite: public KiCad designs read in place.

The suite is off by default. Run it with ``uv run pytest -m real_world tests/real_world``
(or set ``OKM_REAL_WORLD=1``). It skips when the designs have not been fetched. Designs are
never copied into the repo; a test that must write works on a throwaway copy.
"""

from __future__ import annotations

import os
import shutil
from pathlib import Path

import pytest

from harness.real_world import Design, designs, root


def _enabled(config: pytest.Config) -> bool:
    expression = str(config.getoption("markexpr", "") or "")
    return "real_world" in expression or os.environ.get("OKM_REAL_WORLD") == "1"


def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    if _enabled(config):
        return
    off = pytest.mark.skip(reason="real_world is off by default; run with -m real_world")
    for item in items:
        if item.get_closest_marker("real_world"):
            item.add_marker(off)


def pytest_generate_tests(metafunc: pytest.Metafunc) -> None:
    """Every test that takes ``design`` runs once per screened design of tiers A and B."""
    if "design" in metafunc.fixturenames:
        found = designs()
        metafunc.parametrize("design", found, ids=[d.name for d in found])


@pytest.fixture
def design(request: pytest.FixtureRequest) -> Design:
    found: Design = request.param
    if not root().is_dir():
        pytest.skip(f"the real-world designs are not fetched ({root()})")
    if not found.folder.is_dir():
        pytest.skip(f"{found.name} is not fetched")
    return found


@pytest.fixture
def throwaway(design: Design, tmp_path: Path) -> Path:
    """A private copy of the design to write to. The fetched tree is never written."""
    target = tmp_path / design.folder.name
    shutil.copytree(design.folder, target, ignore=shutil.ignore_patterns(".git"), symlinks=True)
    return target
