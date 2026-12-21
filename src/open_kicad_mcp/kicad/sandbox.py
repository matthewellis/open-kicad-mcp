# SPDX-License-Identifier: Apache-2.0
"""Launch a private KiCad PCB editor for tests and the harness, and prove it is private.

KiCad on macOS always puts its API socket in ``/tmp/kicad``, whatever TMPDIR says: ``api.sock``
for the first instance, ``api-<pid>.sock`` for one that cannot lock ``api.lock``. The instance
therefore runs under a ``sandbox-exec`` profile that forbids it to lock that file or to create,
delete or connect to the default socket. It can only use the socket named after its own pid.
On Linux KiCad's documentation puts the socket in "the user's temporary directory", so a
private TMPDIR is enough; the sandbox only ever waits for a socket inside its own folder, and a
KiCad that makes one elsewhere is reported, never used. A Linux install is found on PATH, then in
``/usr/bin`` and ``/usr/local/bin`` (the official PPA and distribution packages).

KiCad 10 only falls back to ``api-<pid>.sock`` when a file is already at ``api.sock``. When
no KiCad of the user's is running there is none, and the sandboxed instance, which may not
create it, ends up with no socket at all. So while it starts, a dead placeholder socket that
nothing listens on is put there, and removed once the instance has its own socket. The
placeholder is made only when ``api.sock`` is absent and removed only while it is still the
same file; starts take turns under a lock so that one start never removes another's.
"""

from __future__ import annotations

import atexit
import contextlib
import fcntl
import json
import os
import pwd
import re
import shutil
import socket
import stat
import subprocess
import sys
import tempfile
import time
from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from pathlib import Path

from .discovery import bundle_version, platform_locations, private_env, temporary_private_env
from .process import kill_tree, program_output

MACOS_API_DIR = Path("/private/tmp/kicad")
_SANDBOX_EXEC = "/usr/bin/sandbox-exec"


@contextlib.contextmanager
def _default_socket_placeholder(api_dir: Path = MACOS_API_DIR) -> Iterator[None]:
    """Hold a dead ``api.sock`` while a sandboxed KiCad picks its socket; never touch a real one."""
    # In /tmp itself, not TMPDIR, so every test process and harness run shares it.
    lock_path = api_dir.parent / f"okm-sandbox-start-{os.getuid()}.lock"
    with lock_path.open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        placeholder = api_dir / "api.sock"
        made: os.stat_result | None = None
        try:
            api_dir.mkdir(mode=0o755, exist_ok=True)
            if not os.path.lexists(placeholder):
                with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as dead:
                    dead.bind(str(placeholder))  # bound, never listening: connections are refused
                made = placeholder.lstat()
        except OSError:
            made = None  # another process made it first; leave it alone
        try:
            yield
        finally:
            if made is not None:
                with contextlib.suppress(OSError):
                    now = placeholder.lstat()
                    if (now.st_dev, now.st_ino) == (made.st_dev, made.st_ino):
                        placeholder.unlink()
            fcntl.flock(lock, fcntl.LOCK_UN)


class SandboxUnavailable(RuntimeError):  # noqa: N818 - public name the tests and harness use
    """No provably private KiCad can be run here; tests should skip with this reason."""


@dataclass(frozen=True)
class SandboxInstall:
    version: str
    editor: Path
    cli: Path

    @property
    def major_minor(self) -> str:
        return ".".join(self.version.split(".")[:2])


def find_sandbox_installs() -> list[SandboxInstall]:
    """Installed KiCads whose PCB editor can be started directly, newest release first."""
    installs: list[SandboxInstall] = []
    if sys.platform == "darwin":
        # Extra app bundles, e.g. a release kept outside /Applications so the server's own
        # discovery does not pick it: OKM_SANDBOX_EXTRA_KICAD=/path/KiCad.app[:...].
        extra = [
            Path(app) / "Contents/MacOS/kicad-cli"
            for app in os.environ.get("OKM_SANDBOX_EXTRA_KICAD", "").split(os.pathsep)
            if app
        ]
        for cli in [*extra, *map(Path, platform_locations("kicad-cli"))]:
            app = cli.parent.parent.parent
            editor = app / "Contents/Applications/pcbnew.app/Contents/MacOS/pcbnew"
            version = bundle_version(app)
            if version and cli.is_file() and editor.is_file():
                installs.append(SandboxInstall(version, editor, cli))
        installs.sort(key=lambda i: _release_key(i.version), reverse=True)
    elif sys.platform.startswith("linux"):
        found = linux_install()
        if found is not None:
            installs.append(found)
    return installs


