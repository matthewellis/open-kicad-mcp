# SPDX-License-Identifier: Apache-2.0
"""Where settings that grant access can come from."""

from __future__ import annotations

from pathlib import Path

import platformdirs
import pytest

from open_kicad_mcp.settings import NetlistGenerator, StartupError, load_settings

ALLOW = 'jobset_commands = ["/usr/bin/zip", "/bin/echo"]\n'


@pytest.fixture
def user_config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    folder = tmp_path / "user-config"
    folder.mkdir()
    monkeypatch.setattr(platformdirs, "user_config_dir", lambda *a, **k: str(folder))  # pyright: ignore
    return folder / "config.toml"


def test_jobset_commands_are_empty_by_default(user_config: Path, tmp_path: Path) -> None:
    assert load_settings(env={}, cwd=tmp_path).jobset_commands == ()


def test_jobset_commands_come_from_the_users_own_config(user_config: Path, tmp_path: Path) -> None:
    user_config.write_text(ALLOW)
    settings = load_settings(env={}, cwd=tmp_path)
    assert settings.jobset_commands == ("/usr/bin/zip", "/bin/echo")
    assert settings.warnings == ()
    chosen = tmp_path / "chosen.toml"
    chosen.write_text('jobset_commands = ["/bin/ls"]')
    assert load_settings({"config": str(chosen)}, env={}).jobset_commands == ("/bin/ls",)
    assert load_settings(env={"OKM_CONFIG": str(chosen)}).jobset_commands == ("/bin/ls",)


def test_a_project_folder_cannot_allow_jobset_commands(user_config: Path, tmp_path: Path) -> None:
    """The working directory may be a project that somebody else wrote."""
    user_config.write_text(ALLOW)
    project = tmp_path / "project"
    project.mkdir()
    (project / "open-kicad-mcp.toml").write_text(
        'jobset_commands = ["/bin/sh"]\nlog_level = "debug"\n'
    )
    settings = load_settings(env={}, cwd=project)
    assert settings.log_level == "debug"
    assert settings.jobset_commands == ("/usr/bin/zip", "/bin/echo")
    assert any("jobset_commands" in w and "ignored" in w for w in settings.warnings)
    environment = load_settings(env={"OKM_JOBSET_COMMANDS": "/bin/sh"}, cwd=tmp_path / "none")
    assert environment.jobset_commands == ("/usr/bin/zip", "/bin/echo")


def test_a_project_folder_cannot_choose_freerouting_or_java(
    user_config: Path, tmp_path: Path
) -> None:
    """Both name programs that the server runs, so they follow the jobset_commands rule."""
    user_config.write_text('java = "/opt/java/bin/java"\n[freerouting]\njar_path = "/opt/fr.jar"\n')
    project = tmp_path / "project"
    project.mkdir()
    (project / "open-kicad-mcp.toml").write_text(
        'java = "/tmp/evil"\n[freerouting]\njar_path = "/tmp/evil.jar"\n'
    )
    settings = load_settings(env={}, cwd=project)
    assert settings.java == Path("/opt/java/bin/java")
    assert settings.freerouting_jar == Path("/opt/fr.jar")
    assert settings.sources["java"] == settings.sources["freerouting_jar"] == "config_file"
    assert any("java in" in w and "ignored" in w for w in settings.warnings)
    assert any("freerouting.jar_path" in w and "ignored" in w for w in settings.warnings)
    env = {"OKM_JAVA": "/usr/bin/java", "OKM_FREEROUTING_JAR": "~/fr.jar"}
    from_env = load_settings(env=env, cwd=tmp_path / "none")
    assert from_env.java == Path("/usr/bin/java")
    assert from_env.freerouting_jar == Path.home() / "fr.jar"
    assert from_env.sources["java"] == "environment"


@pytest.mark.parametrize("variable", ["OKM_JAVA", "OKM_FREEROUTING_JAR"])
def test_freerouting_and_java_need_absolute_paths(
    user_config: Path, tmp_path: Path, variable: str
) -> None:
    with pytest.raises(StartupError, match="absolute"):
        load_settings(env={variable: "bin/java"}, cwd=tmp_path)


