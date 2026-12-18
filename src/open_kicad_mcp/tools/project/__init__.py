# SPDX-License-Identifier: Apache-2.0
"""Tool domain: project. Spec: docs/spec/01-tools/project.md."""

from __future__ import annotations

from typing import Any

from open_kicad_mcp.errors import OkmError
from open_kicad_mcp.kicad.sexpr import Node, parse
from open_kicad_mcp.projects import resolve_project
from open_kicad_mcp.server import ToolContext
from open_kicad_mcp.toolsets import ToolInput, ToolOutput, Toolset, ToolSpec

from ..importing import IMPORT_TOOLS
from . import describe
from .action import ActionInput, ActionOutput, run_editor_action
from .archive import ArchiveProjectInput, ArchiveProjectOutput, archive_project
from .common import ProjectPath
from .create import CreateProjectInput, CreateProjectOutput, create_project
from .diff import DiffInput, DiffOutput, diff_design_files
from .editor import (
    CrossProbeInput,
    CrossProbeOutput,
    EditorStateInput,
    EditorStateOutput,
    NavigationInput,
    NavigationOutput,
    SelectionInput,
    SelectionOutput,
    SetSelectionInput,
    SetSelectionOutput,
    get_editor_selection,
    get_editor_state,
    resolve_cross_probe_target,
    resolve_navigation_target,
    set_editor_selection,
)
from .embedded import EmbeddedInput, EmbeddedOutput, manage_embedded_files
from .expand import ExpandTextInput, ExpandTextOutput, expand_text
from .import_settings import ImportSettingsInput, ImportSettingsOutput, import_project_settings
from .launch import LaunchInput, LaunchOutput, launch_kicad
from .rename import RenameProjectInput, RenameProjectOutput, rename_project
from .save import (
    SaveBoardAsInput,
    SaveBoardAsOutput,
    SaveBoardInput,
    SaveBoardOutput,
    save_board,
    save_board_as,
)
from .settings import (
    GetSettingsInput,
    GetSettingsOutput,
    SetSettingsInput,
    SetSettingsOutput,
    get_kicad_project_settings,
    set_kicad_project_settings,
)
from .snapshot import SnapshotInput, SnapshotOutput, snapshot_project
from .status import (
    KiCadStatusInput,
    KiCadStatusOutput,
    OpenProjectInput,
    OpenProjectOutput,
    get_kicad_status,
    open_project,
)
from .template import SaveTemplateInput, SaveTemplateOutput, save_project_as_template
from .undo import UndoInput, UndoOutput, undo_last_edit
from .upgrade import UpgradeInput, UpgradeOutput, upgrade_kicad_files
from .vcs import ProjectVcsInput, ProjectVcsOutput, project_vcs
from .viewer import ViewerInput, ViewerOutput, open_schematic_viewer


class ProjectInfoInput(ToolInput):
    project: ProjectPath


class ProjectInfoOutput(ToolOutput):
    name: str
    project_file: str
    schematic: str
    board: str
    schematic_exists: bool
    board_exists: bool
    modified_ms: int
    project_file_version: int | None
    schematic_generator_version: str | None
    board_generator_version: str | None
    kicad_version: str | None
    title_block: dict[str, dict[str, Any] | None]
    text_variables: dict[str, Any]
    counts: dict[str, int | None]
    revisions: dict[str, str | None]


