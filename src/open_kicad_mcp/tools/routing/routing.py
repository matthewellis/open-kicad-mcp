# SPDX-License-Identifier: Apache-2.0
"""The ``routing`` toolset."""

from __future__ import annotations

from typing import Any

from open_kicad_mcp.toolsets import Toolset, ToolSpec

from . import (
    cleanup,
    component_classes,
    connected,
    copper_current,
    copying,
    net_edit,
    net_lengths,
    nets,
    pads,
    paths,
    stitching,
    teardrops,
    thieving,
    track_geometry,
    tracks,
    tuning_pattern,
    tuning_profiles,
    vias,
    zone_edit,
    zones,
)
from . import netclass_tools as netclasses


def _spec(name: str, description: str, module: Any, *aliases: str, **options: Any) -> ToolSpec:
    """``do_it`` in ``module``, with its ``DoItInput`` and ``DoItOutput``."""
    models = "".join(word.capitalize() for word in name.split("_"))
    return ToolSpec(
        name=name,
        description=description,
        input=getattr(module, f"{models}Input"),
        output=getattr(module, f"{models}Output"),
        handler=getattr(module, name),
        aliases=aliases,
        **options,
    )


def _live(
    name: str,
    description: str,
    module: Any,
    *aliases: str,
    destructive: bool = False,
    idempotent: bool = False,
) -> ToolSpec:
    """A change made in KiCad when it has the board open, otherwise in the file."""
    return _spec(
        name,
        description,
        module,
        *aliases,
        mode_class="write",
        access="write-live",
        destructive=destructive,
        idempotent=idempotent,
    )


def _project(name: str, description: str) -> ToolSpec:
    """A change of the project file, refused while KiCad has the project open."""
    return _spec(name, description, netclasses, mode_class="write", access="write-project-file")


