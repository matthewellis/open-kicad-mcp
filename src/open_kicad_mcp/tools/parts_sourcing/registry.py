# SPDX-License-Identifier: Apache-2.0
"""search_parts_registry, get_registry_part and download_registry_part (A-PRT-10)."""

from __future__ import annotations

from typing import Annotated, Any, Literal

from anyio.from_thread import check_cancelled
from pydantic import Field

from open_kicad_mcp.errors import ErrorKind, OkmError
from open_kicad_mcp.providers import registry
from open_kicad_mcp.providers.gate import require_provider
from open_kicad_mcp.providers.http import HttpClient
from open_kicad_mcp.server import ToolContext
from open_kicad_mcp.settings import resolve_path
from open_kicad_mcp.toolsets import Record, ToolInput, ToolOutput

from .common import in_thread, invalid

PartId = Annotated[str, Field(min_length=1, max_length=200, description="Registry part id.")]


def _connect(ctx: ToolContext) -> tuple[str, HttpClient]:
    require_provider(ctx.settings, "parts_registry")
    base = registry.base_url(ctx.settings)
    return base, registry.client(ctx.settings, check_cancelled)


# search_parts_registry ---------------------------------------------------------------------------


class SearchRegistryInput(ToolInput):
    query: Annotated[
        str,
        Field(
            description="Words that must all occur in the name, id, keywords, family, "
            "category or manufacturer, ignoring case."
        ),
    ]
    category: Annotated[str | None, Field(description="Part of the category or family name.")] = (
        None
    )
    verified_only: bool = False
    limit: Annotated[int, Field(ge=1, le=100)] = 10


class RegistryHit(Record):
    id: str
    name: str
    category: str
    family: str
    manufacturer: str
    verified: bool
    pin_count: int | None
    has_symbol: bool
    has_footprint: bool
    has_3d_model: bool
    page_url: str | None


class SearchRegistryOutput(ToolOutput):
    registry: str
    parts_searched: int
    count: int
    total_matches: int
    truncated: bool
    results: list[RegistryHit]
    hint: str | None = None


def _hit(entry: dict[str, Any]) -> RegistryHit:
    files = registry.files_of(entry)
    pins = entry.get("pins")
    text = registry.text
    return RegistryHit(
        id=text(entry.get("id")),
        name=text(entry.get("name")) or text(entry.get("id")),
        category=text(entry.get("category")),
        family=text(entry.get("family")),
        manufacturer=text(entry.get("manufacturer")),
        verified=entry.get("verified") is True,
        pin_count=pins if isinstance(pins, int) and not isinstance(pins, bool) else None,
        has_symbol="symbol" in files,
        has_footprint="footprint" in files,
        has_3d_model="model_3d" in files or entry.get("has_3d") is True,
        page_url=text(entry.get("page")) or None,
    )


@in_thread
def search_parts_registry(args: SearchRegistryInput, ctx: ToolContext) -> SearchRegistryOutput:
    tokens = args.query.lower().split()
    if not tokens:
        raise invalid("The query is empty.", "query", "empty")
    base, http = _connect(ctx)
    parts = registry.index(http, base)
    found = [
        p
        for p in parts
        if registry.matches(p, tokens, args.category)
        and (not args.verified_only or p.get("verified") is True)
    ]
    found.sort(key=lambda p: registry.rank(p, args.query))
    results = [_hit(p) for p in found[: args.limit]]
    return SearchRegistryOutput(
        registry=http.shown(base),
        parts_searched=len(parts),
        count=len(results),
        total_matches=len(found),
        truncated=len(found) > len(results),
        results=results,
        hint=None
        if results
        else "Nothing matched. If the part is not in the registry, generate a custom symbol "
        "and footprint instead.",
    )


# get_registry_part -------------------------------------------------------------------------------


class GetRegistryPartInput(ToolInput):
    id: PartId


class RegistryFile(Record):
    kind: Literal["footprint", "symbol", "model_3d", "other"]
    url: str
    allowed: Annotated[
        bool, Field(description="False when download_registry_part would refuse its host.")
    ]


