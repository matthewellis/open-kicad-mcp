# SPDX-License-Identifier: Apache-2.0
"""The server's one view of KiCad: programs, live connection and capabilities."""

from __future__ import annotations

import os
import time
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal

from kipy.errors import ApiError
from kipy.proto.common.envelope_pb2 import ApiStatusCode

from .errors import OkmError
from .kicad.board.access import route_board as board_gate
from .kicad.capabilities import CapabilityView, Feature
from .kicad.cli import CliProbe, CliRunner
from .kicad.discovery import ProgramLocation, locate_cli, locate_gui
from .kicad.ipc import (
    SANDBOX_ENV,
    Endpoint,
    IpcFailure,
    IpcFailureKind,
    IpcTransportError,
    KiCadIpc,
    OpenDocument,
    classify,
    resolve_endpoint,
)
from .settings import Settings

EDITORS = ("pcb", "schematic")


def _format_features(version: str | None) -> Mapping[str, Feature]:
    major = (version or "").split(".", 1)[0]
    known = major in {"9", "10"}
    reason = None if known else "No exact write format is known for this KiCad version"
    return {"file_format_write_versions": Feature(known, "version_table", reason)}


@dataclass
class LiveStatus:
    """What KiCad's API said during one check."""

    endpoint: Endpoint
    responsive: bool = False
    timed_out: bool = False
    failure: IpcFailure | None = None
    version: str | None = None
    documents: list[OpenDocument] = field(default_factory=list[OpenDocument])
    unaddressable: list[str] = field(default_factory=list[str])
    elapsed_ms: int = 0

    def document_list(self) -> list[dict[str, str | None]]:
        return [{"type": d.type, "path": d.path} for d in self.documents]


@dataclass(frozen=True)
class BoardRoute:
    open_in_kicad: bool | None
    write_route: Literal["live", "file", "refused"]
    read_route: Literal["live", "saved"]
    reason: str


class KiCadAccess:
    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self._ipc: KiCadIpc | None = None
        self._runner: CliRunner | None = None
        self._view: tuple[str | None, CapabilityView] | None = None

    def cli(self) -> ProgramLocation:
        return locate_cli(self.settings.from_config("kicad_cli"))

    def cli_runner(self) -> CliRunner:
        """The shared kicad-cli runner. Raises ``not_found`` when kicad-cli is missing."""
        path = self.cli().require()
        if self._runner is None or self._runner.path != str(path):
            self._runner = CliRunner(
                path,
                timeout_s=self.settings.kicad_cli_timeout_s,
                concurrency=self.settings.kicad_cli_concurrency,
            )
        return self._runner

    def gui(self) -> ProgramLocation:
        return locate_gui(self.settings.from_config("kicad_binary"), cli=self.cli().path)

    def endpoint(self) -> Endpoint:
        """The endpoint, found without connecting. Raises when sandbox mode refuses it."""
        path = self.settings.config_path
        # The setting counts as much as the environment variable, so a script that builds its
        # own settings for tests can never reach the user's own KiCad.
        env = {**os.environ, SANDBOX_ENV: "1"} if self.settings.test_sandbox else None
        return resolve_endpoint(
            self.settings.from_config("ipc_endpoint"),
            config_path=str(path) if path else None,
            env=env,
        )

    def ipc(self) -> KiCadIpc:
        endpoint = self.endpoint()
        if self._ipc is None or self._ipc.endpoint != endpoint:
            self._ipc = KiCadIpc(endpoint, recv_timeout_s=self.settings.ipc_timeout_s)
        return self._ipc

    def capabilities(self) -> CapabilityView:
        try:
            ipc = self.ipc()
        except OkmError:  # refused by the sandbox: the program probes still work
            ipc = None
        path = ipc.endpoint.path if ipc else None
        if self._view is None or self._view[0] != path:
            usable = ipc if path is not None else None
            view = CapabilityView(self.cli(), usable, format_features=_format_features)
            self._view = (path, view)
        return self._view[1]

    async def cli_version(self) -> str | None:
        path = self.cli().path
        if path is None:
            return None
        try:
            return await CliProbe(path).version()
        except OkmError:
            return None

    async def live_status(self, timeout_s: float) -> LiveStatus:
        """Ping, then ask for the version and open documents. KiCad being absent is a result."""
        started = time.monotonic()
        ipc = self.ipc()
        status = LiveStatus(ipc.endpoint)
        if not ipc.endpoint.configured:
            status.failure = IpcFailure(
                IpcFailureKind.NOT_CONFIGURED, "No KiCad API socket was found."
            )
            return status
        ping = await ipc.ping(timeout_s)
        status.responsive, status.timed_out = ping.responsive, ping.timed_out
        status.failure = ping.ipc_failure
        if ping.responsive:
            try:
                status.version = (await ipc.version()).full
                for editor in EDITORS:
                    try:
                        status.documents.extend(await ipc.open_documents(editor))
                    except ApiError as exc:
                        if exc.code != ApiStatusCode.AS_UNHANDLED:
                            raise
                        status.unaddressable.append(editor)
            except (ApiError, IpcTransportError) as exc:
                status.failure = classify(exc)
            except OkmError as exc:
                failure = exc.fields.get("ipc_failure", {})
                kind = failure.get("kind", IpcFailureKind.REQUEST_FAILED)
                status.failure = IpcFailure(IpcFailureKind(kind), exc.message)
        status.elapsed_ms = round((time.monotonic() - started) * 1000)
        return status

    async def route_board(self, board: Path, status: LiveStatus) -> BoardRoute:
        """Whether an edit of ``board`` would go through KiCad, to the file, or be refused."""
        if status.timed_out:
            return BoardRoute(None, "refused", "saved", "kicad_not_responding")
        route = await board_gate(self.ipc(), board)
        outcome = route.identity.outcome
        is_open = {"holds_board": True, "other_or_none": False}.get(outcome)
        if route.write == "live":
            return BoardRoute(True, "live", "live", "open_in_kicad")
        if route.write == "file":
            reason = "not_open_in_kicad" if is_open is False else "kicad_unreachable"
            return BoardRoute(is_open, "file", "saved", reason)
        reason = (route.refusal.reason if route.refusal else None) or "kicad_not_responding"
        return BoardRoute(is_open, "refused", "saved", reason)
