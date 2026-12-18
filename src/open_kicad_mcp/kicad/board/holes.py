# SPDX-License-Identifier: Apache-2.0
"""Mounting-hole footprints: KiCad's stock ones, and generated ones (A-PCB-11)."""

from __future__ import annotations

from ..sexpr import Node, build, sym
from .geometry import snap

_SCREWS = {2.2: "M2", 3.2: "M3", 4.3: "M4", 5.3: "M5", 6.4: "M6", 8.4: "M8"}
_PLAIN = (2.0, 2.1, 2.5, 2.7, 3.0, 3.5, 3.7, 4.0, 4.5, 5.0, 5.5, 6.0, 6.5)
#: The drills (mm) that KiCad's MountingHole library has, with their library ids.
STOCK_HOLES = {
    drill: f"MountingHole:MountingHole_{drill:g}mm"
    + (f"_{_SCREWS[drill]}" if drill in _SCREWS else "")
    for drill in sorted((*_PLAIN, *_SCREWS))
}


def generated_hole(drill: float, pad_diameter: float, *, plated: bool) -> Node:
    """A footprint with one round hole, in the form that ``instantiate`` takes. It has no name."""

    def text(kind: str, value: str, y: float, layer: str) -> Node:
        font = build("font", build("size", 1, 1), build("thickness", 0.15))
        return build(
            "property",
            kind,
            value,
            build("at", 0, y, 0),
            build("layer", layer),
            build("effects", font),
        )

    def circle(layer: str, width: float) -> Node:
        return build(
            "fp_circle",
            build("center", 0, 0),
            build("end", snap(pad_diameter / 2 + 0.25), 0),
            build("stroke", build("width", width), build("type", sym("solid"))),
            build("fill", False),
            build("layer", layer),
        )

    offset = snap(pad_diameter / 2 + 1)  # from the pad, so that the mask does not clip the text
    pad = build(
        "pad",
        "1" if plated else "",
        sym("thru_hole" if plated else "np_thru_hole"),
        sym("circle"),
        build("at", 0, 0),
        build("size", snap(pad_diameter), snap(pad_diameter)),
        build("drill", snap(drill)),
        build("layers", "*.Cu", "*.Mask"),
    )
    if plated:
        pad.append(build("remove_unused_layers", False))
    return build(
        "footprint",
        "",
        build("layer", "F.Cu"),
        text("Reference", "REF**", -offset, "F.SilkS"),
        text("Value", "MountingHole", offset, "F.Fab"),
        build("attr", sym("exclude_from_pos_files"), sym("exclude_from_bom")),
        circle("F.Fab", 0.1),
        circle("F.CrtYd", 0.05),
        pad,
    )