class GetRegistryPartOutput(ToolOutput):
    id: str
    name: str
    description: str
    license: str
    datasheet_url: str | None
    files: list[RegistryFile]
    provenance: dict[str, Any]
    parameters: dict[str, Any]
    registry: str


@in_thread
def get_registry_part(args: GetRegistryPartInput, ctx: ToolContext) -> GetRegistryPartOutput:
    base, http = _connect(ctx)
    part = registry.record(http, base, args.id)
    text = registry.text
    hosts = ctx.settings.parts_registry_asset_hosts
    files = [
        RegistryFile(
            kind=kind if kind in ("footprint", "symbol", "model_3d") else "other",  # pyright: ignore[reportArgumentType]
            url=url,
            allowed=registry.allowed_asset(url, base, hosts) is None,
        )
        for kind, url in registry.files_of(part).items()
    ]

    def mapping(key: str) -> dict[str, Any]:
        value = part.get(key)
        return value if isinstance(value, dict) else {}  # pyright: ignore[reportUnknownVariableType]

    return GetRegistryPartOutput(
        id=text(part.get("id")) or args.id,
        name=text(part.get("name")) or args.id,
        description=text(part.get("description")),
        license=text(part.get("license")) or "unknown",
        datasheet_url=text(part.get("datasheet")) or None,
        files=files,
        provenance=mapping("provenance"),
        parameters=mapping("parameters"),
        registry=http.shown(base),
    )


# download_registry_part --------------------------------------------------------------------------


class DownloadRegistryPartInput(ToolInput):
    id: PartId
    format: Annotated[
        registry.Format,
        Field(description="kicad_mod: footprint. kicad_sym: symbol library. step: 3D model."),
    ]
    dest_dir: Annotated[str, Field(description="Existing directory to write the file into.")]
    overwrite: Annotated[bool, Field(description="Replace a file of the same name.")] = False


class DownloadRegistryPartOutput(ToolOutput):
    id: str
    format: str
    source_url: str
    path: str
    bytes: int
    license: str
    next_steps: list[str]


def _next_steps(fmt: str, folder: str) -> list[str]:
    if fmt == "kicad_mod":
        if folder.endswith(".pretty"):
            return [f"Register {folder} with register_footprint_library if it is not yet."]
        return [
            "Move the file into a .pretty folder and register it with register_footprint_library."
        ]
    if fmt == "kicad_sym":
        return ["Register the file with register_symbol_library to use its symbols."]
    return ["Point a footprint's 3D model at the file to show it in the 3D viewer."]


@in_thread
def download_registry_part(
    args: DownloadRegistryPartInput, ctx: ToolContext
) -> DownloadRegistryPartOutput:
    settings = ctx.settings
    require_provider(settings, "parts_registry")
    folder = resolve_path(args.dest_dir, settings)
    if not folder.is_dir():
        raise OkmError(
            ErrorKind.NOT_FOUND,
            f"{folder} is not an existing directory.",
            what="directory",
            path=str(folder),
        )
    base = registry.base_url(settings)
    hosts = settings.parts_registry_asset_hosts

    def check(url: str) -> None:
        if reason := registry.allowed_asset(url, base, hosts):
            raise registry.blocked(reason)

    http = registry.client(settings, check_cancelled, check)
    part = registry.record(http, base, args.id)
    key, extensions = registry.FORMATS[args.format]
    files = registry.files_of(part)
    url = files.get(key)
    if url is None:
        raise OkmError(
            ErrorKind.NOT_FOUND,
            f"The part {args.id} has no {key} file.",
            what="registry_file",
            name=key,
            available=sorted(files),
        )
    check(url)
    target = folder / registry.file_name(url, args.id, extensions)
    if target.exists() and not args.overwrite:
        raise registry.exists(target)
    saved = registry.save(
        http, url, target, settings.data_dir / "registry" / "cache", overwrite=args.overwrite
    )
    return DownloadRegistryPartOutput(
        id=args.id,
        format=args.format,
        source_url=http.shown(url),
        path=str(saved.path),
        bytes=saved.size,
        license=registry.text(part.get("license")) or "unknown",
        next_steps=_next_steps(args.format, str(folder)),
    )
