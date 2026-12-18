# SPDX-License-Identifier: Apache-2.0
"""import_project_settings (A-INV-PRJ-04)."""

from __future__ import annotations

import copy
import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Annotated, Any, Literal, cast

from pydantic import Field

from open_kicad_mcp.errors import ErrorKind, OkmError
from open_kicad_mcp.handles import file_revision, plan_revision
from open_kicad_mcp.kicad import formats
from open_kicad_mcp.kicad.board import LayerTable
from open_kicad_mcp.kicad.json_file import MISSING, Json, dump_json, get_at, parse_json, set_at
from open_kicad_mcp.kicad.netclasses import NetClasses
from open_kicad_mcp.kicad.safety import FileChange
from open_kicad_mcp.kicad.sexpr import Document, Node, build, parse, read_bytes, sym
from open_kicad_mcp.projects import ProjectFiles, resolve_project
from open_kicad_mcp.server import ToolContext
from open_kicad_mcp.settings import resolve_path
from open_kicad_mcp.toolsets import ToolInput, ToolOutput

from .common import DryRun, PlanRevision, check_plan, invalid, project_major, refuse_open
from .common import write_files as write

Category = Literal[
    "board_layers",
    "stackup",
    "design_rules",
    "predefined_sizes",
    "net_classes",
    "text_variables",
    "severities",
    "formatting",
    "bom_presets",
    "field_templates",
    "mask_paste",
    "text_defaults",
    "teardrops",
    "tuning_profiles",
    "component_classes",
    "custom_rules",
]
_DESIGN = ("board", "design_settings")
#: The parts of .kicad_pro that each category copies.
POINTERS: dict[str, tuple[tuple[str, ...], ...]] = {
    "design_rules": ((*_DESIGN, "rules"),),
    "predefined_sizes": (
        (*_DESIGN, "track_widths"),
        (*_DESIGN, "via_dimensions"),
        (*_DESIGN, "diff_pair_dimensions"),
    ),
    "net_classes": (("net_settings", "classes"), ("net_settings", "netclass_patterns")),
    "text_variables": (("text_variables",),),
    "severities": (("erc", "rule_severities"), (*_DESIGN, "rule_severities")),
    "formatting": (("schematic", "drawing"),),
    "bom_presets": (("schematic", "bom_presets"), ("schematic", "bom_fmt_presets")),
    "field_templates": (("schematic", "drawing", "field_names"),),
    "text_defaults": ((*_DESIGN, "defaults"),),
    "teardrops": ((*_DESIGN, "teardrop_options"), (*_DESIGN, "teardrop_parameters")),
    "tuning_profiles": (("tuning_profiles",),),
    "component_classes": (("component_class_settings",),),
}
#: The tokens of a board's setup block that each category copies.
SETUP_TOKENS: dict[str, tuple[str, ...]] = {
    "stackup": ("stackup",),
    "mask_paste": (
        "pad_to_mask_clearance",
        "solder_mask_min_width",
        "pad_to_paste_clearance",
        "pad_to_paste_clearance_ratio",
        "allow_soldermask_bridges_in_footprints",
        "tenting",
        "covering",
        "plugging",
        "capping",
        "filling",
    ),
}
NEEDS_10 = {
    "tuning_profiles": "fmt_tuning_profile",
    "component_classes": "fmt_component_classes_pcb",
}
#: Keys that KiCad 10 added inside the copied parts, and setup tokens that only it reads.
KEYS_10 = frozenset(
    {
        "apply_defaults_to_fp_barcodes",
        "apply_defaults_to_fp_dimensions",
        "footprint_symbol_field_mismatch",
        "hop_over_size_choice",
        "missing_tuning_profile",
        "track_not_centered_on_via",
        "track_on_post_machined_layer",
        "tuning_profile",
        "tuning_profile_track_geometries",
    }
)
TOKENS_10 = frozenset({"covering", "plugging", "capping", "filling"})


class ImportSettingsInput(ToolInput):
    source: Annotated[
        str, Field(description="Project file, project folder or .kicad_pcb to copy from.")
    ]
    target: Annotated[str, Field(description="Project or board to change.")]
    categories: Annotated[list[Category], Field(min_length=1)]
    net_class_mode: Annotated[
        Literal["merge", "replace"],
        Field(description="merge keeps net classes that the source does not have."),
    ] = "replace"
    dry_run: DryRun = True
    expected_plan_revision: PlanRevision = None