def _release_key(version: str) -> tuple[int, ...]:
    return tuple(int(part) for part in re.findall(r"\d+", version))


def _linux_program(name: str) -> Path | None:
    for candidate in (shutil.which(name), *platform_locations(name, platform="linux")[:2]):
        if candidate and Path(candidate).is_file() and os.access(candidate, os.X_OK):
            return Path(candidate)
    return None


def release_of(text: str) -> str:
    """``10.0.6`` from what ``kicad-cli version`` prints, packaging suffixes left out."""
    found = re.search(r"\d+\.\d+(?:\.\d+)?", text)
    return found.group(0) if found else ""


def linux_install() -> SandboxInstall | None:
    """The KiCad of a Linux package: ``pcbnew`` and ``kicad-cli`` side by side."""
    editor, cli = _linux_program("pcbnew"), _linux_program("kicad-cli")
    if editor is None or cli is None:
        return None
    with temporary_private_env() as env:
        version = release_of(program_output([str(cli), "version"], env=env, timeout_s=30) or "")
    return SandboxInstall(version, editor, cli) if version else None


def _quoted(path: Path) -> str:
    return json.dumps(str(path), ensure_ascii=False)


def macos_profile(root: Path, real_home: Path, api_dir: Path = MACOS_API_DIR) -> str:
    """sandbox-exec profile: no default socket, no writes to the user's home, no Apple events."""
    default_socket = _quoted(api_dir / "api.sock")
    return f"""(version 1)
(allow default)
(deny file-lock (literal {_quoted(api_dir / "api.lock")}))
(deny file-write* (literal {default_socket}))
(deny network-bind (literal {default_socket}))
(deny network-outbound (literal {default_socket}))
(deny file-write* (subpath {_quoted(real_home)}))
(allow file-write* (subpath {_quoted(root)}))
(deny appleevent-send)
"""