ROUTING = Toolset(
    name="routing",
    domain="routing",
    description="Nets, tracks, vias, copper zones, rule areas and net classes of a board.",
    tools=(
        _spec(
            "add_net",
            "Add a net to the net table of a closed KiCad 9 board. KiCad 10 boards have no such "
            "table: their nets come from the schematic.",
            netclasses,
            mode_class="write",
            access="write-file",
        ),
        _spec(
            "list_nets",
            "List the nets of a board with their net class, and with include_stats how many "
            "tracks, vias and zones each has and how long its tracks are.",
            nets,
            "get_nets_list",
        ),
        _live(
            "route_trace",
            "Add one straight copper track on one layer. Refuses a track that would touch copper "
            "of another net, but does not check clearance: run DRC for that.",
            tracks,
        ),
        _live(
            "route_path",
            "Add whole routes in one edit: for each net, a list of points that the track follows, "
            "changing layer (with a through via) at any point that names a new layer. Takes many "
            "routes at once and writes them all or none. Prefer it to many route_trace calls. "
            "Refuses copper of another net, but does not check clearance: run DRC for that.",
            paths,
        ),
        _live(
            "route_arc_trace",
            "Add one copper track in the shape of a circular arc through three points. Refuses to "
            "touch copper of another net.",
            tracks,
        ),
        _live(
            "route_pad_to_pad",
            "Connect two pads with a straight or L-shaped track, and with a via when they are on "
            "opposite sides. Does not route around obstacles: it refuses when the path would "
            "touch another net.",
            pads,
        ),
        _live(
            "route_differential_pair",
            "Add two parallel straight tracks on either side of a centre line. The positive net "
            "lies to the right of the direction of travel. No corners, pad connections or length "
            "matching.",
            tracks,
        ),
        _live(
            "modify_trace",
            "Change the ends, layer, width, net or solder mask opening of a track or arc. It "
            "keeps its UUID. Refuses locked tracks and contact with another net.",
            tracks,
            idempotent=True,
        ),
        _live(
            "edit_track_geometry",
            "Reshape tracks and keep them joined: round (fillet) or cut (chamfer) the corner "
            "between two segments, break a track at a point, or merge a straight chain of "
            "segments into one.",
            track_geometry,
        ),
        _live(
            "add_copper_thieving",
            "Plan dots, squares or a crosshatch of unconnected copper in the empty parts of copper "
            "layers, clear of other copper, the board edge and rule areas, to balance copper. "
            "Apply with the plan_revision of the dry run; the elements go into one group.",
            thieving,
        ),
        _live(
            "cleanup_tracks",
            "Find routing debris and, with the plan_revision of the dry run, remove it: tracks "
            "that short two nets, redundant vias, dangling tracks, zero-length segments, tracks "
            "inside a pad, and straight segments that can be merged.",
            cleanup,
            destructive=True,
            idempotent=True,
        ),
        _live(
            "delete_trace",
            "Delete tracks and arcs by UUID, the one nearest a position, or all of a net (with "
            "confirm: true). Locked tracks are skipped or refused.",
            tracks,
            destructive=True,
        ),
        _spec(
            "query_traces",
            "List tracks and arcs, filtered by net, layer, kind or area.",
            tracks,
        ),
        _spec(
            "get_board_connected_items",
            "List the copper joined to one track, via, pad or zone, through other copper and the "
            "zones' stored fills, and any copper of another net that it reaches (a short).",
            connected,
        ),
        _live(
            "edit_board_net",
            "Rename, merge or delete a net of a board by rewriting every pad, track, via and zone "
            "that carries it. Plan with the dry run, apply with its plan_revision. The schematic "
            "is not changed.",
            net_edit,
            destructive=True,
            idempotent=True,
        ),
        _spec(
            "get_net_lengths",
            "Per net: pads, vias, routed length per layer, via and pad-to-die length, total length "
            "and propagation delay, as KiCad's Net Inspector shows them; optionally the length "
            "along the copper between two pads, and a CSV file.",
            net_lengths,
        ),
        _spec(
            "summarize_net_copper",
            "Summarise the copper of one net: numbers of tracks, vias and zones, track length, "
            "layers and extent.",
            nets,
        ),
        _spec(
            "solve_copper_current",
            "Solve the DC resistance of high-current paths through a net's zone fills and vias, "
            "pad to pad, with the current share per layer, the peak A/mm per layer, power at a "
            "chosen current, and an optional density heat map PNG. Never changes the board.",
            copper_current,
        ),
        _live(
            "add_via",
            "Add a via: through, blind, buried or micro, with an optional padstack, protection, "
            "backdrill, post-machining and teardrop. Refuses to touch copper of another net.",
            vias,
        ),
        _spec(
            "query_vias",
            "List vias, filtered by net, area, drill size or lock.",
            vias,
        ),
        _spec(
            "summarize_vias",
            "Count vias by drill size and layer span. Use it for large boards instead of "
            "query_vias.",
            vias,
        ),
        _live(
            "modify_vias",
            "Move, resize or otherwise change vias in one step. Straight track ends at the centre "
            "of a moved via move along unless drag_tracks is false. All changes are made or none.",
            vias,
            "move_vias",
            "modify_via",
            idempotent=True,
        ),
        _live(
            "delete_vias",
            "Delete vias by UUID. Tracks that end on them stay and are listed.",
            vias,
            "delete_via",
            destructive=True,
        ),
        _live(
            "add_stitching_vias",
            "Plan many vias on one net, usually ground, in a grid or around parts, clear of other "
            "copper, holes, keepouts and the board edge. Apply with the plan_revision of the "
            "dry run.",
            stitching,
            "add_gnd_stitching_vias",
        ),
        _live(
            "copy_routing_pattern",
            "Copy the tracks and vias of one area to another, either by region and offset or from "
            "one group of footprints to an identical group with its nets mapped. Apply with the "
            "plan_revision of the dry run.",
            copying,
        ),
        _live(
            "set_teardrops",
            "Turn teardrops on or off on many pads and vias at once, chosen by kind, shape, net, "
            "net class or footprint. Plan with the dry run, apply with its plan_revision. KiCad "
            "makes the teardrop copper when it fills zones.",
            teardrops,
            idempotent=True,
        ),
        _live(
            "add_zone",
            "Add a copper zone (pour or plane) for a net on one or more layers, by default over "
            "the whole board. An open board is refilled by KiCad; in a closed board the zone stays "
            "unfilled until refill_zones.",
            zones,
            "add_copper_pour",
        ),
        _live(
            "add_rule_area",
            "Add a rule area (keepout) that forbids zone fill, tracks, vias, pads or footprints "
            "on copper layers, or that marks where the footprints of a sheet, component class or "
            "group belong.",
            zones,
            "add_copper_keepout",
        ),
        _live(
            "edit_zone",
            "Change the settings or outline of one copper zone: layers, net, priority, clearance, "
            "pad connection, thermal reliefs, island removal, hatching, corner smoothing and "
            "per-layer settings. Its cut-outs must stay inside a new outline.",
            zone_edit,
            idempotent=True,
        ),
        _spec(
            "list_zones",
            "List copper zones and rule areas with their settings, and with include_fill their "
            "filled polygons.",
            zones,
            "query_zones",
        ),
        _live(
            "delete_zones",
            "Delete copper zones and rule areas by UUID.",
            zones,
            destructive=True,
        ),
        _live(
            "refill_zones",
            "Recompute the fill of all zones, in KiCad when it has the board open, otherwise with "
            "kicad-cli 10 on a KiCad 10 board. action unfill removes the fills.",
            zones,
            idempotent=True,
        ),
        _project(
            "create_netclass",
            "Create a net class in the project file or change an existing one, and put nets in it. "
            "Only the values you pass are stored; the rest follow the Default class. Needs the "
            "project closed in KiCad.",
        ),
        _spec(
            "set_tuning_profile",
            "Create, change or delete a KiCad 10 tuning profile: per-layer track width, gap and "
            "propagation delay for time-domain tuning, optionally computed from the board "
            "stackup for a target impedance. Needs the project closed in KiCad.",
            tuning_profiles,
            mode_class="write",
            access="write-project-file",
            idempotent=True,
        ),
        _live(
            "set_tuning_pattern",
            "Create, update or delete a length-tuning meander on a straight segment (single "
            "track, differential pair or pair skew) to reach a target length, delay or skew, or "
            "rebuild every tuning pattern. Writes KiCad tuning-pattern generators on a closed "
            "board; live, the meander is grouped tracks.",
            tuning_pattern,
        ),
        _spec(
            "set_component_classes",
            "Define KiCad 10 component classes and the rules that put footprints in them, by "
            "reference, footprint, side, rotation, field, sheet or a rule expression, and list the "
            "footprints they match now. Needs the project closed in KiCad.",
            component_classes,
            mode_class="write",
            access="write-project-file",
            idempotent=True,
        ),
        _spec(
            "get_netclasses",
            "List the net classes of a project with their settings, patterns and the nets they "
            "apply to, and patterns that match nothing.",
            netclasses,
        ),
        _project(
            "assign_net_to_class",
            "Put nets into an existing net class, by name or by pattern. Needs the project closed "
            "in KiCad.",
        ),
        _project(
            "set_net_color",
            "Set or clear the display colour of a net. Needs the project closed in KiCad.",
        ),
    ),
)