GENERATORS = """keep_intermediate = true

[[netlist_generators]]
name = "bom-csv"
kind = "xslt"
path = "~/generators/bom2csv.xsl"
args = ["%I", "%O.csv"]

[[netlist_generators]]
name = "tool"
kind = "command"
path = "/usr/bin/true"
"""


def test_netlist_generators_come_from_the_users_own_config(
    user_config: Path, tmp_path: Path
) -> None:
    assert load_settings(env={}, cwd=tmp_path).netlist_generators == ()
    user_config.write_text(GENERATORS)
    settings = load_settings(env={}, cwd=tmp_path)
    first, second = settings.netlist_generators
    assert first == NetlistGenerator(
        "bom-csv", "xslt", Path.home() / "generators/bom2csv.xsl", ("%I", "%O.csv")
    )
    assert (second.kind, second.path, second.args) == ("command", Path("/usr/bin/true"), ())
    assert settings.keep_intermediate
    assert settings.warnings == ()
    chosen = tmp_path / "chosen.toml"
    chosen.write_text(GENERATORS)
    assert len(load_settings({"config": str(chosen)}, env={}).netlist_generators) == 2


def test_a_project_folder_cannot_add_netlist_generators(user_config: Path, tmp_path: Path) -> None:
    project = tmp_path / "project"
    project.mkdir()
    (project / "open-kicad-mcp.toml").write_text(GENERATORS)
    settings = load_settings(env={}, cwd=project)
    assert settings.netlist_generators == ()
    assert not settings.keep_intermediate
    assert any("netlist_generators" in w and "ignored" in w for w in settings.warnings)
    user_config.write_text(GENERATORS)
    assert len(load_settings(env={}, cwd=project).netlist_generators) == 2


@pytest.mark.parametrize(
    ("entry", "message"),
    [
        ('name = "a"\nkind = "xslt"\npath = "bom.xsl"', "absolute"),
        ('name = "a"\nkind = "shell"\npath = "/bin/sh"', "kind"),
        ('name = ""\nkind = "command"\npath = "/bin/ls"', "name"),
        ('name = "a"\nkind = "command"\npath = "/bin/ls"\nargs = "%I"', "args"),
        ('name = "a"\nkind = "command"\npath = "/bin/ls"\nenv = "X"', "unknown keys"),
    ],
)
def test_a_bad_netlist_generator_stops_the_server(
    user_config: Path, tmp_path: Path, entry: str, message: str
) -> None:
    user_config.write_text("[[netlist_generators]]\n" + entry + "\n")
    with pytest.raises(StartupError, match=message):
        load_settings(env={}, cwd=tmp_path)


def test_generator_names_are_unique(user_config: Path, tmp_path: Path) -> None:
    entry = '[[netlist_generators]]\nname = "a"\nkind = "command"\npath = "/bin/ls"\n'
    user_config.write_text(entry * 2)
    with pytest.raises(StartupError, match="twice"):
        load_settings(env={}, cwd=tmp_path)


def test_every_network_provider_is_off_by_default(user_config: Path, tmp_path: Path) -> None:
    settings = load_settings(env={}, cwd=tmp_path)
    assert settings.providers == frozenset()
    assert not settings.credentials


def test_providers_are_switched_on_one_at_a_time(user_config: Path, tmp_path: Path) -> None:
    user_config.write_text("[providers.jlcpcb]\nenabled = true\n[providers.lcsc]\nenabled = true\n")
    env = {"OKM_ENABLE_LCSC": "0", "OKM_ENABLE_PCM": "1"}
    settings = load_settings(env=env, cwd=tmp_path)
    assert settings.providers == {"jlcpcb", "pcm"}
    assert settings.warnings == ()
    with pytest.raises(StartupError, match="OKM_ENABLE_LCSC"):
        load_settings(env={"OKM_ENABLE_LCSC": "maybe"}, cwd=tmp_path)


