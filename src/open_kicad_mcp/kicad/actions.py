# SPDX-License-Identifier: Apache-2.0
"""Which KiCad tool actions run_editor_action may ask for (OQ-78: view-only, owner ruling).

Only actions that change the view run. The names are in KiCad 9.0.6 and 10.0.6 (read from the
installed programs). ``OKM_RUN_ACTION_ALLOWLIST`` may narrow or re-pick from :data:`VIEW_ONLY`, but
it is read from the server's own environment only, never from a config file in a project folder,
and nothing outside :data:`VIEW_ONLY` can be allowed: no setting turns on an action that edits,
saves, closes or opens a dialog.
"""

from __future__ import annotations

import os
from collections.abc import Mapping

from open_kicad_mcp.errors import ErrorKind, OkmError

ALLOWLIST_VARIABLE = "OKM_RUN_ACTION_ALLOWLIST"

#: Every action that may ever run, with the first KiCad major version that has it.
VIEW_ONLY: dict[str, int] = {
    **dict.fromkeys(
        (
            "common.Control.zoomFitScreen",
            "common.Control.zoomFitObjects",
            "common.Control.zoomFitSelection",
            "common.Control.zoomIn",
            "common.Control.zoomOut",
            "common.Control.zoomInCenter",
            "common.Control.zoomOutCenter",
            "common.Control.zoomCenter",
            "common.Control.zoomRedraw",
            "common.Control.centerSelection",
            "pcbnew.Control.showRatsnest",
            "pcbnew.Control.ratsnestLineMode",
            "pcbnew.Control.flipBoard",
            "pcbnew.EditorControl.highlightNetSelection",
            "pcbnew.EditorControl.clearHighlight",
            "pcbnew.EditorControl.toggleLastNetHighlight",
        ),
        9,
    ),
}

#: The spec's list: zoom, refresh, ratsnest, net highlight and view flip.
DEFAULT_ALLOWLIST = (
    "common.Control.zoomFitScreen",
    "common.Control.zoomIn",
    "common.Control.zoomOut",
    "common.Control.zoomRedraw",
    "pcbnew.Control.showRatsnest",
    "pcbnew.EditorControl.highlightNetSelection",
    "pcbnew.EditorControl.clearHighlight",
    "pcbnew.Control.flipBoard",
)

#: Words of actions that change, save, close or open something. Refused whatever is configured.
DENIED_WORDS = (
    "delete", "cleanup", "fill", "route", "save", "revert", "undo", "redo", "import", "export",
    "plugin", "quit", "close", "open", "dialog", "remove", "paste", "cut", "copy", "duplicate",
    "properties", "edit.", "interactive", "place", "new", "print", "plot", "update", "repair",
    "annotate", "swap", "setup", "preferences", "move", "rotate", "drag", "lock", "group",
)  # fmt: skip

#: Actions whose effect the server can confirm. KiCad's API cannot read the view back.
VERIFIED: frozenset[str] = frozenset()


def allowlist(env: Mapping[str, str] | None = None) -> tuple[str, ...]:
    """The configured entries, or the default. An entry ending in ``*`` is a prefix."""
    raw = (os.environ if env is None else env).get(ALLOWLIST_VARIABLE, "")
    entries = tuple(e.strip() for e in raw.split(",") if e.strip())
    return entries or DEFAULT_ALLOWLIST


def check_action(action: str, major: int | None, env: Mapping[str, str] | None = None) -> None:
    """Refuse an action that is denied, not allowlisted, or unknown to this KiCad."""
    lowered = action.split(".", 1)[-1].lower()  # not the editor's name: "pcbnew" holds "new"
    denied = next((w for w in DENIED_WORDS if w in lowered), None)
    if denied or action not in VIEW_ONLY:
        raise OkmError(
            ErrorKind.NOT_PERMITTED,
            f"{action} is not a view-only action, so it never runs, whatever is configured.",
            reason="action_denied",
            action=action,
        )
    entries = allowlist(env)
    if not any(action == e or (e.endswith("*") and action.startswith(e[:-1])) for e in entries):
        raise OkmError(
            ErrorKind.NOT_PERMITTED,
            f"{action} is not in the allowlist.",
            reason="action_not_allowlisted",
            action=action,
            allowlist=list(entries),
            hint=f"The server's {ALLOWLIST_VARIABLE} can pick other view-only actions.",
        )
    if major is not None and major < VIEW_ONLY[action]:
        raise OkmError(
            ErrorKind.INVALID_ARGUMENT,
            f"KiCad {major} has no action {action}.",
            reason="unknown_action",
            field="action",
        )
