# SPDX-License-Identifier: Apache-2.0
"""KiCad IPC API client (architecture section 4.5), built on the kicad-python package.

Resolving an endpoint never opens the socket: a half-finished handshake can stall KiCad. With
``OKM_TEST_SANDBOX=1`` every socket not listed in ``OKM_SANDBOX_SOCKETS`` is refused, both when
the endpoint is resolved and again immediately before connecting.
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import re
import stat
import sys
import tempfile
import threading
import time
from collections.abc import AsyncIterator, Callable, Mapping, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import Any, Literal, TypeVar

import pynng
from google.protobuf.empty_pb2 import Empty
from google.protobuf.message import DecodeError, Message
from kipy.board import Board
from kipy.client import KiCadClient
from kipy.errors import ApiError
from kipy.errors import ConnectionError as KipyConnectionError
from kipy.proto.board import board_commands_pb2
from kipy.proto.common import ApiRequest, ApiResponse, ApiStatusCode
from kipy.proto.common.commands import base_commands_pb2, editor_commands_pb2
from kipy.proto.common.types import DocumentSpecifier, DocumentType, base_types_pb2, enums_pb2

from ..errors import ErrorKind, OkmError

T = TypeVar("T")
R = TypeVar("R", bound=Message)

SANDBOX_ENV = "OKM_TEST_SANDBOX"
SANDBOX_SOCKETS_ENV = "OKM_SANDBOX_SOCKETS"
ENDPOINT_ENV = "OKM_IPC_ENDPOINT"

PING_TIMEOUT_S = 2.0
SEND_TIMEOUT_S = 5.0
RECV_TIMEOUT_S = 30.0
#: How long a read waits for a KiCad that is busy with something else.
BUSY_LIMIT_S = 5.0


class IpcFailureKind(StrEnum):
    NOT_CONFIGURED = "not_configured"
    NO_LISTENER = "no_listener"
    ACCESS_DENIED = "access_denied"
    HANDSHAKE_FAILED = "handshake_failed"
    TRANSPORT_ERROR = "transport_error"
    REQUEST_FAILED = "request_failed"


@dataclass(frozen=True)
class IpcFailure:
    kind: IpcFailureKind
    message: str

    def to_dict(self) -> dict[str, str]:
        return {"kind": self.kind.value, "message": self.message}


class IpcTransportError(KipyConnectionError):
    """A request got no usable reply. ``delivered`` is true when KiCad may have received it."""

    def __init__(self, kind: IpcFailureKind, message: str, *, delivered: bool) -> None:
        super().__init__(message)
        self.failure = IpcFailure(kind, message)
        self.delivered = delivered


# --- Endpoint resolution -------------------------------------------------------------------

EndpointOrigin = Literal["config_file", "environment", "detected", "unresolved"]


@dataclass(frozen=True)
class Endpoint:
    """``path`` is the socket (or Windows pipe) path, without scheme, credentials or query."""

    path: str | None
    origin: EndpointOrigin
    origin_path: str | None = None
    raw: str | None = None

    @property
    def configured(self) -> bool:
        return self.path is not None

    @property
    def address(self) -> str | None:
        return None if self.path is None else f"ipc://{self.path}"

    def redacted(self, home: str | None = None) -> str | None:
        return None if self.raw is None else redact_endpoint(self.raw, home)


def _strip(raw: str) -> tuple[str, str]:
    """Split into scheme and bare path, dropping user-info, query and fragment."""
    match = re.match(r"([A-Za-z][A-Za-z0-9+.-]+)://(.*)", raw, re.S)
    if match is None:
        return "ipc", raw
    rest = re.split(r"[?#]", match[2], maxsplit=1)[0]
    # User-info may itself contain '/' only when percent-encoded, so it ends before the path.
    return match[1].lower(), re.sub(r"^[^/\\]*@", "", rest)


def redact_endpoint(raw: str, home: str | None = None) -> str:
    scheme, path = _strip(raw)
    # Socket paths stay strings, exactly as KiCad spells them.
    home = (home or os.path.expanduser("~")).rstrip("/\\")  # noqa: PTH111
    if home and path.startswith(home) and path[len(home) : len(home) + 1] in ("", "/", "\\"):
        path = "~" + path[len(home) :]
    return f"{scheme}://{path}"


def _parse_endpoint(raw: str, origin: EndpointOrigin, origin_path: str | None) -> Endpoint:
    scheme, path = _strip(raw.strip())
    if scheme != "ipc" or not path:
        raise OkmError(
            ErrorKind.INVALID_CONFIGURATION,
            "The KiCad IPC endpoint must be an ipc:// address or a socket path",
            reason="unsupported_endpoint",
            path=origin_path,
            field="ipc_endpoint",
        )
    # Socket paths stay strings, exactly as KiCad spells them.
    return Endpoint(os.path.expanduser(path), origin, origin_path, raw.strip())  # noqa: PTH111


def default_socket_paths(env: Mapping[str, str] | None = None) -> list[str]:
    """KiCad's default socket locations. This only computes paths."""
    environ = os.environ if env is None else env
    if sys.platform == "darwin":
        return ["/tmp/kicad/api.sock"]
    if sys.platform == "win32":
        return [str(Path(tempfile.gettempdir()) / "kicad" / "api.sock")]
    paths = [str(Path(environ.get("TMPDIR") or "/tmp") / "kicad/api.sock"), "/tmp/kicad/api.sock"]
    if home := environ.get("HOME"):
        paths.append(f"{home}/.var/app/org.kicad.KiCad/cache/tmp/kicad/api.sock")
    return list(dict.fromkeys(paths))


