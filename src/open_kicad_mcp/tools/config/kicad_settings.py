# SPDX-License-Identifier: Apache-2.0
"""get_kicad_settings and set_kicad_settings: KiCad's own settings files (A-INV-CFG-01)."""

from __future__ import annotations

import copy
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Annotated, Any, Literal

from pydantic import Field, JsonValue

from open_kicad_mcp.errors import ErrorKind, OkmError
from open_kicad_mcp.handles import file_revision
from open_kicad_mcp.kicad import app_settings
from open_kicad_mcp.kicad.app_settings import CURATED, ConfigDir, SettingsFile, invalid
from open_kicad_mcp.kicad.cli import CliProbe
from open_kicad_mcp.kicad.ipc import canonical_path
from open_kicad_mcp.kicad.json_file import MISSING, dump_json, get_at, parse_json, set_at
from open_kicad_mcp.kicad.processes import (
    config_base_of,
    kicad_processes,
    program_major,
    same_folder,
)
from open_kicad_mcp.kicad.safety import kicad_lock_path, write_document
from open_kicad_mcp.kicad.sexpr import read_bytes
from open_kicad_mcp.projects import ProjectFiles, resolve_project
from open_kicad_mcp.server import ToolContext
from open_kicad_mcp.settings import resolve_path
from open_kicad_mcp.toolsets import ToolInput, ToolOutput, Toolset, ToolSpec

SEPARATORS = {"hotkeys": "\t", "advanced": "="}
DEFAULT_MAJOR = 10
IPC_TIMEOUT_S = 5


class SettingsInput(ToolInput):
    file: Annotated[
        SettingsFile,
        Field(
            description="common: paths, backups, git, API. eeschema, pcbnew, ...: one editor. "
            "project_local: a project's .kicad_prl."
        ),
    ]
    kicad_version: Annotated[
        Literal[9, 10, 11] | None,
        Field(
            description="Whose settings, as each release has its own. The detected one if unset."
        ),
    ] = None
    project: Annotated[
        str | None, Field(description="The project. Only for project_local, which needs it.")
    ] = None


@dataclass
class Target:
    """The settings file that a request is about."""

    file: SettingsFile
    major: int
    cli: str | None
    path: Path
    #: Where this file's settings start inside the JSON.
    prefix: tuple[str, ...]
    config: ConfigDir | None
    project: ProjectFiles | None

    def keys(self, key_path: str) -> tuple[str, ...]:
        parts = tuple(key_path.split("."))
        if not all(parts):
            raise invalid("key_path", "The key path has an empty part.", "key_path")
        return self.prefix + parts


async def _target(args: SettingsInput, ctx: ToolContext) -> Target:
    if (args.file == "project_local") != (args.project is not None):
        raise invalid(
            "project",
            "project_local needs a project, and no other file takes one.",
            "missing" if args.project is None else "not_applicable",
        )
    cli = ctx.kicad.cli().path
    program = str(cli) if cli else None
    major = args.kicad_version
    if major is None:
        major = await CliProbe(program).major() if program else DEFAULT_MAJOR
    if args.project is not None:
        files = resolve_project(args.project, ctx.settings)
        path = resolve_path(str(files.project_file.with_suffix(".kicad_prl")), ctx.settings)
        return Target(args.file, major, program, path, (), None, files)
    config = app_settings.config_dir(major, program)
    path, prefix = config.file(args.file)
    return Target(args.file, major, program, path, prefix, config, None)


def _lines(data: bytes) -> list[str]:
    return data.decode("utf-8-sig", "replace").splitlines()


# get_kicad_settings -----------------------------------------------------------------------------


class GetSettingsInput(SettingsInput):
    key_path: Annotated[
        str | None,
        Field(
            description="Dotted path, such as appearance.show_hidden_pins; or a hotkey action, "
            "or an advanced key. The whole file if unset."
        ),
    ] = None
    view: Annotated[
        Literal["raw", "path_variables"],
        Field(description="path_variables lists the path variables as KiCad resolves them."),
    ] = "raw"


class GetSettingsOutput(ToolOutput):
    config_dir: dict[str, str] | None
    file: dict[str, Any]
    value: JsonValue = None
    curated: Annotated[
        dict[str, Any] | None, Field(description="Type, versions and meaning of a known key.")
    ] = None
    variables: list[dict[str, Any]] | None = None