class ImportSettingsOutput(ToolOutput):
    plan: list[dict[str, str]]
    plan_revision: str
    files: list[dict[str, str | None]] | None = None
    changed: bool


@dataclass
class _Side:
    """The project file, board and custom rules of the source or the target."""

    project: ProjectFiles | None
    board: Path
    major: int

    @property
    def rules(self) -> Path:
        return self.board.with_suffix(".kicad_dru")


def _side(raw: str, ctx: ToolContext) -> _Side:
    try:
        files = resolve_project(raw, ctx.settings)
    except OkmError as exc:
        path = resolve_path(raw, ctx.settings)
        if exc.kind is not ErrorKind.NOT_FOUND or path.suffix != ".kicad_pcb" or not path.is_file():
            raise
        return _Side(None, path, formats.inspect_file(path).major or formats.BASELINE_MAJOR)
    return _Side(files, files.roles["board"], project_major(files))


class _Plan:
    """Collects the changes to the target's files in memory."""

    def __init__(self, source: _Side, target: _Side, ctx: ToolContext) -> None:
        self.source, self.target, self.ctx = source, target, ctx
        self.rows: list[dict[str, str]] = []
        self.old: dict[Path, bytes | None] = {}
        self.new: dict[Path, bytes] = {}

    def row(self, category: str, file: Path, path: str, before: Any, after: Any) -> None:
        action = "set" if before in (MISSING, None) else "replace"
        self.rows.append(
            {
                "category": category,
                "file": str(file),
                "path": path,
                "action": "unchanged" if before == after else action,
                "before_summary": _summary(before),
                "after_summary": _summary(after),
            }
        )

    def absent(self, category: str, what: str) -> None:
        self.ctx.warn("category_absent_in_source", f"{category}: the source has no {what}.")


def _summary(value: Any) -> str:
    if value is MISSING or value is None:
        return "absent"
    if (
        isinstance(value, list)
        and value
        and all(isinstance(v, dict) and "name" in v for v in value)
    ):  # pyright: ignore
        text = ", ".join(str(v["name"]) for v in cast("list[Json]", value))
    else:
        text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
    return text if len(text) <= 200 else text[:197] + "..."


async def import_project_settings(
    args: ImportSettingsInput, ctx: ToolContext
) -> ImportSettingsOutput:
    source, target = _side(args.source, ctx), _side(args.target, ctx)
    categories = list(dict.fromkeys(args.categories))
    if target.board == source.board:
        raise invalid("source", "The source and the target are the same project.", "same_file")
    for category in categories:
        if category in NEEDS_10 and target.major < 10:
            raise OkmError(
                ErrorKind.UNSUPPORTED_CAPABILITY,
                f"The target is in the KiCad 9 format, which cannot hold {category}.",
                capability=NEEDS_10[category],
                required_version="10",
            )
    await refuse_open(ctx, [target.board], project=target.project)

    plan = _Plan(source, target, ctx)
    _project_parts(plan, [c for c in categories if c in POINTERS], args.net_class_mode)
    _board_parts(plan, [c for c in categories if c in ("board_layers", *SETUP_TOKENS)])
    if "custom_rules" in categories:
        _custom_rules(plan)

    revisions = {str(p): file_revision(d) for p, d in plan.old.items() if d is not None}
    contents = {str(p): file_revision(d) for p, d in plan.new.items()}
    revision = plan_revision(
        "import_project_settings",
        [args.source, args.target, sorted(categories), args.net_class_mode],
        revisions,
        [plan.rows, contents],
    )
    check_plan(args.dry_run, args.expected_plan_revision, revision)
    changes = [
        FileChange(path, None if (old := plan.old[path]) is None else file_revision(old), data)
        for path, data in plan.new.items()
        if data != plan.old[path]
    ]
    written = None
    if not args.dry_run:
        folder = target.board.parent
        done = write(ctx, folder, changes, "import_project_settings") if changes else {}
        written = [{"path": str(p), "revision": r} for p, r in done.items()]
    return ImportSettingsOutput(
        plan=plan.rows,
        plan_revision=revision,
        files=written,
        changed=bool(written),
    )


# The project file -------------------------------------------------------------------------------