def _is_own_socket(path: str) -> bool:
    if sys.platform == "win32":
        # Listing the pipe directory does not open the pipe; testing its path would.
        with contextlib.suppress(OSError):
            # The pipe namespace is no folder that pathlib can list.
            return path.lower() in {name.lower() for name in os.listdir("\\\\.\\pipe\\")}  # noqa: PTH208
        return False
    try:
        info = Path(path).stat()
    except OSError:
        return False
    return stat.S_ISSOCK(info.st_mode) and info.st_uid == os.getuid()


def sandbox_active(env: Mapping[str, str] | None = None) -> bool:
    """The process environment always counts, so a caller cannot switch the sandbox off."""
    return any(
        e.get(SANDBOX_ENV, "").strip().lower() not in ("", "0", "false", "no")
        for e in (os.environ, env or {})
    )


def check_sandbox(path: str, env: Mapping[str, str] | None = None) -> None:
    """Refuse a socket the sandbox did not create. Never touches the socket itself."""
    if not sandbox_active(env):
        return
    # The process environment wins, for the same reason as in sandbox_active.
    listed = os.environ.get(SANDBOX_SOCKETS_ENV) or (env or {}).get(SANDBOX_SOCKETS_ENV, "")
    separators = f"[,\\n{re.escape(os.pathsep)}]"
    names = re.split(separators, listed.replace("ipc://", ""))
    allowed = {os.path.realpath(name.strip()) for name in names if name.strip()}
    real = os.path.realpath(path)
    defaults = {os.path.realpath(p) for p in default_socket_paths({})}
    if real not in allowed or real in defaults:
        raise OkmError(
            ErrorKind.NOT_PERMITTED,
            "Sandbox mode refuses a KiCad socket that the sandbox did not create",
            reason="socket_not_in_sandbox",
            path=redact_endpoint(path),
        )


