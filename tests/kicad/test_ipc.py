# SPDX-License-Identifier: Apache-2.0
from __future__ import annotations

import asyncio
import contextlib
import os
import socket
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Iterator
from pathlib import Path

import pynng
import pytest
from google.protobuf.empty_pb2 import Empty
from google.protobuf.message import Message
from kipy.board import Board
from kipy.board_types import BoardSegment
from kipy.errors import ApiError
from kipy.geometry import Vector2
from kipy.proto.board.board_types_pb2 import BoardLayer
from kipy.proto.common import ApiRequest, ApiResponse, ApiStatusCode
from kipy.proto.common.commands import editor_commands_pb2
from kipy.proto.common.types import DocumentType

from open_kicad_mcp.errors import ErrorKind, OkmError
from open_kicad_mcp.kicad import ipc as ipc_module
from open_kicad_mcp.kicad.capabilities import CapabilityView
from open_kicad_mcp.kicad.discovery import ProgramLocation
from open_kicad_mcp.kicad.ipc import (
    Endpoint,
    KiCadIpc,
    SeenLiveLatch,
    redact_endpoint,
    resolve_endpoint,
)
from open_kicad_mcp.kicad.sandbox import KiCadSandbox, macos_profile
from tests.helpers import Listener

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="uses Unix sockets")


LOST = object()
Handler = Callable[[Message], "Message | int | object"]


class FakeKiCad:
    """Answers the IPC protocol. A handler returns a reply, a status code, or ``LOST``."""

    def __init__(self, path: Path, board: Path) -> None:
        self.path, self.board = path, board
        self.log: list[str] = []
        self.handlers: dict[str, Handler] = {}
        #: When set, KiCad's session token: a request with another token is refused unhandled.
        self.token = ""
        self._socket = pynng.Rep0(listen=f"ipc://{path}", recv_timeout=100)
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._serve, daemon=True)
        self._thread.start()

    def _default(self, name: str) -> Message | int:
        if name == "Ping":
            return Empty()
        if name == "GetOpenDocuments":
            reply = editor_commands_pb2.GetOpenDocumentsResponse()
            document = reply.documents.add()
            document.type = DocumentType.DOCTYPE_PCB
            document.board_filename = self.board.name
            document.project.path = str(self.board.parent)
            return reply
        if name == "BeginCommit":
            reply = editor_commands_pb2.BeginCommitResponse()
            reply.id.value = "c1"
            return reply
        if name == "EndCommit":
            return editor_commands_pb2.EndCommitResponse()
        return ApiStatusCode.AS_UNHANDLED

    def _serve(self) -> None:
        while not self._stop.is_set():
            try:
                data = self._socket.recv()
            except pynng.exceptions.Timeout:
                continue
            except pynng.exceptions.NNGException:
                return
            request = ApiRequest()
            request.ParseFromString(data)
            name = request.message.TypeName().rsplit(".", 1)[-1]
            entry = name
            if name == "EndCommit":
                end = editor_commands_pb2.EndCommit()
                request.message.Unpack(end)
                entry = "Commit" if end.action == 1 else "Drop"
            if self.token and request.header.kicad_token not in ("", self.token):
                self.log.append(f"Mismatch {entry}")
                reply = ApiResponse()
                reply.status.status = ApiStatusCode.AS_TOKEN_MISMATCH
                reply.status.error_message = "the provided kicad_token did not match"
                self._socket.send(reply.SerializeToString())
                continue
            self.log.append(entry)
            handler = self.handlers.get(entry)
            answer = handler(request) if handler else self._default(name)
            if answer is LOST:
                continue
            reply = ApiResponse()
            reply.header.kicad_token = self.token
            if isinstance(answer, Message):
                reply.status.status = ApiStatusCode.AS_OK
                reply.message.Pack(answer)
            else:
                reply.status.status = answer  # type: ignore[assignment]
                reply.status.error_message = "refused"
            self._socket.send(reply.SerializeToString())

    def close(self) -> None:
        self._stop.set()
        self._thread.join(2)
        self._socket.close()


