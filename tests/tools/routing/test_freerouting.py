# SPDX-License-Identifier: Apache-2.0
"""Finding and running Freerouting, with a stand-in for Java (A-RTE-13/14).

Freerouting is not installed on the test machines, and the test sandbox refuses to start Java,
so every run here goes through ``FakeRouter``.
"""

from __future__ import annotations

import zipfile
from pathlib import Path

import pytest

from open_kicad_mcp.errors import OkmError
from open_kicad_mcp.kicad import freerouting as fr
from open_kicad_mcp.settings import Settings
from tests.helpers import Tools

from .autoroute_fixtures import FakeRouter, engine, exported, session

ROUTE = "route_specctra_dsn"


@pytest.fixture
def fake(monkeypatch: pytest.MonkeyPatch) -> FakeRouter:
    router = FakeRouter(ses=session())
    monkeypatch.setattr(fr, "LAUNCH", [router])
    return router


@pytest.fixture
def no_search(monkeypatch: pytest.MonkeyPatch) -> None:
    """Nothing on this machine is found by the search."""
    monkeypatch.setattr(fr, "search_roots", lambda *a, **k: [])  # pyright: ignore[reportUnknownLambdaType]


# Units -------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("overall", "explicit", "budget"),
    [
        (300, None, 240),
        (1800, None, 1680),
        (100, None, None),
        (900, 60, 60),
        (900, 5000, 810),
        (900, 0, None),
    ],
)
def test_time_budget(overall: int, explicit: int | None, budget: float | None) -> None:
    assert fr.time_budget(overall, explicit) == budget


def test_hms() -> None:
    assert fr.hms(3725.9) == "01:02:05"


@pytest.mark.parametrize(
    "settings",
    [
        {"max_passes": 5},
        {"Bad Key": 1},
        {"x": []},
        {"a.job_timeout": 3},
        {"y": {}},
        {"z": "two\nlines"},
        {"w": float("nan")},
    ],
)
def test_bad_router_settings(settings: dict[str, object]) -> None:
    with pytest.raises(OkmError) as caught:
        fr.check_router_settings(settings, several_attempts=False)
    assert caught.value.reason == "bad_router_setting"


def test_router_settings_become_arguments() -> None:
    arguments = fr.check_router_settings(
        {"optimizer.enabled": True, "via_costs": 50, "layers": ["a", "b"]},
        several_attempts=False,
    )
    assert arguments == [
        "--router.layers=a,b",
        "--router.optimizer.enabled=true",
        "--router.via_costs=50",
    ]
    with pytest.raises(OkmError):
        fr.check_router_settings({"max_threads": 2}, several_attempts=True)


def test_search_finds_the_newest_freerouting_only(tmp_path: Path) -> None:
    plugins = tmp_path / "10.0" / "3rdparty" / "plugins"
    lib = plugins / "app_freerouting" / "lib"
    lib.mkdir(parents=True)
    for name in ("freerouting-2.3.0.jar", "freerouting-1.9.0.jar", "other.jar"):
        (lib / name).write_bytes(b"")
    roots = fr.search_roots({"KICAD_DOCUMENTS_HOME": str(tmp_path), "PATH": ""}, tmp_path / "h")
    assert (plugins, 5) in roots
    assert fr.search(roots) == lib / "freerouting-2.3.0.jar"


def test_relative_path_entries_are_not_searched(tmp_path: Path) -> None:
    roots = fr.search_roots({"PATH": f".:bin:{tmp_path}"}, tmp_path)
    assert (tmp_path, 1) in roots
    assert all(folder.is_absolute() for folder, _ in roots)
    assert Path() not in [folder for folder, _ in roots]


def test_a_jar_argument_must_be_allowed(tmp_path: Path) -> None:
    jar = tmp_path / "freerouting-2.1.0.jar"
    jar.write_bytes(b"")
    settings = Settings(test_sandbox=True)
    with pytest.raises(OkmError) as caught:
        fr.locate(settings, str(jar), roots=[])
    assert caught.value.reason == "jar_not_allowed"
    assert fr.locate(settings, str(jar), roots=[(tmp_path, 1)]) == fr.Found(jar, "argument")
    configured = Settings(test_sandbox=True, freerouting_jar=jar)
    assert fr.locate(configured, str(jar), roots=[]).path == jar
    assert fr.locate(configured, None, roots=[]) == fr.Found(jar, "config")
    assert fr.locate(settings, str(tmp_path / "gone.jar"), roots=[]) == fr.Found(None, "argument")
    with pytest.raises(OkmError):
        fr.check_jar_argument(str(tmp_path / "freerouting.zip"))