def resolve_endpoint(
    configured: str | None = None,
    *,
    config_path: str | None = None,
    env: Mapping[str, str] | None = None,
    default_paths: Sequence[str] | None = None,
) -> Endpoint:
    """Find the endpoint without connecting.

    Order: ``OKM_IPC_ENDPOINT``, config, ``KICAD_API_SOCKET``, then the platform default, which
    is adopted only when it is a socket owned by this user, and never in sandbox mode.
    """
    environ = os.environ if env is None else env
    endpoint = None
    if value := environ.get(ENDPOINT_ENV):
        endpoint = _parse_endpoint(value, "environment", None)
    elif configured:
        endpoint = _parse_endpoint(configured, "config_file", config_path)
    elif value := environ.get("KICAD_API_SOCKET"):
        endpoint = _parse_endpoint(value, "environment", None)
    if endpoint is not None:
        assert endpoint.path is not None
        check_sandbox(endpoint.path, environ)
        return endpoint
    if not sandbox_active(environ):
        for path in default_socket_paths(environ) if default_paths is None else default_paths:
            if _is_own_socket(path):
                return Endpoint(path, "detected", None, path)
    return Endpoint(None, "unresolved")


# --- Transport -----------------------------------------------------------------------------


class _Client(KiCadClient):
    """kicad-python's client, with the failure detail needed to tell "not sent" from "unknown"."""

    _conn: pynng.Req0

    def __init__(
        self, path: str, name: str, token: str, send_timeout_s: float, recv_timeout_s: float
    ) -> None:
        super().__init__(f"ipc://{path}", name, token, int(recv_timeout_s * 1000))
        self.path = path
        self.connect_failure: tuple[float, IpcTransportError] | None = None
        # A token from KICAD_API_TOKEN is the user's choice; one learned from a reply belongs to
        # the KiCad that sent it and is given up when another KiCad answers on the socket.
        self._token_learned = not token
        #: Counts the KiCads met on this socket, so caches of what one KiCad can do are dropped.
        self.instance = 0
        self._send_ms = int(send_timeout_s * 1000)
        self._recv_ms = int(recv_timeout_s * 1000)

    def set_recv_timeout(self, seconds: float) -> None:
        self._recv_ms = max(1, int(seconds * 1000))
        if self._connected:
            self._conn.recv_timeout = self._recv_ms

    def close(self) -> None:
        if self._connected:
            self._connected = False
            self._conn.close()

    def _connect(self) -> None:
        self.close()
        check_sandbox(self.path)
        if sys.platform != "win32" and not Path(self.path).exists():
            raise IpcTransportError(
                IpcFailureKind.NO_LISTENER, "The KiCad socket does not exist", delivered=False
            )
        try:
            self._conn = pynng.Req0(
                # Never resend by itself: a repeated request could apply an edit twice.
                resend_time=-1,
                dial=self._socket_path,
                block_on_dial=True,
                send_timeout=self._send_ms,
                recv_timeout=self._recv_ms,
            )
        except pynng.exceptions.NNGException as exc:
            kind = IpcFailureKind.HANDSHAKE_FAILED
            if isinstance(exc, pynng.exceptions.ConnectionRefused | pynng.exceptions.NoEntry):
                kind = IpcFailureKind.NO_LISTENER
            elif isinstance(exc, pynng.exceptions.PermissionDenied):
                kind = IpcFailureKind.ACCESS_DENIED
            error = IpcTransportError(kind, f"Cannot connect to KiCad: {exc}", delivered=False)
            self.connect_failure = (time.monotonic(), error)
            raise error from exc
        self._connected = True

    def send(self, command: Message, response_type: type[R]) -> R:  # pyright: ignore[reportIncompatibleMethodOverride]
        try:
            return self._send(command, response_type)
        except ApiError as exc:
            if exc.code != ApiStatusCode.AS_TOKEN_MISMATCH or not self._token_learned:
                raise
        # KiCad was restarted: the socket is the same but the token is new. KiCad checks the
        # token before it handles a request, so the refused request did nothing and sending it
        # once more, without a token, cannot apply it twice.
        self._kicad_token = ""
        self.instance += 1
        return self._send(command, response_type)

    def _send(self, command: Message, response_type: type[R]) -> R:
        if not self._connected:
            self._connect()
        envelope = ApiRequest()
        envelope.message.Pack(command)
        envelope.header.kicad_token = self._kicad_token
        envelope.header.client_name = self._client_name
        delivered = False
        try:
            self._conn.send(envelope.SerializeToString())
            delivered = True
            data = self._conn.recv()
            reply = ApiResponse()
            reply.ParseFromString(data)
        except (pynng.exceptions.NNGException, DecodeError) as exc:
            # A late reply must not be matched to the next request.
            self.close()
            verb = "read KiCad's reply" if delivered else "send the request"
            raise IpcTransportError(
                IpcFailureKind.TRANSPORT_ERROR, f"Could not {verb}: {exc}", delivered=delivered
            ) from exc
        status = reply.status
        if status.status != ApiStatusCode.AS_OK:
            raise ApiError(
                f"KiCad returned an error: {status.error_message}",
                raw_message=status.error_message,
                code=status.status,
            )
        response = response_type()
        if not reply.message.Unpack(response):
            raise IpcTransportError(
                IpcFailureKind.TRANSPORT_ERROR,
                f"KiCad's reply is not a {response_type.__name__}",
                delivered=True,
            )
        if not self._kicad_token:
            self._kicad_token = reply.header.kicad_token
        return response


