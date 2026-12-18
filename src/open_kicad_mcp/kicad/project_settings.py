# SPDX-License-Identifier: Apache-2.0
"""The sections of ``.kicad_pro`` as typed values (A-INV-PRJ-04).

The key names were read from projects that KiCad 9 and 10 wrote. Schematic lengths are stored in
mils and given in mm here.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass
from typing import Annotated, Any, Literal, cast

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, ValidationError

from ..errors import ErrorKind, OkmError
from .json_file import MISSING, Json, get_at, set_at
from .text_variables import SYSTEM_VARIABLES

MIL = 0.0254
NO_COLOR = "rgba(0, 0, 0, 0.000)"
Size = Literal["none", "smallest", "small", "default", "large", "largest"]
SIZES = ("none", "smallest", "small", "default", "large", "largest")
UNIT_NOTATIONS = {
    "alpha": (0, ord("A")),
    "dot_alpha": (ord("."), ord("A")),
    "dot_number": (ord("."), ord("1")),
    "underscore_alpha": (ord("_"), ord("A")),
    "underscore_number": (ord("_"), ord("1")),
}


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


Length = Annotated[float, Field(gt=0, le=1000)]
Ratio = Annotated[float, Field(ge=0, le=100)]


class _Overlay(_Model):
    voltage_precision: Annotated[int, Field(ge=1, le=10)] | None = None
    voltage_range: str | None = None
    current_precision: Annotated[int, Field(ge=1, le=10)] | None = None
    current_range: str | None = None


class _References(_Model):
    show: bool | None = None
    own_page: bool | None = None
    format_short: bool | None = None
    prefix: str | None = None
    suffix: str | None = None


class _Dashes(_Model):
    dash: Ratio | None = None
    gap: Ratio | None = None


class _Formatting(_Model):
    default_text_size: Length | None = None
    default_line_width: Length | None = None
    pin_symbol_size: Length | None = None
    label_offset_ratio: Ratio | None = None
    global_label_margin_ratio: Ratio | None = None
    junction_size: Size | None = None
    hop_over_size: Size | None = None
    operating_point_overlay: _Overlay | None = None
    intersheet_refs: _References | None = None
    dashed_line_ratios: _Dashes | None = None


class _Annotation(_Model):
    allow_reference_reuse: bool | None = None
    unit_notation: (
        Literal["alpha", "dot_alpha", "dot_number", "underscore_alpha", "underscore_number"] | None
    ) = None


class _FieldName(_Model):
    name: Annotated[str, Field(min_length=1)]
    visible: bool = False
    url: bool = False


class _Preset(BaseModel):
    model_config = ConfigDict(extra="allow")

    name: Annotated[str, Field(min_length=1)]


Name = Annotated[str, Field(pattern=r"^[A-Za-z_][A-Za-z0-9_]*$")]
Color = Annotated[str, Field(pattern=r"^#[0-9A-Fa-f]{6}$")]


@dataclass(frozen=True)
class _Key:
    """One value below ``/schematic/drawing``."""

    stored: str
    read: Callable[[Any], Any] = lambda v: v
    write: Callable[[Any], Any] = lambda v: v


def _mils(stored: str) -> _Key:
    return _Key(stored, lambda v: round(v * MIL, 6), lambda v: round(v / MIL, 6))


def _size(stored: str) -> _Key:
    return _Key(stored, lambda v: SIZES[v] if v in range(len(SIZES)) else v, SIZES.index)


_FORMATTING: dict[tuple[str, ...], _Key] = {
    ("default_text_size",): _mils("default_text_size"),
    ("default_line_width",): _mils("default_line_thickness"),
    ("pin_symbol_size",): _mils("pin_symbol_size"),
    ("label_offset_ratio",): _Key("text_offset_ratio"),
    ("global_label_margin_ratio",): _Key("label_size_ratio"),
    ("junction_size",): _size("junction_size_choice"),
    ("hop_over_size",): _size("hop_over_size_choice"),
    ("operating_point_overlay", "voltage_precision"): _Key("operating_point_overlay_v_precision"),
    ("operating_point_overlay", "voltage_range"): _Key("operating_point_overlay_v_range"),
    ("operating_point_overlay", "current_precision"): _Key("operating_point_overlay_i_precision"),
    ("operating_point_overlay", "current_range"): _Key("operating_point_overlay_i_range"),
    ("intersheet_refs", "show"): _Key("intersheets_ref_show"),
    ("intersheet_refs", "own_page"): _Key("intersheets_ref_own_page"),
    ("intersheet_refs", "format_short"): _Key("intersheets_ref_short"),
    ("intersheet_refs", "prefix"): _Key("intersheets_ref_prefix"),
    ("intersheet_refs", "suffix"): _Key("intersheets_ref_suffix"),
    ("dashed_line_ratios", "dash"): _Key("dashed_lines_dash_length_ratio"),
    ("dashed_line_ratios", "gap"): _Key("dashed_lines_gap_length_ratio"),
}
_DRAWING = ("schematic", "drawing")
_ANNOTATION = ("reuse_designators", "subpart_id_separator", "subpart_first_id")

#: Sections that are one value in the file, with its place and the type of a new value.
_WHOLE: dict[str, tuple[tuple[str, ...], TypeAdapter[Any]]] = {
    "text_variables": (("text_variables",), TypeAdapter(dict[Name, str | None])),
    "bus_aliases": (
        ("schematic", "bus_aliases"),
        TypeAdapter(dict[Annotated[str, Field(min_length=1)], list[str] | None]),
    ),
    "field_name_templates": ((*_DRAWING, "field_names"), TypeAdapter(list[_FieldName])),
    "bom_presets": (("schematic", "bom_presets"), TypeAdapter(list[_Preset])),
    "bom_format_presets": (("schematic", "bom_fmt_presets"), TypeAdapter(list[_Preset])),
}
_OTHER: dict[str, TypeAdapter[Any]] = {
    "schematic_formatting": TypeAdapter(_Formatting),
    "annotation": TypeAdapter(_Annotation),
    "pin_swap": TypeAdapter(dict[str, bool | None]),
    "net_class_colors": TypeAdapter(dict[str, Color | None]),
}

Section = Literal[
    "text_variables",
    "bus_aliases",
    "schematic_formatting",
    "field_name_templates",
    "bom_presets",
    "bom_format_presets",
    "annotation",
    "pin_swap",
    "component_classes",
    "net_class_colors",
]
SECTIONS: tuple[Section, ...] = Section.__args__  # pyright: ignore[reportAttributeAccessIssue]
KICAD_10_SECTIONS = frozenset({"annotation", "pin_swap", "component_classes", "bus_aliases"})


def _net_classes(project: Json) -> list[Json]:
    classes = get_at(project, ("net_settings", "classes"))
    return [c for c in classes if isinstance(c, dict)] if isinstance(classes, list) else []  # pyright: ignore


def read_section(project: Json, section: str, major: int) -> tuple[Any, Any]:
    """The typed value of a section and its stored JSON, or ``MISSING`` twice."""
    absent = (MISSING, MISSING)
    if section in KICAD_10_SECTIONS and major < 10:
        return absent
    if section in _WHOLE:
        stored = get_at(project, _WHOLE[section][0])
        if stored is MISSING or stored is None:
            return absent
        return stored, stored
    if section == "schematic_formatting":
        drawing = get_at(project, _DRAWING)
        known = {k.stored for k in _FORMATTING.values()}
        raw = {k: v for k, v in drawing.items() if k in known} if drawing is not MISSING else {}
        typed: Json = {}
        for path, key in _FORMATTING.items():
            if key.stored in raw:
                set_at(typed, path, key.read(raw[key.stored]))
        return (typed, raw) if raw else absent
    if section == "annotation":
        schematic = get_at(project, ("schematic",))
        raw = {k: schematic[k] for k in _ANNOTATION if schematic is not MISSING and k in schematic}
        typed = {}
        if "reuse_designators" in raw:
            typed["allow_reference_reuse"] = raw["reuse_designators"]
        notation = raw.get("subpart_id_separator"), raw.get("subpart_first_id")
        if name := next((n for n, v in UNIT_NOTATIONS.items() if v == notation), None):
            typed["unit_notation"] = name
        return (typed, raw) if raw else absent
    if section == "component_classes":
        stored = get_at(project, ("component_class_settings",))
        return absent if stored in (MISSING, None) else (stored, stored)
    if section == "net_class_colors":
        raw = {str(c.get("name")): c.get("schematic_color") for c in _net_classes(project)}
        return ({n: _hex(c) for n, c in raw.items()}, raw) if raw else absent
    return absent  # pin_swap: KiCad keeps it in its own preferences


def _hex(stored: Any) -> str | None:
    match = re.fullmatch(r"rgba?\((\d+), (\d+), (\d+)(?:, ([\d.]+))?\)", str(stored or ""))
    if match is None or (match[4] is not None and float(match[4]) == 0):
        return None
    return "#" + "".join(f"{int(match[i]):02X}" for i in (1, 2, 3))


def write_section(project: Json, section: str, values: Any, *, replace: bool, major: int) -> None:
    """Change one section in place. A None removes a key, so that KiCad's default holds."""
    typed = _validate(section, values)
    hop_over = section == "schematic_formatting" and "hop_over_size" in typed.model_fields_set
    if section == "pin_swap":
        raise _unsupported(
            "KiCad 10 keeps this option in its own preferences, not in the project."
            if major >= 10
            else "This option needs KiCad 10.",
            hint="Set input.allow_unconstrained_pin_swaps in file eeschema with set_kicad_settings."
            if major >= 10
            else None,
        )
    if major < 10 and (section in KICAD_10_SECTIONS or hop_over):
        raise _unsupported("This project is in the KiCad 9 format, which cannot hold this setting.")

    if section in _WHOLE:
        path = _WHOLE[section][0]
        if isinstance(typed, list):
            new = [i.model_dump() for i in cast("list[BaseModel]", typed)]
            _unique(section, new)
            old = get_at(project, path) if not replace else None
            names = {i["name"]: i for i in new}
            kept = [names.pop(i.get("name"), i) for i in old] if isinstance(old, list) else []  # pyright: ignore
            set_at(project, path, [*kept, *names.values()])
            return
        if section == "text_variables" and (bad := sorted(SYSTEM_VARIABLES & typed.keys())):
            raise _invalid(f"values.{bad[0]}", "KiCad sets this variable itself.", "reserved_name")
        if replace or not isinstance(get_at(project, path), dict):
            set_at(project, path, {})
        for name, value in typed.items():
            set_at(project, (*path, name), MISSING if value is None else value)
    elif section == "net_class_colors":
        classes = {str(c.get("name")): c for c in _net_classes(project)}
        if unknown := [n for n in typed if n not in classes]:
            raise _invalid(f"values.{unknown[0]}", "There is no such net class.", "unknown_class")
        for name, net_class in classes.items():
            if name in typed or replace:
                color = typed.get(name)
                parts = [str(int(color[i : i + 2], 16)) for i in (1, 3, 5)] if color else []
                net_class["schematic_color"] = f"rgb({', '.join(parts)})" if parts else NO_COLOR
    elif section == "annotation":
        given = typed.model_dump(exclude_unset=not replace)
        if "allow_reference_reuse" in given:
            _set_or_drop(
                project, ("schematic", "reuse_designators"), given["allow_reference_reuse"]
            )
        if "unit_notation" in given:
            pair = UNIT_NOTATIONS.get(given["unit_notation"], (None, None))
            for key, value in zip(_ANNOTATION[1:], pair, strict=True):
                _set_or_drop(project, ("schematic", key), value)
    else:
        given = typed.model_dump(exclude_unset=not replace)
        for path, key in _FORMATTING.items():
            value = get_at(given, path)
            if value is MISSING and (not replace) and get_at(given, path[:1]) is not None:
                continue
            value = None if value is MISSING else value
            _set_or_drop(
                project, (*_DRAWING, key.stored), None if value is None else key.write(value)
            )


def _set_or_drop(project: Json, path: tuple[str, ...], value: Any) -> None:
    set_at(project, path, MISSING if value is None else value)


def _validate(section: str, values: Any) -> Any:
    adapter = _WHOLE[section][1] if section in _WHOLE else _OTHER[section]
    try:
        return adapter.validate_python(values)
    except ValidationError as exc:
        first = exc.errors(include_url=False)[0]
        where = ".".join(str(p) for p in first["loc"] if p != "[key]")
        field = f"values.{where}" if where else "values"
        raise _invalid(field, first["msg"], "schema") from exc


def _unique(section: str, items: list[Json]) -> None:
    names = [i["name"] for i in items]
    if repeated := [n for n in names if names.count(n) > 1]:
        raise _invalid("values", f"{repeated[0]!r} is given twice in {section}.", "duplicate_name")


def _invalid(field: str, message: str, reason: str) -> OkmError:
    return OkmError(ErrorKind.INVALID_ARGUMENT, message, field=field, reason=reason)


def _unsupported(message: str, hint: str | None = None) -> OkmError:
    return OkmError(
        ErrorKind.UNSUPPORTED_CAPABILITY,
        message,
        hint=hint,
        capability="fmt_project_settings_10",
        required_version="10",
    )
