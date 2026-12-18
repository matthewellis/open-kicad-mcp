# SPDX-License-Identifier: Apache-2.0
"""Merged view of what the available KiCad can do (architecture 4.6, A-META-04)."""

from __future__ import annotations

import asyncio
import time
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING, Any, Literal

from ..errors import OkmError
from .cli import CliProbe
from .discovery import ProgramLocation

if TYPE_CHECKING:  # kicad-python is an optional dependency
    from .ipc import IpcFailure, KiCadIpc, PingResult

Evidence = Literal["ipc", "cli", "version_table"]
CACHE_TTL_S = 60.0

IPC_FEATURES = (
    "ipc_board_edit",
    "ipc_flip_items",
    "ipc_selection",
    "ipc_schematic_documents",
    "ipc_save_copy",
    "ipc_board_origin",
    "ipc_groups",
    "ipc_inject_drc_error",
)
# feature -> (command, flag that must exist)
CLI_FEATURES: dict[str, tuple[str, str | None]] = {
    "cli_pcb_import": ("pcb import", None),
    "cli_sch_erc_json": ("sch erc", "--format"),
    "cli_pcb_drc_json": ("pcb drc", "--format"),
    "cli_pcb_drc_refill_zones": ("pcb drc", "--refill-zones"),
    "cli_single_gerber": ("pcb export gerber", None),
    "cli_sch_export_hpgl": ("sch export hpgl", None),
    "cli_pcb_export_stats": ("pcb export stats", None),
    "cli_pcb_upgrade": ("pcb upgrade", None),
    "cli_sch_upgrade": ("sch upgrade", None),
}


@dataclass(frozen=True)
class Feature:
    available: bool
    evidence: Evidence
    reason: str | None = None

    def to_dict(self) -> dict[str, Any]:
        body: dict[str, Any] = {"available": self.available, "evidence": self.evidence}
        return body if self.reason is None else {**body, "reason": self.reason}


# Hook for kicad/formats.py: given the KiCad version, or None when unknown, return the
# file-format features (at least ``file_format_write_versions``).
FormatFeatures = Callable[[str | None], Mapping[str, Feature]]


def _no_format_features(_version: str | None) -> Mapping[str, Feature]:
    reason = "No file-format table is registered"
    return {"file_format_write_versions": Feature(False, "version_table", reason)}


@dataclass(frozen=True)
class Capabilities:
    kicad_version: str | None
    api_version: str | None
    probed_at_ms: int
    features: Mapping[str, Feature]
    cli_version: str | None = None
    cli_status: Literal["ok", "not_found", "timeout", "failed"] = "not_found"
    cli_message: str | None = None
    ipc_reachable: bool | None = None
    ipc_timed_out: bool = False
    ipc_failure: IpcFailure | None = None
    age_s: float = field(default=0.0, compare=False)

    def to_dict(self) -> dict[str, Any]:
        """The ``capabilities`` section of ``get_server_info``."""
        return {
            "kicad_version": self.kicad_version,
            "api_version": self.api_version,
            "probed_at_ms": self.probed_at_ms,
            "features": {name: f.to_dict() for name, f in sorted(self.features.items())},
        }


class CapabilityView:
    """Builds and caches ``Capabilities``. A failed probe is data here, never an exception."""

    def __init__(
        self,
        cli: ProgramLocation,
        ipc: KiCadIpc | None,
        *,
        format_features: FormatFeatures = _no_format_features,
        ttl_s: float = CACHE_TTL_S,
    ) -> None:
        self._cli = cli
        self._ipc = ipc
        self._format_features = format_features
        self._ttl_s = ttl_s
        self._cached: tuple[float, Capabilities] | None = None
        self._lock = asyncio.Lock()

    def cached(self) -> Capabilities | None:
        """The last result with its age, without probing (``probe: false``)."""
        if self._cached is None:
            return None
        taken, value = self._cached
        return replace(value, age_s=time.monotonic() - taken)

    async def get(self, *, timeout_s: float = 5.0, refresh: bool = False) -> Capabilities:
        async with self._lock:
            if not refresh and (value := self.cached()) is not None and value.age_s < self._ttl_s:
                return value
            value = await self._probe(timeout_s)
            self._cached = (time.monotonic(), value)
            return value

    async def _probe(self, timeout_s: float) -> Capabilities:
        cli, ipc = await asyncio.gather(self._probe_cli(timeout_s), self._probe_ipc(timeout_s))
        cli_version, status, message, cli_features = cli
        ping, ipc_version, api_version, ipc_features = ipc
        version = ipc_version or cli_version
        return Capabilities(
            kicad_version=version,
            api_version=api_version,
            probed_at_ms=int(time.time() * 1000),
            features={**cli_features, **ipc_features, **self._format_features(version)},
            cli_version=cli_version,
            cli_status=status,
            cli_message=message,
            ipc_reachable=None if ping is None else ping.responsive,
            ipc_timed_out=ping is not None and ping.timed_out,
            ipc_failure=None if ping is None else ping.ipc_failure,
        )

    async def _probe_cli(
        self, timeout_s: float
    ) -> tuple[
        str | None,
        Literal["ok", "not_found", "timeout", "failed"],
        str | None,
        dict[str, Feature],
    ]:
        def absent(reason: str) -> dict[str, Feature]:
            return {name: Feature(False, "cli", reason) for name in CLI_FEATURES}

        if self._cli.path is None:
            return None, "not_found", "kicad-cli was not found", absent("kicad-cli was not found")
        probe = CliProbe(self._cli.path, timeout_s=timeout_s)
        version: str | None = None
        features: dict[str, Feature] = {}
        try:
            version = await probe.version()
            for name, (command, flag) in CLI_FEATURES.items():
                if flag is None:
                    found = await probe.has_subcommand(command)
                else:
                    found = await probe.has_flag(command, flag)
                wanted = command if flag is None else f"{command} {flag}"
                reason = None if found else f"kicad-cli has no `{wanted}`"
                features[name] = Feature(found, "cli", reason)
        except OkmError as exc:
            status = {"timeout": "timeout", "kicad_cli_not_found": "not_found"}.get(
                exc.reason or "", "failed"
            )
            merged = {**absent(exc.message), **features}
            return version, status, exc.message, merged  # type: ignore[return-value]
        return version, "ok", None, features

    async def _probe_ipc(
        self, timeout_s: float
    ) -> tuple[PingResult | None, str | None, str | None, dict[str, Feature]]:
        def absent(reason: str) -> dict[str, Feature]:
            return {name: Feature(False, "ipc", reason) for name in IPC_FEATURES}

        if self._ipc is None:
            return None, None, None, absent("No KiCad IPC endpoint is configured")
        ipc = self._ipc
        ping = await ipc.ping(timeout_s)
        if not ping.responsive:
            failure = ping.ipc_failure
            return ping, None, None, absent(failure.message if failure else "KiCad did not answer")
        found: dict[str, Feature] = {}
        version: str | None = None

        async def collect() -> None:
            nonlocal version
            version = (await ipc.version()).full
            for name, item in (await ipc.capabilities()).items():
                found[name] = Feature(item.available, "ipc", item.reason)

        work: Awaitable[None] = collect()
        try:
            await asyncio.wait_for(work, timeout_s)
        except TimeoutError:
            return ping, version, version, {**absent("The probe timed out"), **found}
        except OkmError as exc:
            return ping, version, version, {**absent(exc.message), **found}
        # KiCad versions its API with the program: GetVersion is the only version it reports.
        return ping, version, version, found
