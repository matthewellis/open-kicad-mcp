# SPDX-License-Identifier: Apache-2.0
"""``export_3d``: a 3D model of a saved board, and which parts are missing from it (A-EXP-08)."""

from __future__ import annotations

import os
import re
from collections.abc import Mapping
from fnmatch import fnmatchcase
from pathlib import Path, PurePosixPath
from typing import Any, Literal

from pydantic import Field

from open_kicad_mcp.kicad.cli import CliProbe, Output
from open_kicad_mcp.kicad.export import MODEL_TIMEOUT_S, Options, export, output_path
from open_kicad_mcp.kicad.libraries import KiCadPaths, find_paths
from open_kicad_mcp.kicad.schematic.hierarchy import node_property
from open_kicad_mcp.kicad.sexpr import Node
from open_kicad_mcp.server import ToolContext
from open_kicad_mcp.toolsets import Record, ToolInput

from .boards import (
    BOARD,
    SavedBoard,
    checked_board,
    destination,
    invalid,
    open_board,
    use_variant,
    warn_unfilled_zones,
)
from .common import ExportOutput, export_facts

Format = Literal["step", "stpz", "brep", "xao", "glb", "stl", "ply", "vrml", "u3d", "pdf3d"]


_ABOVE_PROJECT = re.compile(r"^(\$[{(]KIPRJMOD[})]/)?(\./)*\.\./")


class Origin(Record):
    x: float
    y: float


class Export3dInput(ToolInput):
    board: str = Field(description=BOARD)
    output: str = Field(description="File.")
    format: Format = Field("step", description="stpz, u3d and pdf3d need KiCad 10.")
    include_unspecified: bool = Field(
        True, description="Include parts that are marked neither SMD nor through-hole."
    )
    include_dnp: bool = True
    user_origin: Origin | None = Field(None, description="Origin of the model, in mm.")
    origin: Literal["page", "grid", "drill"] = "page"
    substitute_models: bool = Field(
        False, description="Use the STEP or IGES file beside a VRML model of the same name."
    )
    board_only: bool = False
    include_board_body: bool = True
    include_components: bool = True
    component_filter: str | None = Field(
        None, description="References to include, separated by commas. Wildcards are allowed."
    )
    include_tracks: bool = False
    include_pads: bool = False
    include_zones: bool = False
    include_inner_copper: bool = False
    include_silkscreen: bool = False
    include_soldermask: bool = False
    fuse_shapes: bool = False
    cut_vias_in_body: bool = False
    fill_all_vias: bool = False
    no_extra_pad_thickness: bool = Field(False, description="KiCad 10 only.")
    min_distance_mm: float | None = Field(None, gt=0)
    net_filter: str | None = Field(None, description="Copper of these nets only. Wildcards work.")
    optimize_step: bool = Field(True, description="step and stpz only.")
    vrml_units: Literal["mm", "m", "in", "tenths"] | None = Field(
        None, description="vrml only. Default: mm."
    )
    vrml_models_dir: str | None = Field(
        None,
        description="vrml only: folder beside the output for the part models. Without it they "
        "are put into the file.",
    )
    vrml_models_relative: bool = Field(
        False, description="vrml only: refer to that folder by a relative path."
    )
    variant: str | None = Field(None, description="Design variant to export. KiCad 10 only.")
    overwrite: bool = True


class SkippedModel(Record):
    reference: str
    model: str
    reason: Literal["missing_file", "vrml_only", "not_loaded"]


class Export3dOutput(ExportOutput):
    format: str
    complete: bool = Field(description="False when models of included parts are missing.")
    skipped_models: list[SkippedModel]


_ALL = ("step", "stpz", "brep", "xao", "glb", "stl", "ply", "vrml", "u3d", "pdf3d")
_SOLID = tuple(f for f in _ALL if f != "vrml")
_SWITCHES = {
    "substitute_models": "--subst-models",
    "board_only": "--board-only",
    "include_tracks": "--include-tracks",
    "include_pads": "--include-pads",
    "include_zones": "--include-zones",
    "include_inner_copper": "--include-inner-copper",
    "include_silkscreen": "--include-silkscreen",
    "include_soldermask": "--include-soldermask",
    "fuse_shapes": "--fuse-shapes",
    "cut_vias_in_body": "--cut-vias-in-body",
    "fill_all_vias": "--fill-all-vias",
    "no_extra_pad_thickness": "--no-extra-pad-thickness",
}
#: Options that only some formats have.
_APPLIES: dict[str, tuple[str, ...]] = {
    **dict.fromkeys(_SWITCHES, _SOLID),
    **dict.fromkeys(("origin", "include_board_body", "include_components"), _SOLID),
    **dict.fromkeys(("component_filter", "min_distance_mm", "net_filter"), _SOLID),
    "no_extra_pad_thickness": ("step", "brep", "xao", "glb", "stl", "ply"),
    "optimize_step": ("step", "stpz"),
    **dict.fromkeys(("vrml_units", "vrml_models_dir", "vrml_models_relative"), ("vrml",)),
    "variant": ("step", "brep", "xao", "glb", "stl", "ply", "vrml"),
}
_SUFFIXES = {"pdf3d": ".pdf", "vrml": ".wrl"}


