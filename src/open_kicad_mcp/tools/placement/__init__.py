# SPDX-License-Identifier: Apache-2.0
"""Tool domain: placement. Spec: docs/spec/01-tools/placement.md."""

from __future__ import annotations

from typing import Any

from open_kicad_mcp.toolsets import Toolset, ToolSpec

from . import checks, planners, replicate, rule_areas, scoring


def _spec(
    name: str,
    description: str,
    module: Any,
    *aliases: str,
    write: bool = False,
    idempotent: bool = True,
    destructive: bool = False,
) -> ToolSpec:
    models = "".join(word.capitalize() for word in name.split("_"))
    options: dict[str, Any] = {"mode_class": "write", "access": "write-live"} if write else {}
    return ToolSpec(
        name=name,
        description=description,
        input=getattr(module, f"{models}Input"),
        output=getattr(module, f"{models}Output"),
        handler=getattr(module, name),
        aliases=aliases,
        idempotent=idempotent,
        destructive=destructive,
        **options,
    )


PLACEMENT = Toolset(
    name="placement",
    domain="placement",
    description="Score a placement, check courtyards and clearances, estimate the ratsnest, and "
    "plan moves, decoupling rows and BGA fanouts.",
    tools=(
        _spec(
            "score_placement",
            "Score the placement from 0 to 100, with a verdict. Courtyard overlaps and parts off "
            "the board fail it; far connectors and decoupling capacitors cost points. Courtyard "
            "findings are confirmed with KiCad's DRC when the boxes alone cannot decide.",
            scoring,
        ),
        _spec(
            "place_decoupling_caps",
            "Plan a row of the named capacitors beside an IC, and apply it with the plan_revision. "
            "Blocked when the score would not improve.",
            planners,
            write=True,
        ),
        _spec(
            "plan_bga_fanout",
            "Plan a via and a short track for each inner pad of a ball-grid footprint, and apply "
            "it with the plan_revision. Blocked where new copper would touch another net.",
            planners,
            write=True,
            idempotent=False,
        ),
        _spec(
            "plan_placement",
            "Plan positions for many footprints: grouped packs them by sheet or net clusters, "
            "connectivity shortens their connections. Locked parts never move. Apply with the "
            "plan_revision. Tracks are not moved.",
            planners,
            "auto_place_from_schematic",
            "refine_placement_force_directed",
            "suggest_placement",
            "hierarchical_place",
            write=True,
        ),
        _spec(
            "check_placement_clearance",
            "Find pairs of footprints whose bodies, courtyards, silkscreen, text, keep-outs or pad "
            "areas overlap, by their boxes. Fast, but no copper DRC.",
            checks,
        ),
        _spec(
            "check_courtyard_overlaps",
            "Find courtyards that overlap and parts that pass the board edge, also for positions "
            "that the parts do not have yet. Says which overlaps KiCad's DRC reports.",
            checks,
        ),
        _spec(
            "get_ratsnest",
            "Estimate the unrouted connections of each net as the shortest lines between its pads, "
            "with their lengths. Optionally counts pads joined by tracks and vias as joined.",
            checks,
            "estimate_airwire_lengths",
        ),
        _spec(
            "generate_placement_rule_areas",
            "Plan one placement rule area around the footprints of each sheet instance, component "
            "class or group, as KiCad's Generate Placement Rule Areas does, and apply it with the "
            "plan_revision. Re-running on an unchanged board changes nothing.",
            rule_areas,
            write=True,
        ),
        _spec(
            "replicate_layout",
            "Repeat the layout of one channel (a reused sheet, a rule area or a list of "
            "footprints) on the others, as KiCad's Repeat Layout does: footprints are matched by "
            "symbol path, then by their connections, and moved; tracks and vias, and optionally "
            "zones and drawings, are copied onto the target's nets. Apply with the plan_revision.",
            replicate,
            write=True,
            destructive=True,
        ),
    ),
)

TOOLSETS: list[Toolset] = [PLACEMENT]
