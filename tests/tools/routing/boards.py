# SPDX-License-Identifier: Apache-2.0
"""Boards for the routing tests: F-R2 of the acceptance scenarios and its variants."""

from __future__ import annotations

import json
import uuid
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from open_kicad_mcp.kicad.board.model import BoardDoc
from open_kicad_mcp.kicad.documents import blank_board, blank_project
from open_kicad_mcp.kicad.formats import inspect
from open_kicad_mcp.kicad.sexpr import Node, build, sym

F_R2_NETS = ("GND", "+3V3", "N1")
SMD = ("F.Cu", "F.Mask", "F.Paste")


def uid(*parts: object) -> str:
    return str(uuid.uuid5(uuid.NAMESPACE_OID, "okm-routing/" + "/".join(map(str, parts))))


class Maker:
    """Builds a board and its project file, the same on every run."""

    def __init__(self, major: int = 10, nets: Sequence[str] = (), copper: int = 2) -> None:
        doc = blank_board(major=major, copper_layers=copper)
        self.board = BoardDoc(doc, inspect(doc), "")
        self.root = doc.root
        if self.board.info.supports("net_table"):
            for name in nets:
                self.board.net_node(name)

    def add(self, head: str, *children: Any, net: str | None = None) -> str:
        """Add any top-level item and return its UUID."""
        key = uid(head, sum(1 for _ in self.root.nodes()))
        node = build(head, *children, self.board.net_node(net) if net else None)
        if head == "zone" and net and self.board.info.supports("net_table"):
            node.append(build("net_name", net))
        node.append(build("uuid", key))
        self.board.add(node)
        return key

    def outline(self, x: float, y: float, w: float, h: float) -> None:
        self.add(
            "gr_rect",
            build("start", x, y),
            build("end", x + w, y + h),
            build("stroke", build("width", 0.05), build("type", sym("default"))),
            build("fill", False),
            build("layer", "Edge.Cuts"),
        )

    def footprint(
        self,
        ref: str,
        x: float,
        y: float,
        pads: Sequence[Node],
        turn: float = 0,
        back: bool = False,
    ) -> str:
        side = "B" if back else "F"
        key = uid(ref)
        for i, pad in enumerate(pads):
            pad.append(build("uuid", uid(ref, i)))
            at = pad.find("at")
            assert at is not None
            if turn or at.get(2):
                at.set(2, ((at.get_float(2) or 0) + turn) % 360)
        self.board.add(
            build(
                "footprint",
                f"okm:{ref}",
                build("layer", f"{side}.Cu"),
                build("uuid", key),
                build("at", x, y, turn or None),
                build(
                    "property",
                    "Reference",
                    ref,
                    build("at", 0, -3, 0),
                    build("layer", f"{side}.Fab"),
                    build("uuid", uid(ref, "name")),
                    build("effects", build("font", build("size", 1, 1), build("thickness", 0.15))),
                ),
                build("attr", sym("smd")),
                *pads,
            )
        )
        return key

    def pad(
        self,
        number: str,
        x: float,
        y: float,
        w: float,
        h: float,
        net: str | None = None,
        *extra: Node,
        shape: str = "rect",
        kind: str = "smd",
        turn: float = 0,
        back: bool = False,
        drill: float = 1,
    ) -> Node:
        layers = [n.replace("F.", "B.") for n in SMD] if back else SMD
        hole = kind != "smd"
        return build(
            "pad",
            number,
            sym(kind),
            sym(shape),
            build("at", x, y, turn or None),
            build("size", w, h),
            build("drill", drill) if hole else None,
            build("layers", "*.Cu", "*.Mask") if hole else build("layers", *layers),
            *extra,
            self.board.net_node(net, pad=True) if net else None,
        )

    def chip(
        self, ref: str, x: float, y: float, one: str, two: str, turn: float = 0, back: bool = False
    ) -> str:
        """A two-pad SMD part with pads 1.55 mm apart."""
        pads = [
            self.pad(number, dx, 0, 0.8, 0.95, net, back=back)
            for number, dx, net in (("1", -0.775, one), ("2", 0.775, two))
        ]
        return self.footprint(ref, x, y, pads, turn, back)

    def track(
        self,
        net: str,
        start: tuple[float, float],
        end: tuple[float, float],
        layer: str = "F.Cu",
        width: float = 0.25,
        locked: bool = False,
        mid: tuple[float, float] | None = None,
    ) -> str:
        return self.add(
            "arc" if mid else "segment",
            build("start", *start),
            build("mid", *mid) if mid else None,
            build("end", *end),
            build("width", width),
            build("layer", layer),
            build("locked", True) if locked else None,
            net=net,
        )

    def via(
        self,
        net: str,
        x: float,
        y: float,
        size: float = 0.6,
        drill: float = 0.3,
        locked: bool = False,
        layers: tuple[str, str] | None = None,
    ) -> str:
        return self.add(
            "via",
            *([sym("blind")] if layers else []),
            build("at", x, y),
            build("size", size),
            build("drill", drill),
            build("layers", *(layers or ("F.Cu", "B.Cu"))),
            build("locked", True) if locked else None,
            net=net,
        )

    def write(self, folder: Path, name: str = "board", **net_settings: Any) -> Path:
        folder.mkdir(parents=True, exist_ok=True)
        project = json.loads(blank_project(name, major=self.board.info.major or 10))
        project["net_settings"] |= net_settings
        project["board"]["design_settings"]["rules"] = {"min_copper_edge_clearance": 0.5}
        (folder / f"{name}.kicad_pro").write_text(json.dumps(project, indent=2) + "\n")
        path = folder / f"{name}.kicad_pcb"
        path.write_bytes(self.board.document.to_bytes())
        return path


