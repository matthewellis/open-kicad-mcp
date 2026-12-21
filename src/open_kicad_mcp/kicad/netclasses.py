# SPDX-License-Identifier: Apache-2.0
"""Net classes in ``.kicad_pro``: which class a net has and what it gives (A-RTE-03, 09, 10).

Change them with :func:`edit_classes`, which refuses while KiCad has the project open, or with
:func:`edit_class`, which changes one class in KiCad's open project where its API can
(``netclasses_live``).
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, Generic, TypeVar, cast

from ..errors import ErrorKind, OkmError
from ..handles import file_revision
from .safety import check_not_open_in_kicad, write_document
from .sexpr import read_bytes

if TYPE_CHECKING:
    from ..server import ToolContext

T = TypeVar("T")

DEFAULT = "Default"
Json = dict[str, Any]

#: The rule settings of a class and KiCad's own value for each in the Default class.
SETTINGS: dict[str, float] = {
    "clearance": 0.2,
    "track_width": 0.2,
    "via_diameter": 0.6,
    "via_drill": 0.3,
    "microvia_diameter": 0.3,
    "microvia_drill": 0.1,
    "diff_pair_width": 0.2,
    "diff_pair_gap": 0.25,
    "diff_pair_via_gap": 0.25,
}
#: What KiCad 10.0.6 writes for the other keys of the Default class.
DEFAULT_CLASS: Json = {
    "name": DEFAULT,
    "priority": 2147483647,
    **SETTINGS,
    "bus_width": 12,
    "line_style": 0,
    "pcb_color": "rgba(0, 0, 0, 0.000)",
    "schematic_color": "rgba(0, 0, 0, 0.000)",
    "wire_width": 6,
}
#: Used when there is no project or it says nothing (routing.md, convention 5).
FALLBACK = {
    "clearance": 0.2,
    "track_width": 0.25,
    "via_diameter": 0.8,
    "via_drill": 0.4,
    "microvia_diameter": 0.3,
    "microvia_drill": 0.1,
    "diff_pair_width": 0.2,
    "diff_pair_gap": 0.25,
}


def read_project(path: Path) -> tuple[Json, bytes]:
    """The JSON of a ``.kicad_pro`` and its bytes."""
    data = read_bytes(path)
    try:
        project = json.loads(data.decode("utf-8-sig"))
    except ValueError as exc:
        raise _malformed(path, "it is not valid JSON") from exc
    if not isinstance(project, dict):
        raise _malformed(path, "it does not hold an object")
    settings = cast(Json, project).get("net_settings")
    if settings is not None and not isinstance(settings, dict):
        raise _malformed(path, "net_settings is not an object")
    return cast(Json, project), data


def _malformed(path: Path, why: str) -> OkmError:
    return OkmError(
        ErrorKind.INVALID_ARGUMENT,
        f"{path.name} cannot be used: {why}.",
        reason="parse_failed",
        path=str(path),
    )


def pattern_matches(pattern: str, net: str) -> bool:
    """Whether KiCad applies a net class pattern: as a wildcard or as a regular expression."""
    wildcard = "".join(".*" if c == "*" else "." if c == "?" else re.escape(c) for c in pattern)
    if re.fullmatch(wildcard, net, re.DOTALL):
        return True
    try:
        return re.fullmatch(pattern, net) is not None
    except re.error:
        return False


def exact_pattern(net: str) -> str:
    """A pattern that matches this net and no other, under both readings."""
    escaped = re.sub(r"([\\.^|?*+()\[\]])", r"\\\1", net)
    return re.sub(r"([{}$])", r"[\1]", escaped)


def known_forms(net: str) -> set[str]:
    """Every way an exact entry for ``net`` may have been written."""
    return {
        net,
        exact_pattern(net),
        re.escape(net),
        re.sub(r"([{}$])", r"\\\1", exact_pattern(net)),
    }


@dataclass(frozen=True)
class Size:
    """A value with where it came from: ``explicit``, ``netclass:<name>`` or ``fallback``."""

    value: float
    source: str


class NetClasses:
    """The ``net_settings`` of a project. Changes go into ``project``."""

    def __init__(self, project: Json) -> None:
        self.project = project

    @classmethod
    def of_board(cls, board: Path) -> NetClasses:
        """The classes of the project beside a board. Empty when there is no usable project."""
        try:
            return cls(read_project(board.with_suffix(".kicad_pro"))[0])
        except OkmError:
            return cls({})

    def _list(self, key: str) -> list[Json]:
        rows = (self.project.get("net_settings") or {}).get(key)
        listed = cast("list[Any]", rows) if isinstance(rows, list) else []
        return [cast(Json, row) for row in listed if isinstance(row, dict)]

    @property
    def classes(self) -> list[Json]:
        return self._list("classes")

    @property
    def patterns(self) -> list[Json]:
        return self._list("netclass_patterns")

    @property
    def assignments(self) -> dict[str, list[str]]:
        rows = (self.project.get("net_settings") or {}).get("netclass_assignments")
        if not isinstance(rows, dict):
            return {}
        return {
            net: [names] if isinstance(names, str) else list(names or [])
            for net, names in cast("dict[str, Any]", rows).items()
        }

    def get(self, name: str) -> Json | None:
        return next((c for c in self.classes if c.get("name") == name), None)

    def rows(self, key: str) -> list[Json]:
        """A list of ``net_settings`` to change in place; it is made when it is missing."""
        settings = self.settings()
        if not isinstance(settings.get(key), list):
            settings[key] = []
        return cast("list[Json]", settings[key])

    def settings(self) -> Json:
        """``net_settings`` to change in place."""
        if not self.project.get("net_settings"):
            self.project["net_settings"] = {"meta": {"version": 4}}
        return cast(Json, self.project["net_settings"])

    def settle_version(self) -> bool:
        """Mark net settings with tuning profiles as version 5; whether that was needed.

        KiCad 10 reads version 4 as KiCad 9 settings and clears every net class's tuning
        profile; it writes version 5 itself, without changing the other keys we write.
        """
        settings = self.project.get("net_settings")
        meta = settings.get("meta") if isinstance(settings, dict) else None
        if not isinstance(meta, dict) or meta.get("version") != 4:
            return False
        if not any(c.get("tuning_profile") for c in self.classes):
            return False
        meta["version"] = 5
        return True

    def assign(self, net: str, name: str) -> tuple[str, str | None, bool]:
        """Put one net in a class: the stored pattern, the class it had, and whether it changed."""
        forms = known_forms(net)
        rows = self.rows("netclass_patterns")
        found = [row for row in rows if isinstance(row, dict) and _text(row) in forms]  # pyright: ignore[reportUnnecessaryIsInstance]
        if not found:
            pattern = exact_pattern(net)
            rows.append({"netclass": name, "pattern": pattern})
            return pattern, None, True
        first, *others = found
        before = cast("str | None", first.get("netclass"))
        first["netclass"] = name
        for row in others:
            rows.remove(row)
        return _text(first), before, before != name or bool(others)

    def require(self, name: str) -> Json:
        found = self.get(name)
        if found is None:
            raise OkmError(
                ErrorKind.NOT_FOUND,
                f"There is no net class {name!r}.",
                what="netclass",
                name=name,
                candidates=[str(c.get("name")) for c in self.classes],
                hint="Create it with create_netclass.",
            )
        return found

    def classes_of(self, net: str) -> list[Json]:
        """The classes that apply to a net, the most important first. Default is left out."""
        names = {
            *self.assignments.get(net, []),
            *(p.get("netclass") for p in self.patterns if pattern_matches(_text(p), net)),
        }
        found = [c for c in self.classes if c.get("name") in names and c.get("name") != DEFAULT]
        return sorted(found, key=lambda c: int(c.get("priority") or 0))

    def effective_name(self, net: str) -> str | None:
        """The classes of a net joined with commas, as KiCad shows them."""
        names = [str(c["name"]) for c in self.classes_of(net)]
        return ",".join(names) or (DEFAULT if self.get(DEFAULT) else None)

    def setting(self, net: str, name: str) -> Size:
        for row in [*self.classes_of(net), self.get(DEFAULT) or {}]:
            value = row.get(name)
            # A clearance of 0 is a real setting; a size of 0 means "not set".
            if (
                isinstance(value, int | float)
                and not isinstance(value, bool)
                and (value > 0 or (value == 0 and name == "clearance"))
            ):
                return Size(float(value), f"netclass:{row.get('name')}")
        return Size(FALLBACK[name], "fallback")


def _text(pattern: Json) -> str:
    return str(pattern.get("pattern") or "")


def pick_size(classes: NetClasses, net: str, name: str, given: float | None) -> Size:
    """The caller's value, or the one that the net's class gives (A-RTE-03)."""
    return Size(given, "explicit") if given is not None else classes.setting(net, name)


def size_source(sizes: Iterable[Size]) -> str:
    """One label for several sizes: the first that the caller did not give."""
    return next((s.source for s in sizes if s.source != "explicit"), "explicit")


# Changing ---------------------------------------------------------------------------------------


@dataclass(frozen=True)
class Edited(Generic[T]):
    """What a change of the net settings did."""

    value: T
    revision: str
    changed: bool
    #: ``live`` when KiCad's open project was changed, ``file`` when the project file was.
    source: str = "file"


async def edit_class(
    ctx: ToolContext,
    path: Path,
    name: str,
    change: Callable[[NetClasses], T],
    expected_revision: str | None = None,
    *,
    cannot: str | None = None,
) -> Edited[T]:
    """Change class ``name``: in KiCad when its PCB editor holds the project, else in the file.

    ``change`` may change only that class. ``cannot`` says why this request cannot go to KiCad's
    API (a setting it does not carry); the open project is then refused as before.
    """
    identity = await ctx.kicad.ipc().identify_board(path.with_suffix(".kicad_pcb"))
    if identity.document is None:
        value, revision, changed = await edit_classes(ctx, path, change, expected_revision)
        return Edited(value, revision, changed)
    from .board.access import LiveBoard
    from .netclasses_live import edit_live, refused

    if cannot is not None:
        raise refused(path, cannot)
    live = LiveBoard(ctx.kicad.ipc(), identity.document, path.with_suffix(".kicad_pcb"))
    value, revision, changed = await edit_live(ctx, live, path, name, change, expected_revision)
    return Edited(value, revision, changed, "live")


async def edit_classes(
    ctx: ToolContext,
    path: Path,
    change: Callable[[NetClasses], T],
    expected_revision: str | None = None,
    *,
    cannot: str | None = None,
) -> tuple[T, str, bool]:
    """Change the net settings of a project file: the result, the revision, and if it changed.

    ``cannot`` says why KiCad's API cannot make the change, for the refusal while KiCad has the
    project open.
    """
    project, data = read_project(path)
    revision = file_revision(data)
    if expected_revision not in (None, revision):
        raise OkmError(
            ErrorKind.CONFLICT,
            f"{path.name} changed since it was read.",
            reason="revision_mismatch",
            paths=[str(path)],
            expected_revision=expected_revision,
            current_revision=revision,
        )
    await refuse_open_project(ctx, path, cannot)
    before = json.dumps(project)
    classes = NetClasses(project)
    value = change(classes)
    if classes.settle_version():
        ctx.warn(
            "net_settings_upgraded",
            "The net settings were marked version 5, as KiCad 10 writes them, so that it keeps "
            "the tuning profile of a net class.",
        )
    if json.dumps(project) == before:
        return value, revision, False
    text = json.dumps(project, indent=2, ensure_ascii=False)
    revision = write_document(
        path,
        (text + "\n" * data.endswith(b"\n")).encode(),
        lock_dir=ctx.settings.lock_dir,
        expected_revision=revision,
        backup=ctx.settings.backup_policy,
    )
    return value, revision, True


async def refuse_open_project(ctx: ToolContext, path: Path, cannot: str | None = None) -> None:
    """KiCad writes the project file when it saves any document of the project."""
    # KiCad 9's board editor locks only the board.
    for suffix in (".kicad_pro", ".kicad_pcb", ".kicad_sch"):
        try:
            check_not_open_in_kicad(path.with_suffix(suffix))
        except OkmError as exc:
            exc.fields["path"] = str(path)
            raise
    identity = await ctx.kicad.ipc().identify_board(path.with_suffix(".kicad_pcb"))
    if identity.document is not None:
        why = f", and {cannot}" if cannot else ""
        raise OkmError(
            ErrorKind.NOT_PERMITTED,
            f"KiCad has the project of {path.name} open, so it cannot be changed on disk{why}.",
            reason="file_open_in_kicad",
            hint=f"Close {path.stem} in KiCad and retry.",
            path=str(path),
        )
