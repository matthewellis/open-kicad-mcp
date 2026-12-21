# SPDX-License-Identifier: Apache-2.0
"""KiCad tool actions that act on chosen items of an open board (docs/decision-log.md, P3).

Some board changes have no API message, only a tool action in the editor that works on the
selection: rebuilding tuning patterns (``pcbnew.Generator.regenerateSelected``) and filling some
zones (``pcbnew.ZoneFiller.zoneFill``). :func:`run_on_items` selects exactly the given items, runs
the action and gives the user back the selection they had. These actions edit the board, so they
are never offered through ``run_editor_action`` (OQ-78, view only); only the tools that need them
run them.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from typing import Any

from kipy.errors import ApiError
from kipy.proto.common import ApiStatusCode
from kipy.proto.common.commands import editor_commands_pb2 as commands

from ...errors import ErrorKind, OkmError
from ..editor import change_selection, selection
from ..ipc import IpcTransportError, outcome_uncertain, unavailable
from .access import LiveBoard

REGENERATE_SELECTED = "pcbnew.Generator.regenerateSelected"
ZONE_FILL = "pcbnew.ZoneFiller.zoneFill"
#: The first KiCad major on which these actions were measured to work over the API.
FIRST_MAJOR = 10
CAPABILITY = "ipc_run_action"


async def require_measured(live: LiveBoard, what: str) -> None:
    """Refuse a KiCad older than the one the actions were measured on."""
    found = await live.version()
    if found is None or found[0] < FIRST_MAJOR:
        shown = ".".join(map(str, found)) if found else "unknown"
        raise OkmError(
            ErrorKind.UNSUPPORTED_CAPABILITY,
            f"Only KiCad {FIRST_MAJOR} can {what} on an open board through its API.",
            capability=CAPABILITY,
            required_version=str(FIRST_MAJOR),
            detected=shown,
            hint=f"Close {live.path.name} in KiCad and retry, so that the file is changed instead.",
        )


async def run_on_items(
    live: LiveBoard,
    kiids: Sequence[str],
    action: str,
    *,
    operation: str,
    warn: Callable[[str, str], None],
    timeout_s: float = 120,
) -> None:
    """Select ``kiids``, run ``action`` on them, then put the user's selection back.

    Raises ``unsupported_capability`` when KiCad does not select them all or does not take the
    action, and ``outcome_uncertain`` when the reply to the action is lost. The selection is
    restored in every case; when it cannot be, a warning says so.
    """
    saved = await _saved_selection(live, warn)
    try:
        await _select_only(live, kiids)
        await _run(live, action, operation, timeout_s)
    finally:
        await _restore(live, saved, warn)
    # KiCad answers once the action is done, but a fill may keep it busy a little longer.
    if not (await live.ipc.ping(timeout_s)).responsive:
        raise outcome_uncertain(operation, "action_timeout")


async def _saved_selection(live: LiveBoard, warn: Callable[[str, str], None]) -> list[str] | None:
    try:
        found = await selection(live.ipc, live.document)
    except OkmError:
        warn(
            "selection_not_restored",
            "KiCad's selection could not be read, so it is left cleared afterwards.",
        )
        return None
    kept = [s.kiid for s in found if s.kiid]
    if len(kept) != len(found):
        warn(
            "selection_not_restored",
            "Some selected items have no id (fields), so they are not selected again afterwards.",
        )
    return kept


async def _select_only(live: LiveBoard, kiids: Sequence[str]) -> None:
    await change_selection(live.ipc, live.document, "clear", ())
    request = commands.AddToSelection()
    request.header.document.CopyFrom(live.document.specifier)
    for kiid in kiids:
        request.items.add().value = kiid
    try:
        reply: Any = await live.ipc.call(lambda c: c.send(request, commands.SelectionResponse), 30)
    except ApiError as exc:
        raise live.failure(exc, CAPABILITY) from exc
    except IpcTransportError as exc:
        raise unavailable(exc.failure) from exc
    if len(reply.items) != len(kiids):
        raise OkmError(
            ErrorKind.UNSUPPORTED_CAPABILITY,
            f"KiCad selected {len(reply.items)} of the {len(kiids)} items, so nothing was run.",
            capability=CAPABILITY,
            selected=len(reply.items),
            wanted=len(kiids),
        )


async def _run(live: LiveBoard, action: str, operation: str, timeout_s: float) -> None:
    request = commands.RunAction(action=action)
    try:
        reply: Any = await live.ipc.call(
            lambda c: c.send(request, commands.RunActionResponse), timeout_s
        )
    except IpcTransportError as exc:
        if exc.delivered:
            raise outcome_uncertain(operation, "reply_lost") from exc
        raise unavailable(exc.failure) from exc
    except ApiError as exc:
        if exc.code in (ApiStatusCode.AS_UNKNOWN, ApiStatusCode.AS_TIMEOUT):
            raise outcome_uncertain(operation, "reply_lost") from exc
        raise live.failure(exc, CAPABILITY) from exc
    if reply.status != commands.RunActionStatus.RAS_OK:
        raise OkmError(
            ErrorKind.UNSUPPORTED_CAPABILITY,
            f"This KiCad did not take the action {action}.",
            capability=CAPABILITY,
            action=action,
            kicad_response=commands.RunActionStatus.Name(reply.status),
        )


async def _restore(
    live: LiveBoard, saved: list[str] | None, warn: Callable[[str, str], None]
) -> None:
    try:
        await change_selection(live.ipc, live.document, "replace", saved or ())
    except OkmError:
        warn("selection_not_restored", "KiCad's earlier selection could not be restored.")