async def get_kicad_settings(args: GetSettingsInput, ctx: ToolContext) -> GetSettingsOutput:
    target = await _target(args, ctx)
    if args.view == "path_variables" and args.file != "common":
        raise invalid("view", "The path variables are in the common file.", "not_applicable")
    data = _read(target.path)
    output = GetSettingsOutput(
        config_dir=target.config.to_dict() if target.config else None,
        file={
            "path": str(target.path),
            "exists": data is not None,
            "revision": None if data is None else file_revision(data),
        },
    )
    if args.view == "path_variables":
        assert target.config is not None
        stored = {} if data is None else parse_json(data, target.path)
        output.variables = _variables(target.config, get_at(stored, ("environment", "vars")))
        return output
    key = None if args.key_path is None else app_settings.canonical_key(args.file, args.key_path)
    if key is not None and (known := CURATED.get(args.file, {}).get(key)):
        output.curated = known.to_dict()
    if data is None:
        return output
    if separator := SEPARATORS.get(args.file):
        lines = _lines(data)
        found: Any = (
            lines if key is None else app_settings.line_entries(lines, separator).get(key, MISSING)
        )
    else:
        at = target.prefix if key is None else target.keys(key)
        found = get_at(parse_json(data, target.path), at)
        if key is None and found is MISSING:
            found = None
    if found is MISSING:
        raise OkmError(
            ErrorKind.NOT_FOUND,
            f"{target.path.name} has no {args.key_path}. KiCad uses its default.",
            what="key_path",
            name=args.key_path,
            path=str(target.path),
        )
    output.value = found
    return output


def _read(path: Path) -> bytes | None:
    try:
        return path.read_bytes()
    except FileNotFoundError:
        return None
    except PermissionError as exc:
        raise OkmError(
            ErrorKind.PATH_NOT_ALLOWED, "The settings file cannot be read.", path=str(path)
        ) from exc
    except OSError:
        return read_bytes(path)  # raises the usual error


def _builtins(config: ConfigDir) -> dict[str, str]:
    """The variables that KiCad defines itself."""
    paths, major = config.paths, config.major
    found = {f"KICAD{major}_{name}_DIR": str(path) for name, path in paths.stock.items()}
    if paths.third_party:
        found[f"KICAD{major}_3RD_PARTY"] = str(paths.third_party)
    return found


def _variables(config: ConfigDir, stored: Any) -> list[dict[str, Any]]:
    user: dict[str, Any] = stored if isinstance(stored, dict) else {}
    rows: dict[str, dict[str, Any]] = {}

    def add(name: str, value: str | None, source: str, **extra: Any) -> None:
        expanded, missing = config.paths.expand(value, user) if value else ("", [name])
        exists = None if missing else Path(expanded).exists()
        rows[name] = {"name": name, "value": value, "source": source, "exists": exists, **extra}

    for name, value in _builtins(config).items():
        add(name, value, "builtin")
    add("KIPRJMOD", None, "builtin")  # the folder of the open project
    for name, value in user.items():
        if isinstance(value, str):
            add(name, value, "user")
    for name, value in config.paths.env.items():
        # KiCad lets the environment win over its own settings.
        if name in rows or re.fullmatch(
            r"KICAD\d+_(\w+_DIR|3RD_PARTY)|KICAD_(CONFIG|DOCUMENTS|STOCK_DATA)_HOME", name
        ):
            add(name, value, "environment")
    for current in _builtins(config):
        for major in range(6, config.major):
            old = re.sub(r"\d+", str(major), current, count=1)
            if old not in rows:
                add(old, rows[current]["value"], "fallback", fallback_from=current)
    return sorted(rows.values(), key=lambda row: str(row["name"]))


# set_kicad_settings -----------------------------------------------------------------------------


class SetSettingsInput(SettingsInput):
    key_path: Annotated[
        str | None, Field(description="Key to set or unset, as in get_kicad_settings.")
    ] = None
    value: Annotated[
        JsonValue,
        Field(description='The new value in KiCad\'s stored unit. Lengths may be text: "1.27 mm".'),
    ] = None
    unset: Annotated[bool, Field(description="Remove the key, so KiCad's default holds.")] = False
    path_variables: Annotated[
        dict[str, str | None] | None,
        Field(min_length=1, description="Path variables to set; null removes one. File: common."),
    ] = None
    hotkeys: Annotated[
        dict[str, str | None] | None,
        Field(
            min_length=1,
            description="Action to key, such as Ctrl+Shift+D; null removes the binding.",
        ),
    ] = None
    import_hotkeys: Annotated[
        str | None, Field(description="A .hotkeys file to merge into the user's hotkeys.")
    ] = None
    allow_unlisted_key: Annotated[
        bool, Field(description="Accept a key that this server does not know.")
    ] = False
    create_missing: Annotated[
        bool, Field(description="Create the settings file if KiCad has not written it yet.")
    ] = False
    expected_revision: Annotated[
        str | None, Field(description="Fail with conflict if the file's revision differs.")
    ] = None


