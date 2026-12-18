# SPDX-License-Identifier: Apache-2.0
from __future__ import annotations

import errno
import os
import shutil
import socket
import sys
import tempfile
from collections.abc import Iterator
from pathlib import Path

import pytest

from harness.runner import isolation
from harness.runner.isolation import IsolationError, check_endpoint, isolate, offline_endpoint


@pytest.fixture
def folder() -> Iterator[Path]:
    """A short path, because socket paths are limited to about 100 bytes."""
    with tempfile.TemporaryDirectory(prefix="okm-t-") as name:
        yield Path(os.path.realpath(name))


@pytest.fixture
def foreign(folder: Path) -> Iterator[Path]:
    """A listening socket that stands in for the user's KiCad."""
    path = folder / "api.sock"
    with socket.socket(socket.AF_UNIX) as server:
        server.bind(str(path))
        server.listen(1)
        server.setblocking(False)
        yield path
        with pytest.raises(BlockingIOError):  # nothing ever connected to it
            server.accept()


def test_a_private_path_without_a_listener_is_accepted(folder: Path) -> None:
    check_endpoint(offline_endpoint(folder), folder)


def test_a_kicad_the_harness_did_not_launch_is_refused(folder: Path, foreign: Path) -> None:
    with pytest.raises(IsolationError, match="did not launch"):
        check_endpoint(f"ipc://{foreign}", folder)
    link = folder / "link.sock"
    link.symlink_to(foreign)
    with pytest.raises(IsolationError, match="did not launch"):
        check_endpoint(f"ipc://{link}", folder)


def test_a_launched_kicad_is_accepted(folder: Path, foreign: Path) -> None:
    check_endpoint(f"ipc://{foreign}", folder / "elsewhere", [foreign])


@pytest.mark.parametrize("endpoint", [None, "", "tcp://127.0.0.1:5000", "ipc:///tmp/later.sock"])
def test_unclear_endpoints_are_refused(folder: Path, endpoint: str | None) -> None:
    with pytest.raises(IsolationError):
        check_endpoint(endpoint, folder)


def test_there_is_no_fallback_without_os_isolation(
    folder: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(isolation, "SANDBOX_EXEC", "/no/such/program")
    monkeypatch.setattr(isolation, "BWRAP", "/no/such/program")
    with pytest.raises(IsolationError, match="not implemented"):
        isolate(folder, "/bin/true", [], env={}, readable=[])


@pytest.mark.skipif(sys.platform != "darwin", reason="sandbox-exec is macOS only")
def test_a_server_cannot_be_pointed_at_a_foreign_socket(folder: Path, foreign: Path) -> None:
    root = folder / "root"
    root.mkdir()
    env = {"KICAD_API_SOCKET": f"ipc://{foreign}"}
    with pytest.raises(IsolationError, match="did not launch"):
        isolate(root, "/usr/bin/true", [], env=env, readable=[])


@pytest.mark.skipif(sys.platform != "darwin", reason="sandbox-exec is macOS only")
def test_the_probe_proves_the_profile() -> None:
    assert isolation.prove().failures == []


def test_linux_refusals_count_as_denied() -> None:
    for raw, verdict in (
        ("allowed", "allowed"),
        (f"errno:{errno.EPERM}", "denied"),
        (f"errno:{errno.ENOENT}", "denied"),  # hidden
        (f"errno:{errno.ESRCH}", "denied"),  # another pid namespace
        (f"errno:{errno.EROFS}", "denied"),
        (f"errno:{errno.ECONNREFUSED}", "other:ECONNREFUSED"),  # reached: not isolation
    ):
        assert isolation.verdict_of(raw, "linux") == verdict, raw
    assert isolation.verdict_of(f"errno:{errno.ENOENT}", "darwin") == "other:ENOENT"
    # A private network namespace refuses the connection to the harness's live listener.
    refused = f"errno:{errno.ECONNREFUSED}"
    assert isolation.verdict_of(refused, "linux", check="tcp") == "denied"
    assert isolation.verdict_of(refused, "linux", check="other_socket") == "other:ECONNREFUSED"
    assert isolation.verdict_of(refused, "darwin", check="tcp") == "other:ECONNREFUSED"


def test_bubblewrap_hides_home_and_temp_and_mounts_back(folder: Path) -> None:
    home, root, tool = folder / "home", folder / "case", folder / "home" / "venv"
    for path in (home, root, tool):
        path.mkdir(parents=True, exist_ok=True)
    outside = folder / "relay.sock"
    args = isolation.bwrap_args(root, [tool], [root / "in.sock", outside], home)
    pairs = list(zip(args, args[1:], strict=False))
    assert {"--unshare-net", "--unshare-pid", "--die-with-parent"} <= set(args)
    assert ("--ro-bind", "/") in pairs and ("--tmpfs", str(home)) in pairs
    assert ("--tmpfs", "/tmp") in pairs
    # mounted back after the home folder is emptied, then the home made read-only
    assert args.index(str(tool)) > args.index(str(home))
    assert ("--bind", str(root)) in pairs and ("--bind", str(outside)) in pairs
    assert ("--bind", str(root / "in.sock")) not in pairs
    assert args[args.index("--remount-ro") + 1] == str(home)
    assert args[-2:] == ["--chdir", str(root)]


@pytest.mark.skipif(
    not sys.platform.startswith("linux") or shutil.which("bwrap") is None,
    reason="needs Linux with bubblewrap (the CI kicad job proves it again before the harness)",
)
def test_the_probe_proves_bubblewrap() -> None:
    assert isolation.prove().failures == []
