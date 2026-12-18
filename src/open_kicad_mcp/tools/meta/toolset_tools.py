# SPDX-License-Identifier: Apache-2.0
"""Meta-tools that list, load, unload and search toolsets."""

from __future__ import annotations

from collections.abc import Iterable
from typing import Annotated

from pydantic import Field

from open_kicad_mcp.errors import ErrorKind, OkmError
from open_kicad_mcp.handles import encode_profile
from open_kicad_mcp.search import search
from open_kicad_mcp.server import PROFILE_META_KEY, ToolContext
from open_kicad_mcp.toolsets import Record, ToolInput, ToolOutput, ToolSpec

Profile = Annotated[
    str | None,
    Field(description=f"Toolset profile handle; overrides the _meta key {PROFILE_META_KEY}."),
]
Names = Annotated[
    str | Annotated[list[str], Field(min_length=1, max_length=64)],
    Field(description="One toolset name or a list of names."),
]


class ToolsetInfo(Record):
    name: str
    description: str
    tool_count: int
    visible_count: int


class ToolsetListing(ToolsetInfo):
    domain: str
    loaded: bool
    tools: list[str] | None = None


def _counts(ctx: ToolContext, name: str) -> tuple[int, int]:
    registry = ctx.app.registry
    return len(registry.toolsets[name].tools), len(registry.permitted(name, ctx.settings.mode))


class ListToolsetsInput(ToolInput):
    toolset_profile: Profile = None
    include_tools: Annotated[bool, Field(description="Also list each toolset's tool names.")] = (
        False
    )


class ListToolsetsOutput(ToolOutput):
    mode: str
    profile_source: str
    toolsets: list[ToolsetListing]
    loaded_count: int
    total_tools: int
    total_visible_tools: int
    meta_tools: list[str]
    hint: str


async def list_toolsets(args: ListToolsetsInput, ctx: ToolContext) -> ListToolsetsOutput:
    ctx.use_profile(args.toolset_profile)
    registry, mode = ctx.app.registry, ctx.settings.mode
    listing: list[ToolsetListing] = []
    for toolset in registry.toolsets.values():
        total, visible = _counts(ctx, toolset.name)
        names = [t.name for t in registry.permitted(toolset.name, mode)]
        listing.append(
            ToolsetListing(
                name=toolset.name,
                domain=toolset.domain,
                description=toolset.description,
                tool_count=total,
                visible_count=visible,
                loaded=toolset.name in ctx.loaded,
                tools=names if args.include_tools else None,
            )
        )
    return ListToolsetsOutput(
        mode=mode,
        profile_source=ctx.profile_source,
        toolsets=listing,
        loaded_count=len(ctx.loaded),
        total_tools=sum(t.tool_count for t in listing),
        total_visible_tools=sum(t.visible_count for t in listing),
        meta_tools=[t.name for t in registry.meta],
        hint="Call load_toolset to use a toolset; unload_toolset keeps the context small.",
    )


class LoadToolsetInput(ToolInput):
    name: Names
    toolset_profile: Profile = None


class LoadToolsetOutput(ToolOutput):
    loaded: list[str]
    already_loaded: list[str]
    unknown: list[str]
    available: list[str] | None = None
    tools_added: int
    tools: list[str]
    toolset_profile: str
    profile_source: str
    list_changed: bool
    hint: str


def _split(names: Iterable[str], ctx: ToolContext) -> tuple[list[str], list[str]]:
    clean = list(dict.fromkeys(n.strip().replace("-", "_") for n in names))
    known = [n for n in clean if n in ctx.app.registry.toolsets]
    unknown = [n for n in clean if n not in ctx.app.registry.toolsets]
    if not known:
        raise OkmError(
            ErrorKind.INVALID_ARGUMENT,
            "No known toolset was named: " + ", ".join(unknown),
            field="name",
            reason="unknown_toolset",
            hint="Call list_toolsets for the available names.",
        )
    return known, unknown


