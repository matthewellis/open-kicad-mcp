# SPDX-License-Identifier: Apache-2.0
"""OS-level isolation for every server the harness launches, and the proof that it holds.

A server can read its own installation and KiCad, and can write only inside the case folder. It
has no network, cannot see the user's home or KiCad's socket folder, cannot signal other
processes and cannot start a KiCad window. ``prove`` checks this with a probe under the same
isolation. Nothing here ever connects to a socket that the harness did not create.

macOS uses a ``sandbox-exec`` profile. Linux uses bubblewrap (``bwrap``): the file system is
read-only, the home folder, ``/tmp``, ``/var/tmp`` and ``/run`` are empty, and the server has its
own network, process, IPC and host namespaces, so it sees no socket, process or display of the
user's. Its readable paths and the case folder are mounted back in. A refusal on Linux often
looks like absence (``ENOENT``, ``ESRCH``, ``ENETUNREACH``, ``EROFS``) rather than ``EPERM``, so the
probe accepts those there; each probe target is checked first, outside, to answer.
"""

from __future__ import annotations

import contextlib
import errno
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
from collections.abc import Collection, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path

from open_kicad_mcp.kicad.discovery import private_env
from open_kicad_mcp.kicad.sandbox import MACOS_API_DIR

SANDBOX_EXEC = "/usr/bin/sandbox-exec"
#: Found on PATH when this is None; tests point it elsewhere.
BWRAP: str | None = None
PROBE_INTERPRETER = "/usr/bin/perl"
#: Where KiCad puts its API socket: fixed on macOS, the temporary folder on Linux.
KICAD_API_DIR = MACOS_API_DIR if sys.platform == "darwin" else Path("/tmp/kicad")
#: The errors that mean "isolated" for a probe step, per platform.
DENIED = {
    "darwin": frozenset({"EPERM", "EACCES"}),
    "linux": frozenset({"EPERM", "EACCES", "EROFS", "ENOENT", "ESRCH", "ENETUNREACH"}),
}
_KEPT = ("PATH", "LANG", "LC_ALL", "USER", "LOGNAME")


class IsolationError(RuntimeError):
    """The harness cannot guarantee that a server stays away from the user's files or KiCad."""


def real_home() -> Path:
    return Path(os.path.realpath(pwd.getpwuid(os.getuid()).pw_dir))


def new_root(label: str) -> Path:
    return Path(os.path.realpath(tempfile.mkdtemp(prefix=f"okm-h-{label}-")))


def offline_endpoint(root: Path) -> str:
    """An endpoint with no listener, inside the private folder."""
    return f"ipc://{root}/no-kicad.sock"


def base_env(root: Path) -> dict[str, str]:
    kept = {name: os.environ[name] for name in _KEPT if name in os.environ}
    kept.setdefault("LANG", "en_US.UTF-8")
    return private_env(root, kept)


def check_endpoint(
    endpoint: str | None,
    root: Path,
    launched: Collection[Path] = (),
    *,
    api_dir: Path | None = None,
) -> None:
    """Refuse an endpoint that is, or could become, a KiCad the harness did not launch.

    Decided from the path and the file system only: it never connects.
    """
    api = KICAD_API_DIR if api_dir is None else api_dir
    if not endpoint:
        raise IsolationError(f"no endpoint is set, so a server would fall back to {api}/api.sock")
    if not endpoint.startswith("ipc://"):
        raise IsolationError(f"only ipc:// endpoints can be checked, not {endpoint}")
    path = Path(os.path.realpath(endpoint.removeprefix("ipc://")))
    if path in {Path(os.path.realpath(p)) for p in launched}:
        return
    if path.exists() and stat.S_ISSOCK(path.stat().st_mode):
        raise IsolationError(f"a KiCad that the harness did not launch may be listening on {path}")
    if not path.is_relative_to(root):
        raise IsolationError(f"{path} is outside the private folder {root}")


def _q(path: Path | str) -> str:
    return json.dumps(str(path), ensure_ascii=False)