_endpoint_locks: dict[str, threading.Lock] = {}


async def _in_thread(call: Callable[[], T]) -> T:
    """Run blocking work in a daemon thread, so a stuck socket cannot block process exit."""
    loop = asyncio.get_running_loop()
    future: asyncio.Future[T] = loop.create_future()

    def deliver(result: Any, error: BaseException | None) -> None:
        if future.done():
            return
        if error is None:
            future.set_result(result)
        else:
            future.set_exception(error)

    def work() -> None:
        result, error = None, None
        try:
            result = call()
        except BaseException as exc:  # noqa: BLE001 - handed on to the waiting caller as is
            error = exc
        with contextlib.suppress(RuntimeError):  # the loop was closed after a timeout
            loop.call_soon_threadsafe(deliver, result, error)

    threading.Thread(target=work, name="okm-ipc", daemon=True).start()
    return await future


# --- Client --------------------------------------------------------------------------------


@dataclass(frozen=True)
class PingResult:
    responsive: bool
    timed_out: bool = False
    ipc_failure: IpcFailure | None = None
    latency_ms: float | None = None


@dataclass(frozen=True)
class KiCadVersionInfo:
    major: int
    minor: int
    patch: int
    full: str


@dataclass(frozen=True)
class OpenDocument:
    type: str
    path: str | None
    project_name: str | None
    specifier: DocumentSpecifier


@dataclass(frozen=True)
class BoardIdentity:
    """Result of matching a board path with KiCad's open documents (pcb.md P2)."""

    outcome: Literal["holds_board", "other_or_none", "ambiguous", "unreachable", "rejected"]
    document: OpenDocument | None = None
    open_documents: tuple[OpenDocument, ...] = ()
    ipc_failure: IpcFailure | None = None
    lost: bool = False


@dataclass(frozen=True)
class IpcCapability:
    available: bool
    reason: str | None = None


class SeenLiveLatch:
    """Boards observed open in KiCad. It can only make the server more careful."""

    def __init__(self) -> None:
        self._seen: set[str] = set()

    def observe(self, path: str | Path) -> None:
        self._seen.add(canonical_path(path))

    def seen(self, path: str | Path) -> bool:
        return canonical_path(path) in self._seen


SEEN_LIVE = SeenLiveLatch()


def canonical_path(path: str | Path) -> str:
    """A comparable identity for a path, on case-insensitive file systems too."""
    real = os.path.realpath(path)
    # Test a directory that exists, so that deleting the file does not change its identity.
    folder = Path(real).parent
    while not folder.exists() and folder != folder.parent:
        folder = folder.parent
    try:
        same = Path(folder).samefile(str(folder).swapcase())
    except OSError:
        same = False
    return real.casefold() if same else os.path.normcase(real)


def classify(error: Exception) -> IpcFailure:
    if isinstance(error, IpcTransportError):
        return error.failure
    return IpcFailure(IpcFailureKind.REQUEST_FAILED, str(error))