async def load_toolset(args: LoadToolsetInput, ctx: ToolContext) -> LoadToolsetOutput:
    ctx.use_profile(args.toolset_profile)
    names = [args.name] if isinstance(args.name, str) else args.name
    known, unknown = _split(names, ctx)
    added = [n for n in known if n not in ctx.loaded]
    already = [n for n in known if n in ctx.loaded]
    changed = ctx.set_loaded([*ctx.loaded, *added])
    tools = [t.name for n in added for t in ctx.app.registry.permitted(n, ctx.settings.mode)]
    for name in added:
        if not ctx.app.registry.permitted(name, ctx.settings.mode):
            ctx.warn("toolset_empty_in_mode", f"{name} has no tools in {ctx.settings.mode} mode.")
    stateful_hint = "List the tools again to see the new ones; some clients do so next turn."
    handle_hint = f"Send toolset_profile in _meta[{PROFILE_META_KEY!r}] on later requests."
    return LoadToolsetOutput(
        loaded=added,
        already_loaded=already,
        unknown=unknown,
        available=list(ctx.app.registry.toolsets) if unknown else None,
        tools_added=len(tools),
        tools=tools,
        toolset_profile=encode_profile(ctx.loaded),
        profile_source=ctx.profile_source,
        list_changed=changed,
        hint=stateful_hint if ctx.stateful else handle_hint,
    )


class UnloadToolsetInput(ToolInput):
    name: Names
    toolset_profile: Profile = None


class UnloadToolsetOutput(ToolOutput):
    unloaded: list[str]
    not_loaded: list[str]
    unknown: list[str]
    tools_removed: int
    toolset_profile: str
    profile_source: str
    list_changed: bool
    active_toolsets: list[str]


async def unload_toolset(args: UnloadToolsetInput, ctx: ToolContext) -> UnloadToolsetOutput:
    ctx.use_profile(args.toolset_profile)
    if args.name == "all":
        known, unknown = list(ctx.loaded), list[str]()
    else:
        known, unknown = _split([args.name] if isinstance(args.name, str) else args.name, ctx)
    removed = [n for n in known if n in ctx.loaded]
    absent = [n for n in known if n not in ctx.loaded]
    changed = ctx.set_loaded(n for n in ctx.loaded if n not in removed)
    return UnloadToolsetOutput(
        unloaded=removed,
        not_loaded=absent,
        unknown=unknown,
        tools_removed=sum(_counts(ctx, n)[1] for n in removed),
        toolset_profile=encode_profile(ctx.loaded),
        profile_source=ctx.profile_source,
        list_changed=changed,
        active_toolsets=list(ctx.loaded),
    )


class ActiveToolsetsInput(ToolInput):
    toolset_profile: Profile = None


class ActiveToolsetsOutput(ToolOutput):
    active_toolsets: list[ToolsetInfo]
    total_active_tools: int
    toolset_profile: str
    profile_source: str
    mode: str
    eager: bool
    auto_load: bool


async def get_active_toolsets(args: ActiveToolsetsInput, ctx: ToolContext) -> ActiveToolsetsOutput:
    ctx.use_profile(args.toolset_profile)
    active: list[ToolsetInfo] = []
    for name in ctx.loaded:
        total, visible = _counts(ctx, name)
        description = ctx.app.registry.toolsets[name].description
        active.append(
            ToolsetInfo(name=name, description=description, tool_count=total, visible_count=visible)
        )
    return ActiveToolsetsOutput(
        active_toolsets=active,
        total_active_tools=sum(t.visible_count for t in active),
        toolset_profile=encode_profile(ctx.loaded),
        profile_source=ctx.profile_source,
        mode=ctx.settings.mode,
        eager=ctx.settings.eager_toolsets,
        auto_load=ctx.settings.auto_load_toolsets,
    )


