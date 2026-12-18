# SPDX-License-Identifier: Apache-2.0
"""Locate KiCad installations and report their versions."""

from __future__ import annotations

import os
import plistlib
import re
import shutil
import sys
import tempfile
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Literal

from ..errors import ErrorKind, OkmError
from .process import program_output

CLI_ENV_VAR = "OKM_KICAD_CLI"
GUI_ENV_VAR = "OKM_KICAD_BINARY"

PathSource = Literal["config", "environment", "path", "platform_default", "not_found"]


@dataclass(frozen=True)
class ProgramLocation:
    """Where a KiCad program was found, or every place searched when it was not."""

    path: str | None
    source: PathSource
    searched: tuple[str, ...]

    def require(self, tool: str = "kicad-cli") -> str:
        """Return the path, or raise the uniform "missing program" error (spec 4.6)."""
        if self.path is None:
            raise OkmError(
                ErrorKind.EXTERNAL_TOOL_FAILED,
                f"{tool} was not found",
                reason=f"{tool.replace('-', '_')}_not_found",
                hint=f"Install KiCad, or set {CLI_ENV_VAR if tool == 'kicad-cli' else GUI_ENV_VAR}",
                tool=tool,
                searched=list(self.searched),
            )
        return self.path


@dataclass(frozen=True)
class KiCadInstall:
    cli: str
    version: str | None

    @property
    def major(self) -> int | None:
        if not self.version:
            return None
        head = self.version.split(".", 1)[0]
        return int(head) if head.isdigit() else None

    def to_dict(self) -> dict[str, object]:
        return {**asdict(self), "major": self.major}


def _version_key(text: str) -> tuple[int, ...]:
    """Sort key, newest release first when reversed. Development builds (x.99) rank last."""
    numbers = tuple(int(n) for n in re.findall(r"\d+", text)[:3])
    development = len(numbers) > 1 and numbers[1] == 99
    return (0 if development else 1, *numbers)


def bundle_version(app: Path) -> str:
    """Version of a macOS KiCad bundle, read from its Info.plist without starting it."""
    try:
        with (app / "Contents/Info.plist").open("rb") as handle:
            info = plistlib.load(handle)
    except (OSError, plistlib.InvalidFileException, ValueError):
        return ""
    return str(info.get("CFBundleShortVersionString") or info.get("CFBundleVersion") or "")


def platform_locations(
    program: str, *, env: Mapping[str, str] | None = None, platform: str | None = None
) -> list[str]:
    """Platform default locations for ``kicad-cli`` or ``kicad``, newest version first."""
    environ = os.environ if env is None else env
    system = platform or sys.platform
    home = Path(environ.get("HOME") or Path.home())
    if system == "darwin":
        apps = [
            app
            for root in (Path("/Applications"), home / "Applications")
            for pattern in ("KiCad*/KiCad.app", "KiCad*.app")
            for app in sorted(root.glob(pattern))
        ]
        apps.sort(key=lambda app: _version_key(bundle_version(app)), reverse=True)
        paths = [app / "Contents/MacOS" / program for app in apps]
        paths += [Path(prefix) / "bin" / program for prefix in ("/opt/homebrew", "/usr/local")]
    elif system == "win32":
        roots = [
            Path(environ.get("PROGRAMFILES", r"C:\Program Files")) / "KiCad",
            Path(environ.get("LOCALAPPDATA", home / "AppData/Local")) / "Programs/KiCad",
        ]
        versions = [d for root in roots if root.is_dir() for d in root.iterdir() if d.is_dir()]
        versions.sort(key=lambda d: _version_key(d.name), reverse=True)
        paths = [d / "bin" / f"{program}.exe" for d in versions]
    else:
        paths = [Path("/usr/bin") / program, Path("/usr/local/bin") / program]
        flatpak = "org.kicad.KiCad" if program == "kicad" else f"org.kicad.KiCad.{program}"
        paths += [
            Path("/var/lib/flatpak/exports/bin") / flatpak,
            home / ".local/share/flatpak/exports/bin" / flatpak,
        ]
    return [str(p) for p in paths]


def _usable(path: str | Path) -> bool:
    return Path(path).is_file() and os.access(path, os.X_OK)