def unavailable(failure: IpcFailure) -> OkmError:
    return OkmError(
        ErrorKind.KICAD_UNAVAILABLE,
        f"KiCad's IPC API is not available: {failure.message}",
        ipc_failure=failure.to_dict(),
    )


def outcome_uncertain(
    operation: str,
    reason: str,
    *,
    board_state: Literal["unknown", "unchanged"] = "unknown",
    drop_confirmed: bool | None = None,
    ipc_failure: dict[str, Any] | None = None,
) -> OkmError:
    return OkmError(
        ErrorKind.OUTCOME_UNCERTAIN,
        "KiCad received the change but its result is not known",
        reason=reason,
        hint="Check the board in KiCad before trying again",
        operation=operation,
        board_state=board_state,
        retry_safe=False,
        drop_confirmed=drop_confirmed,
        ipc_failure=ipc_failure,
    )


# With these replies KiCad did not say that it left the change undone.
_UNCERTAIN_CODES = (ApiStatusCode.AS_UNKNOWN, ApiStatusCode.AS_TIMEOUT)
#: KiCad did not look at the request, for example while it still works on the last change.
_LATER_CODES = (ApiStatusCode.AS_NOT_READY, ApiStatusCode.AS_BUSY)


def _is_uncertain(error: Exception) -> bool:
    if isinstance(error, IpcTransportError):
        return error.delivered
    return isinstance(error, ApiError) and error.code in _UNCERTAIN_CODES


class LiveCommit:
    """An open KiCad commit: everything done through ``run`` becomes one undo step."""

    def __init__(self, ipc: KiCadIpc, document: OpenDocument, operation: str) -> None:
        self._ipc = ipc
        self.document = document
        self.operation = operation
        self.failure: Exception | None = None

    async def run(self, change: Callable[[Board], T], *, timeout_s: float | None = None) -> T:
        """Run ``change``. After a KiCad failure the commit can only be dropped."""
        if self.failure is not None:
            raise self.failure
        try:
            return await self._ipc.call(
                lambda c: change(Board(c, self.document.specifier)), timeout_s
            )
        except (KipyConnectionError, ApiError) as exc:
            self.failure = exc
            raise