async def get_project_info(args: ProjectInfoInput, ctx: ToolContext) -> ProjectInfoOutput:
    files = resolve_project(args.project, ctx.settings)
    project = describe.load_project_json(files.project_file)
    roles = {
        role: describe.describe_file(files.roles[role], ctx.warn)
        for role in ("project_file", "root_schematic", "board")
    }
    schematic, board = roles["root_schematic"], roles["board"]

    sheets: list[describe.Sheet] = []
    if schematic["exists"]:
        sheets = describe.walk_sheets(files.roles["root_schematic"], ctx.settings, ctx.warn)
    read = [s for s in sheets if s.root is not None]
    board_root: Node | None = None
    if board["exists"]:
        try:
            path = files.roles["board"]
            board_root = parse(path.read_bytes(), path=path).root
        except OkmError as exc:
            ctx.warn("parse_failed", f"{files.roles['board'].name}: {exc.message}")

    versions = (schematic["generator_version"], board["generator_version"])
    root_sheet = sheets[0].root if sheets else None
    version = describe.json_object(project, "meta").get("version")
    return ProjectInfoOutput(
        name=files.name,
        project_file=str(files.project_file),
        schematic=schematic["path"],
        board=board["path"],
        schematic_exists=schematic["exists"],
        board_exists=board["exists"],
        modified_ms=roles["project_file"]["modified_ms"],
        project_file_version=version if isinstance(version, int) else None,
        schematic_generator_version=versions[0],
        board_generator_version=versions[1],
        kicad_version=versions[0] if versions[0] == versions[1] else None,
        title_block={
            "schematic": describe.title_block(root_sheet) if root_sheet else None,
            "board": describe.title_block(board_root) if board_root else None,
        },
        text_variables=describe.json_object(project, "text_variables"),
        counts={
            "sheet_files": len(read),
            "sheet_instances": sum(s.instances for s in read),
            "symbols": sum(1 for s in read if s.root for _ in s.root.find_all("symbol")),
            "footprints": sum(1 for _ in board_root.find_all("footprint")) if board_root else None,
            "nets_in_board": describe.count_nets(board_root) if board_root else None,
        },
        revisions={
            "project_file": roles["project_file"]["revision"],
            "schematic": schematic["revision"],
            "board": board["revision"],
        },
    )


