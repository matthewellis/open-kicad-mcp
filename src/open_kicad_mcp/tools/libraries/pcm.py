# SPDX-License-Identifier: Apache-2.0
"""Toolset ``pcm``: KiCad's Plugin and Content Manager without KiCad (A-INV-LIB-08).

Opt-in with ``OKM_ENABLE_PCM``. Packages are downloaded, checked, unpacked and registered; no
code in them is ever run or imported.
"""

from __future__ import annotations

import hashlib
import json
import re
import shutil
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Annotated, Any, Literal
from urllib.parse import urljoin

import anyio.to_thread
from pydantic import Field

from open_kicad_mcp.errors import ErrorKind, OkmError
from open_kicad_mcp.kicad import pcm
from open_kicad_mcp.kicad.libraries import KiCadPaths, Kind, Libraries, find_paths
from open_kicad_mcp.kicad.library_edit import TableEdit
from open_kicad_mcp.providers.gate import require_provider
from open_kicad_mcp.providers.http import HttpClient, check_url
from open_kicad_mcp.server import ToolContext
from open_kicad_mcp.settings import resolve_path
from open_kicad_mcp.toolsets import Record, ToolInput, ToolOutput, Toolset, ToolSpec

from .authoring import commit
from .initialize import refuse_running

PackageType = Literal["plugin", "library", "colortheme", "fab"]
_VERSION = re.compile(r"([1-9][0-9]?)(\.[0-9]+)*\Z")
SERVICE = "pcm"
STATE_FILE = "installed_packages.json"
SETTINGS_FILE = "pcm.json"

KiCadVersionArg = Annotated[
    str | None,
    Field(description="KiCad version such as 10.0. Default: the detected KiCad."),
]
RepositoryArg = Annotated[
    str | None,
    Field(
        description="Repository name from KiCad's pcm.json, or its URL. Default: the first "
        "repository in pcm.json, else KiCad's official one."
    ),
]


@dataclass(frozen=True)
class Place:
    """The KiCad version a call is about and where its PCM files are."""

    version: str | None
    major: int
    paths: KiCadPaths
    config_dir: Path
    third_party: Path

    @property
    def settings_file(self) -> Path:
        return self.config_dir / SETTINGS_FILE

    @property
    def state_file(self) -> Path:
        return self.third_party / STATE_FILE


async def _place(raw: str | None, ctx: ToolContext) -> Place:
    require_provider(ctx.settings, "pcm")
    wanted = raw or await ctx.kicad.cli_version()
    match = _VERSION.match(wanted.strip()) if wanted else None
    if raw is not None and (match is None or int(match[1]) < 9):
        raise OkmError(
            ErrorKind.INVALID_ARGUMENT,
            f"{raw!r} is not a KiCad version from 9.0 on.",
            field="kicad_version",
            reason="invalid_version",
        )
    paths = find_paths(ctx.kicad.cli().path, int(match[1]) if match else None)
    searched = Path(paths.config_searched[0])
    major = int(searched.name.partition(".")[0])
    assert paths.third_party is not None
    return Place(
        version=wanted.strip() if match and wanted else None,
        major=major,
        paths=paths,
        config_dir=paths.config_dir or searched,
        third_party=paths.third_party,
    )


# Repositories -----------------------------------------------------------------------------------


@dataclass(frozen=True)
class Catalogue:
    repository: pcm.Repository
    packages: list[dict[str, Any]]
    cached: bool
    fetched_at: str


def _repository_url(raw: str | None, place: Place) -> str:
    listed = pcm.repositories(pcm.read_json(place.settings_file, {}))
    if raw is None:
        if not listed:
            raise OkmError(
                ErrorKind.NOT_FOUND,
                "KiCad's PCM settings list no repositories.",
                what="repository",
                name="",
                hint="Give a repository URL, or add one with add_repository.",
            )
        url = listed[0]["url"]
    elif "://" in raw:
        url = raw
    else:
        found = next((r for r in listed if r["name"] == raw), None)
        if found is None:
            raise OkmError(
                ErrorKind.NOT_FOUND,
                f"KiCad's PCM settings list no repository named {raw!r}.",
                what="repository",
                name=raw,
                hint="Give the repository's URL, or add it with add_repository.",
            )
        url = found["url"]
    return check_url(url, "repository")


