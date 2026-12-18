# SPDX-License-Identifier: Apache-2.0
"""Check settings and design limits in ``.kicad_pro`` (A-VER-08, A-VER-09, A-INV-VER-05).

The rule tables were made by running KiCad 9.0.6 and 10.0.6. KiCad 10's kicad-cli lists every check
with its description when all are set to "ignore". The DRC severities are those of a project that
each PCB editor saved itself; the ERC ones come from each version's manual, compared with the
projects that KiCad ships.
"""

from __future__ import annotations

import json
import math
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal, cast

from ..errors import ErrorKind, OkmError
from ..handles import file_revision
from ..projects import ProjectFiles
from .board.access import route_board
from .netclasses import read_project
from .safety import check_not_open_in_kicad, write_document
from .sexpr import read_bytes

if TYPE_CHECKING:
    from ..server import ToolContext

Kind = Literal["erc", "drc"]
Severity = Literal["error", "warning", "ignore"]
Json = dict[str, Any]


@dataclass(frozen=True)
class Check:
    """One check, with its severity in an unchanged KiCad 9 and 10. None: not in that version."""

    key: str
    description: str
    in_9: Severity | None
    in_10: Severity | None

    def default(self, major: int) -> Severity | None:
        return self.in_9 if major <= 9 else self.in_10


