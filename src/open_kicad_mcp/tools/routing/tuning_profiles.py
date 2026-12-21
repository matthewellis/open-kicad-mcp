# SPDX-License-Identifier: Apache-2.0
"""set_tuning_profile: KiCad 10 tuning profiles in the project file (A-INV-RTE-10).

KiCad 10.0.6 keeps them at ``tuning_profiles.tuning_profiles_impedance_geometric``, as probed
in a sandboxed KiCad (docs/decision-log.md, 2026-12-18): widths and gaps in nm, track and via
delays per mm in attoseconds per mm, a via override's delay in attoseconds, ``type`` 0 for single
and 1 for differential, and ``UNDEFINED`` for a missing reference layer. KiCad drops every profile
when one lacks a key, so each is written whole.
"""

from __future__ import annotations

import copy
from pathlib import Path
from typing import Annotated, Any, Literal

from pydantic import Field

from open_kicad_mcp.errors import ErrorKind, OkmError
from open_kicad_mcp.handles import file_revision
from open_kicad_mcp.kicad.board import BoardDoc
from open_kicad_mcp.kicad.board.layers import is_copper
from open_kicad_mcp.kicad.board.stackup import Row as StackRow
from open_kicad_mcp.kicad.board.stackup import read_stackup
from open_kicad_mcp.kicad.netclasses import NetClasses, edit_classes, read_project
from open_kicad_mcp.kicad.sexpr import read_bytes
from open_kicad_mcp.server import ToolContext
from open_kicad_mcp.tools.calculators.common import solve
from open_kicad_mcp.tools.calculators.line_models import (
    Mode,
    coupled_microstrip,
    coupled_stripline,
    microstrip,
    stripline,
)
from open_kicad_mcp.toolsets import ToolInput, ToolOutput

from .common import Row, bad
from .netclass_tools import ProjectEditInput, _project_file  # pyright: ignore[reportPrivateUsage]
from .stack_delay import Layers, delay

KEY = "tuning_profiles"
LIST = "tuning_profiles_impedance_geometric"
NONE = "UNDEFINED"
#: Stored units: nm for sizes, attoseconds for delays.
NM, AS = 1e6, 1e6
WIDTHS = (0.05, 5.0)
Positive = Annotated[float, Field(gt=0, allow_inf_nan=False)]


class ProfileLayer(ToolInput):
    layer: str
    width: Annotated[Positive | None, Field(description="mm")] = None
    gap: Annotated[Positive | None, Field(description="mm, differential profiles")] = None
    target_impedance: Annotated[
        Positive | None, Field(description="Ohm; default the profile's")
    ] = None
    delay_ps_per_mm: Positive | None = None
    top_reference: Annotated[
        str | None, Field(description="Reference plane above; default the next copper layer up.")
    ] = None
    bottom_reference: Annotated[
        str | None, Field(description="Reference plane below; default the next copper layer down.")
    ] = None


class ViaDelay(ToolInput):
    from_layer: str
    to_layer: str
    delay_ps: Positive | None = None
    via_from: Annotated[str | None, Field(description="The via's first layer; default from.")] = (
        None
    )
    via_to: Annotated[str | None, Field(description="The via's last layer; default to.")] = None


class SetTuningProfileInput(ProjectEditInput):
    action: Literal["upsert", "delete"]
    name: Annotated[str, Field(min_length=1)]
    kind: Literal["single", "differential"] = "single"
    target_impedance: Positive | None = None
    layers: list[ProfileLayer] = []
    via_delays: list[ViaDelay] = []
    via_delay_ps_per_mm: Annotated[
        Positive | None, Field(description="Delay through any via without its own, per mm of it.")
    ] = None
    time_domain: Annotated[bool, Field(description="Enable time-domain tuning.")] = True
    compute_from_stackup: Literal["none", "delay", "width_and_delay"] = "none"
    force: Annotated[
        bool, Field(description="delete: also clear the net classes that use the profile.")
    ] = False


class SetTuningProfileOutput(ToolOutput):
    profile: Row | None
    netclasses_using: list[str]
    cleared_netclasses: list[str]
    file: str
    revision: str
    changed: bool


