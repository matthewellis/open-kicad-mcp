# SPDX-License-Identifier: Apache-2.0
"""PCM tools against a loopback repository and a private KiCad config (SC-INV-LIB-027..029)."""

from __future__ import annotations

import hashlib
import io
import json
import stat
import zipfile
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from open_kicad_mcp.kicad import pcm
from open_kicad_mcp.kicad.libraries import find_paths
from open_kicad_mcp.tools.libraries import initialize
from tests.helpers import Tools
from tests.tools.libraries.conftest import World
from tests.tools.parts_sourcing.stubs import StubServer, stub_server

V = "10.0"
GOOD = "com.example.good"
SYMBOL_LIB = '(kicad_symbol_lib (version 20251024) (generator "t"))\n'
FOOTPRINT = '(footprint "R" (version 20260206) (layer "F.Cu"))\n'


def package_zip(identifier: str, extra: dict[str, bytes] | None = None, **kind: Any) -> bytes:
    metadata = {"identifier": identifier, "name": identifier.split(".")[-1].title(), **kind}
    metadata.setdefault("type", "library")
    metadata.setdefault(
        "versions", [{"version": "1.0", "status": "stable", "kicad_version": "9.0"}]
    )
    files = {
        "metadata.json": json.dumps(metadata).encode(),
        "symbols/MyLib.kicad_sym": SYMBOL_LIB.encode(),
        "footprints/MyFp.pretty/R.kicad_mod": FOOTPRINT.encode(),
        "resources/icon.png": b"\x89PNG",
        **(extra or {}),
    }
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        for name, data in files.items():
            archive.writestr(name, data)
    return buffer.getvalue()


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


class Repo:
    """A repository on the loopback stub, with packages added by the test."""

    def __init__(self, stub: StubServer) -> None:
        self.stub = stub
        self.packages: list[dict[str, Any]] = []
        self.stamp = 1
        self.url = f"{stub.url}/repository.json"

    def add(
        self,
        identifier: str,
        data: bytes,
        *,
        version: str = "1.0",
        kicad_version: str = "9.0",
        checksum: str | None = None,
        type_: str = "library",
        **more: Any,
    ) -> None:
        path = f"/{identifier}-{version}.zip"
        self.stub.route("GET", path, (200, {"Content-Type": "application/zip"}, data))
        entry = {
            "version": version,
            "status": "stable",
            "kicad_version": kicad_version,
            "download_url": self.stub.url + path,
            "download_sha256": checksum or sha(data),
            "download_size": len(data),
            "install_size": 10_000,
            **more,
        }
        found = next((p for p in self.packages if p["identifier"] == identifier), None)
        if found is None:
            found = {
                "identifier": identifier,
                "name": identifier.split(".")[-1].title(),
                "description": f"The {identifier} package",
                "type": type_,
                "author": {"name": "Example"},
                "license": "CC0-1.0",
                "tags": ["test"],
                "versions": [],
            }
            self.packages.append(found)
        found["versions"].append(entry)
        self.publish()

    def publish(self) -> None:
        body = json.dumps({"packages": self.packages}).encode()
        self.stub.route("GET", "/packages.json", (200, {"Content-Type": "application/json"}, body))
        self.stub.json(
            "/repository.json",
            {
                "name": "Test repository",
                "maintainer": {"name": "Tests"},
                "packages": {
                    "url": f"{self.stub.url}/packages.json",
                    "sha256": sha(body),
                    "update_timestamp": self.stamp,
                },
            },
        )
        self.stamp += 1