ERC_RULES: dict[str, Check] = {
    c.key: c
    for c in (
        Check(
            "bus_definition_conflict",
            "Conflict between bus alias definitions across schematic sheets",
            "error",
            "error",
        ),
        Check("bus_entry_needed", "Bus Entry needed", "error", "error"),
        Check(
            "bus_to_bus_conflict",
            "Buses are graphically connected but share no bus members",
            "error",
            "error",
        ),
        Check(
            "bus_to_net_conflict", "Invalid connection between bus and net items", "error", "error"
        ),
        Check(
            "different_unit_footprint",
            "Different footprint assigned in another unit of the symbol",
            "error",
            "error",
        ),
        Check(
            "different_unit_net",
            "Different net assigned to a shared pin in another unit of the symbol",
            "error",
            "error",
        ),
        Check("duplicate_reference", "Duplicate reference designators", "error", "error"),
        Check(
            "duplicate_sheet_names", "Duplicate sheet names within a given sheet", "error", "error"
        ),
        Check(
            "endpoint_off_grid", "Symbol pin or wire end off connection grid", "warning", "warning"
        ),
        Check("extra_units", "Symbol has more units than are defined", "error", "error"),
        Check(
            "field_name_whitespace",
            "Field name has leading or trailing whitespace",
            None,
            "warning",
        ),
        Check(
            "footprint_filter",
            "Assigned footprint doesn't match footprint filters",
            "ignore",
            "ignore",
        ),
        Check("footprint_link_issues", "Footprint link issue", "warning", "warning"),
        Check(
            "four_way_junction", "Four connection points are joined together", "ignore", "ignore"
        ),
        Check(
            "global_label_dangling",
            "Global label not connected anywhere else in the schematic",
            "warning",
            None,
        ),
        Check("ground_pin_not_ground", "Ground pin not connected to ground net", None, "warning"),
        Check(
            "hier_label_mismatch",
            "Mismatch between hierarchical labels and sheet pins",
            "error",
            "error",
        ),
        Check("isolated_pin_label", "Label connected to only one pin", None, "warning"),
        Check("label_dangling", "Label not connected", "error", "error"),
        Check("label_multiple_wires", "Label connects more than one wire", "warning", "warning"),
        Check("lib_symbol_issues", "Library symbol issue", "warning", "warning"),
        Check("lib_symbol_mismatch", "Symbol doesn't match copy in library", "warning", "warning"),
        Check(
            "missing_bidi_pin",
            "Symbol has bidirectional pins that are not placed",
            "warning",
            "warning",
        ),
        Check(
            "missing_input_pin", "Symbol has input pins that are not placed", "warning", "warning"
        ),
        Check(
            "missing_power_pin", "Symbol has power input pins that are not placed", "error", "error"
        ),
        Check("missing_unit", "Symbol has units that are not placed", "warning", "warning"),
        Check(
            "multiple_net_names",
            "More than one name given to this bus or net",
            "warning",
            "warning",
        ),
        Check(
            "net_not_bus_member",
            "Net is graphically connected to a bus but not a bus member",
            "warning",
            "warning",
        ),
        Check(
            "no_connect_connected",
            'A pin with a "no connection" flag is connected',
            "warning",
            "warning",
        ),
        Check("no_connect_dangling", 'Unconnected "no connection" flag', "warning", "warning"),
        Check("pin_not_connected", "Pin not connected", "error", "error"),
        Check("pin_not_driven", "Input pin not driven by any Output pins", "error", "error"),
        Check("pin_to_pin", "Conflict problem between pins", "warning", "warning"),
        Check(
            "power_pin_not_driven",
            "Input Power pin not driven by any Output Power pins",
            "error",
            "error",
        ),
        Check(
            "same_local_global_label",
            "Local and global labels have same name",
            "warning",
            "warning",
        ),
        Check(
            "similar_label_and_power",
            "Power pin and label are similar (lower/upper case difference only)",
            "warning",
            "warning",
        ),
        Check(
            "similar_labels",
            "Labels are similar (lower/upper case difference only)",
            "warning",
            "warning",
        ),
        Check(
            "similar_power",
            "Power pins are similar (lower/upper case difference only)",
            "warning",
            "warning",
        ),
        Check("simulation_model_issue", "SPICE model issue", "ignore", "ignore"),
        Check(
            "single_global_label",
            "Global label only appears once in the schematic",
            "ignore",
            "ignore",
        ),
        Check("stacked_pin_name", "Pin name resembles stacked pin", None, "warning"),
        Check("unannotated", "Symbol is not annotated", "error", "error"),
        Check("unconnected_wire_endpoint", "Unconnected wire endpoint", "warning", "warning"),
        Check("undefined_netclass", "Undefined netclass", "error", "error"),
        Check(
            "unit_value_mismatch", "Units of same symbol have different values", "error", "error"
        ),
        Check("unresolved_variable", "Unresolved text variable", "error", "error"),
        Check("wire_dangling", "Wires not connected to anything", "error", "error"),
    )
}
DRC_RULES: dict[str, Check] = {
    c.key: c
    for c in (
        Check("annular_width", "Annular width", "error", "error"),
        Check("clearance", "Clearance violation", "error", "error"),
        Check("connection_width", "Copper connection too narrow", "warning", "warning"),
        Check("copper_edge_clearance", "Board edge clearance violation", "error", "error"),
        Check("copper_sliver", "Copper sliver", "warning", "warning"),
        Check("courtyards_overlap", "Courtyards overlap", "error", "error"),
        Check("creepage", "Creepage violation", "error", "error"),
        Check("diff_pair_gap_out_of_range", "Differential pair gap out of range", "error", "error"),
        Check(
            "diff_pair_uncoupled_length_too_long",
            "Differential uncoupled length too long",
            "error",
            "error",
        ),
        Check("drill_out_of_range", "Hole size out of range", "error", "error"),
        Check("duplicate_footprints", "Duplicate footprints", "warning", "warning"),
        Check("extra_footprint", "Extra footprint", "warning", "warning"),
        Check("footprint", "Footprint is not valid", "error", "error"),
        Check(
            "footprint_filters_mismatch",
            "Footprint doesn't match symbol's footprint filters",
            "ignore",
            "ignore",
        ),
        Check(
            "footprint_symbol_field_mismatch",
            "Footprint field does not match symbol field",
            None,
            "warning",
        ),
        Check(
            "footprint_symbol_mismatch",
            "Footprint attributes don't match symbol",
            "warning",
            "warning",
        ),
        Check(
            "footprint_type_mismatch",
            "Footprint component type doesn't match footprint pads",
            "ignore",
            "ignore",
        ),
        Check("hole_clearance", "Hole clearance violation", "error", "error"),
        Check("hole_to_hole", "Drilled hole too close to other hole", "warning", "warning"),
        Check("holes_co_located", "Drilled holes co-located", "warning", "warning"),
        Check("invalid_outline", "Board has malformed outline", "error", "error"),
        Check("isolated_copper", "Isolated copper fill", "warning", "warning"),
        Check("item_on_disabled_layer", "Item on a disabled copper layer", "error", "error"),
        Check("items_not_allowed", "Items not allowed", "error", "error"),
        Check("length_out_of_range", "Track length out of range", "error", "error"),
        Check("lib_footprint_issues", "Footprint not found in libraries", "warning", "warning"),
        Check(
            "lib_footprint_mismatch",
            "Footprint doesn't match copy in library",
            "warning",
            "warning",
        ),
        Check("malformed_courtyard", "Footprint has malformed courtyard", "error", "error"),
        Check("microvia_drill_out_of_range", "Micro via hole size out of range", "error", "error"),
        Check("mirrored_text_on_front_layer", "Mirrored text on front layer", "warning", "warning"),
        Check("missing_courtyard", "Footprint has no courtyard defined", "ignore", "ignore"),
        Check("missing_footprint", "Missing footprint", "warning", "warning"),
        Check("missing_tuning_profile", "Missing tuning profile", None, "warning"),
        Check("net_conflict", "Pad net doesn't match schematic", "warning", "warning"),
        Check(
            "nonmirrored_text_on_back_layer",
            "Non-Mirrored text on back layer",
            "warning",
            "warning",
        ),
        Check("npth_inside_courtyard", "NPTH inside courtyard", "ignore", "error"),
        Check("padstack", "Padstack is questionable", "warning", "warning"),
        Check("pth_inside_courtyard", "PTH inside courtyard", "ignore", "error"),
        Check("shorting_items", "Items shorting two nets", "error", "error"),
        Check("silk_edge_clearance", "Silkscreen clipped by board edge", "warning", "warning"),
        Check("silk_over_copper", "Silkscreen clipped by solder mask", "warning", "warning"),
        Check("silk_overlap", "Silkscreen clearance", "warning", "warning"),
        Check("skew_out_of_range", "Skew between tracks out of range", "error", "error"),
        Check(
            "solder_mask_bridge",
            "Solder mask aperture bridges items with different nets",
            "error",
            "error",
        ),
        Check("starved_thermal", "Thermal relief connection to zone incomplete", "error", "error"),
        Check("text_height", "Text height out of range", "warning", "warning"),
        Check("text_on_edge_cuts", "Text or graphic on Edge.Cuts layer", "error", "error"),
        Check("text_thickness", "Text thickness out of range", "warning", "warning"),
        Check("through_hole_pad_without_hole", "Through hole pad has no hole", "error", "error"),
        Check("too_many_vias", "Too many or too few vias on a connection", "error", "error"),
        Check("track_angle", "Track angle", "error", "error"),
        Check("track_dangling", "Track has unconnected end", "warning", "warning"),
        Check("track_not_centered_on_via", "Track endpoint not centered on via", None, "ignore"),
        Check(
            "track_on_post_machined_layer",
            "Track connected to post-machined or backdrilled layer",
            None,
            "error",
        ),
        Check("track_segment_length", "Track segment length", "error", "error"),
        Check("track_width", "Track width", "error", "error"),
        Check("tracks_crossing", "Tracks crossing", "error", "error"),
        Check("tuning_profile_track_geometries", "Tuning profile track geometries", None, "ignore"),
        Check("unconnected_items", "Missing connection between items", "error", "error"),
        Check("unresolved_variable", "Unresolved text variable", "error", "error"),
        Check(
            "via_dangling",
            "Via is not connected or connected on only one layer",
            "warning",
            "warning",
        ),
        Check("zones_intersect", "Copper zones intersect", "error", "error"),
    )
}
RULES = {"erc": ERC_RULES, "drc": DRC_RULES}