# The board and its stackup ----------------------------------------------------------------------


class _Board:
    def __init__(self, project: Path) -> None:
        path = project.with_suffix(".kicad_pcb")
        self.board = BoardDoc.parse(read_bytes(path), file_revision) if path.is_file() else None
        sheet = project.with_suffix(".kicad_sch")
        major = self.board.info.major if self.board else None
        if (major or 10) < 10 or (sheet.is_file() and _sheet_major(sheet) < 10):
            raise OkmError(
                ErrorKind.UNSUPPORTED_CAPABILITY,
                "KiCad 9 projects have no tuning profiles.",
                capability="fmt_tuning_profile",
                required_version="10",
            )
        self.copper = self.board.layers.copper if self.board else None
        stack = read_stackup(self.board.root) if self.board else None
        self.layers = Layers.of(stack)

    def layer(self, raw: str, field: str) -> str:
        if self.board is not None:
            return self.board.layers.resolve(raw, allowed=is_copper, field=field)
        if not is_copper(raw):
            raise bad(field, "not_copper", f"{raw} is not a copper layer.")
        return raw

    def neighbours(self, layer: str) -> tuple[str, str]:
        order = self.copper or []
        if layer not in order:
            return NONE, NONE
        i = order.index(layer)
        return (order[i - 1] if i else NONE, order[i + 1] if i + 1 < len(order) else NONE)


def _sheet_major(path: Path) -> int:
    from open_kicad_mcp.kicad import formats
    from open_kicad_mcp.kicad.sexpr import parse_file

    return formats.inspect(parse_file(path)).major or 10


def _between(rows: list[StackRow], index: int, step: int) -> tuple[float, list[float]] | None:
    """The dielectric thickness and permittivities from copper ``index`` to the next copper."""
    thick, ers = 0.0, []
    i = index + step
    while 0 <= i < len(rows) and rows[i].type != "copper":
        row = rows[i]
        values = [p.epsilon_r for p in row.plies]
        if row.thickness is None or None in values:
            return None
        thick += row.thickness
        ers.append(sum(v or 0 for v in values) / len(values))
        i += step
    return (thick, ers) if 0 <= i < len(rows) else None


class _Geometry:
    """How a track on one layer is modelled: microstrip outside, stripline inside."""

    def __init__(self, layers: Layers, layer: str) -> None:
        rows = layers.rows
        index = next((i for i, r in enumerate(rows) if r.name == layer), None)
        if index is None:
            raise bad("layers", "not_in_stackup", f"The stackup has no layer {layer}.")
        self.t = rows[index].thickness or 0.035
        above, below = _between(rows, index, -1), _between(rows, index, 1)
        sides = [s for s in (above, below) if s is not None]
        if not sides:
            raise bad("layers", "stackup_incomplete", f"The stackup around {layer} lacks values.")
        if above is None or below is None:
            self.model = "microstrip"
            self.h, ers = sides[0]
            self.er = sum(ers) / len(ers)
        else:
            self.model = "stripline"
            self.h = above[0] + below[0] + self.t
            ers = above[1] + below[1]
            self.er = sum(ers) / len(ers)

    def mode(self, width: float, gap: float | None) -> tuple[float, Mode]:
        """The impedance (differential with a gap) and the mode that carries the signal."""
        if gap is None:
            single = (
                microstrip(width, self.h, self.t, self.er)
                if self.model == "microstrip"
                else stripline(width, self.h, self.t, self.er)
            )
            return single.z, single
        pair = (
            coupled_microstrip(width, gap, self.h, self.t, self.er)
            if self.model == "microstrip"
            else coupled_stripline(width, gap, self.h, self.er)
        )
        return 2 * pair.odd.z, pair.odd


# Building the stored profile --------------------------------------------------------------------


