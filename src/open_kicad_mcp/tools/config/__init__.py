# SPDX-License-Identifier: Apache-2.0
"""Tool domain: config. Spec: docs/spec/01-tools/config.md."""

from __future__ import annotations

from pathlib import Path
from typing import Annotated, Any, Literal

from pydantic import Field, JsonValue, StringConstraints

from open_kicad_mcp.errors import ErrorKind, OkmError
from open_kicad_mcp.projects import resolve_project
from open_kicad_mcp.server import ToolContext
from open_kicad_mcp.settings import resolve_path
from open_kicad_mcp.toolsets import ToolInput, ToolOutput, Toolset, ToolSpec

from . import kicad_settings, store

ProjectPath = Annotated[
    str, Field(description="Project file (.kicad_pro), its directory, or a file of the project.")
]
Revision = Annotated[
    str | None, Field(description="Fail with conflict if the file's revision differs.")
]


def _user_path(ctx: ToolContext) -> Path:
    return ctx.settings.data_dir / "config.json"


def _project_path(raw: str, ctx: ToolContext) -> Path:
    directory = resolve_project(raw, ctx.settings).directory
    # Resolving again catches an .okm symlink that leads outside the allowed roots.
    return resolve_path(str(directory / ".okm" / "project.json"), ctx.settings)


def _warn_unknown(ctx: ToolContext, prefs: store.Preferences) -> None:
    for key in prefs.unknown:
        ctx.warn("unknown_key", f"{key} is not a known preference; it is kept as it is.")


class NoInput(ToolInput):
    pass


class UserConfigOutput(ToolOutput):
    config: dict[str, Any]
    filled_from_defaults: list[str]
    path: str
    source: Literal["file", "defaults"]
    revision: str | None


async def get_user_config(args: NoInput, ctx: ToolContext) -> UserConfigOutput:
    prefs = store.load(_user_path(ctx))
    _warn_unknown(ctx, prefs)
    config = store.merge(store.DEFAULTS, prefs.data)
    present = set(store.leaves(prefs.data))
    return UserConfigOutput(
        config=config,
        filled_from_defaults=[leaf for leaf in store.leaves(config) if leaf not in present],
        path=str(prefs.path),
        source="defaults" if prefs.raw is None else "file",
        revision=prefs.revision,
    )


class SetUserConfigInput(ToolInput):
    key_path: Annotated[
        str, Field(description="Dotted key path, for example fab_constraints.layer_count.")
    ]
    value: Annotated[JsonValue, Field(description="The new value; required unless unset.")] = None
    unset: Annotated[bool, Field(description="Remove the key instead of setting it.")] = False
    expected_revision: Revision = None


class SetProjectConfigInput(SetUserConfigInput):
    project: ProjectPath


class SetConfigOutput(ToolOutput):
    config: dict[str, Any]
    path: str
    project_dir: str | None = None
    key_path: str
    value: JsonValue
    created: bool
    changed: bool
    revision: str | None


def _set(path: Path, args: SetUserConfigInput, ctx: ToolContext) -> SetConfigOutput:
    if not args.unset and "value" not in args.model_fields_set:
        raise OkmError(
            ErrorKind.INVALID_ARGUMENT,
            "Give a value, or set unset to true.",
            field="value",
            reason="missing",
        )
    before = store.load(path, tolerate_schema=True)
    if args.expected_revision is not None and args.expected_revision != before.revision:
        raise OkmError(
            ErrorKind.CONFLICT,
            "The file changed since it was read.",
            reason="revision_mismatch",
            paths=[str(path)],
        )
    edited = store.edit(before.data, args.key_path, args.value, args.unset)
    changed = False
    if edited:
        store.validate_write(before.data)
        changed = store.save(before, before.data, args.expected_revision, ctx.settings.lock_dir)
    after = store.load(path, tolerate_schema=not edited)
    _warn_unknown(ctx, after)
    value: Any = after.data
    for segment in args.key_path.split("."):
        value = value.get(segment) if isinstance(value, dict) else None  # pyright: ignore[reportUnknownVariableType,reportUnknownMemberType]
    return SetConfigOutput(
        config=after.data,
        path=str(path),
        key_path=args.key_path,
        value=value,  # pyright: ignore[reportUnknownArgumentType]
        created=changed and before.raw is None,
        changed=changed,
        revision=after.revision,
    )


async def set_user_config(args: SetUserConfigInput, ctx: ToolContext) -> SetConfigOutput:
    return _set(_user_path(ctx), args, ctx)


async def set_project_config(args: SetProjectConfigInput, ctx: ToolContext) -> SetConfigOutput:
    path = _project_path(args.project, ctx)
    output = _set(path, args, ctx)
    output.project_dir = str(path.parent.parent)
    return output


class ProjectConfigInput(ToolInput):
    project: ProjectPath


class ProjectConfigOutput(ToolOutput):
    config: dict[str, Any]
    path: str
    project_dir: str
    source: Literal["file", "absent"]
    revision: str | None


