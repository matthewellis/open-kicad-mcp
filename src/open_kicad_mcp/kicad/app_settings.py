# SPDX-License-Identifier: Apache-2.0
"""KiCad's own settings files (docs/spec/01-tools/config.md K1 to K4, A-INV-CFG-01).

File and key names were read from configurations that KiCad 9.0.6 and 10.0.6 wrote.
"""

from __future__ import annotations

import os
import re
from collections import defaultdict
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Any, Literal

from ..errors import ErrorKind, OkmError
from .discovery import platform_locations
from .libraries import KiCadPaths, find_paths
from .processes import program_major

SettingsFile = Literal[
    "common",
    "eeschema",
    "pcbnew",
    "symbol_editor",
    "footprint_editor",
    "gerbview",
    "pl_editor",
    "pcm",
    "hotkeys",
    "advanced",
    "project_local",
]
MAJORS = (9, 10)
#: file -> (file name, the part of the file that holds these settings)
_NAMES: dict[str, tuple[str, tuple[str, ...]]] = {
    "common": ("kicad_common.json", ()),
    "eeschema": ("eeschema.json", ()),
    "pcbnew": ("pcbnew.json", ()),
    "symbol_editor": ("symbol_editor.json", ()),
    "footprint_editor": ("fpedit.json", ()),
    "gerbview": ("gerbview.json", ()),
    "pl_editor": ("pl_editor.json", ()),
    "pcm": ("kicad.json", ("pcm",)),  # KiCad has no separate file for the package manager
    "hotkeys": ("user.hotkeys", ()),
    "advanced": ("kicad_advanced", ()),
}


@dataclass(frozen=True)
class ConfigDir:
    path: Path
    source: Literal["env", "default"]
    major: int
    paths: KiCadPaths

    def file(self, name: str) -> tuple[Path, tuple[str, ...]]:
        file_name, prefix = _NAMES[name]
        return self.path / file_name, prefix

    def to_dict(self) -> dict[str, str]:
        return {"path": str(self.path), "source": self.source, "version": f"{self.major}.0"}


def config_dir(major: int, cli: str | None) -> ConfigDir:
    """The folder that KiCad ``major`` uses, whether or not it exists."""
    paths = find_paths(cli, major)
    path = Path(paths.config_searched[0])
    if not path.is_dir():
        paths = _without_config(paths)
    source = "env" if os.environ.get("KICAD_CONFIG_HOME") else "default"
    return ConfigDir(path, source, major, paths)


def _without_config(paths: KiCadPaths) -> KiCadPaths:
    """Drop what was read from another release's folder."""
    return KiCadPaths(
        None, paths.config_searched, paths.stock, paths.third_party, {}, paths.shares, paths.env
    )


# Curated keys (K4) ------------------------------------------------------------------------------


@dataclass(frozen=True)
class Key:
    type: type | tuple[type, ...]
    description: str
    majors: tuple[int, ...] = MAJORS
    #: Names for the numbers that KiCad stores.
    choices: Mapping[str, int] | None = None
    minimum: float | None = None
    maximum: float | None = None
    unit: str | None = None

    def in_version(self, major: int) -> bool:
        return min(major, MAJORS[-1]) in self.majors  # a newer release is taken to keep its keys

    def to_dict(self) -> dict[str, Any]:
        types = self.type if isinstance(self.type, tuple) else (self.type,)
        result: dict[str, Any] = {
            "type": "enum" if self.choices else "/".join(_TYPE_NAMES[t] for t in types),
            "versions": list(self.majors),
            "description": self.description,
        }
        optional = (
            ("values", list(self.choices) if self.choices else None),
            ("minimum", self.minimum),
            ("maximum", self.maximum),
            ("unit", self.unit),
        )
        result.update({name: value for name, value in optional if value is not None})
        return result

    def stored(self, value: Any, name: str) -> Any:
        """``value`` as KiCad stores it, after checking its type and range."""
        if self.choices is not None and isinstance(value, str):
            if value not in self.choices:
                raise invalid("value", f"{name} is one of {', '.join(self.choices)}.", "value")
            return self.choices[value]
        if self.unit == "mil" and isinstance(value, str) and (mm := _MM.fullmatch(value)):
            return self.stored(round(float(mm[1]) / 0.0254, 4), name)
        if not is_type(value, self.type):
            raise invalid("value", f"{name} needs {self.to_dict()['type']}.", "type")
        low, high = self.minimum, self.maximum
        number: Any = value
        if (
            (low is not None and number < low)
            or (high is not None and number > high)
            or (self.choices is not None and value not in self.choices.values())
        ):
            raise invalid("value", f"{value} is out of range for {name}.", "range")
        return value