def _json(text: str | bytes, what: str) -> Any:
    try:
        return json.loads(text)
    except ValueError as exc:
        raise pcm.invalid(f"The {what} is not JSON.", "bad_repository", path=what) from exc


def _catalogue(url: str, refresh: bool, ctx: ToolContext) -> Catalogue:
    client = HttpClient(ctx.settings, SERVICE, size_reason="response_too_large", size_field="url")
    repository = pcm.parse_repository(
        _json(client.get_text(url, pcm.REPOSITORY_LIMIT), "repository"), url
    )
    cache = (
        ctx.settings.data_dir / "cache" / "pcm" / f"{hashlib.sha256(url.encode()).hexdigest()}.json"
    )
    kept = pcm.read_json(cache, {}) if cache.is_file() else {}
    fresh = (
        not refresh
        and repository.updated is not None
        and kept.get("updated") == repository.updated
        and kept.get("sha256") == repository.packages_sha256
        and isinstance(kept.get("packages"), dict)
    )
    if fresh:
        return Catalogue(repository, pcm.parse_packages(kept["packages"]), True, kept["fetched_at"])
    target = check_url(urljoin(url, repository.packages_url), "repository")
    reply = client.send("GET", target, pcm.PACKAGES_LIMIT)
    if reply.status != 200:
        raise OkmError(
            ErrorKind.NETWORK_ERROR,
            f"{client.shown(target)} answered HTTP {reply.status}.",
            service=SERVICE,
            status=reply.status,
            url=client.shown(target),
        )
    actual = hashlib.sha256(reply.body).hexdigest()
    if repository.packages_sha256 and actual != repository.packages_sha256.lower():
        raise pcm.invalid(
            "The packages file does not match the repository's checksum.",
            "checksum_mismatch",
            expected=repository.packages_sha256,
            actual=actual,
        )
    data = _json(reply.body, "packages")
    packages = pcm.parse_packages(data)
    fetched_at = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    if repository.updated is not None:
        record = {
            "updated": repository.updated,
            "sha256": repository.packages_sha256,
            "fetched_at": fetched_at,
            "packages": data,
        }
        pcm.write_json(cache, record)
    return Catalogue(repository, packages, False, fetched_at)


def _find(catalogue: Catalogue, identifier: str) -> dict[str, Any]:
    found = next((p for p in catalogue.packages if p["identifier"] == identifier), None)
    if found is None:
        raise OkmError(
            ErrorKind.NOT_FOUND,
            f"{catalogue.repository.name} has no package {identifier}.",
            what="package",
            name=identifier,
        )
    return found


# search_pcm_packages ----------------------------------------------------------------------------


class SearchPcmInput(ToolInput):
    repository: RepositoryArg = None
    query: Annotated[
        str | None,
        Field(description="Words to find in the name, identifier, description, tags or author."),
    ] = None
    type: PackageType | None = None
    kicad_version: KiCadVersionArg = None
    include_installed: Annotated[
        bool, Field(description="Mark the packages in KiCad's installed-packages file.")
    ] = True
    refresh: Annotated[bool, Field(description="Fetch the package list again.")] = False
    limit: Annotated[int, Field(ge=1, le=500)] = 50


class RepositoryInfo(Record):
    name: str
    url: str
    updated: str | None


class PackageVersion(Record):
    version: str
    status: str | None
    kicad_version: str | None
    kicad_version_max: str | None
    download_size: int | None
    install_size: int | None
    compatible: bool