def _entry(
    row: ProfileLayer, args: SetTuningProfileInput, board: _Board, old: Row | None
) -> tuple[Row, Row]:
    """The stored layer entry, and how it is shown."""
    layer = board.layer(row.layer, "layers")
    up, down = board.neighbours(layer)
    top = board.layer(row.top_reference, "layers") if row.top_reference else up
    bottom = board.layer(row.bottom_reference, "layers") if row.bottom_reference else down
    differential = args.kind == "differential"
    if differential and row.gap is None:
        raise bad("layers", "gap_required", f"A differential profile needs a gap on {layer}.")
    gap = row.gap if differential else None
    width, per_mm = row.width, row.delay_ps_per_mm
    computed: list[str] = []
    model = None
    if args.compute_from_stackup != "none":
        if board.layers is None:
            raise OkmError(
                ErrorKind.PLAN_BLOCKED,
                "The board has no stackup to compute from.",
                reason="no_stackup",
                hint="Set the board stackup first, or give widths and delays.",
            )
        geometry = _Geometry(board.layers, layer)
        target = row.target_impedance or args.target_impedance
        if args.compute_from_stackup == "width_and_delay" and width is None:
            if target is None:
                raise bad("target_impedance", "target_required", "Give a target impedance.")
            width = solve(
                lambda w: geometry.mode(w, gap)[0], target, *WIDTHS, field="target_impedance"
            )
            width = round(width, 4)
            computed.append("width")
        if per_mm is None and width is not None:
            per_mm = round(delay(geometry.mode(width, gap)[1].er_eff), 4)
            computed.append("delay_ps_per_mm")
        model = ("coupled_" if differential else "") + geometry.model
    entry = {
        **(old or {}),
        "signal_layer": layer,
        "top_reference_layer": top,
        "bottom_reference_layer": bottom,
        "width": round((width or 0) * NM),
        "diff_pair_gap": round((gap or 0) * NM),
        "delay": round((per_mm or 0) * AS),
    }
    shown = _shown_layer(entry) | {"computed": computed, "model": model}
    return entry, shown


def _shown_layer(entry: Row) -> Row:
    def ref(name: Any) -> str | None:
        return None if name in (None, "", NONE) else str(name)

    return {
        "layer": entry.get("signal_layer"),
        "top_reference": ref(entry.get("top_reference_layer")),
        "bottom_reference": ref(entry.get("bottom_reference_layer")),
        "width": (entry.get("width") or 0) / NM or None,
        "gap": (entry.get("diff_pair_gap") or 0) / NM or None,
        "delay_ps_per_mm": (entry.get("delay") or 0) / AS or None,
    }


def _shown(profile: Row, layers: list[Row] | None = None) -> Row:
    return {
        "name": profile.get("profile_name"),
        "kind": "differential" if profile.get("type") == 1 else "single",
        "target_impedance": profile.get("target_impedance"),
        "time_domain": bool(profile.get("enable_time_domain_tuning")),
        "via_delay_ps_per_mm": (profile.get("via_prop_delay") or 0) / AS or None,
        "layers": layers or [_shown_layer(e) for e in profile.get("layer_entries") or []],
        "via_delays": [
            {
                "from_layer": v.get("signal_layer_from"),
                "to_layer": v.get("signal_layer_to"),
                "via_from": v.get("via_layer_from"),
                "via_to": v.get("via_layer_to"),
                "delay_ps": (v.get("delay") or 0) / AS,
            }
            for v in profile.get("via_overrides") or []
        ],
    }


def _via_delay(args: SetTuningProfileInput, board: _Board) -> tuple[float | None, bool]:
    """ps per mm through a via, and whether it was computed from the stackup."""
    if args.via_delay_ps_per_mm is not None:
        return args.via_delay_ps_per_mm, False
    if args.compute_from_stackup == "none" or board.layers is None:
        return None, False
    order = board.copper or []
    er = board.layers.epsilon(order[0], order[-1]) if len(order) >= 2 else None
    return (round(delay(er), 4), True) if er else (None, False)


def _profiles(project: Row) -> list[Row]:
    stored = project.get(KEY)
    if not isinstance(stored, dict):
        stored = project[KEY] = {}
    rows = stored.get(LIST)
    if not isinstance(rows, list):
        rows = stored[LIST] = []
    return rows  # pyright: ignore[reportUnknownVariableType]