#: Check names that older KiCad versions wrote and that KiCad 9 and 10 no longer have. KiCad loads
#: a project that still names them and ignores them. The templates shipped with KiCad 10.0.6 carry
#: them next to the current names (``hole_near_hole`` beside ``hole_to_hole``), so they are not
#: renamed checks and are not mapped to new ones.
RETIRED: dict[Kind, frozenset[str]] = {
    "erc": frozenset({"bus_label_syntax", "conflicting_netclasses"}),
    "drc": frozenset({"hole_near_hole", "overlapping_pads", "zone_has_empty_net"}),
}

#: Pin types in KiCad's order, and what it thinks of each pair: 0 fine, 1 warning, 2 error.
PIN_TYPES = (
    "input",
    "output",
    "bidirectional",
    "tri_state",
    "passive",
    "free",
    "unspecified",
    "power_in",
    "power_out",
    "open_collector",
    "open_emitter",
    "no_connect",
)
PIN_LEVELS = ("ok", "warning", "error")
DEFAULT_PIN_MAP = [
    [0, 0, 0, 0, 0, 0, 1, 0, 0, 0, 0, 2],
    [0, 2, 0, 1, 0, 0, 1, 0, 2, 2, 2, 2],
    [0, 0, 0, 0, 0, 0, 1, 0, 1, 0, 1, 2],
    [0, 1, 0, 0, 0, 0, 1, 1, 2, 1, 1, 2],
    [0, 0, 0, 0, 0, 0, 1, 0, 0, 0, 0, 2],
    [0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 2],
    [1, 1, 1, 1, 1, 0, 1, 1, 1, 1, 1, 2],
    [0, 0, 0, 1, 0, 0, 1, 0, 0, 0, 0, 2],
    [0, 2, 1, 2, 0, 0, 1, 0, 2, 2, 2, 2],
    [0, 2, 0, 1, 0, 0, 1, 0, 2, 0, 0, 2],
    [0, 2, 1, 1, 0, 0, 1, 0, 2, 0, 0, 2],
    [2, 2, 2, 2, 2, 2, 2, 2, 2, 2, 2, 2],
]