class PackageInfo(Record):
    identifier: str
    name: str
    type: str
    description: str | None
    author: str | None
    license: str | None
    tags: list[str]
    versions: list[PackageVersion]
    installed_version: str | None
    pinned: bool


class SearchPcmOutput(ToolOutput):
    repository: RepositoryInfo
    packages: list[PackageInfo]
    count: int
    cached: bool
    fetched_at: str


def _text(value: Any) -> str | None:
    return None if value is None else str(value)


def _size(value: Any) -> int | None:
    return value if isinstance(value, int) else None


def _matches(package: dict[str, Any], words: list[str]) -> bool:
    author: Any = package.get("author")
    fields = [
        package.get("name"),
        package.get("identifier"),
        package.get("description"),
        package.get("description_full"),
        author.get("name") if isinstance(author, dict) else author,
        *(package.get("tags") or []),
    ]
    text = " ".join(str(f) for f in fields if f).lower()
    return all(word in text for word in words)


def _package_info(
    package: dict[str, Any], version: str | None, installed: dict[str, dict[str, Any]]
) -> PackageInfo:
    entry = installed.get(package["identifier"])
    author: Any = package.get("author")
    tags: Any = package.get("tags")
    return PackageInfo(
        identifier=package["identifier"],
        name=str(package["name"]),
        type=str(package["type"]),
        description=_text(package.get("description")),
        author=_text(author.get("name") if isinstance(author, dict) else author),
        license=_text(package.get("license")),
        tags=[str(t) for t in tags] if isinstance(tags, list) else [],
        versions=[
            PackageVersion(
                version=v["version"],
                status=_text(v.get("status")),
                kicad_version=_text(v.get("kicad_version")),
                kicad_version_max=_text(v.get("kicad_version_max")),
                download_size=_size(v.get("download_size")),
                install_size=_size(v.get("install_size")),
                compatible=pcm.compatible(v, version),
            )
            for v in package["versions"]
        ],
        installed_version=_text(entry.get("current_version")) if entry else None,
        pinned=bool(entry.get("pinned")) if entry else False,
    )


async def search_pcm_packages(args: SearchPcmInput, ctx: ToolContext) -> SearchPcmOutput:
    place = await _place(args.kicad_version, ctx)

    def work() -> SearchPcmOutput:
        catalogue = _catalogue(_repository_url(args.repository, place), args.refresh, ctx)
        installed = (
            pcm.installed(pcm.read_json(place.state_file, {})) if args.include_installed else {}
        )
        words = (args.query or "").lower().split()
        found = [
            p
            for p in catalogue.packages
            if (args.type is None or p["type"] == args.type) and _matches(p, words)
        ]
        found.sort(key=lambda p: str(p["name"]).lower())
        repository = catalogue.repository
        return SearchPcmOutput(
            repository=RepositoryInfo(
                name=repository.name, url=repository.url, updated=repository.updated
            ),
            packages=[_package_info(p, place.version, installed) for p in found[: args.limit]],
            count=len(found),
            cached=catalogue.cached,
            fetched_at=catalogue.fetched_at,
        )

    return await anyio.to_thread.run_sync(work)


# manage_pcm_package -----------------------------------------------------------------------------


class ManagePcmInput(ToolInput):
    action: Literal[
        "install",
        "update",
        "uninstall",
        "pin",
        "unpin",
        "download",
        "install_from_file",
        "add_repository",
        "remove_repository",
    ]
    package: Annotated[str | None, Field(description="Package identifier.")] = None
    version: Annotated[
        str | None, Field(description="Default: the newest compatible stable version.")
    ] = None
    repository: RepositoryArg = None
    file: Annotated[
        str | None,
        Field(description="install_from_file: the package .zip. download: where to save it."),
    ] = None
    repository_url: str | None = None
    repository_name: str | None = None
    auto_add_to_tables: Annotated[
        bool | None,
        Field(
            description="Add a library package's libraries to the global tables. Default: "
            "KiCad's own setting, else true."
        ),
    ] = None
    library_prefix: Annotated[
        str | None, Field(description="Nickname prefix. Default: KiCad's setting, else PCM_.")
    ] = None
    kicad_version: KiCadVersionArg = None
    dry_run: Annotated[
        bool, Field(description="Report what would be downloaded, written and registered.")
    ] = True