class KiCadIpc:
    """Serialised access to one KiCad instance."""

    def __init__(
        self,
        endpoint: Endpoint,
        *,
        token: str | None = None,
        send_timeout_s: float = SEND_TIMEOUT_S,
        recv_timeout_s: float = RECV_TIMEOUT_S,
        ping_timeout_s: float = PING_TIMEOUT_S,
        latch: SeenLiveLatch = SEEN_LIVE,
    ) -> None:
        self.endpoint = endpoint
        self.ping_timeout_s = ping_timeout_s
        self.recv_timeout_s = recv_timeout_s
        self.latch = latch
        self._commit_lock = asyncio.Lock()
        self._capabilities: dict[str, IpcCapability] | None = None
        self._probed = 0  # the client's KiCad instance that the capabilities came from
        self._client: _Client | None = None
        self._lock = threading.Lock()
        if endpoint.path is not None:
            token = os.environ.get("KICAD_API_TOKEN", "") if token is None else token
            name = f"okm-{os.getpid()}"
            self._client = _Client(endpoint.path, name, token, send_timeout_s, recv_timeout_s)
            self._lock = _endpoint_locks.setdefault(os.path.realpath(endpoint.path), self._lock)

    async def call(self, request: Callable[[_Client], T], timeout_s: float | None = None) -> T:
        """Run ``request`` with the client, one at a time per endpoint. Raises kipy errors."""
        client = self._client
        if client is None:
            raise IpcTransportError(
                IpcFailureKind.NOT_CONFIGURED, "No KiCad IPC endpoint was found", delivered=False
            )
        assert self.endpoint.path is not None
        check_sandbox(self.endpoint.path)

        queued = time.monotonic()

        def locked() -> T:
            with self._lock:
                # An earlier call may have left a slow connection attempt behind. If it failed
                # while this call was waiting for it, that is the answer: do not dial again.
                if client.connect_failure is not None and client.connect_failure[0] > queued:
                    raise client.connect_failure[1]
                client.set_recv_timeout(self.recv_timeout_s if timeout_s is None else timeout_s)
                return request(client)

        return await _in_thread(locked)

    async def read(self, request: Callable[[_Client], T]) -> T:
        """Like ``call``, only for reads: asks again for a while when KiCad says it is busy."""
        started = time.monotonic()
        while True:
            try:
                return await self.call(request)
            except ApiError as exc:
                if exc.code not in _LATER_CODES or time.monotonic() - started > BUSY_LIMIT_S:
                    raise
            await asyncio.sleep(0.2)

    async def request(self, request: Callable[[_Client], T], timeout_s: float | None = None) -> T:
        """Like ``call``, for reads: failures become ``kicad_unavailable``."""
        try:
            return await self.call(request, timeout_s)
        except (KipyConnectionError, ApiError) as exc:
            raise unavailable(classify(exc)) from exc

    async def close(self) -> None:
        if (client := self._client) is not None:

            def locked() -> None:
                with self._lock:
                    client.close()

            await _in_thread(locked)

    async def ping(self, timeout_s: float | None = None) -> PingResult:
        """Bounded liveness check. Retries while KiCad says that it is still starting."""
        limit = self.ping_timeout_s if timeout_s is None else timeout_s
        started = time.monotonic()
        failure: IpcFailure | None = None
        while (left := limit - (time.monotonic() - started)) > 0:
            ping = self.call(lambda c: c.send(base_commands_pb2.Ping(), Empty), left + 1)
            try:
                await asyncio.wait_for(ping, left)
                return PingResult(True, latency_ms=(time.monotonic() - started) * 1000)
            except TimeoutError:
                return PingResult(False, timed_out=True)
            except ApiError as exc:
                failure = classify(exc)
                if exc.code not in _LATER_CODES:
                    break
                await asyncio.sleep(min(0.2, left))
            except KipyConnectionError as exc:
                failure = classify(exc)
                break
        return PingResult(False, ipc_failure=failure)

    async def version(self) -> KiCadVersionInfo:
        reply = await self.request(
            lambda c: c.send(base_commands_pb2.GetVersion(), base_commands_pb2.GetVersionResponse),
            self.ping_timeout_s,
        )
        v = reply.version
        return KiCadVersionInfo(v.major, v.minor, v.patch, v.full_version)

    async def open_documents(self, kind: str = "pcb") -> tuple[OpenDocument, ...]:
        """Open documents of one kind (``pcb`` or ``schematic``). Raises kipy errors."""
        command = editor_commands_pb2.GetOpenDocuments()
        command.type = DocumentType.Value(f"DOCTYPE_{kind.upper()}")
        response = editor_commands_pb2.GetOpenDocumentsResponse
        reply = await self.read(lambda c: c.send(command, response))
        found: list[OpenDocument] = []
        for spec in reply.documents:
            path = None
            if spec.board_filename:
                name = Path(spec.board_filename)
                if name.is_absolute() or spec.project.path:
                    path = str(Path(spec.project.path) / name)
            found.append(OpenDocument(kind, path, spec.project.name or None, spec))
        return tuple(found)

    async def identify_board(self, board: str | Path) -> BoardIdentity:
        """Match ``board`` with KiCad's open documents and update the seen-live latch."""
        wanted = canonical_path(board)
        was_seen = self.latch.seen(board)
        try:
            documents = await self.open_documents("pcb")
        except ApiError as exc:
            if exc.code == ApiStatusCode.AS_UNHANDLED:
                # The project manager runs without a PCB editor.
                return BoardIdentity("other_or_none", lost=was_seen)
            return BoardIdentity("rejected", ipc_failure=classify(exc))
        except IpcTransportError as exc:
            outcome = "rejected" if exc.delivered else "unreachable"
            return BoardIdentity(outcome, ipc_failure=exc.failure, lost=was_seen)
        matches = [d for d in documents if d.path and canonical_path(d.path) == wanted]
        if len(matches) == 1:
            self.latch.observe(board)
            return BoardIdentity("holds_board", matches[0], documents)
        if matches or any(d.path is None for d in documents):
            return BoardIdentity("ambiguous", open_documents=documents)
        return BoardIdentity("other_or_none", open_documents=documents, lost=was_seen)

    @asynccontextmanager
    async def commit(
        self, document: OpenDocument, message: str, operation: str
    ) -> AsyncIterator[LiveCommit]:
        """One undo step: committed when the block ends, dropped when it raises.

        If KiCad may have acted on a request whose reply was lost, or the drop fails, the error
        is ``outcome_uncertain``. Nothing is ever retried, except a request that KiCad refused
        for its token before acting on it (``_Client.send``).
        """
        async with self._commit_lock:
            spec = document.specifier
            begin = editor_commands_pb2.BeginCommit()
            begin.header.document.CopyFrom(spec)
            response = editor_commands_pb2.BeginCommitResponse
            opening = asyncio.ensure_future(self.call(lambda c: c.send(begin, response)))
            try:
                commit_id = (await asyncio.shield(opening)).id
            except asyncio.CancelledError:
                with contextlib.suppress(Exception):
                    await self._end(spec, (await opening).id, None)
                raise
            except (KipyConnectionError, ApiError) as exc:
                if _is_uncertain(exc):
                    # Only an empty commit can be open, so the board itself has not changed.
                    raise outcome_uncertain(
                        operation, "begin_reply_lost", board_state="unchanged"
                    ) from exc
                raise unavailable(classify(exc)) from exc

            live = LiveCommit(self, document, operation)
            try:
                yield live
                if live.failure is not None:  # the caller swallowed it
                    raise live.failure
            except BaseException as exc:
                dropped = await asyncio.shield(self._drop(spec, commit_id))
                if not isinstance(exc, Exception):
                    raise
                if _is_uncertain(live.failure or exc):
                    raise outcome_uncertain(
                        operation, "reply_lost", drop_confirmed=dropped
                    ) from exc
                if not dropped:
                    raise outcome_uncertain(operation, "drop_failed", drop_confirmed=False) from exc
                if isinstance(exc, KipyConnectionError | ApiError):
                    raise unavailable(classify(exc)) from exc
                raise
            # From here the commit may land, so wait for the reply even when cancelled.
            ending = asyncio.ensure_future(self._end(spec, commit_id, message))
            try:
                await asyncio.shield(ending)
            except asyncio.CancelledError:
                with contextlib.suppress(Exception):
                    await ending
                raise
            except (KipyConnectionError, ApiError) as exc:
                if _is_uncertain(exc):
                    raise outcome_uncertain(operation, "commit_reply_lost") from exc
                if not await asyncio.shield(self._drop(spec, commit_id)):
                    raise outcome_uncertain(operation, "drop_failed", drop_confirmed=False) from exc
                raise unavailable(classify(exc)) from exc

    async def _end(
        self, spec: DocumentSpecifier, commit_id: base_types_pb2.KIID, message: str | None
    ) -> None:
        command = editor_commands_pb2.EndCommit()
        command.header.document.CopyFrom(spec)
        command.id.CopyFrom(commit_id)
        if message is None:
            command.action = editor_commands_pb2.CommitAction.CMA_DROP
        else:
            command.action = editor_commands_pb2.CommitAction.CMA_COMMIT
            command.message = message
        await self.call(lambda c: c.send(command, editor_commands_pb2.EndCommitResponse))

    async def _drop(self, spec: DocumentSpecifier, commit_id: base_types_pb2.KIID) -> bool:
        try:
            await self._end(spec, commit_id, None)
        except (KipyConnectionError, ApiError):
            return False
        return True

    async def capabilities(self, *, refresh: bool = False) -> dict[str, IpcCapability]:
        """Learn which commands this KiCad handles, from requests that change nothing.

        Editing commands are addressed to a board that is not open. A KiCad that knows the
        command answers "not open"; one that does not answers "unhandled".
        """
        instance = self._client.instance if self._client else 0
        if self._capabilities is not None and not refresh and self._probed == instance:
            return self._capabilities
        try:
            documents = await self.open_documents("pcb")
        except ApiError as exc:
            if exc.code != ApiStatusCode.AS_UNHANDLED:
                raise unavailable(classify(exc)) from exc
            documents = ()
        except KipyConnectionError as exc:
            raise unavailable(classify(exc)) from exc

        result: dict[str, IpcCapability] = {}

        async def probe(name: str, command: Message, response: type[Message], strict: bool) -> None:
            try:
                await self.call(lambda c: c.send(command, response), self.ping_timeout_s)
                result[name] = IpcCapability(True)
            except ApiError as exc:
                absent = (ApiStatusCode.AS_UNHANDLED, ApiStatusCode.AS_UNIMPLEMENTED)
                if exc.code in absent:
                    result[name] = IpcCapability(False, "This KiCad does not handle the command")
                elif strict or exc.code != ApiStatusCode.AS_BAD_REQUEST:
                    result[name] = IpcCapability(False, exc.raw_message)
                else:
                    result[name] = IpcCapability(True)
            except KipyConnectionError as exc:
                raise unavailable(classify(exc)) from exc

        schematics = editor_commands_pb2.GetOpenDocuments()
        schematics.type = DocumentType.DOCTYPE_SCHEMATIC
        documents_response = editor_commands_pb2.GetOpenDocumentsResponse
        await probe("ipc_schematic_documents", schematics, documents_response, True)

        names = (
            "ipc_board_edit",
            "ipc_flip_items",
            "ipc_selection",
            "ipc_board_origin",
            "ipc_groups",
            "ipc_save_copy",
            "ipc_inject_drc_error",
        )
        if not documents:
            # The PCB editor registers these handlers, so they cannot be detected without it.
            closed = IpcCapability(False, "No board is open in KiCad's PCB editor")
            return {**result, **dict.fromkeys(names, closed)}

        spec = documents[0].specifier
        nowhere = DocumentSpecifier()
        nowhere.CopyFrom(spec)
        nowhere.board_filename = "okm-capability-probe-not-open.kicad_pcb"

        end = editor_commands_pb2.EndCommit()  # this client has no commit open: always refused
        end.header.document.CopyFrom(nowhere)
        end.action = editor_commands_pb2.CommitAction.CMA_DROP
        flip = board_commands_pb2.FlipItems()
        flip.header.document.CopyFrom(nowhere)
        selection = editor_commands_pb2.GetSelection()
        selection.header.document.CopyFrom(spec)
        origin = board_commands_pb2.GetBoardOrigin()
        origin.board.CopyFrom(spec)
        origin.type = board_commands_pb2.BoardOriginType.BOT_GRID
        groups = editor_commands_pb2.GetItems()
        groups.header.document.CopyFrom(spec)
        groups.types.append(enums_pb2.KiCadObjectType.KOT_PCB_GROUP)
        copy = editor_commands_pb2.SaveCopyOfDocument()
        copy.document.CopyFrom(nowhere)
        # Addressed to a board that is not open, so no marker can be made.
        marker = board_commands_pb2.InjectDrcError()
        marker.board.CopyFrom(nowhere)

        async with self._commit_lock:
            await probe("ipc_board_edit", end, editor_commands_pb2.EndCommitResponse, False)
        await probe("ipc_flip_items", flip, board_commands_pb2.FlipItemsResponse, False)
        await probe("ipc_selection", selection, editor_commands_pb2.SelectionResponse, True)
        await probe("ipc_board_origin", origin, base_types_pb2.Vector2, True)
        await probe("ipc_groups", groups, editor_commands_pb2.GetItemsResponse, True)
        await probe("ipc_save_copy", copy, Empty, False)
        await probe(
            "ipc_inject_drc_error", marker, board_commands_pb2.InjectDrcErrorResponse, False
        )
        self._capabilities, self._probed = result, instance
        return result