def _locate(
    program: str,
    explicit: Sequence[tuple[str | None, PathSource]],
    beside: str | None,
    env: Mapping[str, str],
    platform: str | None,
) -> ProgramLocation:
    for value, source in explicit:
        if value:
            # abspath normalises ".." without resolving links, unlike Path.resolve.
            path = os.path.abspath(os.path.expanduser(value))  # noqa: PTH100, PTH111
            # An explicit path is authoritative: never fall back to another install.
            if _usable(path):
                return ProgramLocation(path, source, (path,))
            return ProgramLocation(None, "not_found", (path,))
    searched: list[str] = []
    if beside:
        sibling = str(Path(os.path.realpath(beside)).with_name(program + Path(beside).suffix))
        searched.append(sibling)
        if _usable(sibling):
            return ProgramLocation(sibling, "platform_default", tuple(searched))
    search_path = env.get("PATH", "")
    searched.append(f"PATH:{program}")
    # An empty PATH must find nothing; shutil.which would otherwise use its own default.
    if search_path and (on_path := shutil.which(program, path=search_path)):
        return ProgramLocation(on_path, "path", tuple(searched))
    for candidate in platform_locations(program, env=env, platform=platform):
        searched.append(candidate)
        if _usable(candidate):
            return ProgramLocation(candidate, "platform_default", tuple(searched))
    return ProgramLocation(None, "not_found", tuple(searched))


def locate_cli(
    configured: str | None = None,
    *,
    env: Mapping[str, str] | None = None,
    platform: str | None = None,
) -> ProgramLocation:
    """Find kicad-cli: environment, then config, then PATH, then platform locations."""
    environ = os.environ if env is None else env
    explicit: list[tuple[str | None, PathSource]] = [
        (environ.get(CLI_ENV_VAR), "environment"),
        (configured, "config"),
    ]
    return _locate("kicad-cli", explicit, None, environ, platform)


def locate_gui(
    configured: str | None = None,
    *,
    cli: str | None = None,
    env: Mapping[str, str] | None = None,
    platform: str | None = None,
) -> ProgramLocation:
    """Find the KiCad GUI without starting it. ``cli`` is the resolved kicad-cli path."""
    environ = os.environ if env is None else env
    explicit: list[tuple[str | None, PathSource]] = [
        (environ.get(GUI_ENV_VAR), "environment"),
        (configured, "config"),
    ]
    return _locate("kicad", explicit, cli, environ, platform)


def private_env(root: Path, base: Mapping[str, str] | None = None) -> dict[str, str]:
    """An environment whose home, KiCad config, documents and temp dirs are all under ``root``.

    A KiCad 10 kicad-cli with a fresh config scans the whole documents folder for add-on
    libraries, which can take minutes, so all of these directories must be private together.
    """
    result = dict(os.environ if base is None else base)
    for name in [n for n in result if n.startswith("KICAD")]:
        del result[name]
    locations = {
        "HOME": "home",
        "CFFIXED_USER_HOME": "home",
        "USERPROFILE": "home",
        "KICAD_CONFIG_HOME": "config",
        "KICAD_DOCUMENTS_HOME": "documents",
        "XDG_CONFIG_HOME": "xdg-config",
        "XDG_CACHE_HOME": "xdg-cache",
        "XDG_DATA_HOME": "xdg-data",
        "TMPDIR": "tmp",
        "TMP": "tmp",
        "TEMP": "tmp",
    }
    for variable, name in locations.items():
        directory = root / name
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        result[variable] = str(directory)
    return result


@contextmanager
def temporary_private_env(base: Mapping[str, str] | None = None) -> Iterator[dict[str, str]]:
    with tempfile.TemporaryDirectory(prefix="okm-env-", ignore_cleanup_errors=True) as root:
        yield private_env(Path(os.path.realpath(root)), base)


def _candidate_paths() -> list[str]:
    first = locate_cli()
    found = [first.path] if first.path else []
    if first.source in ("path", "platform_default"):
        found += [p for p in platform_locations("kicad-cli") if _usable(p)]
    # de-duplicate on the resolved path (PATH entries are often symlinks), keep order
    unique: dict[str, str] = {}
    for path in found:
        unique.setdefault(os.path.realpath(path), path)
    return list(unique.values())


def _version_of(cli: str) -> str | None:
    with temporary_private_env() as env:
        text = (program_output([cli, "version"], env=env, timeout_s=20) or "").strip()
    return text.splitlines()[0] if text else None


def find_installs() -> list[KiCadInstall]:
    """Return every reachable kicad-cli with its reported version."""
    return [KiCadInstall(cli=p, version=_version_of(p)) for p in _candidate_paths()]