#: The limits that set_design_rules knows. The names are KiCad's own keys.
LIMITS = (
    "min_clearance",
    "min_track_width",
    "min_via_diameter",
    "min_via_annular_width",
    "min_through_hole_diameter",
    "min_hole_to_hole",
    "min_hole_clearance",
    "min_copper_edge_clearance",
    "min_microvia_diameter",
    "min_microvia_drill",
    "min_silk_clearance",
    "min_text_height",
    "min_text_thickness",
    "min_connection",
    "min_groove_width",
    "solder_mask_to_copper_clearance",
    "min_resolved_spokes",
)


# The project file ---------------------------------------------------------------------------------


def _not_an_object(where: str) -> OkmError:
    return OkmError(
        ErrorKind.INVALID_ARGUMENT,
        f"{where} in the project file is not an object.",
        reason="parse_failed",
        field=where,
    )


def section(project: Json, *keys: str, create: bool = False) -> Json:
    """A nested object of the project. Missing ones are empty, and are added with ``create``."""
    here = project
    for i, key in enumerate(keys):
        found = here.get(key)
        if found is None:
            found = {}
            if create:
                here[key] = found
        if not isinstance(found, dict):
            raise _not_an_object(".".join(keys[: i + 1]))
        here = cast(Json, found)
    return here


async def refuse_open_project(ctx: ToolContext, files: ProjectFiles) -> None:
    """Refuse while KiCad has any part of the project open: it writes these files when it closes."""
    for role in ("project_file", "root_schematic", "board", "custom_rules"):
        check_not_open_in_kicad(files.roles[role])
    board = files.roles["board"]
    if not board.is_file():
        return
    route = await route_board(ctx.kicad.ipc(), board)
    if route.refusal is not None:
        raise route.refusal
    if route.write == "live":
        raise OkmError(
            ErrorKind.NOT_PERMITTED,
            "KiCad has this project open, so its settings cannot be changed on disk.",
            reason="file_open_in_kicad",
            hint="Close the project in KiCad and retry.",
            path=str(files.project_file),
        )