TOOLSETS: list[Toolset] = [
    Toolset(
        name="project",
        domain="project",
        description="Create, describe, save, rename, archive and configure KiCad projects, undo "
        "edits, and check the local KiCad.",
        tools=(
            ToolSpec(
                name="create_project",
                description="Create a KiCad project with a schematic and a board: empty, with the "
                "board setup of another board, or from a project template. Never overwrites.",
                input=CreateProjectInput,
                output=CreateProjectOutput,
                handler=create_project,
                mode_class="write",
                access="write-file",
                idempotent=False,
            ),
            ToolSpec(
                name="open_project",
                description="Describe a project: its files, their versions and revisions, its "
                "sheets, and whether KiCad has it open. Keeps no state on the server.",
                input=OpenProjectInput,
                output=OpenProjectOutput,
                handler=open_project,
                aliases=("open_board",),
            ),
            ToolSpec(
                name="get_project_info",
                description="Read a project's title blocks, text variables, item counts and "
                "KiCad versions from its saved files.",
                input=ProjectInfoInput,
                output=ProjectInfoOutput,
                handler=get_project_info,
            ),
            ToolSpec(
                name="get_kicad_status",
                description="Check whether KiCad is running and answering, which documents it "
                "has open, and whether edits to a board would go through KiCad or to its file.",
                input=KiCadStatusInput,
                output=KiCadStatusOutput,
                handler=get_kicad_status,
                aliases=("check_kicad_ui", "get_backend_state"),
            ),
            ToolSpec(
                name="open_schematic_viewer",
                description="Show a schematic to the person: in the viewer that the server's "
                "owner configured, or as SVG pages opened by the system and drawn again when the "
                "sheets change.",
                input=ViewerInput,
                output=ViewerOutput,
                handler=open_schematic_viewer,
                access="external",
                idempotent=False,
            ),
            ToolSpec(
                name="save_board",
                description="Have the running KiCad save one board that it has open. Fails if "
                "KiCad holds another board.",
                input=SaveBoardInput,
                output=SaveBoardOutput,
                handler=save_board,
                mode_class="write",
                access="write-live",
                destructive=True,
                aliases=("save_project",),
            ),
            ToolSpec(
                name="save_board_as",
                description="Write a copy of a board to a new file, from KiCad when the board is "
                "open there. KiCad keeps the original open.",
                input=SaveBoardAsInput,
                output=SaveBoardAsOutput,
                handler=save_board_as,
                mode_class="write",
                access="write-file",
                idempotent=False,
                aliases=("save_as",),
            ),
            ToolSpec(
                name="launch_kicad",
                description="Start KiCad or one of its programs, optionally on a project or "
                "files, and wait until its API answers. Starts nothing if KiCad already runs, "
                "unless asked; never stops or takes over a running KiCad.",
                input=LaunchInput,
                output=LaunchOutput,
                handler=launch_kicad,
                mode_class="write",
                access="external",
                idempotent=False,
                open_world=True,
                aliases=("launch_kicad_ui",),
            ),
            ToolSpec(
                name="rename_project",
                description="Rename a project: its files and the project name inside them, so "
                "symbols keep their references. Needs a dry run first.",
                input=RenameProjectInput,
                output=RenameProjectOutput,
                handler=rename_project,
                mode_class="write",
                access="write-file",
                destructive=True,
                idempotent=False,
            ),
            ToolSpec(
                name="snapshot_project",
                description="Keep a checkpoint of a project before a risky change: PDFs of the "
                "schematic and board, and copies of the design files with their revisions.",
                input=SnapshotInput,
                output=SnapshotOutput,
                handler=snapshot_project,
                mode_class="export",
                access="write-file",
                idempotent=False,
            ),
            ToolSpec(
                name="undo_last_edit",
                description="Revert this server's most recent edits to a project's files. Fails "
                "without changes if anything else changed those files since.",
                input=UndoInput,
                output=UndoOutput,
                handler=undo_last_edit,
                mode_class="write",
                access="write-file",
                destructive=True,
                idempotent=False,
            ),
            ToolSpec(
                name="save_project_as_template",
                description="Save a project as a KiCad project template, for create_project and "
                "for KiCad's New Project from Template.",
                input=SaveTemplateInput,
                output=SaveTemplateOutput,
                handler=save_project_as_template,
                mode_class="write",
                access="write-file",
                idempotent=False,
            ),
            ToolSpec(
                name="archive_project",
                description="Pack a project into a zip with its libraries, models, fabrication "
                "files and documents, or unpack such a zip.",
                input=ArchiveProjectInput,
                output=ArchiveProjectOutput,
                handler=archive_project,
                mode_class="write",
                access="write-file",
                idempotent=False,
            ),
            ToolSpec(
                name="import_project_settings",
                description="Copy chosen settings, such as net classes, design rules or the "
                "stackup, from another project or board. Needs a dry run first.",
                input=ImportSettingsInput,
                output=ImportSettingsOutput,
                handler=import_project_settings,
                mode_class="write",
                access="write-project-file",
            ),
            ToolSpec(
                name="expand_text",
                description="Show what KiCad displays for text with variables such as ${REV} or "
                "${R1:VALUE} and, for KiCad 10, expressions such as @{1+1}.",
                input=ExpandTextInput,
                output=ExpandTextOutput,
                handler=expand_text,
            ),
            ToolSpec(
                name="get_kicad_project_settings",
                description="Read KiCad's project settings: text variables, bus aliases, "
                "schematic formatting, presets, annotation, and net and component classes.",
                input=GetSettingsInput,
                output=GetSettingsOutput,
                handler=get_kicad_project_settings,
            ),
            ToolSpec(
                name="set_kicad_project_settings",
                description="Change one section of KiCad's project settings while the project is "
                "closed in KiCad.",
                input=SetSettingsInput,
                output=SetSettingsOutput,
                handler=set_kicad_project_settings,
                mode_class="write",
                access="write-project-file",
            ),
            ToolSpec(
                name="manage_embedded_files",
                description="List, add, extract or remove the fonts, datasheets, 3D models and "
                "drawing sheets embedded in a schematic, board, symbol or footprint, or embed "
                "every file that it uses.",
                input=EmbeddedInput,
                output=EmbeddedOutput,
                handler=manage_embedded_files,
                mode_class="write",
                access="write-file",
                destructive=True,
                idempotent=False,
            ),
        ),
    ),
    Toolset(
        name="import",
        domain="project",
        description="Bring older and other designs into current KiCad files.",
        tools=(
            ToolSpec(
                name="upgrade_kicad_files",
                description="Upgrade a schematic, board or library to the installed KiCad's file "
                "format, or convert an older library. Writes a new file unless told otherwise.",
                input=UpgradeInput,
                output=UpgradeOutput,
                handler=upgrade_kicad_files,
                mode_class="write",
                access="write-file",
                destructive=True,
            ),
            *IMPORT_TOOLS,
        ),
    ),
    Toolset(
        name="editor",
        domain="project",
        description="See which documents KiCad's editors hold, read and set their selection, and "
        "find an object or its counterpart between schematic and board.",
        tools=(
            ToolSpec(
                name="get_editor_state",
                description="What KiCad's editors have open, and which editor actions its API "
                "offers. Never guesses which window is in front.",
                input=EditorStateInput,
                output=EditorStateOutput,
                handler=get_editor_state,
            ),
            ToolSpec(
                name="get_editor_selection",
                description="The objects selected in one exactly named editor and document.",
                input=SelectionInput,
                output=SelectionOutput,
                handler=get_editor_selection,
            ),
            ToolSpec(
                name="set_editor_selection",
                description="Clear, add to, remove from or replace the selection in one editor, "
                "with objects of the saved document, and check the result. Changes no design.",
                input=SetSelectionInput,
                output=SetSelectionOutput,
                handler=set_editor_selection,
                mode_class="write",
                access="write-live",
                aliases=("mutate_editor_selection",),
            ),
            ToolSpec(
                name="resolve_navigation_target",
                description="Find one saved object of an open document by KIID or reference, "
                "without changing the editor.",
                input=NavigationInput,
                output=NavigationOutput,
                handler=resolve_navigation_target,
            ),
            ToolSpec(
                name="resolve_cross_probe_target",
                description="The board footprint of a schematic symbol, or the reverse, from the "
                "saved link between them. Both documents must be open in KiCad.",
                input=CrossProbeInput,
                output=CrossProbeOutput,
                handler=resolve_cross_probe_target,
            ),
            ToolSpec(
                name="run_editor_action",
                description="Run one view-only KiCad action in the PCB editor that holds the "
                "board, such as zoom to fit or clear the net highlight. Only allowlisted view "
                "actions run; nothing that edits, saves, closes or opens a dialog.",
                input=ActionInput,
                output=ActionOutput,
                handler=run_editor_action,
                mode_class="write",
                access="write-live",
                idempotent=False,
            ),
        ),
    ),
    Toolset(
        name="vcs",
        domain="project",
        description="Version control of a project with git, and semantic differences between "
        "versions of KiCad files.",
        tools=(
            ToolSpec(
                name="project_vcs",
                description="Git on a project, or on KiCad 10's local history: status, log, "
                "diff, init, commit, branch, switch and restore; clone, pull and push when the "
                "server allows network access.",
                input=ProjectVcsInput,
                output=ProjectVcsOutput,
                handler=project_vcs,
                mode_class="write",
                access="write-file",
                destructive=True,
                idempotent=False,
                open_world=True,
            ),
            ToolSpec(
                name="diff_design_files",
                description="Compare two versions of a KiCad schematic, board, library or project "
                "file, from disk or from git: which objects were added, removed or changed, "
                "ignoring UUIDs, ordering and number formatting.",
                input=DiffInput,
                output=DiffOutput,
                handler=diff_design_files,
            ),
        ),
    ),
]
