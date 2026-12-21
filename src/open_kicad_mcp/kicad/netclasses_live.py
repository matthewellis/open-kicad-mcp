# SPDX-License-Identifier: Apache-2.0
"""Net classes of a project open in KiCad's PCB editor, changed through its API.

Measured on sandboxed KiCad 10.0.9 (``scripts/probe_netclasses.py``):

- ``SetNetClasses`` in merge mode changes the classes it names and leaves the others alone; a
  class it does not know is created. Fields left out keep their value, so a field cannot be
  cleared. Replace mode rebuilds every class from the message, which drops what the message
  does not carry, so it is never used.
- The message has no field for microvia sizes (``microvia_stack`` is neither applied nor
  reported) or for the schematic line style (never reported, never applied), none for patterns,
  schematic assignments or net colours (``constituents`` assigns nothing), and none for tuning
  profiles themselves. The tuning profile of a class is accepted unchecked.
- Schematic wire and bus widths are in units of 100 nm; colours are RGBA floats.
- KiCad does not write the ``.kicad_pro`` until the board is saved. The save then keeps the
  patterns, assignments, net colours and tuning profiles. ``common.Interactive.undo`` does not
  take a class change back.
- On 10.0.6 every save after ``SetNetClasses`` hung KiCad, so only 10.0.9 and later are used.
"""

from __future__ import annotations

import copy
import json
import re
from collections.abc import Callable
from typing import TYPE_CHECKING, Any, TypeVar

from google.protobuf.empty_pb2 import Empty
from kipy.errors import ApiError
from kipy.proto.common import ApiStatusCode
from kipy.proto.common.commands import project_commands_pb2 as commands
from kipy.proto.common.types import base_types_pb2
from kipy.proto.common.types import project_settings_pb2 as messages

from ..errors import ErrorKind, OkmError
from ..handles import live_revision
from .board.access import LiveBoard
from .ipc import IpcTransportError, outcome_uncertain, unavailable
from .netclasses import Json, NetClasses, read_project

if TYPE_CHECKING:
    from pathlib import Path

    from ..server import ToolContext

T = TypeVar("T")

#: The capability name of a live net-class change.
CAPABILITY = "ipc_netclasses"
#: The first release whose save survives ``SetNetClasses`` (10.0.7 and 10.0.8 were not measured).
FIRST_RELEASE = (10, 0, 9)
#: Class settings the message cannot carry; they are taken from the saved file for display.
NOT_CARRIED = ("microvia_diameter", "microvia_drill", "line_style")
_NO_COLOR = "rgba(0, 0, 0, 0.000)"
#: Board distances: file key -> message field.
_DISTANCES = {
    "clearance": "clearance",
    "track_width": "track_width",
    "diff_pair_width": "diff_pair_track_width",
    "diff_pair_gap": "diff_pair_gap",
    "diff_pair_via_gap": "diff_pair_via_gap",
}
_NM = 1_000_000
#: Schematic widths come in units of 100 nm; the file has whole mils (254 such units).
_SCH_PER_MIL = 254


# Conversions ------------------------------------------------------------------------------------


def _css(color: base_types_pb2.Color) -> str:
    """KiCad's file form of a colour."""
    if color.a == 0:
        return _NO_COLOR
    red, green, blue = (round(c * 255) for c in (color.r, color.g, color.b))
    if color.a >= 1:
        return f"rgb({red}, {green}, {blue})"
    return f"rgba({red}, {green}, {blue}, {color.a:.3f})"


def _color(text: str, into: base_types_pb2.Color) -> None:
    numbers = [float(n) for n in re.findall(r"[\d.]+", text)]
    red, green, blue = [*numbers, 0, 0, 0][:3]
    into.r, into.g, into.b = red / 255, green / 255, blue / 255
    into.a = numbers[3] if len(numbers) > 3 else 1.0


def _mm(nm: int) -> float:
    return round(nm / _NM, 6)