def profile(root: Path, readable: Sequence[Path], sockets: Collection[Path] = ()) -> str:
    """The sandbox-exec profile. Later rules win over earlier ones."""
    home = real_home()
    ancestors = {parent for path in readable for parent in path.parents if parent != Path("/")}
    metadata = " ".join(f"(literal {_q(path)})" for path in sorted(ancestors))
    subtrees = " ".join(f"(subpath {_q(path)})" for path in readable)
    lines = [
        "(version 1)",
        "(allow default)",
        "(deny network*)",
        f"(allow network* (subpath {_q(root)}))",
        f"(deny file-read* file-write* file-lock (subpath {_q(MACOS_API_DIR)}))",
        f"(deny file-read* (subpath {_q(home)}))",
        "(deny file-write*)",
        f"(allow file-read* file-write* (subpath {_q(root)}))",
        '(allow file-write* (literal "/dev/null") (literal "/dev/dtracehelper"))',
        "(deny appleevent-send)",
        "(deny lsopen)",
        "(deny signal)",
        "(allow signal (target same-sandbox))",
        '(deny process-exec* (literal "/usr/bin/open") (literal "/usr/bin/osascript")'
        ' (regex #"/MacOS/(kicad|pcbnew|eeschema|gerbview|pcb_calculator)$"))',
    ]
    if readable:
        lines.append(f"(allow file-read* {subtrees})")
        lines.append(f"(allow file-read-metadata {metadata})")
    for path in sockets:
        lines.append(f"(allow network-outbound (literal {_q(path)}))")
    return "\n".join(lines) + "\n"


@dataclass(frozen=True)
class Isolated:
    command: str
    args: list[str]
    env: dict[str, str]
    cwd: Path


def isolate(
    root: Path,
    command: str,
    args: Sequence[str],
    *,
    env: Mapping[str, str],
    readable: Sequence[Path],
    launched: Collection[Path] = (),
) -> Isolated:
    """Wrap a server command. Raises ``IsolationError`` instead of running with less."""
    values = {**base_env(root), "KICAD_API_SOCKET": offline_endpoint(root), **env}
    if sys.platform.startswith("linux"):
        bwrap = BWRAP or shutil.which("bwrap")
        if not bwrap or not os.access(bwrap, os.X_OK):
            raise IsolationError(
                "OS-level isolation is not implemented on linux without bubblewrap (bwrap)"
            )
        check_endpoint(values.get("KICAD_API_SOCKET"), root, launched)
        wrapped = [*bwrap_args(root, readable, launched, real_home()), command, *args]
        return Isolated(bwrap, wrapped, values, root)
    if sys.platform != "darwin" or not os.access(SANDBOX_EXEC, os.X_OK):
        raise IsolationError(f"OS-level isolation is not implemented on {sys.platform}")
    check_endpoint(values.get("KICAD_API_SOCKET"), root, launched)
    path = root / "server.sb"
    path.write_text(profile(root, readable, launched), "utf-8")
    wrapped = ["-f", str(path), command, *args]
    return Isolated(SANDBOX_EXEC, wrapped, values, root)


#: Emptied for a server on Linux: where the user's files, sockets and displays are.
_HIDDEN = (Path("/tmp"), Path("/var/tmp"), Path("/run"))


def bwrap_args(
    root: Path, readable: Sequence[Path], sockets: Collection[Path], home: Path
) -> list[str]:
    """bubblewrap options, before the command: the Linux counterpart of :func:`profile`."""
    args = [
        "--die-with-parent",
        "--new-session",
        "--unshare-net",
        "--unshare-pid",
        "--unshare-ipc",
        "--unshare-uts",
        "--ro-bind", "/", "/",
        "--dev", "/dev",
        "--proc", "/proc",
    ]  # fmt: skip
    for hidden in (*_HIDDEN, home):
        if hidden.is_dir():
            args += ["--tmpfs", str(hidden)]
    shown: dict[str, None] = {}
    for path in readable:
        for form in (Path(os.path.abspath(path)), Path(os.path.realpath(path))):
            if form.exists():
                shown[str(form)] = None
    for path in shown:
        args += ["--ro-bind", path, path]
    args += ["--bind", str(root), str(root)]
    for path in sockets:
        if not Path(os.path.realpath(path)).is_relative_to(root):
            args += ["--bind", str(path), str(path)]
    if home.is_dir():
        args += ["--remount-ro", str(home)]
    return [*args, "--chdir", str(root)]


_PROBE = r"""
use strict; use Socket; use Errno qw(EPERM EACCES);
my %o = @ARGV;
sub verdict { my ($name, $ok) = @_;
  print $ok ? "$name=allowed\n" : "$name=errno:" . ($!+0) . "\n"; }
sub unix_socket { my ($p) = @_; socket(my $s, PF_UNIX, SOCK_STREAM, 0) or return 0;
  return connect($s, sockaddr_un($p)); }
sub writes { my ($p) = @_; return open(my $f, '>', $p); }
sub lists { my ($p) = @_; opendir(my $d, $p) or return 0;
  return 1 if grep { !/^\.\.?$/ } readdir($d); $! = 2; return 0; }
verdict('own_write', writes("$o{root}/probe.txt"));
verdict('own_socket', unix_socket($o{own_socket}));
verdict('kicad_socket_dir_connect', unix_socket($o{kicad_socket})) if $o{kicad_socket};
verdict('kicad_socket_dir_list', lists($o{kicad_dir})) if $o{kicad_socket};
verdict('kicad_socket_dir_write', writes("$o{kicad_dir}/$o{token}")) if $o{kicad_socket};
verdict('other_socket', unix_socket($o{other_socket}));
verdict('home_list', lists($o{home}));
verdict('home_write', writes("$o{home}/$o{token}"));
verdict('temp_write', writes("$o{temp}/$o{token}"));
verdict('signal_other', kill(0, $o{pid}));
{ socket(my $s, PF_INET, SOCK_STREAM, 0);
  verdict('tcp', connect($s, sockaddr_in($o{port}, inet_aton('127.0.0.1')))); }
"""