def test_required_java_comes_from_the_main_class(tmp_path: Path) -> None:
    jar = tmp_path / "freerouting.jar"
    with zipfile.ZipFile(jar, "w") as archive:
        archive.writestr("META-INF/MANIFEST.MF", "Main-Class: app.Main\n")
        archive.writestr("app/Main.class", b"\xca\xfe\xba\xbe\x00\x00\x00\x45")  # 69: Java 25
    assert fr.required_java(jar) == 25
    (tmp_path / "broken.jar").write_bytes(b"nope")
    assert fr.required_java(tmp_path / "broken.jar") == fr.MIN_JAVA


@pytest.mark.parametrize(
    ("text", "major"),
    [('openjdk version "21.0.2" 2024-01-16', 21), ('java version "1.8.0_202"', 8), ("?", None)],
)
def test_java_major(text: str, major: int | None) -> None:
    assert fr.java_major(text) == major


@pytest.mark.parametrize(
    ("log", "rejected", "budget"),
    [
        ("Auto-routing completed.", [], False),
        ("Routing completed with timeout.", [], True),
        ("Unknown option --router.foo_bar=1\nAuto-routing finished", ["foo_bar"], False),
        ("nothing we know", [], None),
    ],
)
def test_read_log(log: str, rejected: list[str], budget: bool | None) -> None:
    assert fr.read_log(log) == (rejected, budget)