class KiCadSandbox:
    """One private KiCad PCB editor. Use as a context manager, or call ``stop()``."""

    def __init__(
        self, install: SandboxInstall, board: Path, *, start_timeout_s: float = 60
    ) -> None:
        self.install = install
        self.start_timeout_s = start_timeout_s
        self.root = Path(os.path.realpath(tempfile.mkdtemp(prefix="okm-kicad-")))
        self.project_dir = self.root / "project"
        self.board = self.project_dir / board.name
        self.socket_path: Path | None = None
        self._process: subprocess.Popen[bytes] | None = None
        shutil.copytree(board.parent, self.project_dir)
        self.env = private_env(self.root, _clean_environment())
        self._seed_config()

    @property
    def pid(self) -> int:
        if self._process is None:
            raise RuntimeError("the sandbox is not running")
        return self._process.pid

    @property
    def endpoint(self) -> str:
        if self.socket_path is None:
            raise RuntimeError("the sandbox is not running")
        return f"ipc://{self.socket_path}"

    @property
    def client_env(self) -> dict[str, str]:
        """Variables that point an OKM server or client at this instance only."""
        return {
            "OKM_TEST_SANDBOX": "1",
            "OKM_SANDBOX_SOCKETS": str(self.socket_path),
            "KICAD_API_SOCKET": self.endpoint,
        }

    def _seed_config(self) -> None:
        config = self.root / "config" / self.install.major_minor
        config.mkdir(parents=True)
        # Answered prompts and existing library tables, or KiCad waits in its first-run wizard.
        prompts = (
            "data_collection_prompt",
            "env_var_overwrite_warning",
            "migrate_wrl_prompt",
            "scaled_3d_models_warning",
            "update_check_prompt",
            "zone_fill_warning",
        )
        common = {"api": {"enable_server": True}, "do_not_show_again": dict.fromkeys(prompts, True)}
        (config / "kicad_common.json").write_text(json.dumps(common), "utf-8")
        for table in ("sym", "fp", "design_block"):
            name = f"{table}_lib_table"
            text = f"({name}\n  (version 7)\n)\n"
            (config / name.replace("_", "-")).write_text(text, "utf-8")

    def start(self) -> KiCadSandbox:
        command = [str(self.install.editor), str(self.board)]
        if sys.platform == "darwin":
            if not os.access(_SANDBOX_EXEC, os.X_OK):
                raise SandboxUnavailable("sandbox-exec is missing, so the socket cannot be private")
            profile = self.root / "kicad.sb"
            home = Path(os.path.realpath(pwd.getpwuid(os.getuid()).pw_dir))
            profile.write_text(macos_profile(self.root, home), "utf-8")
            command = [_SANDBOX_EXEC, "-f", str(profile), *command]
        elif sys.platform.startswith("linux"):
            if not (os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY")):
                raise SandboxUnavailable("no display is available for KiCad")
        else:
            raise SandboxUnavailable(f"a private KiCad is not supported on {sys.platform}")
        placeholder = (
            _default_socket_placeholder() if sys.platform == "darwin" else contextlib.nullcontext()
        )
        with placeholder:
            with (self.root / "kicad.log").open("wb") as log:
                self._process = subprocess.Popen(
                    command,
                    env=self.env,
                    cwd=self.root,
                    stdin=subprocess.DEVNULL,
                    stdout=log,
                    stderr=subprocess.STDOUT,
                    start_new_session=True,
                )
            atexit.register(self.stop)
            try:
                self._wait_for_socket()
            except BaseException:
                self.stop()
                raise
        return self

    def _expected_sockets(self) -> list[Path]:
        # sandbox-exec replaces itself with KiCad, so the pid we started is KiCad's own.
        if sys.platform == "darwin":
            return [MACOS_API_DIR / f"api-{self.pid}.sock"]
        private = self.root / "tmp" / "kicad"
        return [private / "api.sock", private / f"api-{self.pid}.sock"]

    def _wait_for_socket(self) -> None:
        assert self._process is not None
        expected = self._expected_sockets()
        deadline = time.monotonic() + self.start_timeout_s
        while time.monotonic() < deadline:
            if self._process.poll() is not None:
                raise SandboxUnavailable(
                    f"KiCad exited with code {self._process.returncode}: {self._log_tail()}"
                )
            for path in expected:
                if path.exists() and self._owns(path):
                    self.socket_path = path
                    return
            time.sleep(0.2)
        raise SandboxUnavailable(
            f"KiCad did not create its private API socket ({expected[0]}) in "
            f"{self.start_timeout_s:.0f} s: {self._log_tail()}"
        )

    def _log_tail(self) -> str:
        """The end of KiCad's own output, for a reason that says what went wrong."""
        try:
            text = (self.root / "kicad.log").read_bytes()[-600:].decode("utf-8", "replace")
        except OSError:
            return "no output"
        return " ".join(text.split()) or "no output"

    def _owns(self, path: Path) -> bool:
        """True when the socket file is ours and our process holds it. Never connects."""
        info = path.stat()
        if not stat.S_ISSOCK(info.st_mode) or info.st_uid != os.getuid():
            return False
        if self.root in path.parents:
            return True
        return os.path.realpath(path) in {os.path.realpath(p) for p in self.held_sockets()}

    def held_sockets(self) -> list[str]:
        """Named Unix sockets that the launched process holds, according to lsof."""
        lsof = shutil.which("lsof") or "/usr/sbin/lsof"
        out = subprocess.run(
            [lsof, "-nP", "-a", "-p", str(self.pid), "-U", "-Fn"],
            capture_output=True,
            text=True,
            timeout=20,
            check=False,
        )
        names = [line[1:] for line in out.stdout.splitlines() if line.startswith("n/")]
        return [name.split(" ")[0] for name in names]

    def stop(self) -> None:
        """Stop only the process started here, then remove its socket and private files."""
        atexit.unregister(self.stop)
        process = self._process
        if process is not None and process.poll() is None:
            process.terminate()
            try:
                process.wait(10)
            except subprocess.TimeoutExpired:
                kill_tree(process)
        if process is not None:
            # Named after our pid or inside our root, so this is never the default socket.
            for path in self._expected_sockets():
                path.unlink(missing_ok=True)
        self.socket_path = None
        shutil.rmtree(self.root, ignore_errors=True)

    def __enter__(self) -> KiCadSandbox:
        return self.start()

    def __exit__(self, *_: object) -> None:
        self.stop()


def _clean_environment() -> Mapping[str, str]:
    keep = ("PATH", "LANG", "LC_ALL", "DISPLAY", "WAYLAND_DISPLAY", "XAUTHORITY", "USER", "LOGNAME")
    result = {name: os.environ[name] for name in keep if name in os.environ}
    result.setdefault("LANG", "en_US.UTF-8")
    return result