async def set_tuning_profile(
    args: SetTuningProfileInput, ctx: ToolContext
) -> SetTuningProfileOutput:
    path = _project_file(args, ctx)
    board = _Board(path)
    cleared: list[str] = []

    def change(classes: NetClasses) -> Row | None:
        rows = _profiles(classes.project)
        index = next((i for i, p in enumerate(rows) if p.get("profile_name") == args.name), None)
        users = [c for c in classes.classes if c.get("tuning_profile") == args.name]
        if args.action == "delete":
            if index is None:
                raise OkmError(
                    ErrorKind.NOT_FOUND,
                    f"The project has no tuning profile {args.name!r}.",
                    what="tuning_profile",
                    name=args.name,
                    candidates=[p.get("profile_name") for p in rows],
                )
            if users and not args.force:
                names = ", ".join(str(c.get("name")) for c in users)
                raise OkmError(
                    ErrorKind.PLAN_BLOCKED,
                    f"The net classes {names} use the tuning profile {args.name}.",
                    reason="profile_in_use",
                    hint="Pass force: true to clear them too.",
                    netclasses=[c.get("name") for c in users],
                )
            for row in users:
                row["tuning_profile"] = ""
                cleared.append(str(row.get("name")))
            del rows[index]
            return None
        old: Row = copy.deepcopy(rows[index]) if index is not None else {}
        old_entries = {e.get("signal_layer"): e for e in old.get("layer_entries") or []}
        entries: list[Row] = []
        shown: list[Row] = []
        for row in args.layers:
            name = board.layer(row.layer, "layers")
            entry, view = _entry(row, args, board, old_entries.get(name))
            if any(e["signal_layer"] == name for e in entries):
                raise bad("layers", "duplicate_layer", f"Layer {name} is given twice.")
            entries.append(entry)
            shown.append(view)
        via, via_computed = _via_delay(args, board)
        overrides = []
        for v in args.via_delays:
            if v.delay_ps is None:
                raise bad("via_delays", "delay_required", "Give delay_ps for each via delay.")
            a, b = board.layer(v.from_layer, "via_delays"), board.layer(v.to_layer, "via_delays")
            overrides.append(
                {
                    "signal_layer_from": a,
                    "signal_layer_to": b,
                    "via_layer_from": board.layer(v.via_from, "via_delays") if v.via_from else a,
                    "via_layer_to": board.layer(v.via_to, "via_delays") if v.via_to else b,
                    "delay": round(v.delay_ps * AS),
                }
            )
        target = args.target_impedance or next(
            (r.target_impedance for r in args.layers if r.target_impedance), None
        )
        profile = {
            **old,
            "profile_name": args.name,
            "type": 1 if args.kind == "differential" else 0,
            "target_impedance": float(target or old.get("target_impedance") or 0),
            "enable_time_domain_tuning": args.time_domain,
            "via_prop_delay": round((via or 0) * AS),
            "layer_entries": entries,
            "via_overrides": overrides,
        }
        if index is None:
            rows.append(profile)
        else:
            rows[index] = profile
        view = _shown(profile, shown)
        view["via_delay_computed"] = via_computed
        if (shown and any(s["computed"] for s in shown)) or via_computed:
            ctx.warn(
                "impedance_approximate",
                "Computed values come from closed-form line models, not a field solver.",
            )
        if users and any(not e["width"] for e in entries):
            ctx.warn("width_missing", "A layer has no width, so KiCad cannot compute its delay.")
        return view

    stored, revision, changed = await edit_classes(
        ctx,
        path,
        change,
        args.expected_revision,
        cannot="KiCad's API cannot change tuning profiles",
    )
    classes = NetClasses(read_project(path)[0]).classes
    users = [str(c.get("name")) for c in classes if c.get("tuning_profile") == args.name]
    return SetTuningProfileOutput(
        profile=stored,
        netclasses_using=users,
        cleared_netclasses=cleared,
        file=str(path),
        revision=revision,
        changed=changed,
    )