def to_row(message: messages.NetClass) -> Json:
    """A class as KiCad reported it, in the form of the project file."""
    row: Json = {"name": message.name, "priority": message.priority}
    board = message.board
    for key, field in _DISTANCES.items():
        if board.HasField(field):  # pyright: ignore[reportArgumentType]
            row[key] = _mm(getattr(board, field).value_nm)
    if board.HasField("via_stack"):
        stack = board.via_stack
        if stack.drill.diameter.x_nm:
            row["via_drill"] = _mm(stack.drill.diameter.x_nm)
        if stack.copper_layers and stack.copper_layers[0].size.x_nm:
            row["via_diameter"] = _mm(stack.copper_layers[0].size.x_nm)
    if board.HasField("color"):
        row["pcb_color"] = _css(board.color)
    if board.HasField("tuning_profile"):
        row["tuning_profile"] = board.tuning_profile
    sch = message.schematic
    for key in ("wire_width", "bus_width"):
        if sch.HasField(key):  # pyright: ignore[reportArgumentType]
            row[key] = round(getattr(sch, key).value_nm / _SCH_PER_MIL)
    if sch.HasField("color"):
        row["schematic_color"] = _css(sch.color)
    return row


def to_message(row: Json) -> messages.NetClass:
    """The message that sets every carried setting of ``row``; the rest is left out."""
    message = messages.NetClass(name=str(row["name"]), type=messages.NCT_EXPLICIT)
    message.priority = int(row.get("priority") or 0)
    board = message.board
    for key, field in _DISTANCES.items():
        if isinstance(row.get(key), int | float):
            getattr(board, field).value_nm = round(row[key] * _NM)
    if isinstance(row.get("via_drill"), int | float):
        drill = round(row["via_drill"] * _NM)
        board.via_stack.drill.diameter.x_nm = board.via_stack.drill.diameter.y_nm = drill
    if isinstance(row.get("via_diameter"), int | float):
        size = board.via_stack.copper_layers.add()
        size.size.x_nm = size.size.y_nm = round(row["via_diameter"] * _NM)
    if isinstance(row.get("pcb_color"), str):
        _color(row["pcb_color"], board.color)
    if isinstance(row.get("tuning_profile"), str):
        board.tuning_profile = row["tuning_profile"]
    sch = message.schematic
    for key in ("wire_width", "bus_width"):
        if isinstance(row.get(key), int | float):
            getattr(sch, key).value_nm = round(row[key] * _SCH_PER_MIL)
    if isinstance(row.get("schematic_color"), str):
        _color(row["schematic_color"], sch.color)
    return message


def _same(key: str, sent: Any, got: Any) -> bool:
    if key in ("pcb_color", "schematic_color"):
        return (sent or _NO_COLOR) == (got or _NO_COLOR)
    if key == "tuning_profile":
        return (sent or "") == (got or "")
    if isinstance(sent, int | float) and isinstance(got, int | float):
        return abs(sent - got) < 1e-6
    return sent == got


# Talking to KiCad --------------------------------------------------------------------------------


async def _read(live: LiveBoard) -> list[messages.NetClass]:
    try:
        reply = await live.ipc.read(
            lambda c: c.send(commands.GetNetClasses(), commands.NetClassesResponse)
        )
    except (ApiError, IpcTransportError) as exc:
        raise live.failure(exc, CAPABILITY) from exc
    return list(reply.net_classes)


async def _send(live: LiveBoard, row: messages.NetClass) -> None:
    command = commands.SetNetClasses(merge_mode=base_types_pb2.MMM_MERGE)
    command.net_classes.append(row)
    try:
        await live.ipc.call(lambda c: c.send(command, Empty))
    except IpcTransportError as exc:
        if exc.delivered:
            raise outcome_uncertain("set_netclasses", "reply_lost") from exc
        raise unavailable(exc.failure) from exc
    except ApiError as exc:
        if exc.code in (ApiStatusCode.AS_UNKNOWN, ApiStatusCode.AS_TIMEOUT):
            raise outcome_uncertain("set_netclasses", "reply_lost") from exc
        raise live.failure(exc, CAPABILITY) from exc


def _rows(found: list[messages.NetClass], saved: NetClasses) -> list[Json]:
    """KiCad's classes in file form, with the settings it does not report from the file."""
    rows: list[Json] = []
    for message in found:
        row = to_row(message)
        stored = saved.get(row["name"]) or {}
        row |= {key: stored[key] for key in NOT_CARRIED if key in stored}
        rows.append(row)
    return rows