def f_r2(
    major: int = 10, *, copper: int = 2, r2_back: bool = False, r1_back: bool = False
) -> Maker:
    """F-R2, with the extra nets D_P, D_N and E1 on pads of J2."""
    made = Maker(major, (*F_R2_NETS, "/SDA", "D_P", "D_N", "E1"), copper)
    made.outline(0, 0, 50, 40)
    soic = [
        made.pad(
            str(n),
            -2.475 if n < 5 else 2.475,
            (n - 2.5) * 1.27 if n < 5 else (6.5 - n) * 1.27,
            1.95,
            0.6,
            {4: "GND", 8: "+3V3", 1: "/SDA"}.get(n),
            build("roundrect_rratio", 0.25),
            shape="roundrect",
        )
        for n in range(1, 9)
    ]
    made.footprint("U1", 25, 20, soic)
    made.chip("C1", 27, 24, "+3V3", "GND")
    made.chip("C2", 45, 35, "+3V3", "GND")
    made.chip("R1", 10, 30, "N1", "GND", back=r1_back)
    made.chip("R2", 14, 30, "N1", "+3V3", back=r2_back)
    header = [
        made.pad(str(i + 1), 0, 2.54 * i, 1.7, 1.7, net, shape="circle", kind="thru_hole")
        for i, net in enumerate(("+3V3", "GND"))
    ]
    made.footprint("J1", 2, 20, header)
    tests = [
        made.pad(str(i + 1), 2 * i, 0, 1, 1, net, shape="oval")
        for i, net in enumerate(("D_P", "D_N", "E1"))
    ]
    made.footprint("J2", 40, 3, tests)
    return made


def f_blk(major: int = 10, turn: float = 0) -> Maker:
    """F-BLK: the routed block U1/R1 and its counterpart U2/R2, 20 mm to the right."""
    made = Maker(major, ("A1", "B1", "A2", "B2", "GND"))
    made.outline(0, 0, 50, 30)
    for n, x in ((1, 10), (2, 30)):
        made.chip(f"U{n}", x, 10, f"A{n}", f"B{n}")
        made.chip(f"R{n}", x + 6, 10, f"B{n}", f"A{n}", turn=turn if n == 2 else 0)
    made.track("B1", (10.775, 10), (15.225, 10), locked=True)
    made.track("A1", (9.225, 10), (9.225, 12), width=0.3)
    made.via("A1", 9.225, 12, 0.7, 0.35)
    return made


def keepout(*points: tuple[float, float], **forbidden: bool) -> Node:
    """A rule area on all copper layers that forbids the named things."""
    names = ("tracks", "vias", "pads", "copperpour", "footprints")
    words = {n: sym("not_allowed" if forbidden.get(n) else "allowed") for n in names}
    return build(
        "zone",
        build("layers", "F.Cu", "B.Cu"),
        build("hatch", sym("edge"), 0.5),
        build("keepout", *(build(n, word) for n, word in words.items())),
        build("polygon", build("pts", *(build("xy", *p) for p in points))),
    )