def _project_parts(plan: _Plan, categories: list[str], class_mode: str) -> None:
    if not categories:
        return
    if plan.source.project is None:
        for category in categories:
            plan.absent(category, "project file")
        return
    if plan.target.project is None:
        raise invalid("target", "These categories need a project file.", "no_project_file")
    source_path, path = plan.source.project.project_file, plan.target.project.project_file
    source = parse_json(read_bytes(source_path), source_path)
    data = read_bytes(path)
    target = parse_json(data, path)
    edited = copy.deepcopy(target)
    for category in categories:
        found = False
        for pointer in POINTERS[category]:
            value = get_at(source, pointer)
            if value is MISSING or value is None:
                continue
            found = True
            before = get_at(edited, pointer)
            value = copy.deepcopy(value)
            if plan.target.major < 10:
                value = _without_10(value, plan)
            if category == "formatting":
                # The field templates are in the same object, but are another category.
                value.pop("field_names", None)
                names = get_at(edited, (*pointer, "field_names"))
                value |= {} if names is MISSING else {"field_names": names}
            if category == "net_classes":
                value = _net_classes(pointer[-1], before, value, class_mode)
            set_at(edited, pointer, value)
            plan.row(category, path, "/" + "/".join(pointer), before, value)
        if not found:
            plan.absent(category, "such settings")
    if plan.target.major >= 10 and NetClasses(edited).settle_version():
        plan.ctx.warn(
            "net_settings_upgraded",
            "The net settings were marked version 5, as KiCad 10 writes them, so that it keeps "
            "the tuning profiles of the net classes.",
        )
    plan.old[path] = data
    plan.new[path] = data if edited == target else dump_json(edited, data)


def _without_10(value: Any, plan: _Plan) -> Any:
    if isinstance(value, list):
        return [_without_10(v, plan) for v in cast("list[Any]", value)]
    if not isinstance(value, dict):
        return value
    kept: Json = {}
    for key, item in cast(Json, value).items():
        if key in KEYS_10:
            if item:
                plan.ctx.warn("key_needs_kicad_10", f"{key} was left out of the KiCad 9 project.")
        else:
            kept[key] = _without_10(item, plan)
    return kept


def _net_classes(key: str, before: Any, value: Any, mode: str) -> Any:
    old: list[Json] = before if isinstance(before, list) else []
    new: list[Json] = value if isinstance(value, list) else []
    if key == "netclass_patterns":
        return [*(p for p in old if p not in new), *new] if mode == "merge" else new
    names = {c.get("name"): c for c in new}
    kept = [names.pop(c.get("name"), c) for c in old] if mode == "merge" else []
    merged = [*kept, *names.values()]
    if not any(c.get("name") == "Default" for c in merged):
        merged += [c for c in old if c.get("name") == "Default"]
    return merged


# The board --------------------------------------------------------------------------------------


def _board_parts(plan: _Plan, categories: list[str]) -> None:
    if not categories:
        return
    if not plan.source.board.is_file():
        for category in categories:
            plan.absent(category, "board")
        return
    path = plan.target.board
    data = read_bytes(path)
    documents: list[Document] = []
    for file, content in ((plan.source.board, read_bytes(plan.source.board)), (path, data)):
        document = parse(content, path=file)
        formats.inspect(document).require("board_layer_ids_v9")
        documents.append(document)
    source, target = (d.root for d in documents)
    if "board_layers" in categories:
        _layers(plan, source, target, stackup="stackup" in categories)
    setup = target.find("setup") or target.insert_after(
        next(n for n in (target.find("layers"), target.find("general")) if n), build("setup")
    )
    source_setup = source.find("setup") or build("setup")
    for category in categories:
        if category not in SETUP_TOKENS:
            continue
        if category == "stackup":
            _check_copper(source, target)
        found = False
        for token in SETUP_TOKENS[category]:
            new, old = source_setup.find(token), setup.find(token)
            if new is not None and plan.target.major < 10 and token in TOKENS_10:
                plan.ctx.warn("key_needs_kicad_10", f"{token} was left out of the KiCad 9 board.")
                continue
            if new is None:
                if old is None or category == "stackup":
                    continue
                setup.remove(old)  # the source uses KiCad's default
            else:
                found = True
                new = _tenting(new, plan.target.major) if token == "tenting" else new.copy()
                if old is None:
                    first = next(setup.nodes(), None)
                    _ = setup.insert_before(first, new) if first else setup.append(new)
                else:
                    setup.replace(old, new)
            plan.row(category, path, f"setup/{token}", _text(old), _text(new))
        if not found:
            plan.absent(category, "such settings")
        elif category == "stackup":
            _thickness(plan, source, target)
    plan.old[path] = data
    plan.new[path] = documents[1].to_bytes()


