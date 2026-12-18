# SPDX-License-Identifier: Apache-2.0
"""KiCad jobset files: the jobs and settings this server knows, and editing (A-INV-EXP-04).

KiCad does not document the file, so the names below were found by running KiCad 9.0.6 and 10.0.6
on jobsets with one setting changed at a time. Only settings that changed an output are listed.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Any, Literal

from ..errors import ErrorKind, OkmError
from .sexpr import read_bytes


@dataclass(frozen=True)
class Setting:
    """One setting: KiCad's key, and how this server's value is written."""

    key: str
    #: This server's value to KiCad's. Empty: the value is written as it is.
    choices: Mapping[Any, Any] = field(default_factory=dict[Any, Any])
    type: type | tuple[type, ...] = bool
    #: First KiCad that has an effect for it.
    since: int = 9

    def encode(self, name: str, value: Any) -> Any:
        if self.choices:
            # 1 == True in Python, so the types are compared as well.
            for ours, kicads in self.choices.items():
                if ours == value and type(ours) is type(value):
                    return kicads
            allowed = ", ".join(json.dumps(c) for c in self.choices)
            raise _bad_setting(name, f"{name} must be one of {allowed}.")
        if not isinstance(value, self.type) or isinstance(value, bool) != (self.type is bool):
            raise _bad_setting(name, f"{name} has the wrong type.")
        if self.type is list and not all(isinstance(v, str) for v in value):
            raise _bad_setting(name, f"{name} must be a list of strings.")
        return value

    def decode(self, value: Any) -> Any:
        for ours, kicads in self.choices.items():
            if kicads == value:
                return ours
        return value


def _bad_setting(name: str, message: str, reason: str = "bad_setting") -> OkmError:
    return OkmError(
        ErrorKind.INVALID_ARGUMENT, message, field=f"job.settings.{name}", reason=reason
    )


NOT: dict[Any, Any] = {True: False, False: True}
NUMBER = (int, float)


def _on(key: str, since: int = 9) -> Setting:
    return Setting(key, since=since)


def _off(key: str) -> Setting:
    return Setting(key, NOT)


def _one_of(key: str, *same: str, **renamed: Any) -> Setting:
    return Setting(key, {**{name: name for name in same}, **renamed})


def _text(key: str, since: int = 9) -> Setting:
    return Setting(key, type=str, since=since)


def _number(key: str, since: int = 9) -> Setting:
    return Setting(key, type=NUMBER, since=since)


def _list(key: str) -> Setting:
    return Setting(key, type=list)


@dataclass(frozen=True)
class JobType:
    #: KiCad's name for the type.
    kicad: str
    settings: Mapping[str, Setting] = field(default_factory=dict[str, Setting])
    #: KiCad settings written to every new job. They make KiCad do what our export tool does.
    fixed: Mapping[str, Any] = field(default_factory=dict[str, Any])
    #: Our settings written to a new job unless the caller gives them.
    defaults: Mapping[str, Any] = field(default_factory=dict[str, Any])
    since: int = 9
    until: int | None = None
    #: The KiCad keys that receive ``output``: a file name, a folder name, or both.
    output: Literal["file", "folder", "file_and_folder"] = "file"
    #: Which layers a new job gets when the caller names none.
    layers: Literal["fabrication", "all_enabled"] | None = None


_PLOT = {
    "layers": _list("layers"),
    "common_layers": _list("layers_to_include_on_all_layers"),
    "exclude_refdes": _off("plot_ref_des"),
    "exclude_value": _off("plot_footprint_values"),
    "include_border_title": _on("plot_drawing_sheet"),
    "subtract_soldermask": _on("subtract_solder_mask_from_silk"),
    "sketch_pads_on_fab_layers": _on("sketch_pads_on_fab_layers"),
    "check_zones": _on("check_zones", 10),
}
_LOOK = {
    "black_and_white": _on("black_and_white"),
    "theme": _text("color_theme"),
    "mirror": _on("mirror"),
    "negative": _on("negative"),
    "drill_shape": _one_of("drill_shape", "none", "small", actual="full"),
}
_SHEET_OFF = {"include_border_title": False}
_PRECISE = {"precision": Setting("precision", type=int)}
_UNITS = _one_of("units", "mm", "in")
_MODEL = {
    "origin": Setting("origin", {"page": "page", "grid": "grid", "drill": "drill"}),
    "include_tracks": _on("export_tracks"),
    "include_pads": _on("export_pads"),
    "include_silkscreen": _on("export_silkscreen"),
    "include_soldermask": _on("export_soldermask"),
    "include_components": _on("export_components"),
    "board_only": _on("board_only"),
    "fuse_shapes": _on("fuse_shapes"),
    "cut_vias_in_body": _on("cut_vias_in_body"),
    "component_filter": _text("component_filter", 10),
    "net_filter": _text("net_filter", 10),
}
_CHECK = {
    "format": _one_of("format", "report", "json"),
    "units": _UNITS,
    "fail_on_violations": _on("fail_on_error"),
}
_SHEETS = {
    "black_and_white": _on("black_and_white"),
    "theme": _text("color_theme"),
    "exclude_drawing_sheet": _off("plot_drawing_sheet"),
    "no_background_color": _off("use_background_color"),
    "draw_hop_over": _on("show_hop_over", 10),
}


def _model(name: str, since: int = 9, **more: Setting) -> JobType:
    settings = {k: v for k, v in _MODEL.items() if k != "origin"} if name == "vrml" else _MODEL
    form = {"pdf3d": "pdf"}.get(name, name)
    return JobType("pcb_export_3d", {**settings, **more}, {"format": form}, since=since)


def _sheets(name: str, form: str, **more: Setting) -> JobType:
    return JobType(
        f"sch_export_plot_{name}", {**_SHEETS, **more}, {"format": form}, output="folder"
    )


#: This server's job types. ``pcb_`` and ``schematic_`` tell the plots of the two editors apart.
JOB_TYPES: dict[str, JobType] = {
    "gerbers": JobType(
        "pcb_export_gerbers",
        {
            **_PLOT,
            "protel_extensions": _on("use_protel_file_extension"),
            "x2": _on("use_x2_format"),
            "netlist_attributes": _on("include_netlist_attributes"),
            "aperture_macros": _off("disable_aperture_macros"),
            "use_drill_file_origin": _on("use_drill_origin"),
            "precision": Setting("precision", {5: 5, 6: 6}),
        },
        defaults={**_SHEET_OFF, "precision": 6},
        layers="fabrication",
    ),
    "drill": JobType(
        "pcb_export_drill",
        {
            "format": _one_of("format", "excellon", "gerber"),
            "origin": _one_of("drill_origin", absolute="abs", plot="plot"),
            "separate_plated": _off("excellon.combine_pth_npth"),
            "excellon_units": _UNITS,
            "excellon_zeros": _one_of(
                "zero_format",
                "decimal",
                suppress_leading="surpress_leading",
                suppress_trailing="surpress_trailing",
                keep="keep_zeros",
            ),
            "excellon_mirror_y": _on("excellon.mirror_y"),
            "excellon_minimal_header": _on("excellon.minimal_header"),
            "generate_map": _on("generate_map"),
            "map_format": _one_of("map_format", "pdf", "gerberx2", "dxf", "svg", ps="postscript"),
            "generate_tenting": _on("generate_tenting", 10),
        },
        # KiCad's default for a job is inches.
        defaults={
            "format": "excellon",
            "origin": "absolute",
            "separate_plated": True,
            "excellon_units": "mm",
        },
        output="folder",
    ),
    "pcb_pdf": JobType(
        "pcb_export_pdf",
        {
            **_PLOT,
            **_LOOK,
            "mode": _one_of(
                "pdf_gen_mode", single="all-layers-one-file", separate="all-layers-separate-files"
            ),
            "scale": _number("scale", 10),
            "background_color": _text("background_color", 10),
            "exclude_property_popups": _off("front_fp_property_popups"),
        },
        defaults=_SHEET_OFF,
        layers="all_enabled",
    ),
    "pcb_svg": JobType(
        "pcb_export_svg",
        {
            **{k: v for k, v in _PLOT.items() if k not in ("exclude_refdes", "exclude_value")},
            **_LOOK,
            "mode": _one_of("gen_mode", "single", "multi"),
            "fit_page_to_board": _on("fit_page_to_board"),
            "scale": _number("scale", 10),
        },
        layers="all_enabled",
    ),
    "pcb_dxf": JobType(
        "pcb_export_dxf",
        {
            **_PLOT,
            "mode": _one_of("gen_mode", "single", "multi"),
            "output_units": _UNITS,
            "use_contours": _on("plot_graphic_items_using_contours"),
            "use_drill_origin": _on("use_drill_origin"),
            "scale": _number("scale", 10),
        },
        defaults={**_SHEET_OFF, "output_units": "mm", "use_contours": False},
        layers="all_enabled",
    ),
    "pcb_ps": JobType(
        "pcb_export_ps",
        {
            **_PLOT,
            **_LOOK,
            "mode": _one_of("gen_mode", "single", separate="multi"),
            "x_scale": _number("x_scale_factor"),
            "y_scale": _number("y_scale_factor"),
            "track_width_correction": _number("track_width_correction"),
            "force_a4": _on("force_a4"),
            "scale": _number("scale"),
        },
        defaults=_SHEET_OFF,
        since=10,
        layers="all_enabled",
    ),
    "position": JobType(
        "pcb_export_pos",
        {
            "format": _one_of("format", "csv", "ascii", "gerber"),
            "side": _one_of("side", "front", "back", "both"),
            "units": _UNITS,
            "bottom_negate_x": _on("negate_bottom_x"),
            "use_drill_file_origin": _on("use_drill_place_file_origin"),
            "smd_only": _on("smd_only"),
            "exclude_through_hole": _on("exclude_footprints_with_th"),
            "exclude_dnp": _on("exclude_dnp"),
            "variant": _text("variant", 10),
        },
        {"single_file": True},
        {"format": "csv", "side": "both", "units": "mm", "use_drill_file_origin": False},
    ),
    "gencad": JobType(
        "pcb_export_gencad",
        {
            "flip_bottom_pads": _on("flip_bottom_pads"),
            "unique_footprints": _on("use_individual_shapes"),
            "use_drill_origin": _on("use_drill_origin"),
        },
    ),
    "ipcd356": JobType("pcb_export_ipcd356"),
    "ipc2581": JobType(
        "pcb_export_ipc2581",
        {
            "version": _one_of("version", "B", "C"),
            "units": _UNITS,
            **_PRECISE,
            "compress": _on("compress"),
            "bom_internal_id_field": _text("field_bom_map.internal_id"),
            "bom_mfg_pn_field": _text("field_bom_map.mfg_pn"),
            "bom_revision": _text("bom_rev", 10),
        },
        defaults={"units": "mm"},
    ),
    "odb": JobType(
        "pcb_export_odb",
        {
            "compression": _one_of("compression", "zip", "tgz", "none"),
            "units": _UNITS,
            **_PRECISE,
            "check_zones": _on("check_zones", 10),
        },
        defaults={"units": "mm", "compression": "zip"},
    ),
    "step": _model("step", optimize_step=_on("optimize_step")),
    "stpz": _model("stpz", 10, optimize_step=_on("optimize_step")),
    **{name: _model(name) for name in ("brep", "xao", "stl", "ply", "vrml")},
    # KiCad 9 answers "Unknown export format", although its own command can write GLB.
    "glb": _model("glb", 10),
    "u3d": _model("u3d", 10),
    "pdf3d": _model("pdf3d", 10),
    "stats": JobType("pcb_export_stats", since=10),
    "render": JobType(
        "pcb_render",
        {
            "format": _one_of("format", "png", "jpeg"),
            "side": _one_of("side", "top", "bottom", "left", "right", "front", "back"),
            "width": Setting("width", type=int),
            "height": Setting("height", type=int),
            "zoom": _number("zoom"),
            "perspective": _on("perspective"),
            "quality": _one_of("quality", "basic", "high"),
            "floor": _on("floor"),
        },
        # Without a size KiCad fails with "Invalid image dimensions".
        defaults={"width": 1600, "height": 900},
    ),
    "drc": JobType("pcb_drc", {**_CHECK, "refill_zones": _on("refill_zones", 10)}),
    "schematic_pdf": _sheets("pdf", "pdf", exclude_property_popups=_off("pdf_property_popups")),
    "schematic_svg": _sheets("svg", "svg"),
    "schematic_dxf": _sheets("dxf", "dxf"),
    "schematic_ps": _sheets("ps", "post"),
    "schematic_hpgl": JobType(
        "sch_export_plot_hpgl",
        {"exclude_drawing_sheet": _off("plot_drawing_sheet")},
        {"format": "hpgl"},
        until=9,
        output="folder",
    ),
    "bom": JobType(
        "sch_export_bom",
        {
            "fields": _list("fields_ordered"),
            "labels": _list("fields_labels"),
            "group_by": _list("fields_group_by"),
            "sort_field": _text("sort_field"),
            "sort_ascending": _on("sort_asc"),
            "filter": _text("filter_string"),
            "field_delimiter": _text("field_delimiter"),
            "string_delimiter": _text("string_delimiter"),
        },
        # KiCad applies the other settings only when the fields are given.
        defaults={
            "fields": ["Reference", "Value", "Footprint", "${QUANTITY}", "${DNP}"],
            "labels": ["Refs", "Value", "Footprint", "Qty", "DNP"],
        },
    ),
    "netlist": JobType(
        "sch_export_netlist",
        {
            "format": _one_of(
                "format",
                *("spice", "cadstar", "orcadpcb2", "pads", "allegro", "spicemodel"),
                kicadsexpr="kicad",
                kicadxml="xml",
            )
        },
        defaults={"format": "kicadsexpr"},
    ),
    "erc": JobType("sch_erc", _CHECK),
    "copy_files": JobType(
        "special_copyfiles",
        {
            "source": _text("source"),
            "destination": _text("dest"),
            "overwrite": _on("overwrite"),
            "generate_error_if_missing": _on("zero_copies_error"),
        },
        defaults={"overwrite": True, "generate_error_if_missing": True},
    ),
    "execute_command": JobType(
        "special_execute",
        {
            "command": _text("command"),
            "ignore_exit_code": _on("ignore_exit_code"),
            "record_output": _on("record_output"),
            "output_path": _text("output_filename"),
        },
    ),
}
_ORIGINS = {"use_grid_origin": "grid", "use_drill_origin": "drill"}
_AMBIGUOUS = {"pdf", "svg", "dxf", "ps", "hpgl"}

#: Job types that make this KiCad crash, or hang where nothing can end it.
CRASHING_JOBS = {("pcb_export_gencad", 9): "makes KiCad 9 crash when a jobset runs it"}


def job_type(name: str, major: int | None) -> JobType:
    """The type with this name, checked against the KiCad version that will run it."""
    known = JOB_TYPES.get(name)
    if known is None:
        hint = f" Use pcb_{name} or schematic_{name}." if name in _AMBIGUOUS else ""
        raise OkmError(
            ErrorKind.INVALID_ARGUMENT,
            f"There is no job type {name}.{hint}",
            field="job.type",
            reason="unknown_job_type",
            known=list(JOB_TYPES),
        )
    if major is not None:
        _check_version(name, known.since, major, f"fmt_jobset_job_{name}")
        if known.until is not None and major > known.until:
            raise OkmError(
                ErrorKind.UNSUPPORTED_CAPABILITY,
                f"KiCad {known.until} was the last version with {name} jobs.",
                capability=f"fmt_jobset_job_{name}",
                detected=str(major),
            )
        if problem := CRASHING_JOBS.get((known.kicad, major)):
            raise OkmError(
                ErrorKind.UNSUPPORTED_CAPABILITY,
                f"A {name} job {problem}.",
                capability=f"fmt_jobset_job_{name}",
                required_version=str(major + 1),
                detected=str(major),
            )
    return known


def _check_version(name: str, since: int, major: int | None, capability: str) -> None:
    if major is not None and major < since:
        raise OkmError(
            ErrorKind.UNSUPPORTED_CAPABILITY,
            f"{name} in a jobset needs KiCad {since}.",
            capability=capability,
            required_version=str(since),
            detected=str(major),
        )


def relative_output(text: str, field: str) -> str:
    """An output path of a job. It must stay inside the destination that the job runs for."""
    path = PurePosixPath(text.replace("\\", "/"))
    if path.is_absolute() or ".." in path.parts or ":" in text or "\0" in text:
        raise OkmError(
            ErrorKind.PATH_NOT_ALLOWED,
            f"{text!r} leads out of the jobset's destination. Give a path inside it.",
            field=field,
            path=text,
        )
    return "" if str(path) == "." else str(path)


def encode_settings(
    name: str, known: JobType, settings: Mapping[str, Any], major: int | None
) -> dict[str, Any]:
    """This server's settings as KiCad's. Unknown ones are refused."""
    result: dict[str, Any] = {}
    for key, value in settings.items():
        if key == "output" and name not in ("copy_files", "execute_command"):
            if not isinstance(value, str):
                raise _bad_setting(key, "output must be a path inside the destination.")
            path = relative_output(value, "job.settings.output")
            folder = path if known.output == "folder" else str(PurePosixPath(path).parent)
            if name == "schematic_pdf" and (major is None or major >= 10):
                result |= {"output_filename": path, "output_dir": _folder(path.rpartition("/")[0])}
            elif name == "schematic_pdf" and path.lower().endswith(".pdf"):
                raise _bad_setting(key, "KiCad 9 names this PDF itself: give a folder.")
            elif known.output == "folder":
                result["output_dir"] = _folder(folder)
            else:
                result["output_filename"] = path
            continue
        setting = known.settings.get(key)
        if setting is None:
            offered = sorted([*known.settings, "output"])
            raise OkmError(
                ErrorKind.INVALID_ARGUMENT,
                f"A {name} job has no setting {key}, or KiCad does not apply it in jobsets.",
                field=f"job.settings.{key}",
                reason="unknown_setting",
                known=offered,
            )
        _check_version(key, setting.since, major, f"fmt_jobset_setting_{key}")
        encoded = setting.encode(key, value)
        if setting is _MODEL["origin"]:
            result |= {flag: origin == value for flag, origin in _ORIGINS.items()}
            continue
        if name in ("copy_files", "execute_command") and key in ("destination", "output_path"):
            encoded = relative_output(value, f"job.settings.{key}")
        result[setting.key] = encoded
    return result


def _folder(path: str) -> str:
    return f"{path}/" if path else ""


def describe_job(job: Mapping[str, Any]) -> tuple[str, dict[str, Any], dict[str, Any]]:
    """The type, the settings in this server's words, and KiCad's other settings as they are."""
    kicad = str(job.get("type", ""))
    raw: dict[str, Any] = dict(job.get("settings") or {})
    name = kicad
    for candidate, known in JOB_TYPES.items():
        if known.kicad == kicad and known.fixed.get("format") in (None, raw.get("format")):
            name = candidate
            break
    else:
        return name, {}, raw
    known = JOB_TYPES[name]
    ours: dict[str, Any] = {}
    for key, setting in known.settings.items():
        if setting is not _MODEL["origin"] and setting.key in raw:
            ours[key] = setting.decode(raw.pop(setting.key))
    if known.kicad == "pcb_export_3d" and set(_ORIGINS) & raw.keys():
        on = [origin for flag, origin in _ORIGINS.items() if raw.pop(flag, False)]
        ours["origin"] = on[0] if on else "page"
    for key, value in known.fixed.items():
        if raw.get(key) == value:
            del raw[key]
    if name not in ("copy_files", "execute_command"):
        folder, file = raw.pop("output_dir", None), raw.pop("output_filename", None)
        if file or folder:
            ours["output"] = str(folder if known.output == "folder" and not file else file)
    return name, ours, raw


# The file ---------------------------------------------------------------------------------------


def blank_jobset(name: str) -> dict[str, Any]:
    return {"jobs": [], "meta": {"filename": name, "version": 1}, "outputs": []}


def to_bytes(data: Mapping[str, Any]) -> bytes:
    return (json.dumps(data, indent=2, ensure_ascii=False) + "\n").encode("utf-8")


def read_jobset(path: Path) -> tuple[dict[str, Any], bytes]:
    """The whole document, checked only as far as this server relies on it."""
    raw = read_bytes(path)

    def broken(message: str) -> OkmError:
        return OkmError(
            ErrorKind.INVALID_ARGUMENT,
            f"{path.name} is not a usable jobset: {message}.",
            reason="parse_failed",
            path=str(path),
        )

    try:
        data: Any = json.loads(raw.decode("utf-8-sig"), parse_constant=_refuse_constant)
    except (ValueError, RecursionError) as exc:
        raise broken(str(exc) or "invalid JSON") from exc
    if not isinstance(data, dict):
        raise broken("it must hold an object")
    for key in ("jobs", "outputs"):
        rows: Any = data.setdefault(key, [])
        if not isinstance(rows, list) or not all(_is_row(row) for row in rows):
            raise broken(f"{key} must be a list of objects with an id and a type")
        ids = [row["id"] for row in rows]
        if len(set(ids)) != len(ids):
            raise broken(f"two {key} have the same id")
    return data, raw


def _refuse_constant(name: str) -> None:
    raise ValueError(f"{name} is not valid JSON")


def _is_row(row: Any) -> bool:
    return (
        isinstance(row, dict)
        and isinstance(row.get("id"), str)
        and isinstance(row.get("type"), str)
        and isinstance(row.get("settings", {}), dict | None)
        and isinstance(row.get("only", []), list | None)
    )


def new_id() -> str:
    return str(uuid.uuid4())