_TYPE_NAMES = {bool: "boolean", int: "integer", float: "number", str: "string", list: "array"}
_TYPE_NAMES |= {dict: "object"}
_MM = re.compile(r"\s*(\d+(?:\.\d+)?)\s*mm\s*")
_ONLY_9, _ONLY_10 = (9,), (10,)


def is_type(value: Any, kind: type | tuple[type, ...]) -> bool:
    kinds = kind if isinstance(kind, tuple) else (kind,)
    if isinstance(value, bool):
        return bool in kinds
    return isinstance(value, kinds) or (isinstance(value, int) and float in kinds)


def same_type(value: Any, existing: Any) -> bool:
    """Whether both are the same kind of JSON value. Whole and other numbers are one kind."""
    for kind in (bool, (int, float), str, list, dict):
        if is_type(existing, kind):
            return is_type(value, kind)
    return value is None


_GRID = {
    "window.grid.sizes": Key(list, "Grid sizes offered, as objects with name, x and y."),
    "window.grid.last_size": Key(int, "Index of the current grid size.", minimum=0),
    "window.grid.show": Key(bool, "Show the grid."),
    "window.grid.style": Key(int, "How the grid is drawn.", minimum=0, maximum=2),
    "window.grid.overrides_enabled": Key(bool, "Use other grids for some kinds of items."),
    "appearance.color_theme": Key(str, "Name of the colour theme."),
}
_MAGNET = {"no_effect": 0, "when_routing": 1, "always": 2}

