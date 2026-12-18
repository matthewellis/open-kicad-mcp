# SPDX-License-Identifier: Apache-2.0
"""KiCad's Plugin and Content Manager (A-INV-LIB-08): repositories, checks and safe installs.

Formats follow KiCad's add-on documentation (dev-docs.kicad.org/en/addons): the archive holds
``metadata.json`` and the folders plugins, symbols, footprints, 3dmodels, resources and colors,
each installed under ``<3rdparty>/<folder>/<identifier with . as _>``. Where KiCad keeps its own
state is not documented there; this module uses ``pcm.json`` in the config folder and
``installed_packages.json`` in the third-party folder, and keeps every other key it finds.

Downloads are untrusted: their checksum is checked, their members may not leave the target
folder, links and special files are refused, sizes are capped, and nothing in them is run.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import stat
import sys
import time
import zipfile
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any

from open_kicad_mcp.errors import ErrorKind, OkmError
from open_kicad_mcp.kicad.safety import atomic_write

OFFICIAL_REPOSITORY = "https://repository.kicad.org/repository.json"
FOLDERS = ("plugins", "symbols", "footprints", "3dmodels", "resources", "colors")
TYPES = ("plugin", "library", "colortheme", "fab")
STATUS_ORDER = {"stable": 0, "testing": 1, "development": 2, "deprecated": 3}
REPOSITORY_LIMIT = 1 << 20
PACKAGES_LIMIT = 64 << 20
ARCHIVE_LIMIT = 512 << 20
EXTRACT_LIMIT = 2 << 30
MAX_MEMBERS = 50_000
_IDENTIFIER = re.compile(r"^[A-Za-z][A-Za-z0-9.\-_]{0,98}[A-Za-z0-9]$")


def invalid(message: str, reason: str, **fields: Any) -> OkmError:
    return OkmError(ErrorKind.INVALID_ARGUMENT, message, reason=reason, **fields)


def folder_name(identifier: str) -> str:
    if not _IDENTIFIER.match(identifier) or ".." in identifier:
        raise invalid(f"{identifier!r} is not a package identifier.", "bad_identifier")
    return identifier.replace(".", "_")


def version_key(text: str) -> tuple[int, ...]:
    return tuple(int(p) for p in re.findall(r"\d+", text)[:4]) or (0,)


def platform_name() -> str:
    return {"darwin": "macos", "win32": "windows"}.get(sys.platform, "linux")


# Repositories -----------------------------------------------------------------------------------


@dataclass(frozen=True)
class Repository:
    name: str
    url: str
    packages_url: str
    packages_sha256: str | None
    updated: str | None


def parse_repository(data: Any, url: str) -> Repository:
    if not isinstance(data, dict) or not isinstance(data.get("packages"), dict):
        raise invalid(
            "The repository file has no packages entry.", "bad_repository", path="packages"
        )
    packages: dict[str, Any] = data["packages"]
    target = packages.get("url")
    if not isinstance(target, str) or not target:
        raise invalid(
            "The repository's packages entry has no url.", "bad_repository", path="packages.url"
        )
    stamp = packages.get("update_timestamp") or packages.get("update_time_utc")
    name = data.get("name")
    return Repository(
        name=name if isinstance(name, str) else url,
        url=url,
        packages_url=target,
        packages_sha256=packages.get("sha256") if isinstance(packages.get("sha256"), str) else None,
        updated=None if stamp is None else str(stamp),
    )


def parse_packages(data: Any) -> list[dict[str, Any]]:
    """Packages with the documented fields checked. Unknown keys are kept and ignored."""
    if not isinstance(data, dict) or not isinstance(data.get("packages"), list):
        raise invalid("The packages file has no packages list.", "bad_repository", path="packages")
    found: list[dict[str, Any]] = []
    items: list[Any] = data["packages"]
    for index, item in enumerate(items):
        where = f"packages[{index}]"
        if not isinstance(item, dict):
            raise invalid("A package is not an object.", "bad_repository", path=where)
        package: dict[str, Any] = item
        for key in ("identifier", "name", "type", "versions"):
            if key not in package:
                raise invalid(f"A package has no {key}.", "bad_repository", path=f"{where}.{key}")
        folder_name(str(package["identifier"]))
        versions: Any = package["versions"]
        if not isinstance(versions, list) or not all(
            isinstance(v, dict) and isinstance(v.get("version"), str) for v in versions
        ):
            raise invalid("A package's versions are malformed.", "bad_repository", path=where)
        found.append(package)
    return found


def compatible(version: Mapping[str, Any], kicad: str | None) -> bool:
    platforms = version.get("platforms")
    if isinstance(platforms, list) and platforms and platform_name() not in platforms:
        return False
    if kicad is None:
        return True
    have = version_key(kicad)[:2]
    low = version_key(str(version.get("kicad_version", "0")))[:2]
    high = version.get("kicad_version_max")
    return have >= low and (high is None or have <= version_key(str(high))[:2])


def best_version(
    package: Mapping[str, Any], kicad: str | None, wanted: str | None = None
) -> dict[str, Any]:
    versions: list[dict[str, Any]] = list(package["versions"])
    if wanted is not None:
        found = next((v for v in versions if v["version"] == wanted), None)
        if found is None:
            raise OkmError(
                ErrorKind.NOT_FOUND,
                f"{package['identifier']} has no version {wanted}.",
                what="version",
                name=wanted,
            )
        if not compatible(found, kicad):
            raise invalid(f"{wanted} does not fit KiCad {kicad}.", "incompatible_version")
        return found
    usable = [v for v in versions if compatible(v, kicad) and v.get("status") == "stable"]
    if not usable:
        raise invalid(
            f"{package['identifier']} has no stable version for KiCad {kicad}.",
            "no_compatible_version",
        )
    return max(usable, key=lambda v: version_key(v["version"]))


# State files ------------------------------------------------------------------------------------


def read_json(path: Path, default: dict[str, Any]) -> dict[str, Any]:
    if not path.is_file():
        return default
    try:
        data: Any = json.loads(path.read_bytes())
    except ValueError as exc:
        raise invalid(f"{path.name} is not JSON.", "malformed_state_file", path=str(path)) from exc
    if not isinstance(data, dict):
        raise invalid(f"{path.name} is not a JSON object.", "malformed_state_file", path=str(path))
    return data


def write_json(path: Path, data: Mapping[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    atomic_write(path, (json.dumps(data, indent=2) + "\n").encode())


def repositories(settings: Mapping[str, Any]) -> list[dict[str, str]]:
    """The repositories in KiCad's PCM settings, as objects or ``[name, url]`` pairs.

    Without a list, KiCad's official repository; an empty list means none.
    """
    found: Any = settings.get("repositories")
    rows: list[dict[str, str]] = []
    for row in found if isinstance(found, list) else []:
        if isinstance(row, dict) and isinstance(row.get("url"), str):
            rows.append({"name": str(row.get("name") or row["url"]), "url": row["url"]})
        elif isinstance(row, list) and len(row) == 2 and all(isinstance(v, str) for v in row):
            rows.append({"name": row[0], "url": row[1]})
    if not isinstance(found, list):
        return [{"name": "KiCad official repository", "url": OFFICIAL_REPOSITORY}]
    return rows


def with_repositories(settings: Mapping[str, Any], rows: list[dict[str, str]]) -> dict[str, Any]:
    """The settings with another repository list, in the shape the file already uses."""
    found: Any = settings.get("repositories")
    pairs = isinstance(found, list) and any(isinstance(r, list) for r in found)
    listed: list[Any] = [[r["name"], r["url"]] if pairs else dict(r) for r in rows]
    return {**settings, "repositories": listed}


def installed(state: Mapping[str, Any]) -> dict[str, dict[str, Any]]:
    entries: Any = state.get("packages")
    found: dict[str, dict[str, Any]] = {}
    for entry in entries if isinstance(entries, list) else []:
        if isinstance(entry, dict) and isinstance(entry.get("package"), dict):
            identifier = entry["package"].get("identifier")
            if isinstance(identifier, str):
                found[identifier] = entry
    return found


# Archives ---------------------------------------------------------------------------------------


def sha256_of(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        while block := handle.read(1 << 20):
            digest.update(block)
    return digest.hexdigest()


def _member_path(info: zipfile.ZipInfo) -> PurePosixPath:
    name = info.filename
    path = PurePosixPath(name)
    # Zip writers that do not record a file type leave these bits 0; any other type is refused.
    kind = stat.S_IFMT(info.external_attr >> 16)
    unsafe = (
        not name
        or "\\" in name
        or name.startswith("/")
        or re.match(r"^[A-Za-z]:", name) is not None
        or ".." in path.parts
        or kind not in (0, stat.S_IFREG, stat.S_IFDIR)
    )
    if unsafe:
        raise invalid(
            f"The archive member {name!r} is not safe.", "unsafe_archive_member", member=name
        )
    return path


def read_metadata(archive: Path) -> dict[str, Any]:
    with zipfile.ZipFile(archive) as opened:
        try:
            data: Any = json.loads(opened.read("metadata.json"))
        except KeyError as exc:
            raise invalid("The package has no metadata.json.", "bad_package") from exc
        except ValueError as exc:
            raise invalid("The package's metadata.json is not JSON.", "bad_package") from exc
    if not isinstance(data, dict) or not isinstance(data.get("identifier"), str):
        raise invalid("The package's metadata.json has no identifier.", "bad_package")
    folder_name(data["identifier"])
    return data


def plan_archive(archive: Path, limit: int) -> list[tuple[zipfile.ZipInfo, PurePosixPath]]:
    """Every member to extract, after every check, before anything is written."""
    try:
        opened = zipfile.ZipFile(archive)
    except zipfile.BadZipFile as exc:
        raise invalid("The package is not a zip archive.", "bad_package") from exc
    with opened:
        members = opened.infolist()
        if len(members) > MAX_MEMBERS:
            raise invalid("The package has too many files.", "archive_too_large")
        planned = [(m, _member_path(m)) for m in members]
        if sum(m.file_size for m in members) > limit:
            raise invalid("The package unpacks to more than allowed.", "archive_too_large")
        for info, path in planned:
            top = path.parts[0]
            if not info.is_dir() and top not in FOLDERS and path.as_posix() != "metadata.json":
                raise invalid(
                    f"The package holds {path}, outside KiCad's package folders.",
                    "unsafe_archive_member",
                    member=info.filename,
                )
    return planned


def extract(archive: Path, identifier: str, third_party: Path, limit: int) -> list[Path]:
    """Install the package's folders under ``third_party``; return the files written.

    Members go to a staging folder first; bytes are counted while they are read, so a member that
    lies about its size cannot fill the disk.
    """
    planned = plan_archive(archive, limit)
    package = folder_name(identifier)
    staging = third_party / f".okm-staging-{package}-{os.getpid()}"
    shutil.rmtree(staging, ignore_errors=True)
    written: list[Path] = []
    total = 0
    try:
        with zipfile.ZipFile(archive) as opened:
            for info, path in planned:
                if info.is_dir() or path.as_posix() == "metadata.json":
                    continue
                target = staging / path.parts[0] / package / Path(*path.parts[1:])
                target.parent.mkdir(parents=True, exist_ok=True)
                with opened.open(info) as source, target.open("xb") as out:
                    while block := source.read(1 << 20):
                        total += len(block)
                        if total > limit:
                            raise invalid(
                                "The package unpacks to more than allowed.", "archive_too_large"
                            )
                        out.write(block)
                written.append(target.relative_to(staging))
        for relative in written:
            final = third_party / relative
            if final.exists():
                raise OkmError(
                    ErrorKind.CONFLICT,
                    f"{final} already exists.",
                    reason="file_exists",
                    path=str(final),
                )
        for relative in written:
            final = third_party / relative
            final.parent.mkdir(parents=True, exist_ok=True)
            (staging / relative).replace(final)
    finally:
        shutil.rmtree(staging, ignore_errors=True)
    return [third_party / r for r in written]


def remove_files(files: Iterable[Path], third_party: Path) -> list[Path]:
    """Delete recorded files inside ``third_party`` only, then their empty folders."""
    root = Path(os.path.realpath(third_party))
    removed: list[Path] = []
    folders: set[Path] = set()
    for file in files:
        real = Path(os.path.realpath(file))
        if root not in real.parents or not real.is_file():
            continue
        real.unlink()
        removed.append(file)
        folders.update(p for p in real.parents if root in p.parents)
    for folder in sorted(folders, key=lambda p: len(p.parts), reverse=True):
        if folder.is_dir() and not any(folder.iterdir()):
            folder.rmdir()
    return removed


def libraries_of(files: Iterable[Path], third_party: Path) -> list[tuple[str, Path]]:
    """The symbol libraries and footprint folders among installed files: (kind, path)."""
    found: dict[Path, str] = {}
    for file in files:
        relative = file.relative_to(third_party)
        if relative.parts[0] == "symbols" and file.suffix == ".kicad_sym":
            found[file] = "symbol"
        elif relative.parts[0] == "footprints" and file.parent.suffix == ".pretty":
            found[file.parent] = "footprint"
    return [(kind, path) for path, kind in found.items()]


def now() -> int:
    return int(time.time())