class SetSettingsOutput(ToolOutput):
    file: dict[str, Any]
    before: JsonValue
    after: JsonValue
    conflicts: Annotated[
        list[dict[str, Any]], Field(description="Keys bound to several actions in the file.")
    ] = []
    changed: bool


CHANGES = ("key_path", "path_variables", "hotkeys", "import_hotkeys")


async def set_kicad_settings(args: SetSettingsInput, ctx: ToolContext) -> SetSettingsOutput:
    _check_request(args)
    target = await _target(args, ctx)
    path = resolve_path(str(target.path), ctx.settings)
    await _refuse_running(target, ctx)
    data = _read(path)
    if data is None and not args.create_missing and args.file not in SEPARATORS:
        raise OkmError(
            ErrorKind.NOT_FOUND,
            f"{path.name} does not exist.",
            what="settings file",
            path=str(path),
            hint="Start KiCad once, or set create_missing.",
        )
    revision = None if data is None else file_revision(data)
    if args.expected_revision not in (None, revision):
        raise OkmError(
            ErrorKind.CONFLICT,
            "The settings file changed since it was read.",
            reason="revision_mismatch",
            paths=[str(path)],
            expected_revision=args.expected_revision,
            current_revision=revision,
        )
    conflicts: list[dict[str, Any]] = []
    if args.file in SEPARATORS:
        new, before, after = await _edit_text(args, target, data, ctx)
        if args.file == "hotkeys":
            entries = app_settings.line_entries(_lines(new), "\t")
            conflicts = app_settings.hotkey_conflicts(entries)
            for found in conflicts:
                ctx.warn(
                    "hotkey_conflict", f"{found['key']} is bound to {', '.join(found['actions'])}."
                )
    else:
        new, before, after = _edit_json(args, target, data, ctx)
    changed = new != (data or b"")
    if changed:
        revision = write_document(
            path,
            new,
            lock_dir=ctx.settings.lock_dir,
            expected_revision=revision,
            must_not_exist=data is None,
            backup=ctx.settings.backup_policy,
        )
    return SetSettingsOutput(
        file={"path": str(path), "revision": revision},
        before=before,
        after=after,
        conflicts=conflicts,
        changed=changed,
    )


def _check_request(args: SetSettingsInput) -> None:
    given = [name for name in CHANGES if getattr(args, name) is not None]
    if len(given) != 1:
        raise invalid(
            given[1] if given else "key_path",
            f"Give exactly one of {', '.join(CHANGES)}.",
            "mutually_exclusive" if given else "missing",
        )
    wanted = {"path_variables": "common", "hotkeys": "hotkeys", "import_hotkeys": "hotkeys"}
    if args.file != wanted.get(given[0], args.file):
        raise invalid("file", f"{given[0]} needs file {wanted[given[0]]}.", "not_applicable")
    if args.file == "hotkeys" and given == ["key_path"]:
        raise invalid("key_path", "Use hotkeys to change a hotkey.", "not_applicable")
    has_value = "value" in args.model_fields_set
    if given == ["key_path"] and has_value == args.unset:
        raise invalid("value", "Give a value, or set unset to true.", "missing")
    if given != ["key_path"] and (has_value or args.unset):
        raise invalid("value", "value and unset go with key_path.", "not_applicable")


async def _refuse_running(target: Target, ctx: ToolContext) -> None:
    """KiCad reads its settings at start and writes them on exit, so it would undo a change."""
    if target.project is not None:
        what = await _open_documents(target.project, ctx)
        hint = "Close the project in KiCad and retry."
    else:
        assert target.config is not None
        what = await _running(target.major, target.config.path.parent, ctx)
        hint = f"Quit KiCad {target.major} and retry."
    if what:
        raise OkmError(
            ErrorKind.NOT_PERMITTED,
            f"{what}, so it would overwrite the change. Nothing was changed.",
            reason="file_open_in_kicad",
            hint=hint,
            path=str(target.path),
        )


