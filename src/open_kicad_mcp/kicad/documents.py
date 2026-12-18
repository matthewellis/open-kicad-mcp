# SPDX-License-Identifier: Apache-2.0
"""Builders for new, empty KiCad documents, in the format of a chosen KiCad release."""

from __future__ import annotations

import json
import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from importlib.metadata import PackageNotFoundError, version
from typing import Any

from .formats import BASELINE_MAJOR, LIB_TABLE_VERSION, FileType, stamp
from .sexpr import Document, Node, build, sym

GENERATOR = "open_kicad_mcp"

# The same in the KiCad 9 and 10 formats. Inner copper layers are 4, 6, 8, ...
_TECH_LAYERS: tuple[tuple[int, str, str | None], ...] = (
    (9, "F.Adhes", "F.Adhesive"),
    (11, "B.Adhes", "B.Adhesive"),
    (13, "F.Paste", None),
    (15, "B.Paste", None),
    (5, "F.SilkS", "F.Silkscreen"),
    (7, "B.SilkS", "B.Silkscreen"),
    (1, "F.Mask", None),
    (3, "B.Mask", None),
    (17, "Dwgs.User", "User.Drawings"),
    (19, "Cmts.User", "User.Comments"),
    (21, "Eco1.User", "User.Eco1"),
    (23, "Eco2.User", "User.Eco2"),
    (25, "Edge.Cuts", None),
    (27, "Margin", None),
    (31, "F.CrtYd", "F.Courtyard"),
    (29, "B.CrtYd", "B.Courtyard"),
    (35, "F.Fab", None),
    (33, "B.Fab", None),
)


def new_uuid() -> str:
    return str(uuid.uuid4())


def _generator_version() -> str:
    try:
        return version("open-kicad-mcp")
    except PackageNotFoundError:
        return "0"


def _header(head: str, file_type: FileType, major: int, name: str | None = None) -> Node:
    return build(
        head,
        name,
        build("version", stamp(file_type, major)),
        build("generator", GENERATOR),
        build("generator_version", _generator_version()),
    )


def blank_schematic(
    *,
    major: int = BASELINE_MAJOR,
    paper: str = "A4",
    sheet_uuid: str | None = None,
    page: str | None = "1",
) -> Document:
    """An empty schematic. Pass ``page=None`` for a child sheet, which has no page list."""
    root = _header("kicad_sch", FileType.SCHEMATIC, major)
    root.append(build("uuid", sheet_uuid or new_uuid()))
    root.append(build("paper", paper))
    root.append(build("lib_symbols"))
    if page is not None:
        root.append(build("sheet_instances", build("path", "/", build("page", page))))
    root.append(build("embedded_fonts", False))
    return Document(root)


def blank_board(
    *,
    major: int = BASELINE_MAJOR,
    paper: str = "A4",
    copper_layers: int = 2,
    thickness: float = 1.6,
) -> Document:
    """An empty board with KiCad's standard layers and no outline."""
    if copper_layers < 2 or copper_layers > 32 or copper_layers % 2:
        raise ValueError("copper_layers must be an even number from 2 to 32")
    root = _header("kicad_pcb", FileType.BOARD, major)
    root.append(build("general", build("thickness", thickness), build("legacy_teardrops", False)))
    root.append(build("paper", paper))
    layers = root.append(build("layers"))
    copper = [(0, "F.Cu"), *((2 + 2 * i, f"In{i}.Cu") for i in range(1, copper_layers - 1))]
    for number, name in [*copper, (2, "B.Cu")]:
        layers.append(build(str(number), name, sym("signal")))
    for number, name, alias in _TECH_LAYERS:
        layers.append(build(str(number), name, sym("user"), alias))
    root.append(
        build(
            "setup",
            build("pad_to_mask_clearance", 0),
            build("allow_soldermask_bridges_in_footprints", False),
        )
    )
    if major <= 9:
        root.append(build("net", 0, ""))
    root.append(build("embedded_fonts", False))
    return Document(root)


def blank_symbol_library(*, major: int = BASELINE_MAJOR) -> Document:
    return Document(_header("kicad_symbol_lib", FileType.SYMBOL_LIBRARY, major))


def blank_footprint(name: str, *, major: int = BASELINE_MAJOR) -> Document:
    """A library footprint (``.kicad_mod``) with no pads or graphics."""
    root = _header("footprint", FileType.FOOTPRINT, major, name)
    root.append(build("layer", "F.Cu"))
    return Document(root)


@dataclass(frozen=True)
class LibTableRow:
    name: str
    uri: str
    type: str = "KiCad"
    options: str = ""
    description: str = ""


def library_table(file_type: FileType, rows: Sequence[LibTableRow] = ()) -> Document:
    """A ``sym-lib-table`` or ``fp-lib-table`` file."""
    head = {
        FileType.SYMBOL_LIB_TABLE: "sym_lib_table",
        FileType.FOOTPRINT_LIB_TABLE: "fp_lib_table",
    }[file_type]
    root = build(head, build("version", LIB_TABLE_VERSION))
    for row in rows:
        root.append(
            build(
                "lib",
                build("name", row.name),
                build("type", row.type),
                build("uri", row.uri),
                build("options", row.options),
                build("descr", row.description),
            )
        )
    return Document(root)


def net_settings_version(major: int) -> int:
    """The version of the net settings that KiCad ``major`` writes."""
    return 5 if major >= 10 else 4


def blank_project(
    name: str, *, root_sheet_uuid: str | None = None, major: int = BASELINE_MAJOR
) -> bytes:
    """The content of ``<name>.kicad_pro``. KiCad fills in every setting that is missing.

    KiCad 10 writes its net settings as version 5, and on reading version 4 it clears the
    tuning profile of every net class; KiCad 9 writes version 4.
    """
    body: dict[str, Any] = {
        "board": {"design_settings": {"defaults": {}, "rules": {}}},
        "boards": [],
        "libraries": {"pinned_footprint_libs": [], "pinned_symbol_libs": []},
        "meta": {"filename": f"{name}.kicad_pro", "version": 3},
        "net_settings": {
            "classes": [
                {
                    "clearance": 0.2,
                    "diff_pair_gap": 0.25,
                    "diff_pair_width": 0.2,
                    "microvia_diameter": 0.3,
                    "microvia_drill": 0.1,
                    "name": "Default",
                    "priority": 2147483647,
                    "track_width": 0.2,
                    "via_diameter": 0.6,
                    "via_drill": 0.3,
                }
            ],
            "meta": {"version": net_settings_version(major)},
        },
        "schematic": {"legacy_lib_dir": "", "legacy_lib_list": []},
        "sheets": [[root_sheet_uuid, "Root"]] if root_sheet_uuid else [],
        "text_variables": {},
    }
    return (json.dumps(body, indent=2, ensure_ascii=False) + "\n").encode()