class ProjectSettings:
    """A ``.kicad_pro`` being read or changed. Keys that nothing touches keep their values."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self.data, raw = read_project(path)
        self.revision = file_revision(raw)
        self._before = json.dumps(self.data)

    @property
    def changed(self) -> bool:
        return json.dumps(self.data) != self._before

    def expect(self, revision: str | None) -> None:
        if revision is not None and revision != self.revision:
            raise revision_conflict(self.path, revision, self.revision)

    def save(self, ctx: ToolContext) -> None:
        """Write the file when something changed."""
        if not self.changed:
            return
        data = json.dumps(self.data, indent=2, ensure_ascii=False) + "\n"
        self.revision = write_document(
            self.path,
            data.encode(),
            lock_dir=ctx.settings.lock_dir,
            expected_revision=self.revision,
            backup=ctx.settings.backup_policy,
        )


def revision_conflict(path: Path, expected: str, current: str | None) -> OkmError:
    return OkmError(
        ErrorKind.CONFLICT,
        f"{path.name} changed since it was read.",
        reason="revision_mismatch",
        hint="Read it again and retry with its current revision.",
        paths=[str(path)],
        expected_revision=expected,
        current_revision=current,
    )


# Checks -------------------------------------------------------------------------------------------


def check_section(project: Json, kind: Kind, *, create: bool = False) -> Json:
    keys = ("erc",) if kind == "erc" else ("board", "design_settings")
    return section(project, *keys, create=create)


def severities(project: Json, kind: Kind) -> Json:
    """What the project says about each check, by KiCad's key."""
    return section(check_section(project, kind), "rule_severities")


def pin_map(project: Json) -> list[list[int]]:
    """The project's pin conflict map, or KiCad's own."""
    stored: Any = check_section(project, "erc").get("pin_map")
    if stored is None:
        return [list(row) for row in DEFAULT_PIN_MAP]
    size = range(len(PIN_TYPES))
    try:
        rows = [[int(stored[a][b]) for b in size] for a in size]
        if any(cell not in (0, 1, 2) for row in rows for cell in row):
            raise ValueError
    except (TypeError, ValueError, LookupError) as exc:
        raise OkmError(
            ErrorKind.INVALID_ARGUMENT,
            "The pin conflict map in the project file is not a table of 12 by 12 levels.",
            reason="parse_failed",
            field="erc.pin_map",
        ) from exc
    return rows


# Predefined sizes ---------------------------------------------------------------------------------

#: Each list with the keys of its entries. KiCad's first entry is 0: "use the net class".
SIZE_LISTS: dict[str, tuple[str, ...]] = {
    "track_widths": (),
    "via_dimensions": ("diameter", "drill"),
    "diff_pair_dimensions": ("width", "gap", "via_gap"),
}


def checked_sizes(name: str, entries: Sequence[Any]) -> list[Any]:
    """The list as KiCad stores it: its 0 entry first, then each size once (A-VER-09)."""
    keys = SIZE_LISTS[name]
    zero: Any = dict.fromkeys(keys, 0.0) if keys else 0.0
    stored = [zero]
    for i, entry in enumerate(entries):
        for key in keys or ("",):
            value = entry[key] if key else entry
            if not math.isfinite(value) or value <= 0:
                where = f"{name}[{i}]" + (f".{key}" if key else "")
                message = f"{where} must be more than 0. KiCad's own 0 entry is added for you."
                raise OkmError(
                    ErrorKind.INVALID_ARGUMENT, message, field=where, reason="not_positive"
                )
        if "drill" in keys and entry["drill"] >= entry["diameter"]:
            where = f"{name}[{i}].drill"
            message = f"{where} must be smaller than the via."
            raise OkmError(ErrorKind.INVALID_ARGUMENT, message, field=where, reason="drill_too_big")
        if entry not in stored:
            stored.append(entry)
    return stored


def stored_revision(path: Path) -> str | None:
    return file_revision(read_bytes(path)) if path.is_file() else None