async def _running(major: int, base: Path, ctx: ToolContext) -> str | None:
    """A KiCad of ``major`` (or of an unknown release) that uses the config base ``base``.
    A KiCad on another config folder, such as the user's own beside a private one, is
    no obstacle."""
    for process in kicad_processes():
        found = await program_major(process["executable"])
        if found not in (None, major) or not same_folder(config_base_of(process["pid"]), base):
            continue
        if found == major:
            return f"KiCad {major} is running (process {process['pid']})"
        if found is None:  # it may be the one that uses these settings
            return f"A KiCad of unknown version is running (process {process['pid']})"
    try:
        status = await ctx.kicad.live_status(IPC_TIMEOUT_S)
    except OkmError:  # the sandbox refused the socket, so there is nothing to ask
        return None
    if status.version:
        same = status.version.startswith(f"{major}.")
        return f"KiCad {status.version} is running" if same else None
    if status.responsive or status.timed_out:
        return "A KiCad of unknown version answers on the API socket"
    return None


async def _open_documents(project: ProjectFiles, ctx: ToolContext) -> str | None:
    roles = project.roles
    for role in ("project_file", "root_schematic", "board"):
        if kicad_lock_path(roles[role]).exists():
            return f"KiCad has {roles[role].name} open"
    try:
        documents = (await ctx.kicad.live_status(IPC_TIMEOUT_S)).documents
    except OkmError:
        return None
    folder = canonical_path(project.directory)
    for document in documents:
        if document.path and canonical_path(Path(document.path).parent) == folder:
            return f"KiCad has {Path(document.path).name} open"
    return None


def _edit_json(
    args: SetSettingsInput, target: Target, data: bytes | None, ctx: ToolContext
) -> tuple[bytes, Any, Any]:
    stored = (
        {} if data is None else parse_json(data, target.path, kind=ErrorKind.INVALID_CONFIGURATION)
    )
    edited = copy.deepcopy(stored)
    if args.path_variables is not None:
        at = ("environment", "vars")
        assert target.config is not None
        for name, value in args.path_variables.items():
            _check_variable(name, value, target.config, ctx)
            set_at(edited, (*at, name), MISSING if value is None else value)
    else:
        assert args.key_path is not None
        key = app_settings.canonical_key(args.file, args.key_path)
        at = target.keys(key)
        value = MISSING if args.unset else _checked(args, target, key, get_at(stored, at), ctx)
        set_at(edited, at, value)
    new = (data or b"") if edited == stored else dump_json(edited, data or b"\n")
    before, after = (get_at(v, at) for v in (stored, edited))
    return new, None if before is MISSING else before, None if after is MISSING else after


def _checked(
    args: SetSettingsInput, target: Target, key: str, existing: Any, ctx: ToolContext
) -> Any:
    if known := CURATED.get(args.file, {}).get(key):
        if not known.in_version(target.major):
            raise OkmError(
                ErrorKind.UNSUPPORTED_CAPABILITY,
                f"KiCad {target.major} has no setting {key}.",
                capability=f"settings_key:{args.file}.{key}",
                required_version=str(known.majors[0]),
                detected=f"{target.major}.0",
            )
        if (args.file, key) == ("common", "environment.vars"):
            raise invalid("key_path", "Use path_variables to change these.", "not_applicable")
        return known.stored(args.value, key)
    if not args.allow_unlisted_key:
        raise OkmError(
            ErrorKind.INVALID_ARGUMENT,
            f"{key} is not a setting that this server knows.",
            field="key_path",
            reason="unlisted_key",
            hint="Check it with get_kicad_settings and set allow_unlisted_key to write it anyway.",
        )
    if existing is MISSING:
        ctx.warn("unknown_key_preserved", f"{key} was not in the file. KiCad may ignore it.")
    elif existing is not None and not app_settings.same_type(args.value, existing):
        raise invalid("value", f"{key} holds another type of value.", "type")
    return args.value