async def get_project_config(args: ProjectConfigInput, ctx: ToolContext) -> ProjectConfigOutput:
    prefs = store.load(_project_path(args.project, ctx))
    _warn_unknown(ctx, prefs)
    return ProjectConfigOutput(
        config=prefs.data,
        path=str(prefs.path),
        project_dir=str(prefs.path.parent.parent),
        source="absent" if prefs.raw is None else "file",
        revision=prefs.revision,
    )


class EffectiveConfigInput(ToolInput):
    project: ProjectPath | None = None


class EffectiveConfigOutput(ToolOutput):
    effective_config: dict[str, Any]
    sources: dict[str, str]
    origins: dict[str, str]
    paths: dict[str, str | None]
    revisions: dict[str, str | None]


def _levels(
    project: str | None, ctx: ToolContext
) -> tuple[store.Preferences, store.Preferences | None, dict[str, str]]:
    user = store.load(_user_path(ctx))
    prefs = store.load(_project_path(project, ctx)) if project is not None else None
    sources = {"user": "defaults" if user.raw is None else "file", "project": "not_requested"}
    if prefs is not None:
        sources["project"] = "absent" if prefs.raw is None else "file"
    return user, prefs, sources


async def get_effective_config(
    args: EffectiveConfigInput, ctx: ToolContext
) -> EffectiveConfigOutput:
    user, project, sources = _levels(args.project, ctx)
    project_data = project.data if project else {}
    for prefs in (user, project):
        if prefs:
            _warn_unknown(ctx, prefs)
    effective = store.merge(store.merge(store.DEFAULTS, user.data), project_data)
    effective["design_guidelines"] = [
        {**entry, "scope": scope}
        for scope, data in (("user", user.data), ("project", project_data))
        for entry in data.get("design_guidelines", [])
    ]
    from_user, from_project = set(store.leaves(user.data)), set(store.leaves(project_data))
    origins = {
        leaf: "project" if leaf in from_project else "user" if leaf in from_user else "default"
        for leaf in store.leaves(effective)
    }
    if store.via_conflict(effective):
        ctx.warn(
            "effective_constraint_violation",
            "Merged, fab_constraints.min_via_diameter_mm does not exceed min_via_drill_mm.",
        )
    return EffectiveConfigOutput(
        effective_config=effective,
        sources=sources,
        origins=origins,
        paths={"user": str(user.path), "project": str(project.path) if project else None},
        revisions={"user": user.revision, "project": project.revision if project else None},
    )


Tag = Annotated[str, StringConstraints(min_length=1, max_length=40)]


class AddGuidelineInput(ToolInput):
    text: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=2000)]
    scope: Literal["project", "user"] = "project"
    project: Annotated[ProjectPath | None, Field(description="Required for project scope.")] = None
    tags: Annotated[list[Tag], Field(max_length=10)] = []
    expected_revision: Revision = None


class AddGuidelineOutput(ToolOutput):
    guideline: dict[str, Any]
    scope: str
    path: str
    created: bool
    changed: bool
    revision: str | None


def _scope_path(scope: str, project: str | None, ctx: ToolContext) -> Path:
    if scope == "user":
        return _user_path(ctx)
    if project is None:
        raise OkmError(
            ErrorKind.INVALID_ARGUMENT,
            "A project guideline needs the project argument.",
            field="project",
            reason="missing",
        )
    return _project_path(project, ctx)


async def add_design_guideline(args: AddGuidelineInput, ctx: ToolContext) -> AddGuidelineOutput:
    path = _scope_path(args.scope, args.project, ctx)
    before = store.load(path)
    entries: list[dict[str, Any]] = before.data.get("design_guidelines", [])
    text = store.normalise_text(args.text)
    entry = next((e for e in entries if store.normalise_text(e["text"]) == text), None)
    changed = entry is None
    if entry is None:
        entry = store.new_guideline(text, args.tags, entries)
        before.data["design_guidelines"] = [*entries, entry]
        store.save(before, before.data, args.expected_revision, ctx.settings.lock_dir)
    return AddGuidelineOutput(
        guideline=entry,
        scope=args.scope,
        path=str(path),
        created=changed and before.raw is None,
        changed=changed,
        revision=store.load(path).revision,
    )


class RemoveGuidelineInput(ToolInput):
    id: Annotated[str | None, Field(description="From list_design_guidelines.")] = None
    text: Annotated[str | None, Field(description="The whole text, instead of the id.")] = None
    scope: Literal["project", "user"] = "project"
    project: Annotated[ProjectPath | None, Field(description="Required for project scope.")] = None
    expected_revision: Revision = None


class RemoveGuidelineOutput(ToolOutput):
    removed: dict[str, Any]
    remaining: int
    scope: str
    path: str
    changed: bool
    revision: str | None


