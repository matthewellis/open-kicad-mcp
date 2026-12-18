# SPDX-License-Identifier: Apache-2.0
"""File types, version stamps and what each format version can hold.

This is the only place that compares version stamps. Tools ask for a capability by name.

The 9 and 10 stamps were read from files written by kicad-cli 9.0.6 and 10.0.6, or shipped with
them; tests/kicad/test_kicad_cli.py checks them again. The 6 to 8 stamps are the published
release stamps and only matter for reading older files.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path

from ..errors import ErrorKind, OkmError
from .sexpr import Document, parse, read_bytes, unquote

BASELINE_MAJOR = 10
OLDEST_WRITABLE_MAJOR = 9
OLDEST_READABLE_MAJOR = 6
NEWER_FORMAT_WARNING = "newer_format_best_effort"


class FileType(StrEnum):
    SCHEMATIC = "schematic"
    BOARD = "board"
    SYMBOL_LIBRARY = "symbol_library"
    FOOTPRINT = "footprint"
    SYMBOL_LIB_TABLE = "symbol_lib_table"
    FOOTPRINT_LIB_TABLE = "footprint_lib_table"


_HEADS = {
    "kicad_sch": FileType.SCHEMATIC,
    "kicad_pcb": FileType.BOARD,
    "kicad_symbol_lib": FileType.SYMBOL_LIBRARY,
    "footprint": FileType.FOOTPRINT,
    "module": FileType.FOOTPRINT,
    "sym_lib_table": FileType.SYMBOL_LIB_TABLE,
    "fp_lib_table": FileType.FOOTPRINT_LIB_TABLE,
}

# Newest stamp written by each release. Stamps between two releases are development versions
# of the later one.
_STAMPS: dict[FileType, dict[int, int]] = {
    FileType.SCHEMATIC: {6: 20211123, 7: 20230121, 8: 20231120, 9: 20250114, 10: 20260306},
    FileType.BOARD: {
        5: 20171130,
        6: 20211014,
        7: 20221018,
        8: 20240108,
        9: 20241229,
        10: 20260206,
    },
    FileType.SYMBOL_LIBRARY: {6: 20211014, 7: 20220914, 8: 20231120, 9: 20241209, 10: 20251024},
    FileType.FOOTPRINT: {6: 20211014, 7: 20221018, 8: 20240108, 9: 20241229, 10: 20260206},
}

# KiCad 9 and 10 both write this, so a table's stamp does not identify the release.
LIB_TABLE_VERSION = 7

_SCH, _PCB = FileType.SCHEMATIC, FileType.BOARD
_SYM, _FP = FileType.SYMBOL_LIBRARY, FileType.FOOTPRINT
_TABLES = frozenset({FileType.SYMBOL_LIB_TABLE, FileType.FOOTPRINT_LIB_TABLE})


@dataclass(frozen=True)
class Capability:
    name: str
    file_types: frozenset[FileType]
    first_major: int
    last_major: int | None
    description: str


def _cap(
    name: str, types: set[FileType] | frozenset[FileType], first: int, last: int | None, text: str
) -> Capability:
    return Capability(name, frozenset(types), first, last, text)


_ROWS = (
    _cap("generator_version", {_SCH, _PCB, _SYM, _FP}, 8, None, "generator_version token"),
    _cap("embedded_files", {_SCH, _PCB, _SYM, _FP}, 9, None, "files embedded in the document"),
    _cap("board_layer_ids_v9", {_PCB}, 9, None, "layer numbering with B.Cu = 2"),
    _cap("net_table", {_PCB}, 5, 9, "top-level net table; items refer to nets by number"),
    _cap("nets_by_name", {_PCB}, 10, None, "items refer to nets by name; no net table"),
    # kicad-cli 9.0.6 cannot load a library with named body styles or a local power symbol.
    _cap("fmt_body_styles", {_SCH, _SYM}, 10, None, "more than two or named body styles"),
    _cap("fmt_variants", {_SCH, _PCB}, 10, None, "assembly variants"),
    _cap("fmt_in_pos_files", {_SCH, _SYM}, 10, None, "in_pos_files symbol attribute"),
    _cap("fmt_local_power", {_SCH, _SYM}, 10, None, "local power symbols"),
    # kicad-cli 9.0.6 fails to load a schematic with either of these.
    _cap("fmt_groups_sch", {_SCH}, 10, None, "groups of schematic items"),
    _cap(
        "fmt_pin_swap_setting",
        {_SCH},
        10,
        None,
        "pin and unit swaps that the symbol does not allow",
    ),
    _cap("fmt_rule_area_flags", {_SCH}, 10, None, "attributes of a rule area, such as in_bom"),
    _cap("fmt_multi_top_sheets", {_SCH}, 10, None, "a design with several top-level sheets"),
    _cap(
        "jumper_pin_numbers",
        {_SCH, _SYM},
        10,
        None,
        "duplicate_pin_numbers_are_jumpers symbol attribute",
    ),
    _cap(
        "property_show_name",
        {_SCH, _SYM},
        10,
        None,
        "show_name and do_not_autoplace on properties",
    ),
    _cap(
        "property_hide_direct",
        {_SCH, _SYM},
        10,
        None,
        "hide is a child of the property instead of its effects",
    ),
    _cap("rectangle_radius", {_SCH, _PCB, _SYM, _FP}, 10, None, "rounded rectangle corners"),
    _cap("footprint_units", {_PCB, _FP}, 10, None, "units block in footprints"),
    _cap("fmt_pad_post_machining", {_PCB, _FP}, 10, None, "counterbored or countersunk pads"),
    _cap("fmt_backdrill", {_PCB, _FP}, 10, None, "backdrilled pads"),
    _cap("fmt_pad_die_delay", {_PCB, _FP}, 10, None, "pad-to-die delay"),
    # KiCad 9 loads a press-fit pad but silently drops the property.
    _cap("fmt_pad_pressfit", {_PCB, _FP}, 10, None, "press-fit pad property"),
    # KiCad 9.0.6 cannot load a file with jumper groups.
    _cap("fmt_jumper_pins", {_SCH, _SYM, _PCB, _FP}, 10, None, "jumper pins and pads"),
    # KiCad 9.0.6 loads and keeps this number, but as the name of one pin, not of several.
    _cap("fmt_stacked_pins", {_SCH, _SYM}, 10, None, "pin numbers in brackets for stacked pins"),
    # KiCad 9.0.6 loads and keeps unit names. The spec reserves them for the KiCad 10 format.
    _cap("fmt_unit_names", {_SCH, _SYM}, 10, None, "unit display names"),
    _cap("fmt_fp_stackup", {_PCB, _FP}, 10, None, "custom footprint copper layers"),
    # KiCad 9 writes ids only for the cells of a table, and refuses one on the table.
    _cap("fmt_table_uuid", {_PCB, _FP}, 10, None, "an id on a table itself"),
    _cap("fmt_barcode", {_PCB, _FP}, 10, None, "barcodes"),
    _cap("fmt_fp_inner_layers", {_FP}, 10, None, "graphics on inner layers of a footprint"),
    _cap("fmt_symdir", {_SYM}, 10, None, "symbol library folders with one file per symbol"),
    # KiCad 9.0.6 reads the flag without an error. Whether it writes it back is not known.
    _cap("fmt_lib_table_hidden", _TABLES, 10, None, "hidden library table rows"),
    _cap("fmt_nested_lib_tables", _TABLES, 10, None, "library table rows of type Table"),
    _cap("fmt_via_protection", {_PCB}, 10, None, "via tenting, plugging, filling and capping"),
    _cap("fmt_via_post_machining", {_PCB}, 10, None, "counterbored or countersunk vias"),
    _cap("fmt_zone_layer_override", {_PCB}, 10, None, "zone properties per layer"),
    # kicad-cli 9.0.6 cannot load a board with any of these five.
    _cap("fmt_zone_hatch_offsets", {_PCB}, 10, None, "hatch offsets per layer for zones"),
    _cap("fmt_point", {_PCB}, 10, None, "points"),
    _cap("fmt_hatched_shape", {_PCB}, 10, None, "hatched shapes"),
    _cap("fmt_rounded_rect", {_PCB}, 10, None, "rounded rectangles on boards"),
    _cap("fmt_design_block_pcb", {_PCB}, 10, None, "design block links on groups"),
    _cap("fmt_zone_group_placement", {_PCB}, 10, None, "rule areas placed from a group"),
    _cap("fmt_component_classes_pcb", {_PCB}, 10, None, "component classes of footprints"),
)
CAPABILITIES: dict[str, Capability] = {row.name: row for row in _ROWS}
if len(CAPABILITIES) != len(_ROWS):  # a merge can leave the same row twice
    raise RuntimeError("two capabilities have the same name")


@dataclass(frozen=True)
class FormatInfo:
    """What a file says about itself. ``major`` is None when the stamp does not tell."""

    file_type: FileType
    version: int | None
    generator: str | None
    generator_version: str | None
    major: int | None
    newer_than_known: bool = False

    @property
    def writable(self) -> bool:
        """Files from before KiCad 9 are read-only. Newer unknown formats are best effort."""
        return self.file_type in _TABLES or (
            self.major is not None and self.major >= OLDEST_WRITABLE_MAJOR
        )

    @property
    def warnings(self) -> tuple[str, ...]:
        return (NEWER_FORMAT_WARNING,) if self.newer_than_known else ()

    def supports(self, capability: str, *, kicad_major: int | None = None) -> bool:
        """Whether this file can hold ``capability``.

        ``kicad_major`` is used when the stamp does not identify a release, as in library tables.
        """
        entry = _capability(capability)
        major = self.major if self.major is not None else kicad_major
        return (
            self.file_type in entry.file_types
            and major is not None
            and major >= entry.first_major
            and (entry.last_major is None or major <= entry.last_major)
        )

    def require(self, capability: str, *, kicad_major: int | None = None) -> None:
        """Raise ``unsupported_capability`` unless the file can hold ``capability``."""
        if self.supports(capability, kicad_major=kicad_major):
            return
        entry = _capability(capability)
        applies = self.file_type in entry.file_types
        needed = entry.first_major
        major = self.major if self.major is not None else kicad_major
        if entry.last_major is not None and major is not None and major > entry.last_major:
            needed = entry.last_major
        raise OkmError(
            ErrorKind.UNSUPPORTED_CAPABILITY,
            f"This {self.file_type.value.replace('_', ' ')} cannot hold: {entry.description}."
            + (f" It needs the KiCad {needed} format." if applies else ""),
            capability=capability,
            required_version=f"{needed}.0" if applies else None,
        )

    def require_writable(self) -> None:
        if not self.writable:
            raise OkmError(
                ErrorKind.UNSUPPORTED_CAPABILITY,
                "Files from before KiCad 9 can be read but not changed.",
                hint="Open the file in KiCad 9 or later and save it, then retry.",
                capability="write",
                required_version=f"{OLDEST_WRITABLE_MAJOR}.0",
            )


def _capability(name: str) -> Capability:
    try:
        return CAPABILITIES[name]
    except KeyError:
        raise ValueError(f"unknown capability {name!r}") from None


def stamp(file_type: FileType, major: int = BASELINE_MAJOR) -> int:
    """The version stamp to put in a new file for a KiCad release."""
    if file_type in _TABLES:
        return LIB_TABLE_VERSION
    try:
        return _STAMPS[file_type][major]
    except KeyError:
        raise ValueError(f"no {file_type.value} format known for KiCad {major}") from None


def major_for(file_type: FileType, version: int) -> tuple[int | None, bool]:
    """The KiCad major for a stamp, and whether it is newer than every known one."""
    if file_type in _TABLES:
        return None, version > LIB_TABLE_VERSION
    stamps = _STAMPS[file_type]
    for major, newest in sorted(stamps.items()):
        if version <= newest:
            return major, False
    return max(stamps) + 1, True


_HEADER_START = re.compile(r'﻿?\s*\(\s*([^\s()"]+)(?:\s+(?:"(?:[^"\\]|\\.)*"|[^\s()"]+))?')
_HEADER_FIELD = re.compile(
    r'\s*\(\s*(version|generator|generator_version|host)\s+("(?:[^"\\]|\\.)*"|[^\s()"]+)([^()]*)\)'
)


def inspect(data: bytes | str | Document, *, path: str | Path | None = None) -> FormatInfo:
    """Identify a file from its first few tokens, without parsing the rest."""
    if isinstance(data, Document):
        root = data.root
        fields = {
            key: value
            for key in ("version", "generator", "generator_version")
            if (value := root.value_of(key)) is not None
        }
        return _info(root.head, fields, path or data.path)
    text = data if isinstance(data, str) else data[:8192].decode("utf-8", "replace")
    match = _HEADER_START.match(text)
    if match is None:
        parse(data, path=path)  # reports where the file stops making sense
        return _info("", {}, path)
    head = match[1]
    fields = {}
    pos = match.end()
    while field := _HEADER_FIELD.match(text, pos):
        fields[field[1]] = unquote(field[2])
        pos = field.end()
    return _info(head, fields, path)


def inspect_file(path: str | Path) -> FormatInfo:
    return inspect(read_bytes(path), path=path)


def detect_file_type(data: bytes | str | Document) -> FileType | None:
    """The type of a file from its content, or None when it is not a supported KiCad file."""
    try:
        return inspect(data).file_type
    except OkmError:
        return None


def _info(head: str, fields: dict[str, str], path: str | Path | None) -> FormatInfo:
    file_type = _HEADS.get(head)
    where = None if path is None else str(path)
    if file_type is None:
        raise OkmError(
            ErrorKind.INVALID_ARGUMENT,
            f"{where or 'The data'} is not a supported KiCad file.",
            reason="unknown_file_type",
            path=where,
        )
    version: int | None = None
    major: int | None = None
    newer = False
    if "version" in fields:
        if not re.fullmatch(r"[0-9]{1,9}", fields["version"]):
            raise OkmError(
                ErrorKind.INVALID_ARGUMENT,
                f"{where or 'The data'} has an invalid format version.",
                reason="bad_version",
                path=where,
            )
        version = int(fields["version"])
        major, newer = major_for(file_type, version)
    return FormatInfo(
        file_type,
        version,
        fields.get("generator"),
        fields.get("generator_version"),
        major,
        newer,
    )