CURATED: dict[str, dict[str, Key]] = {
    "common": {
        "environment.vars": Key(dict, "The user's path variables; see path_variables."),
        "auto_backup.enabled": Key(bool, "Make project backups automatically."),
        "auto_backup.format": Key(
            int,
            "How project backups are stored.",
            _ONLY_10,
            choices={"incremental": 0, "zip": 1},
        ),
        "auto_backup.limit_total_size": Key(
            int, "Most space for a project's backups.", minimum=0, unit="bytes"
        ),
        "auto_backup.backup_on_autosave": Key(bool, "Also back up on autosave.", _ONLY_9),
        "auto_backup.limit_total_files": Key(int, "Most backups to keep.", _ONLY_9, minimum=0),
        "auto_backup.limit_daily_files": Key(int, "Most backups per day.", _ONLY_9, minimum=0),
        "auto_backup.min_interval": Key(
            int, "Shortest time between two backups.", _ONLY_9, minimum=0, unit="seconds"
        ),
        "api.enable_server": Key(bool, "Run the API server that live tools need."),
        "api.interpreter_path": Key(str, "Python interpreter for plugins."),
        "git.enableGit": Key(bool, "Use git in the project manager."),
        "git.updatInterval": Key(
            int, "Time between checks of the remote.", minimum=0, unit="minutes"
        ),
        "git.useDefaultAuthor": Key(bool, "Take the commit author from git's own settings."),
        "git.authorName": Key(str, "Commit author name."),
        "git.authorEmail": Key(str, "Commit author address."),
        "appearance.show_scrollbars": Key(bool, "Show scroll bars in the editors."),
        "appearance.use_icons_in_menus": Key(bool, "Show icons in menus."),
        "appearance.toolbar_icon_size": Key(
            int, "Size of the toolbar icons.", minimum=16, maximum=64, unit="pixels"
        ),
        "session.remember_open_files": Key(bool, "Open the last files again with a project."),
        "system.file_history_size": Key(int, "Number of recent files.", minimum=1, maximum=99),
        "system.clear_3d_cache_interval": Key(
            int, "Age at which cached 3D models are removed; 0 keeps them.", minimum=0, unit="days"
        ),
        "system.text_editor": Key(str, "Program that opens text files."),
        "system.pdf_viewer_name": Key(str, "Program that opens PDF files."),
        "system.use_system_pdf_viewer": Key(bool, "Open PDF files with the system's program."),
        "system.autosave_interval": Key(
            int, "Time between autosaves.", _ONLY_9, minimum=0, unit="seconds"
        ),
        "system.local_history_debounce": Key(
            int, "Idle time before a change is kept.", _ONLY_10, minimum=0, unit="seconds"
        ),
    },
    "eeschema": {
        **_GRID,
        "appearance.show_hidden_pins": Key(bool, "Show hidden pins."),
        "appearance.show_hidden_fields": Key(bool, "Show hidden fields."),
        "appearance.show_erc_errors": Key(bool, "Show ERC errors on the sheet."),
        "appearance.show_erc_warnings": Key(bool, "Show ERC warnings on the sheet."),
        "appearance.show_erc_exclusions": Key(bool, "Show excluded ERC findings."),
        "appearance.custom_toolbars": Key(bool, "Use the user's toolbars.", _ONLY_10),
        "autoplace_fields.enable": Key(bool, "Place the fields of new symbols automatically."),
        "drawing.field_names": Key(str, "Global field name templates, as KiCad stores them."),
        "drawing.default_text_size": Key(
            (int, float), "Size of new text.", minimum=1, maximum=10_000, unit="mil"
        ),
        "drawing.auto_start_wires": Key(bool, "Start a wire when a pin is clicked."),
        "annotation.automatic": Key(bool, "Give new symbols a reference at once."),
        "input.drag_is_move": Key(bool, "Dragging a symbol does not stretch its wires."),
        "input.allow_unconstrained_pin_swaps": Key(
            bool, "Allow swapping pins that the symbol does not mark as equal.", _ONLY_10
        ),
    },
    "pcbnew": {
        **_GRID,
        "editing.magnetic_pads": Key(int, "When pads attract the cursor.", choices=_MAGNET),
        "editing.magnetic_tracks": Key(int, "When tracks attract the cursor.", choices=_MAGNET),
        "editing.magnetic_graphics": Key(bool, "Graphics attract the cursor."),
        "editing.auto_fill_zones": Key(bool, "Refill zones after each change."),
        "editing.allow_free_pads": Key(bool, "Allow moving single pads of a footprint."),
        "editing.flip_left_right": Key(bool, "Flip items left to right."),
        "editing.rotation_angle": Key(
            int, "Rotation step.", minimum=1, maximum=3600, unit="tenths of a degree"
        ),
        "appearance.custom_toolbars": Key(bool, "Use the user's toolbars.", _ONLY_10),
        "pcb_display.pad_numbers": Key(bool, "Show pad numbers."),
        "pcb_display.ratsnest_curved": Key(bool, "Draw ratsnest lines as curves."),
        "pcb_display.ratsnest_global": Key(bool, "Show the ratsnest."),
        "pcb_display.live_3d_refresh": Key(bool, "Update the 3D viewer while editing."),
        "pcb_display.net_names_mode": Key(
            int, "Where net names show: 0 none, 1 pads, 2 tracks, 3 both.", minimum=0, maximum=3
        ),
    },
    "symbol_editor": _GRID,
    "footprint_editor": {
        **_GRID,
        "editing.magnetic_pads": Key(int, "When pads attract the cursor.", choices=_MAGNET),
    },
    "pcm": {
        "check_for_updates": Key(bool, "Look for updates of packages."),
        "lib_auto_add": Key(bool, "Add installed libraries to the library tables."),
        "lib_auto_remove": Key(bool, "Remove uninstalled libraries from the tables."),
        "lib_prefix": Key(str, "Prefix for the names of added libraries."),
        "repositories": Key(list, "Package repositories, as objects with name and url."),
    },
}
#: Names used in this server's documentation for keys that KiCad calls otherwise.
_ALIASES = {
    "common": {
        "backup.enabled": "auto_backup.enabled",
        "backup.format": "auto_backup.format",
        "backup.limit_total_size": "auto_backup.limit_total_size",
        "git.enable_integration": "git.enableGit",
        "git.update_interval": "git.updatInterval",
    },
    "pcbnew": {
        "pcb_display.magnetic_pads": "editing.magnetic_pads",
        "pcb_display.magnetic_tracks": "editing.magnetic_tracks",
    },
}


