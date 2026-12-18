# SPDX-License-Identifier: Apache-2.0
"""get_kicad_project_settings and set_kicad_project_settings (A-INV-PRJ-04)."""

from __future__ import annotations

import copy
from typing import Annotated, Any, Literal

from pydantic import Field, JsonValue

from open_kicad_mcp.errors import ErrorKind, OkmError
from open_kicad_mcp.handles import file_revision
from open_kicad_mcp.kicad.json_file import MISSING, dump_json, get_at, parse_json
from open_kicad_mcp.kicad.project_settings import SECTIONS, Section, read_section, write_section
from open_kicad_mcp.kicad.safety import write_document
from open_kicad_mcp.kicad.sexpr import read_bytes
from open_kicad_mcp.projects import resolve_project
from open_kicad_mcp.server import ToolContext
from open_kicad_mcp.toolsets import ToolInput, ToolOutput

from .common import ProjectPath, project_major, refuse_open


class GetSettingsInput(ToolInput):
    project: ProjectPath
    sections: Annotated[
        list[Section] | None, Field(min_length=1, description="All sections if unset.")
    ] = None
    include_raw: Annotated[bool, Field(description="Also return the stored JSON.")] = False


class GetSettingsOutput(ToolOutput):
    project_file: str
    revision: str
    format_version: int | None
    text_variables: dict[str, Any] | None = None
    bus_aliases: dict[str, Any] | None = None
    schematic_formatting: dict[str, Any] | None = None
    field_name_templates: list[Any] | None = None
    bom_presets: list[Any] | None = None
    bom_format_presets: list[Any] | None = None
    annotation: dict[str, Any] | None = None
    pin_swap: dict[str, Any] | None = None
    component_classes: dict[str, Any] | None = None
    net_class_colors: dict[str, str | None] | None = None
    raw: dict[str, Any] | None = None
    absent: Annotated[
        list[str], Field(description="Sections the file does not have, so KiCad's defaults hold.")
    ]


async def get_kicad_project_settings(args: GetSettingsInput, ctx: ToolContext) -> GetSettingsOutput:
    files = resolve_project(args.project, ctx.settings)
    data = read_bytes(files.project_file)
    project, major = parse_json(data, files.project_file), project_major(files)
    values: dict[str, Any] = {}
    raw: dict[str, Any] = {}
    absent: list[str] = []
    for section in args.sections or SECTIONS:
        typed, stored = read_section(project, section, major)
        if typed is MISSING:
            absent.append(section)
        else:
            values[section], raw[section] = typed, stored
    version = get_at(project, ("meta", "version"))
    return GetSettingsOutput(
        project_file=str(files.project_file),
        revision=file_revision(data),
        format_version=version if isinstance(version, int) else None,
        raw=raw if args.include_raw else None,
        absent=absent,
        **values,
    )


class SetSettingsInput(ToolInput):
    project: ProjectPath
    section: Literal[
        "text_variables",
        "bus_aliases",
        "schematic_formatting",
        "field_name_templates",
        "bom_presets",
        "bom_format_presets",
        "annotation",
        "pin_swap",
        "net_class_colors",
    ]
    values: Annotated[
        dict[str, JsonValue] | list[JsonValue],
        Field(
            description="The new values, shaped as get_kicad_project_settings returns the section. "
            "Lengths are in mm."
        ),
    ]
    mode: Annotated[
        Literal["merge", "replace"],
        Field(description="merge changes the given keys, and null removes one."),
    ] = "merge"
    expected_revision: Annotated[
        str | None, Field(description="Fail if the .kicad_pro has another revision.")
    ] = None


class SetSettingsOutput(ToolOutput):
    section: str
    before: JsonValue
    after: JsonValue
    revision: str
    changed: bool


async def set_kicad_project_settings(args: SetSettingsInput, ctx: ToolContext) -> SetSettingsOutput:
    files = resolve_project(args.project, ctx.settings)
    path = files.project_file
    await refuse_open(ctx, [path], project=files)
    data = read_bytes(path)
    revision = file_revision(data)
    if args.expected_revision not in (None, revision):
        raise OkmError(
            ErrorKind.CONFLICT,
            "The project file changed since it was read.",
            reason="revision_mismatch",
            paths=[str(path)],
            expected_revision=args.expected_revision,
            current_revision=revision,
        )
    project, major = parse_json(data, path), project_major(files)
    edited = copy.deepcopy(project)
    write_section(edited, args.section, args.values, replace=args.mode == "replace", major=major)
    if edited != project:
        revision = write_document(
            path,
            dump_json(edited, data),
            lock_dir=ctx.settings.lock_dir,
            expected_revision=revision,
            backup=ctx.settings.backup_policy,
        )
    before, after = (read_section(p, args.section, major)[0] for p in (project, edited))
    return SetSettingsOutput(
        section=args.section,
        before=None if before is MISSING else before,
        after=None if after is MISSING else after,
        revision=revision,
        changed=edited != project,
    )