def _options(args: Export3dInput) -> Options:
    for name, formats in _APPLIES.items():
        default = Export3dInput.model_fields[name].default
        if getattr(args, name) != default and args.format not in formats:
            raise invalid(
                name,
                f"{name} does not apply to {args.format}, only to {', '.join(formats)}.",
                "not_for_this_format",
                applies_to=list(formats),
            )
    if args.user_origin is not None and args.origin != "page":
        raise invalid("user_origin", "Give either origin or user_origin.", "one_of")
    if args.vrml_models_relative and args.vrml_models_dir is None:
        raise invalid(
            "vrml_models_relative", "vrml_models_relative needs vrml_models_dir.", "needs_dir"
        )
    options = Options()
    options.switch("--no-unspecified", not args.include_unspecified)
    options.switch("--no-dnp", not args.include_dnp)
    if (at := args.user_origin) is not None:
        # With a leading space kicad-cli does not take a negative number for an option.
        options.value("--user-origin", f" {at.x:g}x{at.y:g}mm", field="user_origin")
    if args.format == "vrml":
        options.value("--units", args.vrml_units or "mm", field="vrml_units")
        options.value("--models-dir", args.vrml_models_dir, field="vrml_models_dir")
        options.switch("--models-relative", args.vrml_models_relative)
        return options.switch("--force", True)
    options.switch("--grid-origin", args.origin == "grid")
    options.switch("--drill-origin", args.origin == "drill")
    options.switch("--no-board-body", not args.include_board_body)
    options.switch("--no-components", not args.include_components)
    for name, flag in _SWITCHES.items():
        options.switch(flag, getattr(args, name))
    options.value("--component-filter", args.component_filter, field="component_filter")
    options.value("--net-filter", args.net_filter, field="net_filter")
    if args.min_distance_mm is not None:
        options.value("--min-distance", f"{args.min_distance_mm:g}mm", field="min_distance_mm")
    options.switch("--no-optimize-step", args.format in ("step", "stpz") and not args.optimize_step)
    return options.switch("--force", True)


async def export_3d(args: Export3dInput, ctx: ToolContext) -> Export3dOutput:
    options = _options(args)
    target = output_path(
        destination(args.output, args.variant), ctx.settings, overwrite=args.overwrite
    )
    models_dir = _models_dir(args, target, ctx)
    saved = open_board(args.board, ctx)
    # A model above the project folder would be missing beside a copy, so the saved file is used.
    async with checked_board(saved, ctx, live=not models_leave_project(saved)) as board:
        command = f"pcb export {'3dpdf' if args.format == 'pdf3d' else args.format}"
        runner = ctx.kicad.cli_runner()
        probe = CliProbe(runner.path)
        await probe.require(command)
        await use_variant(args.variant, command, board, options, ctx)

        def place(staged: Mapping[str, Path]) -> dict[str, Path]:
            """Publish the model with its folder of part models."""
            model = staged[target.name]
            if not args.vrml_models_relative:  # it then names the parts by their staged paths
                here, there = (os.fsencode(p.parent) for p in (model, target))
                model.write_bytes(model.read_bytes().replace(here, there))
            return {name: target.parent / name for name in staged}

        if models_dir is None:
            output = Output(f"model{_SUFFIXES.get(args.format, f'.{args.format}')}", target)
        else:
            output = Output("model", place, "directory", entry=target.name)
        major = await probe.major()
        paths = find_paths(runner.path, major)
        done = await export(
            runner,
            command,
            board.path,
            output,
            options,
            overwrite=args.overwrite,
            timeout_s=MODEL_TIMEOUT_S,
            checked=board.checked,
        )
        skipped = _skipped_models(args, board, paths, major, done.log)
        if skipped:
            names = ", ".join(dict.fromkeys(s.reference for s in skipped))
            ctx.warn("models_skipped", f"The 3D models of these parts are missing: {names}.")
        if args.include_zones:
            outer = [x for x in board.layers.copper if args.include_inner_copper or x[:2] != "In"]
            warn_unfilled_zones(board, outer, ctx, checked=False)
        return Export3dOutput.model_validate(
            {
                **export_facts(done, target, ctx),
                "format": args.format,
                "complete": not skipped,
                "skipped_models": skipped,
            }
        )


