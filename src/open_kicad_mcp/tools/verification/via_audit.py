# SPDX-License-Identifier: Apache-2.0
"""``audit_via_nets``: vias that changed against an earlier version of the board (A-VER-13)."""

from __future__ import annotations

import asyncio
import os
import subprocess
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from pydantic import Field

from open_kicad_mcp.errors import ErrorKind, OkmError
from open_kicad_mcp.handles import file_revision
from open_kicad_mcp.kicad.board import BoardDoc, board_path, item_id
from open_kicad_mcp.kicad.board.items import point_of
from open_kicad_mcp.kicad.board.schemas import BoardPath
from open_kicad_mcp.kicad.git import Git
from open_kicad_mcp.kicad.live_copy import board_for_check
from open_kicad_mcp.kicad.sexpr import read_bytes
from open_kicad_mcp.server import ToolContext
from open_kicad_mcp.toolsets import Record, ToolInput, ToolOutput

from .common import Point
from .drc import CheckedSource

GIT_TIMEOUT_S = 60
_NO_NET = "<no net>"


class AuditViaNetsInput(ToolInput):
    board: BoardPath
    reference: str = Field(
        description="An earlier .kicad_pcb file, or a git revision of this board, such as HEAD."
    )


class ViaRecord(Record):
    uuid: str | None
    position: Point
    start_layer: str
    end_layer: str
    net: str | None


class NetChange(Record):
    uuid: str | None
    position: Point
    start_layer: str
    end_layer: str
    reference_net: str | None
    board_net: str | None
    matched_by: Literal["uuid", "position"]


class AuditViaNetsOutput(ToolOutput):
    reference: str
    vias_reference: int
    vias_board: int
    vias_compared: int
    net_changed_count: int
    net_changed: list[NetChange]
    net_transitions: dict[str, int]
    moved_count: int
    moved: list[dict[str, Any]] = Field(description="uuid, net, from and to.")
    added_count: int
    added: list[ViaRecord]
    removed_count: int
    removed: list[ViaRecord]
    summary: str
    checked_source: CheckedSource = Field(
        "saved_file",
        description="live_copy: a copy of the board open in KiCad, unsaved changes included.",
    )


@dataclass(frozen=True)
class _Via:
    uuid: str | None
    at: tuple[float, float]
    start: str
    end: str
    net: str | None

    @property
    def place(self) -> tuple[float, float, str, str]:
        return (*self.at, self.start, self.end)

    def record(self) -> ViaRecord:
        return ViaRecord(
            uuid=self.uuid,
            position=_point(self.at),
            start_layer=self.start,
            end_layer=self.end,
            net=self.net,
        )


def _point(at: tuple[float, float]) -> Point:
    return Point(x=at[0], y=at[1])


def _vias(data: bytes, name: str) -> list[_Via]:
    try:
        board = BoardDoc.parse(data, file_revision, path=name)
    except OkmError as exc:
        raise OkmError(
            ErrorKind.INVALID_ARGUMENT,
            f"{name} is not a readable KiCad board: {exc.message}",
            reason="not_a_board",
        ) from exc
    found: list[_Via] = []
    for node in board.root.find_all("via"):
        layers = node.find("layers")
        names = [a.value for a in layers.atoms()] if layers is not None else []
        ends = (names[0], names[-1]) if names else ("F.Cu", "B.Cu")
        x, y = point_of(node, "at")
        at = round(x, 6), round(y, 6)
        found.append(_Via(item_id(node), at, *ends, board.net_of(node)))
    return found


# Git ------------------------------------------------------------------------------------------


async def _git(folder: Path, *args: str) -> tuple[int, bytes]:
    try:
        return await asyncio.to_thread(Git(folder).read, *args, timeout_s=GIT_TIMEOUT_S)
    except FileNotFoundError as exc:
        raise OkmError(
            ErrorKind.EXTERNAL_TOOL_FAILED,
            "git was not found.",
            reason="git_not_found",
            tool="git",
            hint="Install git, or give an earlier board file as the reference.",
        ) from exc
    except subprocess.TimeoutExpired as exc:
        raise OkmError(
            ErrorKind.EXTERNAL_TOOL_FAILED, "git did not finish.", reason="timeout", tool="git"
        ) from exc