async def remove_design_guideline(
    args: RemoveGuidelineInput, ctx: ToolContext
) -> RemoveGuidelineOutput:
    if (args.id is None) == (args.text is None):
        raise OkmError(
            ErrorKind.INVALID_ARGUMENT,
            "Give either id or text.",
            field="id",
            reason="one_of",
        )
    path = _scope_path(args.scope, args.project, ctx)
    before = store.load(path)
    entries: list[dict[str, Any]] = before.data.get("design_guidelines", [])
    text = None if args.text is None else store.normalise_text(args.text)
    found = [e for e in entries if e["id"] == args.id or store.normalise_text(e["text"]) == text]
    if len(found) != 1:
        raise OkmError(
            ErrorKind.AMBIGUOUS_TARGET if found else ErrorKind.NOT_FOUND,
            f"{len(found)} guidelines match." if found else "There is no such guideline.",
            what="guideline",
            name=args.id if args.id is not None else args.text,
            available=[e["id"] for e in found or entries],
            hint=f"List the {args.scope} guidelines and pass the id of one.",
        )
    left = [e for e in entries if e is not found[0]]
    if left:
        before.data["design_guidelines"] = left
    else:
        del before.data["design_guidelines"]
    store.save(before, before.data, args.expected_revision, ctx.settings.lock_dir)
    return RemoveGuidelineOutput(
        removed=found[0],
        remaining=len(left),
        scope=args.scope,
        path=str(path),
        changed=True,
        revision=store.load(path).revision,
    )


class ListGuidelinesInput(ToolInput):
    project: ProjectPath | None = None
    tag: Annotated[str | None, Field(description="Only guidelines with this tag.")] = None


class ListGuidelinesOutput(ToolOutput):
    user_guidelines: list[dict[str, Any]]
    project_guidelines: list[dict[str, Any]]
    total: int
    sources: dict[str, str]
    paths: dict[str, str | None]


async def list_design_guidelines(
    args: ListGuidelinesInput, ctx: ToolContext
) -> ListGuidelinesOutput:
    user, project, sources = _levels(args.project, ctx)

    def select(prefs: store.Preferences | None) -> list[dict[str, Any]]:
        entries: list[dict[str, Any]] = prefs.data.get("design_guidelines", []) if prefs else []
        return [e for e in entries if args.tag is None or args.tag in e.get("tags", [])]

    mine, theirs = select(user), select(project)
    return ListGuidelinesOutput(
        user_guidelines=mine,
        project_guidelines=theirs,
        total=len(mine) + len(theirs),
        sources=sources,
        paths={"user": str(user.path), "project": str(project.path) if project else None},
    )


TOOLSETS: list[Toolset] = [
    Toolset(
        name="config",
        domain="config",
        description="Design preferences and design guidelines, per user and per project.",
        tools=(
            ToolSpec(
                name="get_user_config",
                description="Read the user-level design preferences, or the defaults if none "
                "are stored.",
                input=NoInput,
                output=UserConfigOutput,
                handler=get_user_config,
                aliases=("load_user_config",),
            ),
            ToolSpec(
                name="set_user_config",
                description="Set or remove one user-level design preference by dotted key path.",
                input=SetUserConfigInput,
                output=SetConfigOutput,
                handler=set_user_config,
                mode_class="write",
                access="write-file",
                aliases=("save_user_config",),
            ),
            ToolSpec(
                name="get_project_config",
                description="Read a project's own preference overrides, without merging.",
                input=ProjectConfigInput,
                output=ProjectConfigOutput,
                handler=get_project_config,
                aliases=("load_project_config",),
            ),
            ToolSpec(
                name="set_project_config",
                description="Set or remove one project-level preference override by dotted "
                "key path.",
                input=SetProjectConfigInput,
                output=SetConfigOutput,
                handler=set_project_config,
                mode_class="write",
                access="write-file",
                aliases=("save_project_config",),
            ),
            ToolSpec(
                name="get_effective_config",
                description="Read the preferences that apply to a project: defaults, then user, "
                "then project values.",
                input=EffectiveConfigInput,
                output=EffectiveConfigOutput,
                handler=get_effective_config,
            ),
            ToolSpec(
                name="add_design_guideline",
                description="Add a free-text design guideline to the project or user "
                "preferences. These are advice for designers, not KiCad DRC rules.",
                input=AddGuidelineInput,
                output=AddGuidelineOutput,
                handler=add_design_guideline,
                mode_class="write",
                access="write-file",
                aliases=("add_design_rule",),
            ),
            ToolSpec(
                name="remove_design_guideline",
                description="Remove one design guideline from the project or user preferences.",
                input=RemoveGuidelineInput,
                output=RemoveGuidelineOutput,
                handler=remove_design_guideline,
                mode_class="write",
                access="write-file",
                destructive=True,
            ),
            ToolSpec(
                name="list_design_guidelines",
                description="List the user-level and project-level design guidelines.",
                input=ListGuidelinesInput,
                output=ListGuidelinesOutput,
                handler=list_design_guidelines,
                aliases=("list_design_rules",),
            ),
        ),
    ),
    kicad_settings.TOOLSET,
]