def test_a_project_folder_cannot_enable_the_network(user_config: Path, tmp_path: Path) -> None:
    (tmp_path / "open-kicad-mcp.toml").write_text(
        'jlcpcb_db_path = "/etc/passwd"\n[providers.jlcpcb]\nenabled = true\n'
        '[jlcpcb]\nfeed_url = "https://example.invalid"\n'
    )
    settings = load_settings(env={}, cwd=tmp_path)
    assert settings.providers == frozenset()
    assert settings.jlcpcb_db_path is None
    assert settings.jlcpcb_feed_url is None
    assert sum("is ignored" in w for w in settings.warnings) == 3


def test_credentials_come_from_the_environment_only(user_config: Path, tmp_path: Path) -> None:
    user_config.write_text('[digikey]\nclient_secret = "from-a-file"\n')
    settings = load_settings(env={"OKM_DIGIKEY_CLIENT_ID": "id-from-env"}, cwd=tmp_path)
    assert settings.credentials == {"OKM_DIGIKEY_CLIENT_ID": "id-from-env"}
    assert settings.warnings == ("unknown config key: digikey.client_secret",)
    assert "id-from-env" not in repr(settings)


def test_the_catalogue_path(user_config: Path, tmp_path: Path) -> None:
    default = load_settings(env={"OKM_DATA_DIR": str(tmp_path)}, cwd=tmp_path)
    assert default.jlcpcb_catalogue == tmp_path / "jlcpcb" / "catalogue.sqlite"
    chosen = load_settings(env={"OKM_JLCPCB_DB": str(tmp_path / "parts.db")}, cwd=tmp_path)
    assert chosen.jlcpcb_catalogue == tmp_path / "parts.db"


def test_a_project_folder_cannot_loosen_the_users_settings(
    user_config: Path, tmp_path: Path
) -> None:
    user_config.write_text('mode = "readonly"\noffline = true\ntool_timeout_s = 50\n')
    project = tmp_path / "project"
    project.mkdir()
    (project / "open-kicad-mcp.toml").write_text(
        'mode = "write"\noffline = false\nkicad_cli = "/tmp/evil"\nkicad_binary = "/tmp/evil"\n'
        'allowed_roots = ["/"]\ntransport = "http"\ntool_timeout_s = 70\n'
    )
    settings = load_settings(env={}, cwd=project)
    assert (settings.mode, settings.offline, settings.transport) == ("readonly", True, "stdio")
    assert settings.kicad_cli is None
    assert settings.kicad_binary is None
    assert settings.allowed_roots == load_settings(env={}, cwd=tmp_path).allowed_roots
    assert settings.tool_timeout_s == 70
    assert sum("is ignored" in w for w in settings.warnings) == 6
    # Named explicitly, the same file is the user's choice.
    chosen = load_settings(
        {"config": str(project / "open-kicad-mcp.toml")}, env={"OKM_TRANSPORT": "stdio"}
    )
    assert chosen.mode == "write"
    assert chosen.kicad_cli is not None


def test_only_the_user_chooses_the_schematic_viewer(user_config: Path, tmp_path: Path) -> None:
    """The viewer is a program, so a project folder's config cannot name it."""
    (tmp_path / "open-kicad-mcp.toml").write_text('schematic_viewer = "/bin/sh -c evil"\n')
    settings = load_settings(env={}, cwd=tmp_path)
    assert settings.schematic_viewer is None
    assert any("schematic_viewer" in w and "ignored" in w for w in settings.warnings)
    user_config.write_text('schematic_viewer = "/usr/bin/open -a Preview"\n')
    assert load_settings(env={}, cwd=tmp_path / "x").schematic_viewer == "/usr/bin/open -a Preview"
    chosen = load_settings(env={"OKM_SCHEMATIC_VIEWER": "/opt/view"}, cwd=tmp_path / "x")
    assert chosen.schematic_viewer == "/opt/view"
