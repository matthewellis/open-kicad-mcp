# SPDX-License-Identifier: Apache-2.0
"""run_editor_action: one allowlisted, view-only KiCad action in the PCB editor (OQ-78)."""

from __future__ import annotations

from typing import Annotated, Any, Literal

from kipy.errors import ApiError
from kipy.proto.common.commands import editor_commands_pb2 as commands
from kipy.proto.common.envelope_pb2 import ApiStatusCode
from pydantic import Field

from open_kicad_mcp.errors import ErrorKind, OkmError
from open_kicad_mcp.kicad import actions
from open_kicad_mcp.kicad.board.access import open_live_board
from open_kicad_mcp.kicad.ipc import IpcTransportError, classify, unavailable
from open_kicad_mcp.server import ToolContext
from open_kicad_mcp.toolsets import ToolInput, ToolOutput


class ActionInput(ToolInput):
    board: Annotated[str, Field(description="The board that KiCad must hold.")]
    action: Annotated[
        str, Field(min_length=1, description="For example common.Control.zoomFitScreen.")
    ]
    timeout_seconds: Annotated[float, Field(ge=1, le=60)] = 10


class ActionOutput(ToolOutput):
    action: str
    kicad_response: str
    outcome: dict[str, Any]


def _uncertain(action: str) -> OkmError:
    return OkmError(
        ErrorKind.OUTCOME_UNCERTAIN,
        f"KiCad may have run {action}, but its reply was lost.",
        operation="run_editor_action",
        reason="reply_lost",
    )


async def run_editor_action(args: ActionInput, ctx: ToolContext) -> ActionOutput:
    # Refused before KiCad is asked anything, so a denied action never reaches it.
    actions.check_action(args.action, None)
    live = await open_live_board(ctx, args.board)
    version = await live.ipc.version()
    actions.check_action(args.action, version.major)
    request = commands.RunAction(action=args.action)
    try:
        reply: Any = await live.ipc.call(
            lambda c: c.send(request, commands.RunActionResponse), args.timeout_seconds
        )
    except IpcTransportError as exc:
        if exc.delivered:
            raise _uncertain(args.action) from exc
        raise unavailable(exc.failure) from exc
    except ApiError as exc:
        if exc.code in (ApiStatusCode.AS_UNHANDLED, ApiStatusCode.AS_UNIMPLEMENTED):
            raise OkmError(
                ErrorKind.UNSUPPORTED_CAPABILITY,
                "This KiCad's API cannot run actions.",
                capability="ipc_run_action",
            ) from exc
        if exc.code in (ApiStatusCode.AS_UNKNOWN, ApiStatusCode.AS_TIMEOUT):
            raise _uncertain(args.action) from exc
        raise unavailable(classify(exc)) from exc
    status = commands.RunActionStatus.Name(reply.status)
    if reply.status == commands.RunActionStatus.RAS_INVALID:
        raise OkmError(
            ErrorKind.INVALID_ARGUMENT,
            f"KiCad {version.full} does not know the action {args.action}.",
            reason="unknown_action",
            field="action",
        )
    if reply.status != commands.RunActionStatus.RAS_OK:
        raise OkmError(
            ErrorKind.WRONG_DOCUMENT,
            "KiCad's PCB editor did not take the action.",
            kicad_response=status,
        )
    verified = args.action in actions.VERIFIED
    state: Literal["complete", "uncertain"] = "complete" if verified else "uncertain"
    if not verified:
        ctx.warn("effect_unverified", "KiCad took the action; its API cannot show the result.")
    return ActionOutput(
        action=args.action,
        kicad_response=status,
        outcome={"status": state, "verified": verified},
    )