def _text(node: Node | None) -> Any:
    return (
        MISSING
        if node is None
        else re.sub(r"\s+", " ", Document(node.copy()).to_bytes().decode()).strip()
    )


def _tenting(node: Node, major: int) -> Node:
    """KiCad 10 writes ``(tenting (front yes) (back no))``, and KiCad 9 ``(tenting front)``."""
    sides = [s for s in ("front", "back") if node.value_of(s) == "yes"]
    sides += [a.value for a in node.atoms() if a.value in {"front", "back"}]
    if major >= 10:
        return build("tenting", *(build(s, s in sides) for s in ("front", "back")))
    return build("tenting", *(sym(s) for s in sides or ["none"]))


def _layers(plan: _Plan, source: Node, target: Node, *, stackup: bool) -> None:
    old, new = target.find("layers"), source.find("layers")
    if old is None or new is None:
        raise invalid("source", "A board has no layer table.", "no_layers")
    before, after = LayerTable(target), LayerTable(source)
    removed = {layer.name for layer in before} - {layer.name for layer in after}
    used: set[str] = set()
    for item in target.nodes():
        if item.head in {"general", "layers", "setup"}:
            continue
        for node in (item, *item.walk()):
            if node.head in {"layer", "layers"}:
                used |= removed & {a.value for a in node.atoms()}
    if used:
        raise invalid(
            "categories",
            "The source does not have layers that items of the target are on.",
            "layer_in_use",
            layers=sorted(used),
        )
    if before.copper != after.copper:
        plan.ctx.warn(
            "layer_count_differs",
            f"The target goes from {len(before.copper)} to {len(after.copper)} copper layers.",
        )
        setup = target.find("setup")
        own = setup.find("stackup") if setup else None
        if setup and own and not stackup:
            setup.remove(own)
            plan.row("board_layers", plan.target.board, "setup/stackup", _text(own), MISSING)
            plan.ctx.warn(
                "stackup_removed",
                "The target's stackup was for another layer count, so KiCad's default holds now.",
            )
    plan.row("board_layers", plan.target.board, "layers", _names(before), _names(after))
    target.replace(old, new.copy())


def _names(table: LayerTable) -> list[str]:
    return [
        f"{layer.name} ({layer.user_name})" if layer.user_name else layer.name for layer in table
    ]


def _check_copper(source: Node, target: Node) -> None:
    counts = len(LayerTable(source).copper), len(LayerTable(target).copper)
    if counts[0] != counts[1]:
        raise invalid(
            "categories",
            f"The source's stackup has {counts[0]} copper layers and the target {counts[1]}. "
            "Import board_layers too.",
            "layer_count_differs",
        )


def _thickness(plan: _Plan, source: Node, target: Node) -> None:
    """The board thickness belongs to the stackup, but is stored in another block."""
    new, general = source.find("general"), target.find("general")
    value = new.value_of("thickness") if new else None
    if general and value and (old := general.value_of("thickness")) != value:
        general.set_child("thickness", sym(value))
        plan.row("stackup", plan.target.board, "general/thickness", old, value)


# Custom rules -----------------------------------------------------------------------------------


def _custom_rules(plan: _Plan) -> None:
    if not plan.source.rules.is_file():
        plan.absent("custom_rules", ".kicad_dru file")
        return
    data, path = read_bytes(plan.source.rules), plan.target.rules
    check_rules(data, plan.source.rules)
    old = read_bytes(path) if path.is_file() else None
    plan.old[path], plan.new[path] = old, data
    plan.row("custom_rules", path, "", old and old.decode("utf-8", "replace"), data.decode())


def check_rules(data: bytes, path: Path) -> None:
    """KiCad ignores a rules file that it cannot read, so never copy such a file."""
    try:
        text = data.decode("utf-8-sig")
        plain = re.sub(r'("(?:[^"\\]|\\.)*")|#[^\n]*', lambda m: m[1] or "", text)
        forms = list(parse(f"(rules {plain}\n)").root.nodes())
        if not forms or {f.head for f in forms} - {"version", "rule"}:
            raise ValueError("expected a version and rules")
    except (OkmError, ValueError) as exc:
        raise OkmError(
            ErrorKind.PLAN_BLOCKED,
            f"{path.name} is not a valid rules file: {exc}",
            reasons=["rules_file_unparseable"],
            path=str(path),
        ) from exc