class Checksum(Record):
    expected: str | None
    actual: str | None


class RegisteredLibrary(Record):
    nickname: str
    table: str


class ManagePcmOutput(ToolOutput):
    action: str
    package: str | None
    version: str | None
    sha256: Checksum
    installed_paths: list[str]
    registered_libraries: list[RegisteredLibrary]
    removed_paths: list[str]
    repositories: list[dict[str, str]] | None
    restart_required: bool
    changed: bool
    dry_run: bool


@dataclass
class _Result:
    package: str | None = None
    version: str | None = None
    expected: str | None = None
    actual: str | None = None
    installed: list[Path] | None = None
    registered: list[RegisteredLibrary] | None = None
    removed: list[Path] | None = None
    repositories: list[dict[str, str]] | None = None
    restart: bool = False
    changed: bool = False


def _required(value: str | None, name: str, action: str) -> str:
    if not value:
        raise OkmError(
            ErrorKind.INVALID_ARGUMENT,
            f"{action} needs {name}.",
            field=name,
            reason="missing_field",
        )
    return value


class _Manager:
    """One manage_pcm_package call."""

    def __init__(self, args: ManagePcmInput, ctx: ToolContext, place: Place) -> None:
        self.args = args
        self.ctx = ctx
        self.place = place
        self.settings = pcm.read_json(place.settings_file, {})
        self.state = pcm.read_json(place.state_file, {})
        self.records = ctx.settings.data_dir / "pcm" / "installed"

    # Files we may write: KiCad's, checked against the allowed roots before anything happens.

    def allowed(self, path: Path) -> Path:
        return resolve_path(str(path), self.ctx.settings)

    def record_file(self, identifier: str) -> Path:
        key = hashlib.sha256(str(self.place.third_party).encode()).hexdigest()[:16]
        return self.records / key / f"{pcm.folder_name(identifier)}.json"

    def save_state(self, entries: dict[str, dict[str, Any]]) -> None:
        state = {**self.state, "packages": list(entries.values())}
        pcm.write_json(self.allowed(self.place.state_file), state)

    # Downloads

    def fetch(self, package: dict[str, Any], version: dict[str, Any], folder: Path) -> Path:
        url = check_url(str(version.get("download_url", "")), "download_url")
        expected = version.get("download_sha256")
        if not isinstance(expected, str) or not expected:
            raise pcm.invalid(
                f"{package['identifier']} {version['version']} has no checksum.",
                "checksum_missing",
            )
        size = _size(version.get("download_size"))
        limit = min(int(size * 1.1) + 1024, pcm.ARCHIVE_LIMIT) if size else pcm.ARCHIVE_LIMIT
        target = folder / "package.zip"
        client = HttpClient(
            self.ctx.settings, SERVICE, size_reason="archive_too_large", size_field="download_url"
        )
        client.download(url, target, limit)
        actual = pcm.sha256_of(target)
        if actual != expected.lower():
            target.unlink()
            raise pcm.invalid(
                f"The download of {package['identifier']} does not match its checksum.",
                "checksum_mismatch",
                expected=expected,
                actual=actual,
            )
        return target

    def chosen(
        self, catalogue: Catalogue, identifier: str
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        package = _find(catalogue, identifier)
        return package, pcm.best_version(package, self.place.version, self.args.version)

    # Tables

    def table_choice(self) -> tuple[bool, str]:
        auto = self.args.auto_add_to_tables
        if auto is None:
            auto = bool(self.settings.get("lib_auto_add", True))
        prefix = self.args.library_prefix
        if prefix is None:
            found = self.settings.get("lib_prefix")
            prefix = found if isinstance(found, str) else "PCM_"
        return auto, prefix

    def tables(self) -> dict[Kind, Path]:
        libraries = Libraries(self.place.paths, None, self.ctx.warn)
        found: dict[Kind, Path] = {}
        for kind in (Kind.SYMBOL, Kind.FOOTPRINT):
            path, origin = libraries.global_table(kind)
            if path is not None and origin == "user":
                found[kind] = path
        return found

    def register(self, files: list[Path], name: str, write: bool) -> list[RegisteredLibrary]:
        auto, prefix = self.table_choice()
        libraries = pcm.libraries_of(files, self.place.third_party)
        if not auto or not libraries:
            return []
        tables = self.tables()
        variable = f"${{KICAD{self.place.major}_3RD_PARTY}}"
        done: list[RegisteredLibrary] = []
        for kind, table_path in tables.items():
            label = "symbol" if kind is Kind.SYMBOL else "footprint"
            wanted = [path for k, path in libraries if k == label]
            if not wanted:
                continue
            table = TableEdit.open(self.allowed(table_path), kind)
            for library in wanted:
                nickname = prefix + library.stem
                uri = f"{variable}/{library.relative_to(self.place.third_party).as_posix()}"
                row = table.find(nickname)
                if row is not None:
                    if row.value_of("uri") != uri:
                        self.ctx.warn(
                            "nickname_taken",
                            f"{table_path.name} has another library named {nickname}; "
                            "it was left as it is.",
                        )
                    continue
                table.insert(nickname, "KiCad", uri, f"{name} (PCM)")
                done.append(RegisteredLibrary(nickname=nickname, table=str(table_path)))
            if write:
                commit(self.ctx, table_path, table.changes(), "manage_pcm_package")
        for kind in (Kind.SYMBOL, Kind.FOOTPRINT):
            if kind not in tables and any(k == kind.label for k, _ in libraries):
                self.ctx.warn(
                    "global_table_missing",
                    f"KiCad {self.place.major} has no global {kind.table} yet, so the "
                    "package's libraries were not added. initialize_library_tables makes one.",
                )
        return done

    def unregister(self, identifier: str, write: bool) -> list[RegisteredLibrary]:
        folder = pcm.folder_name(identifier)
        variable = f"${{KICAD{self.place.major}_3RD_PARTY}}"
        bases = (variable, self.place.third_party.as_posix())
        done: list[RegisteredLibrary] = []
        for kind, table_path in self.tables().items():
            table = TableEdit.open(self.allowed(table_path), kind)
            sub = "symbols" if kind is Kind.SYMBOL else "footprints"
            inside = tuple(f"{base}/{sub}/{folder}/" for base in bases)
            for row in table.rows:
                if (row.value_of("uri") or "").startswith(inside):
                    table.file.root.remove(row)
                    done.append(
                        RegisteredLibrary(
                            nickname=row.value_of("name") or "", table=str(table_path)
                        )
                    )
            if write:
                commit(self.ctx, table_path, table.changes(), "manage_pcm_package")
        return done

    # Install and remove

    def unpack(
        self, archive: Path, metadata: dict[str, Any], version: str, install_size: int | None
    ) -> _Result:
        identifier = metadata["identifier"]
        third_party = self.allowed(self.place.third_party)
        limit = (
            min(int(install_size * 1.1) + 1024, pcm.EXTRACT_LIMIT)
            if install_size
            else pcm.EXTRACT_LIMIT
        )
        name = str(metadata.get("name") or identifier)
        restart = metadata.get("type") in ("plugin", "fab")
        folder = pcm.folder_name(identifier)
        if self.args.dry_run:
            planned = [
                third_party / path.parts[0] / folder / Path(*path.parts[1:])
                for info, path in pcm.plan_archive(archive, limit)
                if not info.is_dir() and path.as_posix() != "metadata.json"
            ]
            return _Result(
                identifier,
                version,
                installed=planned,
                registered=self.register(planned, name, write=False),
                restart=restart,
            )
        files = pcm.extract(archive, identifier, third_party, limit)
        try:
            registered = self.register(files, name, write=True)
        except Exception:
            pcm.remove_files(files, third_party)
            raise
        entries = pcm.installed(self.state)
        entries[identifier] = {
            "package": metadata,
            "current_version": version,
            "repository_id": self.args.repository or "",
            "repository_name": self.args.repository or "",
            "install_timestamp": pcm.now(),
            "pinned": False,
        }
        self.save_state(entries)
        pcm.write_json(
            self.record_file(identifier),
            {"identifier": identifier, "version": version, "files": [str(f) for f in files]},
        )
        return _Result(
            identifier,
            version,
            installed=files,
            registered=registered,
            restart=restart,
            changed=True,
        )

    def remove(self, identifier: str) -> _Result:
        entries = pcm.installed(self.state)
        record = pcm.read_json(self.record_file(identifier), {})
        if identifier not in entries and not record:
            raise OkmError(
                ErrorKind.NOT_FOUND,
                f"{identifier} is not installed for KiCad {self.place.major}.",
                what="package",
                name=identifier,
            )
        third_party = self.allowed(self.place.third_party)
        files = [Path(f) for f in record.get("files", [])]
        if not record:
            self.ctx.warn(
                "no_file_record",
                f"{identifier} was not installed by this server, so its package folders are "
                "removed.",
            )
            folder = pcm.folder_name(identifier)
            files = [
                f
                for top in pcm.FOLDERS
                if (third_party / top / folder).is_dir()
                for f in sorted((third_party / top / folder).rglob("*"))
                if f.is_file()
            ]
        entry = entries.get(identifier, {})
        restart = entry.get("package", {}).get("type") in ("plugin", "fab")
        version = _text(entry.get("current_version") or record.get("version"))
        if self.args.dry_run:
            existing = [f for f in files if f.is_file()]
            return _Result(
                identifier,
                version,
                removed=existing,
                registered=self.unregister(identifier, write=False),
                restart=restart,
            )
        rows = self.unregister(identifier, write=True)
        removed = pcm.remove_files(files, third_party)
        entries.pop(identifier, None)
        self.save_state(entries)
        self.record_file(identifier).unlink(missing_ok=True)
        return _Result(
            identifier, version, removed=removed, registered=rows, restart=restart, changed=True
        )

    # Actions

    def install(self) -> _Result:
        identifier = _required(self.args.package, "package", "install")
        if identifier in pcm.installed(self.state):
            raise OkmError(
                ErrorKind.CONFLICT,
                f"{identifier} is installed already.",
                reason="already_installed",
                hint="Use update for a newer version, or uninstall first.",
            )
        return self.from_repository(identifier)

    def from_repository(self, identifier: str) -> _Result:
        catalogue = _catalogue(_repository_url(self.args.repository, self.place), False, self.ctx)
        package, version = self.chosen(catalogue, identifier)
        with self.scratch() as folder:
            archive = self.fetch(package, version, Path(folder))
            metadata = pcm.read_metadata(archive)
            if metadata["identifier"] != identifier:
                raise pcm.invalid(
                    f"The archive is for {metadata['identifier']}, not {identifier}.",
                    "bad_package",
                )
            actual = pcm.sha256_of(archive)
            result = self.unpack(
                archive, metadata, version["version"], _size(version.get("install_size"))
            )
        result.expected = version.get("download_sha256")
        result.actual = actual
        return result

    def update(self) -> _Result:
        identifier = _required(self.args.package, "package", "update")
        entry = pcm.installed(self.state).get(identifier)
        if entry is None:
            raise OkmError(
                ErrorKind.NOT_FOUND,
                f"{identifier} is not installed.",
                what="package",
                name=identifier,
            )
        current = _text(entry.get("current_version"))
        if entry.get("pinned"):
            self.ctx.warn("package_pinned", f"{identifier} is pinned, so it was not updated.")
            return _Result(identifier, current)
        catalogue = _catalogue(_repository_url(self.args.repository, self.place), False, self.ctx)
        _, version = self.chosen(catalogue, identifier)
        if (
            current is not None
            and self.args.version is None
            and (pcm.version_key(version["version"]) <= pcm.version_key(current))
        ):
            self.ctx.warn("up_to_date", f"{identifier} {current} is the newest compatible version.")
            return _Result(identifier, current)
        if self.args.dry_run:
            return self.from_repository(identifier)
        removed = self.remove(identifier)
        self.state = pcm.read_json(self.place.state_file, {})
        result = self.from_repository(identifier)
        result.removed = removed.removed
        return result

    def pin(self, pinned: bool) -> _Result:
        identifier = _required(self.args.package, "package", self.args.action)
        entries = pcm.installed(self.state)
        entry = entries.get(identifier)
        if entry is None:
            raise OkmError(
                ErrorKind.NOT_FOUND,
                f"{identifier} is not installed.",
                what="package",
                name=identifier,
            )
        changed = bool(entry.get("pinned")) != pinned
        if changed and not self.args.dry_run:
            entry["pinned"] = pinned
            self.save_state(entries)
        return _Result(
            identifier,
            _text(entry.get("current_version")),
            changed=changed and not self.args.dry_run,
        )

    def download(self) -> _Result:
        identifier = _required(self.args.package, "package", "download")
        output = self.allowed(Path(_required(self.args.file, "file", "download")))
        if output.exists():
            raise OkmError(
                ErrorKind.CONFLICT,
                f"{output} exists already.",
                reason="file_exists",
                path=str(output),
            )
        catalogue = _catalogue(_repository_url(self.args.repository, self.place), False, self.ctx)
        package, version = self.chosen(catalogue, identifier)
        result = _Result(identifier, version["version"], expected=version.get("download_sha256"))
        if self.args.dry_run:
            return result
        with self.scratch() as folder:
            archive = self.fetch(package, version, Path(folder))
            result.actual = pcm.sha256_of(archive)
            output.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(archive, output)
        result.installed = [output]
        result.changed = True
        return result

    def install_from_file(self) -> _Result:
        archive = self.allowed(Path(_required(self.args.file, "file", "install_from_file")))
        if not archive.is_file():
            raise OkmError(
                ErrorKind.NOT_FOUND, f"No such file: {archive}", what="file", path=str(archive)
            )
        if archive.stat().st_size > pcm.ARCHIVE_LIMIT:
            raise pcm.invalid("The package file is too large.", "archive_too_large")
        pcm.plan_archive(archive, pcm.EXTRACT_LIMIT)
        metadata = pcm.read_metadata(archive)
        identifier = metadata["identifier"]
        if identifier in pcm.installed(self.state):
            raise OkmError(
                ErrorKind.CONFLICT,
                f"{identifier} is installed already.",
                reason="already_installed",
                hint="Uninstall it first.",
            )
        versions: Any = metadata.get("versions")
        first = versions[0] if isinstance(versions, list) and versions else {}
        version = str(first.get("version", "")) if isinstance(first, dict) else ""
        result = self.unpack(archive, metadata, version, None)
        result.actual = pcm.sha256_of(archive)
        return result

    def add_repository(self) -> _Result:
        url = check_url(
            _required(self.args.repository_url, "repository_url", "add_repository"),
            "repository_url",
        )
        rows = pcm.repositories(self.settings)
        if any(r["url"] == url for r in rows):
            return _Result(repositories=rows)
        rows.append({"name": self.args.repository_name or url, "url": url})
        if not self.args.dry_run:
            pcm.write_json(
                self.allowed(self.place.settings_file), pcm.with_repositories(self.settings, rows)
            )
        return _Result(repositories=rows, changed=not self.args.dry_run)

    def remove_repository(self) -> _Result:
        url, name = self.args.repository_url, self.args.repository_name
        if not url and not name:
            _required(None, "repository_url", "remove_repository")
        rows = pcm.repositories(self.settings)
        kept = [r for r in rows if r["url"] != url and r["name"] != name]
        if len(kept) == len(rows):
            raise OkmError(
                ErrorKind.NOT_FOUND,
                "KiCad's PCM settings list no such repository.",
                what="repository",
                name=url or name or "",
            )
        if not self.args.dry_run:
            pcm.write_json(
                self.allowed(self.place.settings_file), pcm.with_repositories(self.settings, kept)
            )
        return _Result(repositories=kept, changed=not self.args.dry_run)

    def run(self) -> _Result:
        action = self.args.action
        if self.args.package is not None:
            pcm.folder_name(self.args.package)
        if action == "install":
            return self.install()
        if action == "update":
            return self.update()
        if action == "uninstall":
            return self.remove(_required(self.args.package, "package", "uninstall"))
        if action in ("pin", "unpin"):
            return self.pin(action == "pin")
        if action == "download":
            return self.download()
        if action == "install_from_file":
            return self.install_from_file()
        if action == "add_repository":
            return self.add_repository()
        return self.remove_repository()

    def scratch(self) -> tempfile.TemporaryDirectory[str]:
        base = self.ctx.settings.data_dir / "pcm" / "downloads"
        base.mkdir(parents=True, exist_ok=True)
        return tempfile.TemporaryDirectory(dir=base)


async def manage_pcm_package(args: ManagePcmInput, ctx: ToolContext) -> ManagePcmOutput:
    place = await _place(args.kicad_version, ctx)
    if not args.dry_run and args.action != "download":
        await refuse_running(place.major, Path(place.paths.config_searched[0]).parent)
    result = await anyio.to_thread.run_sync(lambda: _Manager(args, ctx, place).run())
    return ManagePcmOutput(
        action=args.action,
        package=result.package,
        version=result.version,
        sha256=Checksum(expected=result.expected, actual=result.actual),
        installed_paths=[str(p) for p in result.installed or []],
        registered_libraries=result.registered or [],
        removed_paths=[str(p) for p in result.removed or []],
        repositories=result.repositories,
        restart_required=result.restart,
        changed=result.changed,
        dry_run=args.dry_run,
    )


PCM_TOOLSET = Toolset(
    name="pcm",
    domain="libraries",
    description="Find, install and remove KiCad add-on packages (Plugin and Content Manager). "
    "Off unless OKM_ENABLE_PCM is set.",
    tools=(
        ToolSpec(
            name="search_pcm_packages",
            description="List or search the packages of a KiCad PCM repository (plugins, "
            "libraries, colour themes, fabrication plugins), with each version's KiCad "
            "compatibility and what is installed. Needs OKM_ENABLE_PCM.",
            input=SearchPcmInput,
            output=SearchPcmOutput,
            handler=search_pcm_packages,
            access="external",
            open_world=True,
        ),
        ToolSpec(
            name="manage_pcm_package",
            description="Install, update, uninstall, pin or download a KiCad PCM package, "
            "install one from a .zip, or edit KiCad's repository list. Downloads are checked "
            "against the repository's sha256 and unpacked safely; package code is never run. "
            "KiCad must be closed. dry_run defaults to true. Needs OKM_ENABLE_PCM.",
            input=ManagePcmInput,
            output=ManagePcmOutput,
            handler=manage_pcm_package,
            mode_class="write",
            access="external",
            destructive=True,
            idempotent=False,
            open_world=True,
        ),
    ),
)