def _models_dir(args: Export3dInput, target: Path, ctx: ToolContext) -> Path | None:
    """The folder for the part models. It must be a real one below the output's folder."""
    if args.vrml_models_dir is None:
        return None
    relative = PurePosixPath(args.vrml_models_dir)
    if relative.is_absolute() or not relative.parts or ".." in relative.parts:
        raise invalid("vrml_models_dir", "Give a folder name, beside the output.", "not_relative")
    wanted = target.parent / relative
    folder = output_path(str(wanted), ctx.settings, kind="directory", field="vrml_models_dir")
    if folder != wanted:
        raise invalid(
            "vrml_models_dir", "The folder is behind a symbolic link.", "output_is_design_file"
        )
    return folder


# Missing models ---------------------------------------------------------------------------------


def _flags(footprint: Node, variant: str | None) -> set[str]:
    attributes = footprint.find("attr")
    flags = {a.value for a in attributes.atoms()} if attributes is not None else set[str]()
    for clause in footprint.find_all("variant"):
        if variant is not None and clause.value_of("name") == variant:
            change = clause.value_of("dnp")
            if change is not None:
                flags = flags | {"dnp"} if change == "yes" else flags - {"dnp"}
    return flags


def _included(args: Export3dInput, reference: str, flags: set[str]) -> bool:
    if args.board_only or not args.include_components:
        return False
    if not args.include_dnp and "dnp" in flags:
        return False
    if not args.include_unspecified and not flags & {"smd", "through_hole"}:
        return False
    patterns = [p.strip() for p in (args.component_filter or "").split(",") if p.strip()]
    return not patterns or any(fnmatchcase(reference, p) for p in patterns)


def _resolve(uri: str, board: SavedBoard, paths: KiCadPaths) -> Path | None:
    folder = board.path.parent
    text, unresolved = paths.expand(uri, {"KIPRJMOD": str(folder)})
    if unresolved:
        return None
    stock = paths.stock.get("3DMODEL")
    bases = [folder, *([stock] if stock else [])]
    return next((base / text for base in bases if (base / text).is_file()), None)


def models_leave_project(board: SavedBoard) -> bool:
    """Whether a model path climbs above the project folder (``${KIPRJMOD}/..`` or ``../``)."""
    return any(
        _ABOVE_PROJECT.match((model.get(0) or "").replace("\\", "/"))
        for footprint in board.root.find_all("footprint")
        for model in footprint.find_all("model")
    )


def _skipped_models(
    args: Export3dInput, board: SavedBoard, paths: KiCadPaths, major: int, log: str
) -> list[SkippedModel]:
    # KiCad 9 reads VRML models only into a VRML file. KiCad 10 also reads them into meshes.
    reads_vrml = args.format == "vrml" or (
        major >= 10 and args.format not in ("step", "stpz", "brep", "xao")
    )
    failed = set(re.findall(r"Could not add 3D model for (\S+)\.", log))
    skipped: list[SkippedModel] = []

    def skip(reference: str, uri: str, reason: Any) -> None:
        skipped.append(SkippedModel(reference=reference, model=uri, reason=reason))

    for footprint in board.root.find_all("footprint"):
        texts: dict[str | None, str] = {
            t.get(0): t.get(1) or "" for t in footprint.find_all("fp_text")
        }
        reference = node_property(footprint, "Reference") or texts.get("reference", "")
        if not _included(args, reference, _flags(footprint, args.variant)):
            continue
        before = len(skipped)
        shown = [m for m in footprint.find_all("model") if not _hidden(m)]
        for model in shown:
            uri = model.get(0) or ""
            if uri.startswith("kicad-embed://"):
                continue
            path = _resolve(uri, board, paths)
            vrml = uri.lower().endswith((".wrl", ".wrz"))
            if vrml and args.substitute_models and _has_solid_twin(uri, board, paths):
                continue
            if path is None:
                skip(reference, uri, "missing_file")
            elif vrml and not reads_vrml:
                skip(reference, uri, "vrml_only")
        if reference in failed and len(skipped) == before and shown:
            skip(reference, shown[0].get(0) or "", "not_loaded")
    return skipped


def _has_solid_twin(uri: str, board: SavedBoard, paths: KiCadPaths) -> bool:
    stem = uri.rpartition(".")[0]
    suffixes = (".step", ".stp", ".iges", ".igs")
    names = [stem + s for suffix in suffixes for s in (suffix, suffix.upper())]
    return any(_resolve(name, board, paths) is not None for name in names)


def _hidden(model: Node) -> bool:
    return model.value_of("hide") == "yes" or any(a.value == "hide" for a in model.atoms())