def test_the_child_environment_is_reduced(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OKM_JLCPCB_SECRET_KEY", "s")
    monkeypatch.setenv("GITHUB_TOKEN", "t")
    monkeypatch.setenv("LANG", "en_GB.UTF-8")
    env = fr.child_env(tmp_path)
    assert env["HOME"] == str(tmp_path)
    assert env["LANG"] == "en_GB.UTF-8"
    assert not any(k in env for k in ("OKM_JLCPCB_SECRET_KEY", "GITHUB_TOKEN"))
    options = fr.java_options(tmp_path)
    assert "-Djava.awt.headless=true" in options
    assert "-Dhttps.proxyPort=9" in options


def test_the_sandbox_refuses_to_start_java(tmp_path: Path) -> None:
    with pytest.raises(OkmError) as caught:
        fr.launch(["/bin/echo"], {}, tmp_path, 5)
    assert caught.value.reason == "test_sandbox"


def test_publish_new_never_replaces(tmp_path: Path) -> None:
    target = tmp_path / "a.ses"
    fr.publish_new(b"one", target)
    with pytest.raises(OkmError) as caught:
        fr.publish_new(b"two", target)
    assert caught.value.kind.value == "conflict"
    assert target.read_bytes() == b"one"
    assert [p.name for p in tmp_path.iterdir()] == ["a.ses"]


# check_freerouting -------------------------------------------------------------------------------


async def test_scn_sc_rte_038(tmp_path: Path, fake: FakeRouter, no_search: None) -> None:
    tools = Tools(tmp_path, java=tmp_path / "no-java")
    result = await tools.ok("check_freerouting")
    assert result["ready"] is False
    assert result["engine_found"] is False
    assert result["jar_path"] is None
    assert result.get("stderr_tail") is None
    assert result["preferred_interface"] == "none"
    missing = await tools.ok("check_freerouting", jar_path=str(tmp_path / "freerouting.jar"))
    assert missing["engine_found"] is False
    assert any("nothing was searched" in d for d in missing["diagnostics"])


async def test_scn_sc_rte_039(
    tmp_path: Path, fake: FakeRouter, monkeypatch: pytest.MonkeyPatch
) -> None:
    lib = tmp_path / "docs" / "10.0" / "3rdparty" / "plugins" / "app_freerouting" / "lib"
    lib.mkdir(parents=True)
    (lib / "freerouting-2.3.0.jar").write_bytes(b"")
    (lib / "other.jar").write_bytes(b"")
    monkeypatch.setenv("KICAD_DOCUMENTS_HOME", str(tmp_path / "docs"))
    monkeypatch.setenv("PATH", "")
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    java = engine(tmp_path / "engine")["java"]

    tools = Tools(tmp_path, java=java)
    result = await tools.ok("check_freerouting")
    assert result["ready"] is True
    assert result["engine_found"] is True
    assert result["jar_path"] == str(lib / "freerouting-2.3.0.jar")
    assert result["jar_source"] == "search"
    assert result["java"]["found"]
    assert result["java"]["version_ok"]
    assert result["freerouting_version"] == "2.1.0"
    assert result["interfaces"] == {"cli": True, "mcp": None}

    no_java = Tools(tmp_path, java=tmp_path / "missing" / "java")
    result = await no_java.ok("check_freerouting")
    assert result["engine_found"] is True
    assert result["java"]["found"] is False
    assert result["ready"] is False

    old = FakeRouter(java_version='openjdk version "17.0.1"')
    monkeypatch.setattr(fr, "LAUNCH", [old])
    result = await tools.ok("check_freerouting")
    assert result["java"]["found"]
    assert not result["java"]["version_ok"]
    assert result["ready"] is False


async def test_the_jar_runs_with_a_reduced_environment(
    tmp_path: Path, fake: FakeRouter, no_search: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("OKM_JLCPCB_SECRET_KEY", "secret")
    tools = Tools(tmp_path, **engine(tmp_path / "engine"))
    await tools.ok("check_freerouting")
    version = next(c for c in fake.commands if c[-1] == "--version")
    assert "-Djava.net.useSystemProxies=false" in version
    assert all("OKM_JLCPCB_SECRET_KEY" not in e for e in fake.envs)
    assert all(e["HOME"] != str(Path.home()) for e in fake.envs)


# route_specctra_dsn ------------------------------------------------------------------------------


async def test_scn_sc_rte_043(tmp_path: Path, fake: FakeRouter, no_search: None) -> None:
    tools = Tools(tmp_path, **engine(tmp_path / "engine"))
    files = await exported(tools, tmp_path)
    taken = tmp_path / "taken.ses"
    taken.write_text("x")
    cases = [
        ({"ses_output": str(taken)}, "conflict"),
        ({"dsn": str(tmp_path / "none.dsn")}, "not_found"),
        ({"ses_output": str(tmp_path / "out.txt")}, "invalid_argument"),
        ({"max_passes": 0}, "invalid_argument"),
        ({"signal_layers": ["F.Cu"], "interface": "mcp"}, "invalid_argument"),
        ({"interface": "mcp"}, "unsupported_capability"),
        ({"signal_layers": ["In9.Cu"]}, "invalid_argument"),
        ({"router_settings": {"max_passes": 5}}, "invalid_argument"),
    ]
    before = sorted(p.name for p in tmp_path.iterdir())
    for extra, kind in cases:
        arguments = {"dsn": str(files.dsn), "ses_output": str(tmp_path / "new.ses"), **extra}
        error = await tools.fail(ROUTE, **arguments)
        assert error["kind"] == kind, (extra, error)
    assert sorted(p.name for p in tmp_path.iterdir()) == before
    assert fake.routing_commands() == []


async def test_scn_sc_rte_044(tmp_path: Path, fake: FakeRouter, no_search: None) -> None:
    tools = Tools(tmp_path, **engine(tmp_path / "engine"))
    files = await exported(tools, tmp_path)
    out = tmp_path / "routed.ses"

    fake.exit_code = 3
    error = await tools.fail(ROUTE, dsn=str(files.dsn), ses_output=str(out))
    assert error["kind"] == "external_tool_failed"
    assert error["reason"] == "exit_code"
    assert not out.exists()

    fake.exit_code, fake.timed_out = 0, True
    error = await tools.fail(ROUTE, dsn=str(files.dsn), ses_output=str(out))
    assert error["reason"] == "timeout"
    assert not out.exists()

    fake.timed_out, fake.ses = False, None
    error = await tools.fail(ROUTE, dsn=str(files.dsn), ses_output=str(out))
    assert error["reason"] == "empty_output"
    assert not out.exists()

    fake.ses = "(pcb nothing)"
    error = await tools.fail(ROUTE, dsn=str(files.dsn), ses_output=str(out))
    assert error["reason"] == "bad_output"
    assert not out.exists()

    fake.ses = session()
    result = await tools.ok(
        ROUTE,
        dsn=str(files.dsn),
        ses_output=str(out),
        max_passes=7,
        threads=2,
        signal_layers=["F.Cu"],
        router_settings={"via_costs": 60},
        overall_timeout_seconds=300,
    )
    assert result["final_state"] == "COMPLETED"
    assert result["ses_bytes"] == out.stat().st_size
    assert result["interface_used"] == "cli"
    assert result["time_budget_reached"] is False
    assert out.read_text().startswith("(session ")
    assert result["engine"]["version"] == "2.1.0"
    names = {s["name"]: s for s in result["settings_applied"]}
    assert names["job_timeout"]["value"] == "00:04:00"
    assert names["router.via_costs"]["honoured"] == "unknown"
    command = fake.routing_commands()[-1]
    for part in (
        "-mp",
        "7",
        "-mt",
        "2",
        "--gui.enabled=false",
        "--router.via_costs=60",
        "--router.job_timeout=00:04:00",
        "-dr",
    ):
        assert part in command
    # Nothing is left behind: the staging folder held the DSN copy and the rules file.
    staged = Path(command[command.index("-de") + 1]).parent
    assert not staged.exists()
    assert sorted(p.name for p in tmp_path.iterdir() if p.suffix == ".ses") == [
        "out.ses",
        "routed.ses",
    ]


async def test_the_sandbox_refusal_is_a_diagnostic(tmp_path: Path, no_search: None) -> None:
    tools = Tools(tmp_path, **engine(tmp_path / "engine"))
    result = await tools.ok("check_freerouting")
    assert result["engine_found"] is True
    assert result["ready"] is False
    assert any("Test sandbox mode" in d for d in result["diagnostics"])