@pytest.fixture
def running(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    """The KiCad programs that the tool sees, instead of the developer's."""
    found: list[dict[str, Any]] = []
    monkeypatch.setattr(initialize, "kicad_processes", lambda: found)
    monkeypatch.setattr(
        initialize,
        "config_base_of",
        lambda pid: next(p["config_base"] for p in found if p["pid"] == pid),
    )
    return found


@pytest.fixture
def repo(world: World, running: list[dict[str, Any]]) -> Iterator[Repo]:
    world.table(world.config / "sym-lib-table", [])
    world.table(world.config / "fp-lib-table", [])
    with stub_server() as stub:
        made = Repo(stub)
        made.add(GOOD, package_zip(GOOD))
        made.add("com.example.future", package_zip("com.example.future"), kicad_version="11.0")
        made.add("com.example.bad", package_zip("com.example.bad"), checksum="0" * 64)
        made.add(
            "com.example.plugin",
            package_zip(
                "com.example.plugin", {"plugins/__init__.py": b"open('/x','w')"}, type="plugin"
            ),
            type_="plugin",
        )
        yield made


@pytest.fixture
def pcm_tools(tmp_path: Path, world: World, repo: Repo) -> Tools:
    pcm_json = world.config / "pcm.json"
    pcm_json.write_text(json.dumps({"repositories": [{"name": "test", "url": repo.url}]}))
    return Tools(tmp_path, kicad_cli=str(tmp_path / "no-kicad-cli"), providers=frozenset({"pcm"}))


@pytest.fixture
def third_party(world: World) -> Path:
    found = find_paths(None, 10).third_party
    assert found is not None
    assert world.root in found.parents
    return found


def codes(result: dict[str, Any]) -> list[str]:
    return [w["code"] for w in result["warnings"]]


def files_under(folder: Path) -> list[str]:
    if not folder.exists():
        return []
    return sorted(p.relative_to(folder).as_posix() for p in folder.rglob("*") if p.is_file())


async def install(tools: Tools, identifier: str = GOOD, **more: Any) -> dict[str, Any]:
    arguments = {"action": "install", "package": identifier, "kicad_version": V, "dry_run": False}
    return await tools.ok("manage_pcm_package", **{**arguments, **more})


# SC-INV-LIB-027


async def test_scn_sc_inv_lib_027(
    tmp_path: Path, world: World, pcm_tools: Tools, repo: Repo
) -> None:
    off = Tools(tmp_path, kicad_cli=str(tmp_path / "no-kicad-cli"))
    error = await off.fail("search_pcm_packages", kicad_version=V)
    assert error["kind"] == "not_permitted"
    assert error["reason"] == "provider_disabled"
    assert error["config_key"] == "OKM_ENABLE_PCM"
    assert repo.stub.hits("/repository.json") == 0

    first = await pcm_tools.ok("search_pcm_packages", type="library", kicad_version=V)
    found = {p["identifier"]: p for p in first["packages"]}
    assert set(found) == {GOOD, "com.example.future", "com.example.bad"}
    assert found[GOOD]["versions"][0]["compatible"] is True
    assert found["com.example.future"]["versions"][0]["compatible"] is False
    assert first["repository"]["name"] == "Test repository"
    assert first["cached"] is False
    second = await pcm_tools.ok("search_pcm_packages", type="library", kicad_version=V)
    assert second["cached"] is True
    assert repo.stub.hits("/packages.json") == 1
    third = await pcm_tools.ok("search_pcm_packages", refresh=True, kicad_version=V)
    assert third["cached"] is False
    assert third["count"] == 4


async def test_search_query_installed_and_limit(pcm_tools: Tools, repo: Repo) -> None:
    found = await pcm_tools.ok("search_pcm_packages", query="FUTURE", kicad_version=V)
    assert [p["identifier"] for p in found["packages"]] == ["com.example.future"]
    await install(pcm_tools)
    marked = await pcm_tools.ok("search_pcm_packages", query="good", kicad_version=V)
    assert marked["packages"][0]["installed_version"] == "1.0"
    assert marked["packages"][0]["pinned"] is False
    short = await pcm_tools.ok("search_pcm_packages", limit=1, kicad_version=V)
    assert len(short["packages"]) == 1
    assert short["count"] == 4


async def test_search_refuses_a_tampered_package_list(pcm_tools: Tools, repo: Repo) -> None:
    repo.stub.route("GET", "/packages.json", (200, {}, b'{"packages": []}'))
    error = await pcm_tools.fail("search_pcm_packages", kicad_version=V)
    assert error["kind"] == "invalid_argument"
    assert error["reason"] == "checksum_mismatch"


async def test_search_refuses_a_malformed_repository(pcm_tools: Tools, repo: Repo) -> None:
    repo.stub.json("/repository.json", {"name": "x"})
    error = await pcm_tools.fail("search_pcm_packages", kicad_version=V)
    assert error["reason"] == "bad_repository"
    assert error["path"] == "packages"


async def test_search_by_repository_name_and_unknown_name(pcm_tools: Tools) -> None:
    named = await pcm_tools.ok("search_pcm_packages", repository="test", kicad_version=V)
    assert named["count"] == 4
    error = await pcm_tools.fail("search_pcm_packages", repository="nope", kicad_version=V)
    assert error["kind"] == "not_found"


async def test_repository_must_be_https_or_loopback(pcm_tools: Tools) -> None:
    error = await pcm_tools.fail(
        "search_pcm_packages", repository="http://example.com/r.json", kicad_version=V
    )
    assert error["kind"] == "invalid_configuration"


# SC-INV-LIB-028


async def test_scn_sc_inv_lib_028(world: World, pcm_tools: Tools, third_party: Path) -> None:
    result = await install(pcm_tools, auto_add_to_tables=True)
    folder = "com_example_good"
    assert files_under(third_party) == [
        f"footprints/{folder}/MyFp.pretty/R.kicad_mod",
        "installed_packages.json",
        f"resources/{folder}/icon.png",
        f"symbols/{folder}/MyLib.kicad_sym",
    ]
    assert result["changed"] is True
    assert result["version"] == "1.0"
    assert result["sha256"]["expected"] == result["sha256"]["actual"]
    assert {r["nickname"] for r in result["registered_libraries"]} == {"PCM_MyLib", "PCM_MyFp"}
    table = (world.config / "sym-lib-table").read_text()
    assert '(uri "${KICAD10_3RD_PARTY}/symbols/com_example_good/MyLib.kicad_sym")' in table
    assert "PCM_MyFp" in (world.config / "fp-lib-table").read_text()
    listed = await pcm_tools.ok("list_symbol_libraries")
    assert "PCM_MyLib" in json.dumps(listed)
    state = json.loads((third_party / "installed_packages.json").read_text())
    assert state["packages"][0]["current_version"] == "1.0"
    assert state["packages"][0]["package"]["identifier"] == GOOD

    before = files_under(third_party)
    error = await pcm_tools.fail(
        "manage_pcm_package",
        action="install",
        package="com.example.bad",
        kicad_version=V,
        dry_run=False,
    )
    assert error["kind"] == "invalid_argument"
    assert error["reason"] == "checksum_mismatch"
    assert error["expected"] == "0" * 64
    assert files_under(third_party) == before
    assert files_under(pcm_tools.data_dir / "pcm" / "downloads") == []

    again = await pcm_tools.fail(
        "manage_pcm_package", action="install", package=GOOD, kicad_version=V, dry_run=False
    )
    assert again["kind"] == "conflict"
    assert again["reason"] == "already_installed"


async def test_install_dry_run_writes_nothing(
    world: World, pcm_tools: Tools, third_party: Path
) -> None:
    table = (world.config / "sym-lib-table").read_bytes()
    result = await pcm_tools.ok(
        "manage_pcm_package", action="install", package=GOOD, kicad_version=V
    )
    assert result["dry_run"] is True
    assert result["changed"] is False
    assert (
        str(third_party / "symbols/com_example_good/MyLib.kicad_sym") in result["installed_paths"]
    )
    assert {r["nickname"] for r in result["registered_libraries"]} == {"PCM_MyLib", "PCM_MyFp"}
    assert files_under(third_party) == []
    assert (world.config / "sym-lib-table").read_bytes() == table


async def test_install_without_tables_or_with_prefix(world: World, pcm_tools: Tools) -> None:
    (world.config / "fp-lib-table").unlink()
    result = await install(pcm_tools, library_prefix="X_")
    assert [r["nickname"] for r in result["registered_libraries"]] == ["X_MyLib"]
    assert "global_table_missing" in codes(result)


async def test_install_respects_kicads_auto_add_setting(world: World, pcm_tools: Tools) -> None:
    pcm_json = world.config / "pcm.json"
    pcm_json.write_text(json.dumps({**json.loads(pcm_json.read_text()), "lib_auto_add": False}))
    result = await install(pcm_tools)
    assert result["registered_libraries"] == []
    assert "PCM_" not in (world.config / "sym-lib-table").read_text()


async def test_plugin_install_needs_restart_and_runs_nothing(
    pcm_tools: Tools, third_party: Path, tmp_path: Path
) -> None:
    result = await install(pcm_tools, "com.example.plugin")
    assert result["restart_required"] is True
    assert (third_party / "plugins/com_example_plugin/__init__.py").is_file()
    assert not Path("/x").exists()


async def test_incompatible_and_missing_versions(pcm_tools: Tools) -> None:
    error = await pcm_tools.fail(
        "manage_pcm_package", action="install", package="com.example.future", kicad_version=V
    )
    assert error["reason"] == "no_compatible_version"
    missing = await pcm_tools.fail(
        "manage_pcm_package", action="install", package=GOOD, version="9.9", kicad_version=V
    )
    assert missing["kind"] == "not_found"
    unknown = await pcm_tools.fail(
        "manage_pcm_package", action="install", package="com.example.none", kicad_version=V
    )
    assert unknown["kind"] == "not_found"


async def test_update_and_pin(pcm_tools: Tools, repo: Repo, third_party: Path) -> None:
    await install(pcm_tools, version="1.0")
    repo.add(
        GOOD, package_zip(GOOD, {"symbols/Second.kicad_sym": SYMBOL_LIB.encode()}), version="1.1"
    )
    pinned = await pcm_tools.ok(
        "manage_pcm_package", action="pin", package=GOOD, kicad_version=V, dry_run=False
    )
    assert pinned["changed"] is True
    skipped = await pcm_tools.ok(
        "manage_pcm_package", action="update", package=GOOD, kicad_version=V, dry_run=False
    )
    assert skipped["changed"] is False
    assert "package_pinned" in codes(skipped)
    await pcm_tools.ok(
        "manage_pcm_package", action="unpin", package=GOOD, kicad_version=V, dry_run=False
    )
    updated = await pcm_tools.ok(
        "manage_pcm_package", action="update", package=GOOD, kicad_version=V, dry_run=False
    )
    assert updated["version"] == "1.1"
    assert updated["changed"] is True
    assert (third_party / "symbols/com_example_good/Second.kicad_sym").is_file()
    state = json.loads((third_party / "installed_packages.json").read_text())
    assert [p["current_version"] for p in state["packages"]] == ["1.1"]
    again = await pcm_tools.ok(
        "manage_pcm_package", action="update", package=GOOD, kicad_version=V, dry_run=False
    )
    assert again["changed"] is False
    assert "up_to_date" in codes(again)


async def test_download(pcm_tools: Tools, tmp_path: Path, third_party: Path) -> None:
    target = tmp_path / "out" / "good.zip"
    result = await pcm_tools.ok(
        "manage_pcm_package",
        action="download",
        package=GOOD,
        file=str(target),
        kicad_version=V,
        dry_run=False,
    )
    assert sha(target.read_bytes()) == result["sha256"]["expected"] == result["sha256"]["actual"]
    assert files_under(third_party) == []
    outside = await pcm_tools.fail(
        "manage_pcm_package",
        action="download",
        package=GOOD,
        file="/etc/good.zip",
        kicad_version=V,
        dry_run=False,
    )
    assert outside["kind"] == "path_not_allowed"


# SC-INV-LIB-029


def raw_zip(path: Path, members: list[tuple[zipfile.ZipInfo | str, bytes]]) -> Path:
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr("metadata.json", json.dumps({"identifier": "com.example.evil"}))
        for info, data in members:
            archive.writestr(info, data)
    return path


def link(name: str) -> zipfile.ZipInfo:
    info = zipfile.ZipInfo(name)
    info.external_attr = (stat.S_IFLNK | 0o777) << 16
    return info


@pytest.mark.parametrize(
    "members",
    [
        [("../evil.txt", b"x")],
        [("symbols/../../evil.txt", b"x")],
        [("/tmp/evil.txt", b"x")],
        [("C:/evil.txt", b"x")],
        [("symbols\\..\\evil.txt", b"x")],
        [(link("symbols/link"), b"/etc/passwd")],
        [("run.sh", b"#!/bin/sh")],
    ],
    ids=["dotdot", "nested-dotdot", "absolute", "drive", "backslash", "symlink", "top-level"],
)
async def test_unsafe_archives_write_nothing(
    pcm_tools: Tools, tmp_path: Path, third_party: Path, members: list[tuple[Any, bytes]]
) -> None:
    archive = raw_zip(tmp_path / "evil.zip", members)
    error = await pcm_tools.fail(
        "manage_pcm_package",
        action="install_from_file",
        file=str(archive),
        kicad_version=V,
        dry_run=False,
    )
    assert error["kind"] == "invalid_argument"
    assert error["reason"] == "unsafe_archive_member"
    assert files_under(third_party) == []
    assert not (tmp_path / "evil.txt").exists()


def test_extract_counts_bytes_actually_read(tmp_path: Path) -> None:
    archive = raw_zip(tmp_path / "big.zip", [("symbols/big.kicad_sym", b"x" * 5000)])
    with pytest.raises(pcm.OkmError) as caught:
        pcm.extract(archive, "com.example.evil", tmp_path / "3rd", 1000)
    assert caught.value.reason == "archive_too_large"
    assert files_under(tmp_path / "3rd") == []


async def test_scn_sc_inv_lib_029(
    world: World,
    pcm_tools: Tools,
    tmp_path: Path,
    third_party: Path,
    running: list[dict[str, Any]],
    repo: Repo,
) -> None:
    archive = raw_zip(tmp_path / "evil.zip", [("../evil.txt", b"x")])
    error = await pcm_tools.fail(
        "manage_pcm_package",
        action="install_from_file",
        file=str(archive),
        kicad_version=V,
        dry_run=False,
    )
    assert error["reason"] == "unsafe_archive_member"
    assert files_under(third_party) == []

    await install(pcm_tools)
    keep = third_party / "symbols/com_example_good/notes.txt"
    keep.write_text("the user's own file")
    other = await install(pcm_tools, "com.example.plugin")
    assert other["changed"] is True
    removed = await pcm_tools.ok(
        "manage_pcm_package", action="uninstall", package=GOOD, kicad_version=V, dry_run=False
    )
    assert sorted(Path(p).name for p in removed["removed_paths"]) == [
        "MyLib.kicad_sym",
        "R.kicad_mod",
        "icon.png",
    ]
    assert {r["nickname"] for r in removed["registered_libraries"]} == {"PCM_MyLib", "PCM_MyFp"}
    assert keep.is_file()
    assert "PCM_" not in (world.config / "sym-lib-table").read_text()
    assert "PCM_" not in (world.config / "fp-lib-table").read_text()
    state = json.loads((third_party / "installed_packages.json").read_text())
    assert [p["package"]["identifier"] for p in state["packages"]] == ["com.example.plugin"]
    gone = await pcm_tools.fail(
        "manage_pcm_package", action="uninstall", package=GOOD, kicad_version=V, dry_run=False
    )
    assert gone["kind"] == "not_found"

    added = await pcm_tools.ok(
        "manage_pcm_package",
        action="add_repository",
        repository_url="https://example.com/r.json",
        repository_name="extra",
        kicad_version=V,
        dry_run=False,
    )
    assert added["changed"] is True
    assert [r["url"] for r in added["repositories"]] == [repo.url, "https://example.com/r.json"]
    saved = json.loads((world.config / "pcm.json").read_text())
    assert saved["repositories"][1] == {"name": "extra", "url": "https://example.com/r.json"}

    running.append(
        {"pid": 1, "name": "kicad", "executable": None, "config_base": world.config.parent}
    )
    for action in ("install", "uninstall", "pin", "add_repository", "remove_repository"):
        refused = await pcm_tools.fail(
            "manage_pcm_package",
            action=action,
            package=GOOD,
            repository_url=repo.url,
            kicad_version=V,
            dry_run=False,
        )
        assert refused["kind"] == "not_permitted"
        assert refused["reason"] == "file_open_in_kicad"


async def test_remove_repository_and_default(world: World, pcm_tools: Tools, repo: Repo) -> None:
    dry = await pcm_tools.ok(
        "manage_pcm_package", action="remove_repository", repository_name="test", kicad_version=V
    )
    assert dry["changed"] is False
    assert dry["repositories"] == []
    done = await pcm_tools.ok(
        "manage_pcm_package",
        action="remove_repository",
        repository_url=repo.url,
        kicad_version=V,
        dry_run=False,
    )
    assert done["changed"] is True
    assert json.loads((world.config / "pcm.json").read_text())["repositories"] == []
    missing = await pcm_tools.fail(
        "manage_pcm_package",
        action="remove_repository",
        repository_name="zzz",
        kicad_version=V,
        dry_run=False,
    )
    assert missing["kind"] == "not_found"
    none = await pcm_tools.fail("search_pcm_packages", kicad_version=V)
    assert none["kind"] == "not_found"
    assert none["what"] == "repository"


async def test_uninstall_of_a_package_kicad_installed(pcm_tools: Tools, third_party: Path) -> None:
    folder = third_party / "symbols/com_example_kicad"
    folder.mkdir(parents=True)
    (folder / "Lib.kicad_sym").write_text(SYMBOL_LIB)
    state = {"packages": [{"package": {"identifier": "com.example.kicad"}, "current_version": "2"}]}
    (third_party / "installed_packages.json").write_text(json.dumps(state))
    result = await pcm_tools.ok(
        "manage_pcm_package",
        action="uninstall",
        package="com.example.kicad",
        kicad_version=V,
        dry_run=False,
    )
    assert "no_file_record" in codes(result)
    assert not folder.exists()


async def test_missing_arguments(pcm_tools: Tools) -> None:
    error = await pcm_tools.fail("manage_pcm_package", action="install", kicad_version=V)
    assert error["reason"] == "missing_field"
    assert error["field"] == "package"
    bad = await pcm_tools.fail("manage_pcm_package", action="pin", package="../x", kicad_version=V)
    assert bad["reason"] == "bad_identifier"


def test_compatibility_rules(monkeypatch: pytest.MonkeyPatch) -> None:
    version = {"version": "1", "kicad_version": "9.0", "kicad_version_max": "9.99"}
    assert pcm.compatible(version, "9.0.6")
    assert not pcm.compatible(version, "10.0")
    monkeypatch.setattr(pcm, "platform_name", lambda: "linux")
    assert not pcm.compatible({**version, "platforms": ["windows"]}, "9.0")
    package = {
        "identifier": "a.b",
        "versions": [
            {"version": "1.2", "status": "stable", "kicad_version": "9.0"},
            {"version": "1.10", "status": "stable", "kicad_version": "9.0"},
            {"version": "2.0", "status": "testing", "kicad_version": "9.0"},
        ],
    }
    assert pcm.best_version(package, "10.0")["version"] == "1.10"
    assert pcm.best_version(package, "10.0", "2.0")["version"] == "2.0"


def test_repository_list_defaults() -> None:
    assert pcm.repositories({})[0]["url"] == pcm.OFFICIAL_REPOSITORY
    pairs = {"repositories": [["one", "https://a/r.json"]], "other": 1}
    assert pcm.repositories(pairs) == [{"name": "one", "url": "https://a/r.json"}]
    rows = [*pcm.repositories(pairs), {"name": "two", "url": "https://b/r.json"}]
    assert pcm.with_repositories(pairs, rows)["repositories"][1] == ["two", "https://b/r.json"]