def _check_variable(name: str, value: str | None, config: ConfigDir, ctx: ToolContext) -> None:
    field = f"path_variables.{name}"
    if not re.fullmatch(r"[A-Z0-9_]+", name):
        raise invalid(field, "A variable name uses only A-Z, 0-9 and _.", "name")
    if name == "KIPRJMOD" or re.fullmatch(r"KICAD\d*_\w+_DIR|KICAD\d*_3RD_PARTY", name):
        raise invalid(field, f"KiCad sets {name} itself.", "reserved_name")
    if value is None:
        return
    if not value.strip():
        raise invalid(field, "The path is empty. Use null to remove the variable.", "path")
    expanded, missing = config.paths.expand(value, {})
    if missing or not Path(expanded).exists():
        ctx.warn("path_does_not_exist", f"{name}: {value} does not exist.")


async def _edit_text(
    args: SetSettingsInput, target: Target, data: bytes | None, ctx: ToolContext
) -> tuple[bytes, Any, Any]:
    changes: dict[str, str | None]
    if args.hotkeys is not None:
        changes = dict(args.hotkeys)
        for action, key in changes.items():
            if key is not None:
                app_settings.check_hotkey(action, key)
        await _check_actions(changes, target, ctx, strict=True)
    elif args.import_hotkeys is not None:
        source = resolve_path(args.import_hotkeys, ctx.settings)
        changes = dict(app_settings.line_entries(_lines(read_bytes(source)), "\t"))
        if not changes:
            raise invalid("import_hotkeys", f"{source.name} has no hotkeys.", "parse_failed")
        await _check_actions(changes, target, ctx, strict=False)
    else:
        assert args.key_path is not None
        key = args.key_path.removeprefix("advanced.")
        if not re.fullmatch(r"[A-Za-z0-9_]+", key):
            raise invalid("key_path", "An advanced key is one word.", "key_path")
        changes = {key: None if args.unset else _advanced_value(args.value)}
        ctx.warn("unknown_key_preserved", f"KiCad ignores {key} if it does not know it.")
    separator = SEPARATORS[args.file]
    raw = data or b""
    old = _lines(raw)
    new = app_settings.edit_lines(old, changes, separator)
    before, after = (
        {name: entries.get(name) for name in changes}
        for entries in (app_settings.line_entries(v, separator) for v in (old, new))
    )
    if args.key_path is not None:
        before, after = next(iter(before.values())), next(iter(after.values()))
    if new == old:
        return raw, before, after
    end = "\r\n" if b"\r\n" in raw else "\n"
    return "".join(line + end for line in new).encode(), before, after


def _advanced_value(value: Any) -> str:
    if isinstance(value, bool):
        return str(int(value))
    if not isinstance(value, str | int | float) or re.search(r"[\r\n]", str(value)):
        raise invalid("value", "An advanced setting is a number, boolean or one line.", "type")
    return str(value)


async def _check_actions(
    changes: dict[str, str | None], target: Target, ctx: ToolContext, *, strict: bool
) -> None:
    """Typed names must be actions of this release. Imported ones may come from another."""
    known = await app_settings.known_actions(target.major, target.cli)
    if not known:
        ctx.warn(
            "actions_not_checked", f"KiCad {target.major} is not installed to check the actions."
        )
    for action in changes:
        if known and action not in known:
            if strict and changes[action] is not None:
                raise invalid(
                    f"hotkeys.{action}",
                    f"KiCad {target.major} has no action {action}.",
                    "unknown_action",
                )
            ctx.warn("unknown_key_preserved", f"KiCad {target.major} has no action {action}.")
        elif not re.fullmatch(r"[\w]+(\.\w+)+", action):
            raise invalid(f"hotkeys.{action}", "An action is named app.Tool.action.", "name")


TOOLSET = Toolset(
    name="kicad_settings",
    domain="config",
    description="KiCad's own preferences: paths, backups, editor options and hotkeys.",
    tools=(
        ToolSpec(
            name="get_kicad_settings",
            description="Read KiCad's own preferences or a project's local state: one key, a "
            "whole file, the hotkeys, or the path variables as KiCad resolves them.",
            input=GetSettingsInput,
            output=GetSettingsOutput,
            handler=get_kicad_settings,
        ),
        ToolSpec(
            name="set_kicad_settings",
            description="Change KiCad's own preferences: one key, path variables or hotkeys. "
            "Refused while that KiCad release is running, because it would undo the change.",
            input=SetSettingsInput,
            output=SetSettingsOutput,
            handler=set_kicad_settings,
            mode_class="write",
            access="write-file",
        ),
    ),
)