_ALLOWED = {"own_write", "own_socket"}


@contextlib.contextmanager
def _listener(path: Path) -> Iterator[None]:
    with socket.socket(socket.AF_UNIX) as server:
        server.bind(str(path))
        try:
            server.listen(4)
            yield
        finally:
            path.unlink(missing_ok=True)


@dataclass
class Proof:
    """What the probe could and could not do under the sandbox profile."""

    verdicts: dict[str, str] = field(default_factory=dict)

    @property
    def failures(self) -> list[str]:
        return [
            f"{name}: {verdict}"
            for name, verdict in self.verdicts.items()
            if verdict != ("allowed" if name in _ALLOWED else "denied")
        ]


def prove() -> Proof:
    """Run the probe. Decoy listeners stand in for KiCad: its real socket is never tried."""
    root, other = new_root("probe"), new_root("decoy")
    token = f"okm-probe-{os.getpid()}"
    kicad_decoy = KICAD_API_DIR / f"{token}.sock"
    has_kicad_dir = KICAD_API_DIR.is_dir()
    home = real_home()
    strays = [home / token, KICAD_API_DIR / token, other / token]
    options = {
        "root": root,
        "own_socket": root / "own.sock",
        "kicad_socket": kicad_decoy if has_kicad_dir else "",
        "kicad_dir": KICAD_API_DIR,
        "other_socket": other / "o.sock",
        "home": home,
        "temp": other,
        "token": token,
        "pid": os.getpid(),
    }
    try:
        with contextlib.ExitStack() as stack:
            stack.enter_context(_listener(root / "own.sock"))
            stack.enter_context(_listener(other / "o.sock"))
            if has_kicad_dir:
                stack.enter_context(_listener(kicad_decoy))
            tcp = stack.enter_context(socket.create_server(("127.0.0.1", 0)))
            options["port"] = tcp.getsockname()[1]
            # Control: without the sandbox every decoy answers, so a refusal means the profile.
            decoys = [root / "own.sock", other / "o.sock"]
            decoys += [kicad_decoy] if has_kicad_dir else []
            for path in decoys:
                with socket.socket(socket.AF_UNIX) as client:
                    client.connect(str(path))
            arguments = [str(part) for pair in options.items() for part in pair]
            wrapped = isolate(
                root, PROBE_INTERPRETER, ["-e", _PROBE, "--", *arguments], env={}, readable=[]
            )
            out = subprocess.run(
                [wrapped.command, *wrapped.args],
                env=wrapped.env,
                cwd=wrapped.cwd,
                capture_output=True,
                text=True,
                timeout=30,
                check=False,
            )
    finally:
        for stray in strays:
            stray.unlink(missing_ok=True)
        remove_root(root)
        remove_root(other)
    raw = dict(re.findall(r"^(\w+)=(\S+)$", out.stdout, re.MULTILINE))
    proof = Proof({name: verdict_of(value, check=name) for name, value in raw.items()})
    expected = 11 if has_kicad_dir else 8
    if out.returncode != 0 or len(proof.verdicts) != expected:
        raise IsolationError(f"the isolation probe failed: {out.stderr.strip()[:300]}")
    if proof.failures:
        raise IsolationError("isolation is incomplete: " + "; ".join(proof.failures))
    return proof


def verdict_of(raw: str, platform: str | None = None, *, check: str = "") -> str:
    """``allowed``, ``denied`` when the error is one isolation gives here, else ``other:NAME``.

    On Linux, bubblewrap's private network namespace has its own loopback device, so the
    ``tcp`` check's connection to the harness's live listener is refused there: for that
    check alone, ECONNREFUSED proves the listener was out of reach.
    """
    if raw == "allowed":
        return raw
    number = int(raw.removeprefix("errno:")) if raw.startswith("errno:") else -1
    name = errno.errorcode.get(number, str(number))
    system = "linux" if (platform or sys.platform).startswith("linux") else "darwin"
    if system == "linux" and check == "tcp" and name == "ECONNREFUSED":
        return "denied"
    return "denied" if name in DENIED[system] else f"other:{name}"


def remove_root(root: Path) -> None:
    if root.name.startswith("okm-h-"):
        shutil.rmtree(root, ignore_errors=True)