def _revision(rows: list[Json]) -> str:
    return live_revision(json.dumps(rows, sort_keys=True).encode())


# The gate ---------------------------------------------------------------------------------------


def refused(path: Path, why: str, **fields: Any) -> OkmError:
    """The refusal of a change that cannot be made in the open project."""
    return OkmError(
        ErrorKind.NOT_PERMITTED,
        f"KiCad has the project of {path.name} open, so it cannot be changed on disk, and {why}.",
        reason="file_open_in_kicad",
        hint=f"Close {path.stem} in KiCad and retry.",
        path=str(path),
        **fields,
    )


async def require_release(live: LiveBoard, path: Path) -> None:
    """Refuse a KiCad older than the first release whose save survives ``SetNetClasses``."""
    found = await live.version()
    if found is not None and tuple(found) >= FIRST_RELEASE:
        return
    wanted = ".".join(map(str, FIRST_RELEASE))
    raise refused(
        path,
        f"only KiCad {wanted} or later can change net classes in an open project",
        capability=CAPABILITY,
        required_version=wanted,
        detected=".".join(map(str, found)) if found else "unknown",
    )


# Editing ----------------------------------------------------------------------------------------


async def edit_live(
    ctx: ToolContext,
    live: LiveBoard,
    path: Path,
    name: str,
    change: Callable[[NetClasses], T],
    expected_revision: str | None,
) -> tuple[T, str, bool]:
    """Change class ``name`` in the open project, then read it back.

    ``change`` sees KiCad's classes in file form, with the file's patterns and tuning profiles,
    and may change only class ``name``. The result, the live revision and whether it changed.
    """
    await require_release(live, path)
    project = read_project(path)[0]
    rows = _rows(await _read(live), NetClasses(project))
    revision = _revision(rows)
    if expected_revision not in (None, revision):
        raise OkmError(
            ErrorKind.CONFLICT,
            f"The net classes of {path.name} in KiCad changed since they were read.",
            reason="revision_mismatch",
            paths=[str(path)],
            expected_revision=expected_revision,
            current_revision=revision,
        )
    working = copy.deepcopy(project)
    settings = working.get("net_settings")
    if not isinstance(settings, dict):
        settings = working["net_settings"] = {}
    settings["classes"] = copy.deepcopy(rows)
    before = copy.deepcopy(working)
    classes = NetClasses(working)
    value = change(classes)
    target = classes.get(name)
    untouched = {**working, "net_settings": {**settings, "classes": None}}
    others = [r for r in classes.classes if r.get("name") != name]
    if (
        untouched != {**before, "net_settings": {**before["net_settings"], "classes": None}}
        or others != [r for r in rows if r.get("name") != name]
        or target is None
    ):
        # A change the API cannot carry: the tool should have refused it before.
        raise refused(path, "KiCad's API can only change one net class's settings")
    old = next((r for r in rows if r.get("name") == name), None)
    keys = [
        k
        for k in target
        if k not in NOT_CARRIED and (old is None or not _same(k, target[k], old.get(k)))
    ]
    if old is not None and not keys:
        return value, revision, False
    await _send(live, to_message(target))
    after = _rows(await _read(live), NetClasses(project))
    got = next((r for r in after if r.get("name") == name), None)
    wrong = [
        f"{k}: sent {target.get(k)!r}, KiCad has {(got or {}).get(k)!r}"
        for k in keys
        if got is None or not _same(k, target.get(k), got.get(k))
    ]
    if wrong:
        raise OkmError(
            ErrorKind.READBACK_MISMATCH,
            f"KiCad's net class {name} does not match the request: {wrong[0]}. The change may "
            "be partly made in KiCad.",
            operation="set_netclasses",
            details=wrong,
            hint=f"Check the net class in KiCad's Board Setup before saving {path.stem}.",
        )
    ctx.warn(
        "project_unsaved_in_kicad",
        f"The change is in KiCad's open project; {path.name} gets it when the board is saved "
        "in KiCad.",
    )
    ctx.warn(
        "netclass_change_not_undoable",
        "KiCad's Undo does not take a net class change back; change it again or use Board Setup.",
    )
    return value, _revision(after), True