class SearchToolsInput(ToolInput):
    query: Annotated[str, Field(min_length=1, max_length=200, pattern=r"\S")]
    toolset: Annotated[str | None, Field(description="Search this toolset only.")] = None
    include_unloaded: bool = True
    limit: Annotated[int, Field(ge=1, le=50)] = 10
    toolset_profile: Profile = None


class ToolMatch(Record):
    tool: str
    toolset: str | None
    loaded: bool
    score: float
    mode_class: str
    summary: str


class SearchToolsOutput(ToolOutput):
    query: str
    count: int
    total_matches: int
    truncated: bool
    matches: list[ToolMatch]
    toolsets_to_load: list[str]
    hint: str


async def search_tools(args: SearchToolsInput, ctx: ToolContext) -> SearchToolsOutput:
    ctx.use_profile(args.toolset_profile)
    registry = ctx.app.registry
    if args.toolset is not None and args.toolset not in registry.toolsets:
        raise OkmError(
            ErrorKind.INVALID_ARGUMENT,
            f"Unknown toolset: {args.toolset}",
            field="toolset",
            reason="unknown_toolset",
        )
    ranked, relaxed = search(registry, args.query, ctx.settings.mode, ctx.loaded)
    found = [
        ToolMatch(
            tool=tool.name,
            toolset=owner,
            loaded=owner is None or owner in ctx.loaded,
            score=score,
            mode_class=tool.mode_class,
            summary=tool.summary if len(tool.summary) <= 200 else tool.summary[:199] + "…",
        )
        for tool, owner, score in ranked
        if args.toolset is None or owner == args.toolset
    ]
    if not args.include_unloaded:
        found = [m for m in found if m.loaded]
    matches = found[: args.limit]
    if relaxed and matches:
        ctx.warn("relaxed_match", "No tool matched every word, so any-word matches are listed.")
    to_load = dict.fromkeys(m.toolset for m in matches if m.toolset and not m.loaded)
    if not matches:
        hint = "Nothing matched. Call list_toolsets to browse the catalogue."
    elif to_load:
        hint = "Call load_toolset with toolsets_to_load to use the tools that are not loaded."
    else:
        hint = "Every listed tool is ready to call."
    return SearchToolsOutput(
        query=args.query,
        count=len(matches),
        total_matches=len(found),
        truncated=len(found) > len(matches),
        matches=matches,
        toolsets_to_load=list(to_load),
        hint=hint,
    )


TOOLSET_TOOLS = (
    ToolSpec(
        name="list_toolsets",
        description="List every toolset with its description, tool counts and load state. "
        "Start here to discover what the server can do.",
        input=ListToolsetsInput,
        output=ListToolsetsOutput,
        handler=list_toolsets,
        aliases=("list_toolboxes", "list_tool_categories", "get_category_tools"),
    ),
    ToolSpec(
        name="load_toolset",
        description="Make the tools of one or more toolsets visible and callable.",
        input=LoadToolsetInput,
        output=LoadToolsetOutput,
        handler=load_toolset,
        read_only=False,
        aliases=("open_toolbox",),
    ),
    ToolSpec(
        name="unload_toolset",
        description='Hide one or more toolsets to keep the tool list small; "all" hides '
        "every toolset.",
        input=UnloadToolsetInput,
        output=UnloadToolsetOutput,
        handler=unload_toolset,
        read_only=False,
        aliases=("close_toolbox",),
    ),
    ToolSpec(
        name="get_active_toolsets",
        description="Report which toolsets are loaded for this caller, with the profile handle.",
        input=ActiveToolsetsInput,
        output=ActiveToolsetsOutput,
        handler=get_active_toolsets,
    ),
    ToolSpec(
        name="search_tools",
        description="Find tools by what they do, including tools in toolsets that are not "
        "loaded. Returns a ranked list that says which toolset to load.",
        input=SearchToolsInput,
        output=SearchToolsOutput,
        handler=search_tools,
    ),
)