@pytest.fixture
def fake(short_dir: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[FakeKiCad]:
    board = short_dir / "B.kicad_pcb"
    board.write_text("x")
    server = FakeKiCad(short_dir / "s", board)
    monkeypatch.setenv("OKM_SANDBOX_SOCKETS", str(server.path))
    yield server
    server.close()


def client(path: Path, token: str | None = None, **options: float) -> KiCadIpc:
    endpoint = Endpoint(str(path), "environment", None, str(path))
    return KiCadIpc(endpoint, token=token, latch=SeenLiveLatch(), **options)  # type: ignore[arg-type]


# --- Endpoints and the sandbox -------------------------------------------------------------


async def test_scn_x_008_foreign_socket_is_refused_without_connecting(
    short_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    listener = Listener(short_dir / "foreign")
    monkeypatch.setenv("OKM_SANDBOX_SOCKETS", str(short_dir / "harness"))
    monkeypatch.setenv("KICAD_API_SOCKET", f"ipc://{listener.path}")
    with pytest.raises(OkmError) as caught:
        resolve_endpoint()
    assert caught.value.kind is ErrorKind.NOT_PERMITTED
    assert caught.value.reason == "socket_not_in_sandbox"
    with pytest.raises(OkmError) as caught:
        await client(listener.path).ping()
    assert caught.value.reason == "socket_not_in_sandbox"
    # A caller's own mapping cannot switch the sandbox off.
    with pytest.raises(OkmError):
        resolve_endpoint(env={"OKM_TEST_SANDBOX": "0", "KICAD_API_SOCKET": str(listener.path)})
    await asyncio.sleep(0.1)
    assert listener.connections == []
    listener.close()


def test_default_socket_is_refused_even_when_listed(monkeypatch: pytest.MonkeyPatch) -> None:
    default = ipc_module.default_socket_paths({})[0]
    monkeypatch.setenv("OKM_SANDBOX_SOCKETS", default)
    with pytest.raises(OkmError):
        ipc_module.check_sandbox(default)
    assert resolve_endpoint().origin == "unresolved"


def test_resolution_order_and_no_connection(
    short_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("OKM_TEST_SANDBOX", "0")
    listener = Listener(short_dir / "default")
    defaults = [str(short_dir / "none"), str(listener.path)]
    env = {"OKM_IPC_ENDPOINT": "/a", "KICAD_API_SOCKET": "ipc:///c"}
    assert resolve_endpoint("/b", env=env).path == "/a"
    del env["OKM_IPC_ENDPOINT"]
    found = resolve_endpoint("/b", config_path="cfg", env=env)
    assert (found.path, found.origin, found.origin_path) == ("/b", "config_file", "cfg")
    assert resolve_endpoint(env=env).path == "/c"
    found = resolve_endpoint(env={}, default_paths=defaults)
    assert (found.path, found.origin) == (str(listener.path), "detected")
    (short_dir / "file").write_text("not a socket")
    assert not resolve_endpoint(env={}, default_paths=[str(short_dir / "file")]).configured
    time.sleep(0.1)
    assert listener.connections == []
    listener.close()


def test_unsupported_scheme() -> None:
    with pytest.raises(OkmError) as caught:
        resolve_endpoint("tcp://host:1", env={})
    assert caught.value.kind is ErrorKind.INVALID_CONFIGURATION


def test_redaction() -> None:
    assert redact_endpoint("ipc://user:pw@/home/u/x.sock?t=1", "/home/u") == "ipc://~/x.sock"
    assert redact_endpoint("ipc:///home/user2/x", "/home/u") == "ipc:///home/user2/x"


# --- Liveness ------------------------------------------------------------------------------


async def test_no_listener_and_not_configured(
    short_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    stale = short_dir / "stale"
    dead = socket.socket(socket.AF_UNIX)
    dead.bind(str(stale))
    dead.close()
    monkeypatch.setenv("OKM_SANDBOX_SOCKETS", f"{stale},{short_dir / 'none'}")
    for path in (stale, short_dir / "none"):
        result = await client(path).ping()
        assert result.ipc_failure
        assert result.ipc_failure.kind == "no_listener"
    result = await KiCadIpc(Endpoint(None, "unresolved")).ping()
    assert result.ipc_failure
    assert result.ipc_failure.kind == "not_configured"


async def test_scn_prj_031_listener_that_never_speaks(
    short_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    listener = Listener(short_dir / "mute")
    monkeypatch.setenv("OKM_SANDBOX_SOCKETS", str(listener.path))
    ipc = client(listener.path)
    started = time.monotonic()
    result = await ipc.ping()
    assert time.monotonic() - started < 3
    assert result.timed_out
    assert result.ipc_failure is None
    result = await ipc.ping(15)
    assert result.ipc_failure
    assert result.ipc_failure.kind == "handshake_failed"
    assert not result.timed_out
    listener.close()


async def test_ping_waits_while_kicad_starts(fake: FakeKiCad) -> None:
    answers = iter([ApiStatusCode.AS_NOT_READY, ApiStatusCode.AS_NOT_READY])
    fake.handlers["Ping"] = lambda _: next(answers, Empty())
    assert (await client(fake.path).ping()).responsive
    assert fake.log.count("Ping") == 3


async def test_requests_are_serialised(fake: FakeKiCad) -> None:
    ipc, other = client(fake.path), client(fake.path)
    active, peak = 0, 0

    def work(_: object) -> None:
        nonlocal active, peak
        active += 1
        peak = max(peak, active)
        time.sleep(0.02)
        active -= 1

    await asyncio.gather(*(c.call(work) for c in (ipc, other) * 4))
    assert peak == 1


async def test_a_read_waits_for_a_busy_kicad_but_a_change_does_not(
    fake: FakeKiCad, monkeypatch: pytest.MonkeyPatch
) -> None:
    ipc = client(fake.path)
    answers = iter([ApiStatusCode.AS_BUSY, ApiStatusCode.AS_NOT_READY])
    default = fake._default
    fake.handlers["GetOpenDocuments"] = lambda _: next(answers, default("GetOpenDocuments"))
    assert len(await ipc.open_documents()) == 1
    assert fake.log.count("GetOpenDocuments") == 3
    monkeypatch.setattr(ipc_module, "BUSY_LIMIT_S", 0.3)
    fake.handlers["GetOpenDocuments"] = lambda _: ApiStatusCode.AS_BUSY
    with pytest.raises(ApiError):
        await ipc.open_documents()
    document = _open_document(fake)
    fake.handlers["BeginCommit"] = lambda _: ApiStatusCode.AS_BUSY
    with pytest.raises(OkmError):
        async with ipc.commit(document, "Edit", "edit"):
            pass
    assert fake.log.count("BeginCommit") == 1


def _open_document(fake: FakeKiCad) -> ipc_module.OpenDocument:
    spec = editor_commands_pb2.GetOpenDocumentsResponse().documents.add()
    return ipc_module.OpenDocument("pcb", str(fake.board), None, spec)


# --- Documents -----------------------------------------------------------------------------


async def test_identity_and_seen_live_latch(fake: FakeKiCad, short_dir: Path) -> None:
    ipc = client(fake.path)
    other = short_dir / "A.kicad_pcb"
    other.write_text("x")
    link = short_dir / "link.kicad_pcb"
    link.symlink_to(fake.board)
    assert (await ipc.identify_board(link)).outcome == "holds_board"
    assert (await ipc.identify_board(other)).outcome == "other_or_none"
    fake.handlers["GetOpenDocuments"] = lambda _: ApiStatusCode.AS_UNHANDLED
    lost = await ipc.identify_board(fake.board)
    assert (lost.outcome, lost.lost) == ("other_or_none", True)
    assert not (await ipc.identify_board(other)).lost
    fake.handlers["GetOpenDocuments"] = lambda _: ApiStatusCode.AS_BAD_REQUEST
    assert (await ipc.identify_board(fake.board)).outcome == "rejected"
    fake.board.unlink()
    assert ipc.latch.seen(link)
    assert ipc.latch.seen(fake.board)


# --- Commits -------------------------------------------------------------------------------


async def _document(ipc: KiCadIpc) -> ipc_module.OpenDocument:
    return (await ipc.open_documents())[0]


def _edit(board: Board) -> None:
    board.create_items(BoardSegment())


async def test_commit_success_and_caller_error(fake: FakeKiCad) -> None:
    fake.handlers["CreateItems"] = lambda _: editor_commands_pb2.CreateItemsResponse()
    ipc = client(fake.path)
    document = await _document(ipc)
    async with ipc.commit(document, "m", "op") as live:
        await live.run(_edit)
    assert fake.log[-3:] == ["BeginCommit", "CreateItems", "Commit"]
    with pytest.raises(ValueError, match="the caller's own"):
        async with ipc.commit(document, "m", "op"):
            raise ValueError("the caller's own")
    assert fake.log[-1] == "Drop"


async def test_refused_edit_is_dropped_and_certain(fake: FakeKiCad) -> None:
    fake.handlers["CreateItems"] = lambda _: ApiStatusCode.AS_BAD_REQUEST
    ipc = client(fake.path)
    with pytest.raises(OkmError) as caught:
        async with ipc.commit(await _document(ipc), "m", "op") as live:
            await live.run(_edit)
    assert caught.value.kind is ErrorKind.KICAD_UNAVAILABLE
    assert caught.value.fields["ipc_failure"]["kind"] == "request_failed"
    assert fake.log[-1] == "Drop"


@pytest.mark.parametrize(
    ("lost", "reason", "state"),
    [
        ("BeginCommit", "begin_reply_lost", "unchanged"),
        ("CreateItems", "reply_lost", "unknown"),
        ("Commit", "commit_reply_lost", "unknown"),
    ],
)
async def test_lost_reply_is_uncertain_and_never_resent(
    fake: FakeKiCad, lost: str, reason: str, state: str
) -> None:
    fake.handlers["CreateItems"] = lambda _: editor_commands_pb2.CreateItemsResponse()
    fake.handlers[lost] = lambda _: LOST
    ipc = client(fake.path, recv_timeout_s=0.5)
    with pytest.raises(OkmError) as caught:
        async with ipc.commit(await _document(ipc), "m", "op") as live:
            await live.run(_edit)
    error = caught.value
    assert (error.kind, error.reason) == (ErrorKind.OUTCOME_UNCERTAIN, reason)
    assert error.fields["board_state"] == state
    assert error.fields["retry_safe"] is False
    assert fake.log.count(lost) == 1
    if lost == "CreateItems":
        assert error.fields["drop_confirmed"] is True


async def test_failed_drop_is_uncertain(fake: FakeKiCad) -> None:
    fake.handlers["CreateItems"] = lambda _: ApiStatusCode.AS_BAD_REQUEST
    fake.handlers["Drop"] = lambda _: ApiStatusCode.AS_BAD_REQUEST
    ipc = client(fake.path)
    with pytest.raises(OkmError) as caught:
        async with ipc.commit(await _document(ipc), "m", "op") as live:
            await live.run(_edit)
    assert caught.value.reason == "drop_failed"
    assert caught.value.fields["drop_confirmed"] is False


async def test_swallowed_failure_is_not_committed(fake: FakeKiCad) -> None:
    fake.handlers["CreateItems"] = lambda _: LOST
    ipc = client(fake.path, recv_timeout_s=0.3)
    # The commit itself must fail, after an edit whose failure was swallowed inside it.
    with pytest.raises(OkmError) as caught:  # noqa: PT012
        async with ipc.commit(await _document(ipc), "m", "op") as live:
            with contextlib.suppress(Exception):
                await live.run(_edit)
    assert caught.value.kind is ErrorKind.OUTCOME_UNCERTAIN
    assert "Commit" not in fake.log


async def test_cancelled_edit_is_dropped(fake: FakeKiCad) -> None:
    def slow(_: Message) -> Message:
        time.sleep(0.4)
        return editor_commands_pb2.CreateItemsResponse()

    fake.handlers["CreateItems"] = slow
    ipc = client(fake.path)
    document = await _document(ipc)

    async def edit() -> None:
        async with ipc.commit(document, "m", "op") as live:
            await live.run(_edit)

    task = asyncio.create_task(edit())
    while "CreateItems" not in fake.log:
        await asyncio.sleep(0.02)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert fake.log[-1] == "Drop"
    assert "Commit" not in fake.log


# --- Capability view -----------------------------------------------------------------------


async def test_capability_view_without_kicad() -> None:
    view = CapabilityView(ProgramLocation(None, "not_found", ()), None)
    assert view.cached() is None
    result = await view.get()
    assert result.cli_status == "not_found"
    assert result.ipc_reachable is None
    features = result.to_dict()["features"]
    for name in ("ipc_board_edit", "cli_pcb_import", "file_format_write_versions"):
        assert features[name]["available"] is False
        assert features[name]["reason"]
    again = view.cached()
    assert again is not None
    assert again.probed_at_ms == result.probed_at_ms


# --- Real KiCad ----------------------------------------------------------------------------


@pytest.mark.skipif(sys.platform != "darwin", reason="macOS sandbox profile")
def test_macos_profile_blocks_the_default_socket(short_dir: Path) -> None:
    api, root = Path(os.path.realpath(short_dir)), Path(os.path.realpath(short_dir)) / "root"
    listener = Listener(api / "api.sock")
    script = """
import fcntl, os, socket, sys
d = sys.argv[1]
def denied(f):
    try: f()
    except PermissionError: return 1
    return 0
s = lambda: socket.socket(socket.AF_UNIX)
lock = open(d + '/api.lock', 'w')
print(denied(lambda: fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)),
      denied(lambda: os.unlink(d + '/api.sock')), denied(lambda: s().connect(d + '/api.sock')),
      denied(lambda: s().bind(d + '/api-1.sock')))
"""
    profile = macos_profile(root, api / "home", api)
    command = ["/usr/bin/sandbox-exec", "-p", profile, sys.executable, "-c", script, str(api)]
    out = subprocess.run(command, capture_output=True, text=True, timeout=20, check=False)
    listener.close()
    assert out.stdout.split() == ["1", "1", "1", "0"], out.stderr


@pytest.mark.kicad
async def test_real_instance_is_private(kicad_sandbox: KiCadSandbox) -> None:
    assert kicad_sandbox.socket_path is not None
    held = {os.path.realpath(p) for p in kicad_sandbox.held_sockets()}
    assert os.path.realpath(kicad_sandbox.socket_path) in held
    assert not held & {os.path.realpath(p) for p in ipc_module.default_socket_paths({})}


async def test_the_probe_finds_inject_drc_error(fake: FakeKiCad) -> None:
    """KiCad 10 refuses a marker for a board that is not open; KiCad 9 has no such command."""
    ipc = client(fake.path)
    found = await ipc.capabilities()
    assert not found["ipc_inject_drc_error"].available
    fake.handlers["InjectDrcError"] = lambda _: ApiStatusCode.AS_BAD_REQUEST
    found = await ipc.capabilities(refresh=True)
    assert found["ipc_inject_drc_error"].available
    assert "InjectDrcError" in fake.log
    await ipc.close()


@pytest.mark.kicad
async def test_real_version_documents_and_capabilities(kicad_sandbox: KiCadSandbox) -> None:
    ipc = KiCadIpc(resolve_endpoint(), latch=SeenLiveLatch())
    assert (await ipc.ping(30)).responsive
    assert (await ipc.version()).full.startswith(kicad_sandbox.install.version)
    assert (await ipc.identify_board(kicad_sandbox.board)).outcome == "holds_board"
    other = kicad_sandbox.project_dir / "other.kicad_pcb"
    assert (await ipc.identify_board(other)).outcome == "other_or_none"
    cli = ProgramLocation(str(kicad_sandbox.install.cli), "config", ())
    result = await CapabilityView(cli, ipc).get(timeout_s=20)
    assert result.cli_status == "ok"
    assert result.ipc_reachable
    available = {name for name, f in result.features.items() if f.available}
    ten = kicad_sandbox.install.version.startswith("10.")
    assert {"ipc_board_edit", "ipc_selection", "ipc_save_copy", "cli_pcb_drc_json"} <= available
    assert ("ipc_flip_items" in available) is ten
    assert ("ipc_inject_drc_error" in available) is ten
    assert ("cli_pcb_import" in available) is ten
    await ipc.close()


@pytest.mark.kicad
async def test_real_commit_and_drop(kicad_sandbox: KiCadSandbox) -> None:
    ipc = KiCadIpc(resolve_endpoint(), latch=SeenLiveLatch())
    assert (await ipc.ping(30)).responsive
    document = (await ipc.open_documents())[0]

    def add(board: Board) -> None:
        segment = BoardSegment()
        segment.layer = BoardLayer.BL_Edge_Cuts
        segment.start, segment.end = Vector2.from_xy_mm(10, 10), Vector2.from_xy_mm(20, 10)
        board.create_items(segment)

    async def shapes() -> list[BoardSegment]:
        return await ipc.request(lambda c: list(Board(c, document.specifier).get_shapes()))  # type: ignore[arg-type]

    # The failure has to come from inside the commit, after the edit, so the block has two lines.
    with pytest.raises(ValueError, match="after the edit"):  # noqa: PT012
        async with ipc.commit(document, "dropped", "test") as live:
            await live.run(add)
            raise ValueError("after the edit")
    assert await shapes() == []
    async with ipc.commit(document, "added", "test") as live:
        await live.run(add)
    added = await shapes()
    assert len(added) == 1
    async with ipc.commit(document, "removed", "test") as live:
        await live.run(lambda board: board.remove_items(added))
    assert await shapes() == []
    await ipc.close()


# --- A restarted KiCad ----------------------------------------------------------------------


async def test_a_restarted_kicad_is_answered_with_its_new_token(fake: FakeKiCad) -> None:
    """KiCad keeps its socket path across restarts but makes a new token."""
    fake.token = "first"
    ipc = client(fake.path, token="")
    assert (await ipc.ping()).responsive
    before = await ipc.capabilities()
    assert not before["ipc_inject_drc_error"].available
    fake.token = "second"  # KiCad was closed and opened again
    fake.handlers["InjectDrcError"] = lambda _: ApiStatusCode.AS_BAD_REQUEST
    fake.log.clear()
    assert (await ipc.ping()).responsive
    assert fake.log == ["Mismatch Ping", "Ping"]
    # What the old KiCad could do is no guide to the new one.
    assert (await ipc.capabilities())["ipc_inject_drc_error"].available
    assert "Mismatch" not in " ".join(fake.log[2:])
    await ipc.close()


async def test_a_token_the_user_set_is_never_replaced(fake: FakeKiCad) -> None:
    fake.token = "kicad"
    ipc = client(fake.path, token="mine")
    ping = await ipc.ping()
    assert not ping.responsive
    assert fake.log
    assert set(fake.log) == {"Mismatch Ping"}
    await ipc.close()


async def test_a_change_refused_for_its_token_runs_once(fake: FakeKiCad) -> None:
    fake.token = "first"
    ipc = client(fake.path, token="")
    assert (await ipc.ping()).responsive
    document = await _document(ipc)
    fake.token = "second"
    fake.handlers["CreateItems"] = lambda _: editor_commands_pb2.CreateItemsResponse()
    fake.log.clear()
    async with ipc.commit(document, "m", "op") as live:
        await live.run(_edit)
    assert fake.log == ["Mismatch BeginCommit", "BeginCommit", "CreateItems", "Commit"]
    await ipc.close()
