# SPDX-License-Identifier: Apache-2.0
"""OKM_SANDBOX_EXTRA_KICAD adds app bundles kept outside the usual locations."""

import plistlib
import sys
from pathlib import Path

import pytest

from open_kicad_mcp.kicad import sandbox

pytestmark = pytest.mark.skipif(sys.platform != "darwin", reason="macOS app bundles")


def _bundle(root: Path, version: str) -> Path:
    app = root / f"KiCad-{version}" / "KiCad.app"
    for program in (
        "Contents/MacOS/kicad-cli",
        "Contents/Applications/pcbnew.app/Contents/MacOS/pcbnew",
    ):
        (app / program).parent.mkdir(parents=True, exist_ok=True)
        (app / program).write_text("")
    with (app / "Contents/Info.plist").open("wb") as handle:
        plistlib.dump({"CFBundleShortVersionString": version}, handle)
    return app


def test_extra_bundles_join_and_sort_newest_first(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    old, new = _bundle(tmp_path, "10.0.6"), _bundle(tmp_path, "10.0.9")
    monkeypatch.setattr(sandbox, "platform_locations", lambda _program: [])
    monkeypatch.setenv("OKM_SANDBOX_EXTRA_KICAD", f"{old}:{new}")
    found = sandbox.find_sandbox_installs()
    assert [i.version for i in found] == ["10.0.9", "10.0.6"]
    assert found[0].cli == new / "Contents/MacOS/kicad-cli"


def test_without_the_variable_nothing_is_added(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _bundle(tmp_path, "10.0.9")
    monkeypatch.setattr(sandbox, "platform_locations", lambda _program: [])
    monkeypatch.delenv("OKM_SANDBOX_EXTRA_KICAD", raising=False)
    assert sandbox.find_sandbox_installs() == []