def canonical_key(file: str, key: str) -> str:
    """The key as stored. The file name may be given in front of it, as in the documentation."""
    key = key.removeprefix(f"{file}.")
    return _ALIASES.get(file, {}).get(key, key)


def invalid(field: str, message: str, reason: str) -> OkmError:
    return OkmError(ErrorKind.INVALID_ARGUMENT, message, field=field, reason=reason)


# Hotkeys and advanced settings: one entry per line ----------------------------------------------


def line_entries(lines: Iterable[str], separator: str) -> dict[str, str]:
    """The entries of a text settings file. The last line for a name counts."""
    found: dict[str, str] = {}
    for line in lines:
        name, mark, value = line.partition(separator)
        if mark and name.strip() and not name.lstrip().startswith("#"):
            found[name.strip()] = value.strip()
    return found


def edit_lines(lines: list[str], changes: Mapping[str, str | None], separator: str) -> list[str]:
    """Replace, append or (None) remove entries, and keep every other line as it is."""
    result: list[str] = []
    waiting = dict(changes)
    for line in lines:
        name = line.partition(separator)[0].strip()
        if separator not in line or name not in changes or line.lstrip().startswith("#"):
            result.append(line)
        elif (value := waiting.pop(name, None)) is not None:
            result.append(f"{name}{separator}{value}")
    return result + [f"{n}{separator}{v}" for n, v in waiting.items() if v is not None]


def hotkey_conflicts(hotkeys: Mapping[str, str]) -> list[dict[str, Any]]:
    """Keys bound to several actions that can be active in the same editor."""
    users: defaultdict[str, list[str]] = defaultdict(list)
    for action, keys in hotkeys.items():
        for key in filter(None, keys.split("\t")):  # the second one is KiCad's alternative key
            users[key.strip()].append(action)
    found: list[dict[str, Any]] = []
    for key, actions in users.items():
        editors = [a.partition(".")[0] for a in actions]
        if any(editors.count(e) > 1 for e in editors) or ("common" in editors and len(editors) > 1):
            found.append({"key": key, "actions": sorted(actions)})
    return found


_MODIFIERS = {"ctrl", "shift", "alt", "cmd", "meta", "win"}


def check_hotkey(action: str, key: str) -> None:
    parts = key.split("+") if key != "+" else ["+"]
    if key.endswith("++"):
        parts = [*key[:-2].split("+"), "+"]
    if (
        not all(parts)
        or re.search(r"[\t\r\n]", key)
        or any(p.lower() not in _MODIFIERS for p in parts[:-1])
        or parts[-1].lower() in _MODIFIERS
    ):
        raise invalid(f"hotkeys.{action}", f"{key!r} is not a key such as Ctrl+Shift+D.", "key")


_ACTION = re.compile(
    rb"\0((?:common|eeschema|pcbnew|kicad|gerbview|plEditor|cvpcb|3DViewer)"
    rb"\.[A-Za-z0-9_]+\.[A-Za-z0-9_.]+)(?=\0)"
)


@lru_cache(maxsize=4)
def _actions(program: Path, _stamp: int) -> frozenset[str]:
    folder = program.parent
    files = [program, *folder.glob("_*.kiface"), *folder.glob("*/_*.kiface")]
    files += folder.parent.glob("PlugIns/_*.kiface")
    found: set[str] = set()
    for file in files:
        found |= {name.decode() for name in _ACTION.findall(file.read_bytes())}
    return frozenset(found)


async def known_actions(major: int, cli: str | None) -> frozenset[str]:
    """Every hotkey action of an installed KiCad, read from its programs without running them.

    Empty when that release is not installed here.
    """
    programs = [cli] if cli else []
    for candidate in dict.fromkeys(programs + platform_locations("kicad-cli")):
        program = Path(os.path.realpath(candidate))
        program = program.with_name("kicad" + program.suffix)
        if program.is_file() and await program_major(candidate) == major:
            try:
                return _actions(program, program.stat().st_mtime_ns)
            except OSError:
                continue
    return frozenset()
