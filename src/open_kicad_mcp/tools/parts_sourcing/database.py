# SPDX-License-Identifier: Apache-2.0
"""download_jlcpcb_database and get_jlcpcb_database_stats."""

from __future__ import annotations

from typing import Annotated, Any, Literal

import anyio.from_thread
from pydantic import Field

from open_kicad_mcp.errors import ErrorKind, OkmError
from open_kicad_mcp.kicad.safety import document_lock
from open_kicad_mcp.providers import jlcpcb_api
from open_kicad_mcp.providers.catalogue import Catalogue, age_in_days, open_catalogue
from open_kicad_mcp.providers.feed import build_catalogue
from open_kicad_mcp.providers.gate import require_provider
from open_kicad_mcp.providers.http import HttpClient
from open_kicad_mcp.server import ToolContext
from open_kicad_mcp.toolsets import Record, ToolInput, ToolOutput

from .common import in_thread


class TierCounts(Record):
    basic: int
    preferred: int
    extended: int


class DownloadInput(ToolInput):
    force: Annotated[
        bool,
        Field(description="Rebuild even when a catalogue exists; replaces any file at its path."),
    ] = False
    source: Annotated[
        Literal["community_feed", "community_sqlite", "jlcpcb_api"],
        Field(
            description="community_feed: the full public feed. community_sqlite: one SQLite file "
            "at OKM_JLCPCB_SQLITE_URL. jlcpcb_api: JLCPCB's official API, with the "
            "OKM_JLCPCB_* credentials."
        ),
    ] = "community_feed"


class DownloadOutput(ToolOutput):
    status: Literal["built", "already_exists"]
    path: str
    size_bytes: int
    part_count: int
    snapshot_observed_at: str | None
    # Only for status "built"
    source: str | None = None
    source_url: str | None = None
    tier_counts: TierCounts | None = None
    in_stock_count: int | None = None
    age_days: float | None = None
    stale: bool | None = None
    downloaded_bytes: int | None = None
    downloaded_chunks: int | None = None


class StatsInput(ToolInput):
    pass


class StatsOutput(ToolOutput):
    exists: bool
    path: str
    valid: Annotated[
        bool | None, Field(description="False when the file is not one of our catalogues.")
    ] = None
    reason: str | None = None
    note: str | None = None
    size_bytes: int | None = None
    schema_version: int | None = None
    source: str | None = None
    source_url: str | None = None
    part_count: int | None = None
    tier_counts: TierCounts | None = None
    in_stock_count: int | None = None
    snapshot_observed_at: str | None = None
    downloaded_at: str | None = None
    age_days: float | None = None
    stale: bool | None = None


def _summary(catalogue: Catalogue, ctx: ToolContext) -> dict[str, Any]:
    stats = catalogue.stats()
    age = age_in_days(catalogue.observed_at)
    stale = None if age is None else age >= ctx.settings.jlcpcb_stale_days
    if stale:
        ctx.warn(
            "stale_snapshot",
            f"The parts data is {age:g} days old; stock and prices may have changed.",
        )
    return {
        "source": catalogue.meta.get("source"),
        "source_url": catalogue.meta.get("source_url"),
        "part_count": stats.part_count,
        "tier_counts": TierCounts(**stats.tier_counts),
        "in_stock_count": stats.in_stock_count,
        "snapshot_observed_at": catalogue.observed_at,
        "age_days": age,
        "stale": stale,
    }


@in_thread
def download_jlcpcb_database(args: DownloadInput, ctx: ToolContext) -> DownloadOutput:
    settings = ctx.settings
    require_provider(settings, "jlcpcb")
    path = settings.jlcpcb_catalogue.resolve()
    if path.is_dir():
        raise OkmError(
            ErrorKind.INVALID_CONFIGURATION,
            f"The catalogue path {path} is a directory.",
            reason="path",
            field="OKM_JLCPCB_DB",
            path=str(path),
        )
    with document_lock(path, settings.lock_dir, timeout=0):
        if path.exists() and not args.force:
            with open_catalogue(path) as catalogue:
                return DownloadOutput(
                    status="already_exists",
                    path=str(path),
                    size_bytes=path.stat().st_size,
                    part_count=catalogue.stats().part_count,
                    snapshot_observed_at=catalogue.observed_at,
                )
        setting, url = {
            "community_feed": ("OKM_JLCPCB_FEED_URL", settings.jlcpcb_feed_url),
            "community_sqlite": ("OKM_JLCPCB_SQLITE_URL", settings.jlcpcb_sqlite_url),
            "jlcpcb_api": ("OKM_JLCPCB_API_URL", settings.jlcpcb_api_url),
        }[args.source]
        client = HttpClient(settings, setting, checkpoint=anyio.from_thread.check_cancelled)
        if args.source == "jlcpcb_api":
            jlcpcb_api.check_credentials(client)
        build = build_catalogue(
            args.source,
            url,
            path,
            settings.data_dir / "jlcpcb" / "cache" / args.source,
            client,
        )
        if build.partial:
            ctx.warn(
                "partial_catalogue",
                f"The API listing stopped early, so the catalogue holds only the parts "
                f"fetched before: {build.partial}",
            )
        if build.skipped_rows:
            ctx.warn("rows_skipped", f"{build.skipped_rows} rows had no valid LCSC number.")
        with open_catalogue(path) as catalogue:
            return DownloadOutput(
                status="built",
                path=str(path),
                size_bytes=path.stat().st_size,
                downloaded_bytes=build.downloaded_bytes,
                downloaded_chunks=build.downloaded_chunks,
                **_summary(catalogue, ctx),
            )


@in_thread
def get_jlcpcb_database_stats(args: StatsInput, ctx: ToolContext) -> StatsOutput:
    path = ctx.settings.jlcpcb_catalogue
    if not path.exists():
        return StatsOutput(
            exists=False,
            path=str(path),
            note="Build the catalogue with download_jlcpcb_database (needs OKM_ENABLE_JLCPCB=1).",
        )
    try:
        with open_catalogue(path) as catalogue:
            return StatsOutput(
                exists=True,
                valid=True,
                path=str(path),
                size_bytes=path.stat().st_size,
                schema_version=int(catalogue.meta["schema_version"]),
                downloaded_at=catalogue.meta.get("downloaded_at"),
                **_summary(catalogue, ctx),
            )
    except OkmError as exc:
        if exc.reason != "foreign_catalogue_schema":
            raise
        return StatsOutput(
            exists=True, valid=False, path=str(path), reason=exc.reason, note=exc.message
        )
