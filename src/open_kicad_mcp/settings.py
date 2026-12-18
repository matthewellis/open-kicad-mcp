# SPDX-License-Identifier: Apache-2.0
"""Server settings: command line, then environment, then one config file, then default.

Spec: docs/spec/02-behaviours.md section 9.
"""

from __future__ import annotations

import json
import os
import tempfile
import tomllib
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field, fields, replace
from pathlib import Path
from typing import Any, Literal

import platformdirs

from .errors import ErrorKind, OkmError
from .kicad.safety import BackupPolicy
from .kicad.spelling import on_disk

Mode = Literal["write", "readonly", "manufacturing"]
APP = "open-kicad-mcp"


class StartupError(Exception):
    """The server must not start with this configuration."""


def _bool(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    text = str(value).strip().lower()
    if text in {"1", "true", "yes", "on"}:
        return True
    if text in {"0", "false", "no", "off", ""}:
        return False
    raise ValueError("expected a boolean")


def _number(value: Any) -> float:
    if isinstance(value, bool) or (number := float(value)) <= 0 or number == float("inf"):
        raise ValueError("expected a positive number")
    if number != number:
        raise ValueError("expected a positive number")
    return number


def _integer(value: Any) -> int:
    number = _number(value)
    if not number.is_integer():
        raise ValueError("expected a whole number")
    return int(number)


def _path(value: Any) -> Path:
    if not str(value).strip():
        raise ValueError("expected a path")
    # abspath normalises ".." without resolving links, unlike Path.resolve.
    return Path(os.path.abspath(os.path.expanduser(str(value))))  # noqa: PTH100, PTH111


def _program(value: Any) -> Path:
    """A program to run: an absolute path, so that no working folder can choose it."""
    path = Path(str(value).strip()).expanduser()
    if not str(value).strip() or not path.is_absolute():
        raise ValueError("expected an absolute path")
    return Path(os.path.normpath(path))


def _paths(value: Any) -> tuple[Path, ...]:
    items = value if isinstance(value, list) else str(value).split(os.pathsep)
    return tuple(_path(item) for item in items if str(item).strip())


def _strings(value: Any) -> tuple[str, ...]:
    items = value if isinstance(value, list) else str(value).split(",")
    return tuple(str(item).strip() for item in items if str(item).strip())


def _choice(*allowed: str) -> Callable[[Any], str]:
    def parse(value: Any) -> str:
        text = str(value).strip().lower()
        if text not in allowed:
            raise ValueError("expected one of " + ", ".join(allowed))
        return text

    return parse


def _call_log(value: Any) -> Path | None:
    return None if str(value).strip().lower() in {"", "off", "0"} else _path(value)


def _default_data_dir() -> Path:
    return Path(platformdirs.user_data_dir(APP, appauthor=False))


def _default_roots() -> tuple[Path, ...]:
    return (Path.home(), Path(tempfile.gettempdir()))


@dataclass(frozen=True)
class NetlistGenerator:
    """One entry of the ``netlist_generators`` allowlist (export-manufacturing.md E12)."""

    name: str
    kind: Literal["xslt", "python", "command"]
    path: Path
    args: tuple[str, ...] = ()


def _generators(value: Any) -> tuple[NetlistGenerator, ...]:
    """Each entry is ``{name, kind, path, args}``; ``path`` must be absolute after ``~``."""
    if not isinstance(value, list):
        raise ValueError("expected a list of tables")
    found: dict[str, NetlistGenerator] = {}
    for index, table in enumerate(value):  # pyright: ignore[reportUnknownVariableType]
        where = f"entry {index + 1}"
        if not isinstance(table, dict):
            raise ValueError(f"{where}: expected a table")
        entry = dict(table)  # pyright: ignore[reportUnknownArgumentType]
        extra = set(entry) - {"name", "kind", "path", "args"}
        if extra:
            raise ValueError(f"{where}: unknown keys " + ", ".join(sorted(map(str, extra))))
        name = entry.get("name")
        if not isinstance(name, str) or not name.strip():
            raise ValueError(f"{where}: name must be a non-empty string")
        name = name.strip()
        if name in found:
            raise ValueError(f"{where}: the name {name!r} is used twice")
        kind = entry.get("kind")
        if kind not in ("xslt", "python", "command"):
            raise ValueError(f"{where}: kind must be xslt, python or command")
        raw = entry.get("path")
        if not isinstance(raw, str) or not raw.strip():
            raise ValueError(f"{where}: path must be a non-empty string")
        path = Path(raw.strip()).expanduser()
        if not path.is_absolute():
            raise ValueError(f"{where}: path must be absolute (a leading ~ is allowed)")
        args = entry.get("args", [])
        if not isinstance(args, list) or not all(isinstance(a, str) for a in args):  # pyright: ignore[reportUnknownVariableType]
            raise ValueError(f"{where}: args must be a list of strings")
        found[name] = NetlistGenerator(name, kind, Path(os.path.normpath(path)), tuple(args))  # pyright: ignore[reportUnknownArgumentType]
    return tuple(found.values())


@dataclass(frozen=True)
class Settings:
    transport: str = "stdio"
    http_address: str = "127.0.0.1:8765"
    http_allowed_origins: tuple[str, ...] = ()
    http_auth_issuer: str | None = None
    http_resource_uri: str | None = None
    mode: Mode = "write"
    eager_toolsets: bool = True
    auto_load_toolsets: bool = False
    compat_aliases: bool = False
    allowed_roots: tuple[Path, ...] = field(default_factory=_default_roots)
    data_dir: Path = field(default_factory=_default_data_dir)
    log_level: str = "info"
    call_log: Path | None = None
    tool_timeout_s: float = 600
    kicad_cli: Path | None = None
    kicad_cli_timeout_s: float = 300
    kicad_cli_concurrency: int = 2
    kicad_binary: Path | None = None
    #: The viewer program for open_schematic_viewer, with arguments. Names a program, so only the
    #: environment or the user's own config can set it.
    schematic_viewer: str | None = None
    ipc_endpoint: str | None = None
    ipc_timeout_s: float = 30
    offline: bool = False
    backups: bool = True
    backup_dir: Path | None = None
    backup_max_age_days: float = 30
    backup_max_count: int = 20
    test_sandbox: bool = False
    #: Programs a jobset may run. Read only from a config file that the user chose or that sits in
    #: their config folder: the working directory can be a project folder from somebody else.
    jobset_commands: tuple[str, ...] = ()
    #: Custom BOM and netlist generators that ``run_netlist_generator`` may run; same source rule.
    netlist_generators: tuple[NetlistGenerator, ...] = ()
    #: Keep the intermediate XML of ``run_netlist_generator`` beside its outputs.
    keep_intermediate: bool = False
    #: Network services that the user switched on. Empty by default (owner ruling).
    providers: frozenset[str] = frozenset()
    jlcpcb_db_path: Path | None = None
    jlcpcb_feed_url: str | None = None
    jlcpcb_sqlite_url: str | None = None
    jlcpcb_stale_days: float = 14
    #: Freerouting and the Java that runs it. Never from a project-local config file.
    freerouting_jar: Path | None = None
    java: Path | None = None
    #: Service addresses. Credentials go to them, so a project's config file cannot set them.
    jlcpcb_api_url: str | None = None
    lcsc_api_url: str | None = None
    parts_registry_url: str | None = None
    parts_registry_asset_hosts: tuple[str, ...] = ()
    digikey_api_url: str | None = None
    digikey_locale_site: str | None = None
    digikey_locale_language: str | None = None
    digikey_locale_currency: str | None = None
    #: Secrets by environment variable name; never in a config file, a result or a log.
    credentials: Mapping[str, str] = field(default_factory=dict[str, str], repr=False)
    # provenance, reported by get_server_info
    mode_source: str = "default"
    mode_warning: str | None = None
    config_source: str = "defaults"
    config_path: Path | None = None
    skipped_config_paths: tuple[Path, ...] = ()
    environment_overrides: tuple[str, ...] = ()
    sources: Mapping[str, str] = field(default_factory=dict[str, str])
    warnings: tuple[str, ...] = ()

    @property
    def jlcpcb_catalogue(self) -> Path:
        return self.jlcpcb_db_path or self.data_dir / "jlcpcb" / "catalogue.sqlite"

    @property
    def lock_dir(self) -> Path:
        return self.data_dir / "locks"

    @property
    def backup_policy(self) -> BackupPolicy:
        return BackupPolicy(
            self.backup_dir or self.data_dir / "backups",
            enabled=self.backups,
            max_age_days=self.backup_max_age_days,
            max_count=self.backup_max_count,
        )

    def from_config(self, name: str) -> str | None:
        """A setting as text, unless it came from the environment, which is read separately."""
        value = getattr(self, name)
        return None if value is None or self.sources.get(name) == "environment" else str(value)

    @property
    def http_host_port(self) -> tuple[str, int]:
        host, sep, port = self.http_address.rpartition(":")
        if not sep or not host or not port.isdigit() or int(port) > 65535:
            raise StartupError(f"http_address must be HOST:PORT, got {self.http_address!r}")
        return host.strip("[]"), int(port)


#: setting -> (environment variable, config key, parser)
_OPTIONS: dict[str, tuple[str, str | None, Callable[[Any], Any]]] = {
    "transport": ("OKM_TRANSPORT", "transport", _choice("stdio", "http", "both")),
    "http_address": ("OKM_HTTP_ADDRESS", "http_address", str),
    "http_allowed_origins": ("OKM_HTTP_ALLOWED_ORIGINS", "http_allowed_origins", _strings),
    "http_auth_issuer": ("OKM_HTTP_AUTH_ISSUER", "http_auth.issuer", str),
    "http_resource_uri": ("OKM_HTTP_RESOURCE_URI", "http_auth.resource_uri", str),
    "eager_toolsets": ("OKM_EAGER_TOOLSETS", "eager_toolsets", _bool),
    "auto_load_toolsets": ("OKM_AUTO_LOAD_TOOLSETS", "auto_load_toolsets", _bool),
    "compat_aliases": ("OKM_COMPAT_ALIASES", "compat_aliases", _bool),
    "allowed_roots": ("OKM_ALLOWED_ROOTS", "allowed_roots", _paths),
    "data_dir": ("OKM_DATA_DIR", "data_dir", _path),
    "log_level": ("OKM_LOG_LEVEL", "log_level", _choice("error", "warning", "info", "debug")),
    "call_log": ("OKM_CALL_LOG", "call_log", _call_log),
    "tool_timeout_s": ("OKM_TOOL_TIMEOUT_S", "tool_timeout_s", _number),
    "kicad_cli": ("OKM_KICAD_CLI", "kicad_cli", _path),
    "kicad_cli_timeout_s": ("OKM_KICAD_CLI_TIMEOUT_S", "kicad_cli_timeout_s", _number),
    "kicad_cli_concurrency": ("OKM_KICAD_CLI_CONCURRENCY", "kicad_cli_concurrency", _integer),
    "kicad_binary": ("OKM_KICAD_BINARY", "kicad_binary", _path),
    "schematic_viewer": ("OKM_SCHEMATIC_VIEWER", "schematic_viewer", str),
    "ipc_endpoint": ("OKM_IPC_ENDPOINT", "ipc_endpoint", str),
    "ipc_timeout_s": ("OKM_IPC_TIMEOUT_S", "ipc_timeout_s", _number),
    "offline": ("OKM_OFFLINE", "offline", _bool),
    "backups": ("OKM_BACKUPS", "backups", _bool),
    "backup_dir": ("OKM_BACKUP_DIR", "backup_dir", _path),
    "backup_max_age_days": ("OKM_BACKUP_MAX_AGE_DAYS", "backup_max_age_days", _number),
    "backup_max_count": ("OKM_BACKUP_MAX_COUNT", "backup_max_count", _integer),
    "test_sandbox": ("OKM_TEST_SANDBOX", None, _bool),
    "freerouting_jar": ("OKM_FREEROUTING_JAR", "freerouting.jar_path", _program),
    "java": ("OKM_JAVA", "java", _program),
    "jlcpcb_db_path": ("OKM_JLCPCB_DB", "jlcpcb_db_path", _path),
    "jlcpcb_feed_url": ("OKM_JLCPCB_FEED_URL", "jlcpcb.feed_url", str),
    "jlcpcb_sqlite_url": ("OKM_JLCPCB_SQLITE_URL", "jlcpcb.sqlite_url", str),
    "jlcpcb_stale_days": ("OKM_JLCPCB_STALE_DAYS", "jlcpcb.stale_days", _number),
    "jlcpcb_api_url": ("OKM_JLCPCB_API_URL", None, str),
    "lcsc_api_url": ("OKM_LCSC_API_URL", "lcsc.api_url", str),
    "parts_registry_url": ("OKM_PARTS_REGISTRY_URL", "parts_registry.url", str),
    "parts_registry_asset_hosts": (
        "OKM_PARTS_REGISTRY_ASSET_HOSTS",
        "parts_registry.asset_hosts",
        _strings,
    ),
    "digikey_api_url": ("OKM_DIGIKEY_API_URL", "digikey.api_url", str),
    "digikey_locale_site": ("OKM_DIGIKEY_LOCALE_SITE", "digikey.locale.site", str),
    "digikey_locale_language": ("OKM_DIGIKEY_LOCALE_LANGUAGE", "digikey.locale.language", str),
    "digikey_locale_currency": ("OKM_DIGIKEY_LOCALE_CURRENCY", "digikey.locale.currency", str),
}

#: Each network service has ``OKM_ENABLE_<NAME>`` and the config key ``providers.<name>.enabled``.
PROVIDERS = (
    "jlcpcb",
    "lcsc",
    "parts_registry",
    "digikey",
    "pcm",
    "git_remote",
    "http_libraries",
)
CREDENTIALS = (
    "OKM_JLCPCB_APP_ID",
    "OKM_JLCPCB_ACCESS_KEY",
    "OKM_JLCPCB_SECRET_KEY",
    "OKM_DIGIKEY_CLIENT_ID",
    "OKM_DIGIKEY_CLIENT_SECRET",
)
#: What a config file found in the working directory may set. That folder can be somebody else's
#: project, so it cannot choose programs, folders, network access, the mode or the transport.
_PROJECT_KEYS = frozenset(
    {
        "eager_toolsets",
        "auto_load_toolsets",
        "compat_aliases",
        "log_level",
        "tool_timeout_s",
        "kicad_cli_timeout_s",
        "kicad_cli_concurrency",
        "ipc_timeout_s",
        "jlcpcb.stale_days",
    }
)


def provider_variable(name: str) -> str:
    return f"OKM_ENABLE_{name.upper()}"


def _flatten(data: Mapping[str, Any], prefix: str = "") -> dict[str, Any]:
    flat: dict[str, Any] = {}
    for key, value in data.items():
        if isinstance(value, dict):
            flat.update(_flatten(value, f"{prefix}{key}."))  # pyright: ignore[reportUnknownArgumentType]
        else:
            flat[prefix + key] = value
    return flat


def _read_config(path: Path) -> dict[str, Any]:
    try:
        text = path.read_text(encoding="utf-8-sig")
        data: Any = json.loads(text) if path.suffix.lower() == ".json" else tomllib.loads(text)
    except (OSError, ValueError) as exc:
        raise StartupError(f"cannot read the config file {path}: {exc}") from exc
    if not isinstance(data, dict):
        raise StartupError(f"the config file {path} must hold a table of settings")
    return _flatten(data)  # pyright: ignore[reportUnknownArgumentType]


def _parse_mode(value: Any) -> Mode | None:
    key = str(value).strip().lower().replace("-", "").replace("_", "")
    modes: dict[str, Mode] = {
        "write": "write",
        "readonly": "readonly",
        "manufacturing": "manufacturing",
    }
    return modes.get(key)


def load_settings(
    cli: Mapping[str, Any] | None = None,
    env: Mapping[str, str] | None = None,
    cwd: Path | None = None,
) -> Settings:
    """Resolve the settings. ``cli`` holds setting names plus ``config`` for an explicit path."""
    env = os.environ if env is None else env
    cli = {k: v for k, v in (cli or {}).items() if v is not None}
    warnings: list[str] = []

    explicit = cli.pop("config", None) or env.get("OKM_CONFIG")
    config_dir = Path(platformdirs.user_config_dir(APP, appauthor=False))
    candidates = [(cwd or Path.cwd()) / "open-kicad-mcp.toml", config_dir / "config.toml"]
    selected = _path(explicit) if explicit else next((c for c in candidates if c.exists()), None)
    config = _read_config(selected) if selected else {}
    skipped = tuple(c for c in candidates if c.exists()) if explicit else ()
    if selected == candidates[0] and not explicit:
        local, user = config, candidates[1]
        config = _read_config(user) if user.exists() else {}
        for key, value in local.items():
            if key in _PROJECT_KEYS:
                config[key] = value
            else:
                warnings.append(
                    f"{key} in {selected} is ignored: set it in {user} or in the file named by "
                    "--config or OKM_CONFIG"
                )

    known = {key for _, key, _ in _OPTIONS.values() if key} | {"mode", "jobset_commands"}
    known |= {"netlist_generators", "keep_intermediate"}
    known |= {f"providers.{name}.enabled" for name in PROVIDERS}
    # Keys of later milestones are valid configuration, so they are not reported as unknown.
    reserved = []
    warnings += [
        f"unknown config key: {key}"
        for key in config
        if key not in known and not key.startswith(tuple(reserved))
    ]

    values: dict[str, Any] = {}
    sources: dict[str, str] = {}
    for name, (variable, key, parse) in _OPTIONS.items():
        if name in cli:
            raw, source = cli[name], "command_line"
        elif env.get(variable, "").strip():
            raw, source = env[variable], "environment"
        elif key and key in config:
            raw, source = config[key], "config_file"
        else:
            continue
        try:
            values[name] = parse(raw)
        except (TypeError, ValueError) as exc:
            # The value itself is left out: it may be sensitive.
            raise StartupError(f"invalid value for {name} (from {source}): {exc}") from exc
        sources[name] = source

    if "jobset_commands" in config:
        values["jobset_commands"] = _strings(config["jobset_commands"])
        sources["jobset_commands"] = "config_file"
    if "netlist_generators" in config:
        try:
            values["netlist_generators"] = _generators(config["netlist_generators"])
        except ValueError as exc:
            raise StartupError(f"invalid value for netlist_generators: {exc}") from exc
        sources["netlist_generators"] = "config_file"
    if "keep_intermediate" in config:
        try:
            values["keep_intermediate"] = _bool(config["keep_intermediate"])
        except ValueError as exc:
            raise StartupError(f"invalid value for keep_intermediate: {exc}") from exc
        sources["keep_intermediate"] = "config_file"

    enabled: set[str] = set()
    for name in PROVIDERS:
        variable = provider_variable(name)
        raw = env.get(variable, "").strip() or config.get(f"providers.{name}.enabled", False)
        try:
            if _bool(raw):
                enabled.add(name)
        except ValueError as exc:
            raise StartupError(f"invalid value for {variable}: {exc}") from exc
    values["providers"] = frozenset(enabled)
    values["credentials"] = {k: v for k in CREDENTIALS if (v := env.get(k, "").strip())}

    mode_source, mode_warning = "default", None
    raw_mode = env.get("OKM_MODE")
    if raw_mode is not None:
        mode_source = "environment"
    elif "mode" in config:
        raw_mode, mode_source = config["mode"], "config_file"
    if raw_mode is not None:
        mode = _parse_mode(raw_mode)
        if mode is None:
            mode, mode_source = "readonly", "fail_closed"
            mode_warning = "OKM_MODE is not a known mode, so the server is read-only."
            warnings.append(mode_warning)
        values["mode"] = mode

    settings = Settings(
        **values,
        mode_source=mode_source,
        mode_warning=mode_warning,
        config_source="explicit_path" if explicit else "search_path" if selected else "defaults",
        config_path=selected,
        skipped_config_paths=skipped,
        environment_overrides=tuple(sorted(k for k in env if k.startswith("OKM_"))),
        sources=sources,
        warnings=tuple(warnings),
    )
    if settings.transport != "stdio":
        check_http(settings)
    return settings


def is_loopback(host: str) -> bool:
    return host in {"localhost", "127.0.0.1", "::1"}


def check_http(settings: Settings) -> None:
    """Refuse a non-loopback bind without authorization."""
    host, _ = settings.http_host_port
    if bool(settings.http_auth_issuer) != bool(settings.http_resource_uri):
        raise StartupError("OKM_HTTP_AUTH_ISSUER and OKM_HTTP_RESOURCE_URI must be set together")
    if not is_loopback(host) and not settings.http_auth_issuer:
        raise StartupError(
            f"binding {host} needs authorization: set OKM_HTTP_AUTH_ISSUER "
            "and OKM_HTTP_RESOURCE_URI"
        )


def resolve_path(
    raw: str, settings: Settings, *, base: Path | None = None, extra_roots: tuple[Path, ...] = ()
) -> Path:
    """Canonicalise a path argument and check it against the allowed roots."""
    if not raw.strip() or "\0" in raw:
        raise OkmError(ErrorKind.INVALID_ARGUMENT, "The path is empty or invalid.", reason="path")
    path = Path(raw).expanduser()
    if not path.is_absolute():
        if base is None:
            raise OkmError(
                ErrorKind.INVALID_ARGUMENT, "The path must be absolute.", reason="relative_path"
            )
        path = base / path
    try:
        resolved = path.resolve()
    except (OSError, RuntimeError) as exc:
        raise OkmError(
            ErrorKind.INVALID_ARGUMENT, "The path cannot be resolved.", reason="path"
        ) from exc
    # The allowed-roots check is on the real path; the result is spelled as on disk, so that
    # two spellings of one file on a case-insensitive disk become one path.
    for root in (*settings.allowed_roots, *extra_roots):
        real_root = root.resolve()
        if resolved.is_relative_to(real_root) or (
            on_disk(resolved).is_relative_to(on_disk(real_root))
        ):
            return on_disk(resolved)
    raise OkmError(
        ErrorKind.PATH_NOT_ALLOWED, "The path is outside the allowed roots.", path=str(resolved)
    )


def with_overrides(settings: Settings, **changes: Any) -> Settings:
    names = {f.name for f in fields(Settings)}
    if unknown := changes.keys() - names:
        raise TypeError(f"unknown settings: {sorted(unknown)}")
    return replace(settings, **changes)