def _bad(message: str, reason: str) -> OkmError:
    return OkmError(ErrorKind.INVALID_ARGUMENT, message, field="reference", reason=reason)


async def _from_git(board: Path, revision: str) -> tuple[bytes, str]:
    """The board as it was in one commit, read from git's own storage."""
    code, top = await _git(board.parent, "rev-parse", "--show-toplevel")
    if code:
        message = f"{revision!r} is no .kicad_pcb file, and the board is not in a git repository."
        raise _bad(message, "not_a_git_repository")
    commit = f"{revision}^{{commit}}"
    code, sha = await _git(
        board.parent, "rev-parse", "--verify", "--quiet", "--end-of-options", commit
    )
    if code:
        raise _bad(f"Git knows no commit {revision!r} here.", "unknown_revision")
    commit = sha.decode().strip().splitlines()[-1]
    path = board.relative_to(Path(os.fsdecode(top.rstrip(b"\r\n"))).resolve()).as_posix()
    code, data = await _git(board.parent, "cat-file", "blob", f"{commit}:{path}")
    if code:
        raise _bad(f"{path} is not part of {revision}.", "not_in_revision")
    return data, f"git:{revision} ({commit})"


# Comparing ------------------------------------------------------------------------------------


def _match(
    old: list[_Via], new: list[_Via]
) -> tuple[list[tuple[_Via, _Via, Literal["uuid", "position"]]], list[_Via], list[_Via]]:
    """Pairs by UUID, then by exact place; and what is left over on both sides."""
    pairs: list[tuple[_Via, _Via, Literal["uuid", "position"]]] = []
    keys: list[tuple[Literal["uuid", "position"], Callable[[_Via], object]]] = [
        ("uuid", lambda v: v.uuid),
        ("position", lambda v: v.place),
    ]
    for how, key in keys:
        waiting: dict[object, list[_Via]] = {}
        for via in old:
            if key(via) is not None:
                waiting.setdefault(key(via), []).append(via)
        rest: list[_Via] = []
        for via in new:
            if found := waiting.get(key(via)):
                pairs.append((found.pop(0), via, how))
            else:
                rest.append(via)
        matched = {id(a) for a, _, _ in pairs}
        old, new = [v for v in old if id(v) not in matched], rest
    return pairs, old, new


async def audit_via_nets(args: AuditViaNetsInput, ctx: ToolContext) -> AuditViaNetsOutput:
    path = board_path(ctx, args.board)
    wanted = args.reference.strip()
    if not wanted or wanted.startswith("-"):
        raise _bad("The reference is empty or starts with '-'.", "bad_reference")
    if wanted.endswith(".kicad_pcb"):
        file = board_path(ctx, wanted)
        data, label = read_bytes(file), str(file)
    else:
        data, label = await _from_git(path, wanted)
    old = _vias(data, label)
    async with board_for_check(ctx, path) as source:
        new = _vias(read_bytes(source.board), path.name)
    source.warn(ctx)
    pairs, removed, added = _match(old, new)
    changed = [
        NetChange(
            uuid=b.uuid,
            position=_point(b.at),
            start_layer=b.start,
            end_layer=b.end,
            reference_net=a.net,
            board_net=b.net,
            matched_by=how,
        )
        for a, b, how in pairs
        if a.net != b.net
    ]
    moved = [
        {
            "uuid": b.uuid,
            "net": b.net,
            "from": _point(a.at).model_dump(),
            "to": _point(b.at).model_dump(),
        }
        for a, b, _ in pairs
        if a.at != b.at
    ]
    steps = Counter(f"{c.reference_net or _NO_NET} -> {c.board_net or _NO_NET}" for c in changed)
    summary = (
        f"{len(pairs)} vias compared: {len(changed)} on another net, {len(moved)} moved, "
        f"{len(added)} added, {len(removed)} removed."
    )
    return AuditViaNetsOutput(
        reference=label,
        vias_reference=len(old),
        vias_board=len(new),
        vias_compared=len(pairs),
        net_changed_count=len(changed),
        net_changed=changed,
        net_transitions=dict(sorted(steps.items())),
        moved_count=len(moved),
        moved=moved,
        added_count=len(added),
        added=[v.record() for v in added],
        removed_count=len(removed),
        removed=[v.record() for v in removed],
        summary=summary,
        checked_source=source.source,
    )
