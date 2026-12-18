# SPDX-License-Identifier: Apache-2.0
"""A board in a pretend KiCad, for the failures that a real KiCad does not produce on demand."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest
from google.protobuf.message import Message
from kipy.board import Board
from kipy.errors import ApiError
from kipy.proto.common import ApiRequest
from kipy.proto.common.commands import editor_commands_pb2 as commands
from kipy.proto.common.types import ItemRequestStatus

from open_kicad_mcp.kicad.ipc import IpcTransportError, KiCadIpc, SeenLiveLatch, resolve_endpoint
from open_kicad_mcp.kicad.sandbox import KiCadSandbox
from open_kicad_mcp.kicad_access import KiCadAccess
from open_kicad_mcp.server import ToolContext
from open_kicad_mcp.settings import Settings

from .test_ipc import FakeKiCad


def context(root: Path) -> ToolContext:
    """Enough of a tool context for the board module."""
    settings = Settings(allowed_roots=(root,), data_dir=root / "data", ipc_timeout_s=30)
    warnings: list[str] = []

    def warn(code: str, message: str) -> None:
        warnings.append(code)

    fields = {"settings": settings, "kicad": KiCadAccess(settings), "warnings": warnings}
    return cast(ToolContext, SimpleNamespace(**fields, warn=warn))


def serve_board(
    fake: FakeKiCad,
    monkeypatch: pytest.MonkeyPatch,
    text: str,
    item_code: commands.ItemStatusCode.ValueType = commands.ItemStatusCode.ISC_OK,
) -> None:
    """Make ``fake`` hold ``text`` as its board and answer item changes with ``item_code``."""
    monkeypatch.setenv("KICAD_API_SOCKET", f"ipc://{fake.path}")

    def snapshot(_: Message) -> Message:
        return commands.SavedDocumentResponse(contents=text)

    def changing(
        request_type: Callable[[], Any], reply_type: Callable[[], Any], results: str
    ) -> Callable[[Message], Message]:
        def answer(request: Message) -> Message:
            asked, reply = request_type(), reply_type()
            cast(ApiRequest, request).message.Unpack(asked)
            reply.status = ItemRequestStatus.IRS_OK
            for i in range(len(asked.items)):
                # Only the last item fails, so one good item must not hide it.
                status = getattr(reply, results).add().status
                last = i == len(asked.items) - 1
                status.code = item_code if last else commands.ItemStatusCode.ISC_OK
                status.error_message = "no overlap with the board" if last else ""
            return reply

        return answer

    fake.handlers["SaveDocumentToString"] = snapshot
    fake.handlers["CreateItems"] = changing(
        commands.CreateItems, commands.CreateItemsResponse, "created_items"
    )
    fake.handlers["UpdateItems"] = changing(
        commands.UpdateItems, commands.UpdateItemsResponse, "updated_items"
    )


@pytest.fixture
async def live_board(kicad_sandbox: KiCadSandbox) -> Path:
    """The board open in a private KiCad that has finished starting."""
    ipc = KiCadIpc(resolve_endpoint(), latch=SeenLiveLatch())
    # macOS runs an idle KiCad window at low priority, which a busy machine can starve for minutes.
    assert (await ipc.ping(180)).responsive
    # KiCad answers before its editor has opened the board, so wait until the board can be read.
    last: object = None
    for _ in range(150):
        identity = await ipc.identify_board(kicad_sandbox.board)
        last = identity
        if identity.document is not None:
            specifier = identity.document.specifier
            try:
                await ipc.read(lambda c, spec=specifier: Board(c, spec).get_as_string())
                break
            except (ApiError, IpcTransportError) as exc:
                last = exc
        await asyncio.sleep(0.2)
    else:
        pytest.fail(f"KiCad did not open the board: {last}")
    await ipc.close()
    return kicad_sandbox.board
