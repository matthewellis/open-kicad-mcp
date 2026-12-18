# SPDX-License-Identifier: Apache-2.0
"""KiCad 9 and 10 load every footprint the authoring tools write, and keep all of it.

kicad-cli runs with private folders, one at a time. ``fp upgrade --force`` loads a footprint and
writes it again, so anything KiCad did not understand is missing from its copy.
"""

from __future__ import annotations

import re
import subprocess
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest
from PIL import Image

from open_kicad_mcp.kicad.discovery import private_env
from open_kicad_mcp.kicad.documents import blank_footprint
from open_kicad_mcp.kicad.footprint_edit import item_id
from open_kicad_mcp.kicad.sandbox import SandboxInstall
from open_kicad_mcp.kicad.sexpr import Node, parse_file
from tests.helpers import Tools

from .test_editing_footprints import (
    BARCODES,
    EVERY_GRAPHIC,
    GRAPHICS,
    METADATA,
    MODELS,
    PAD,
    SAMPLE,
    STACK,
    VERSIONS,
)

pytestmark = pytest.mark.kicad


class Kicad:
    def __init__(self, install: SandboxInstall, work: Path) -> None:
        self.install, self.work = install, work
        self.major = int(install.version.split(".")[0])

    def cli(self, *args: str | Path) -> None:
        done = subprocess.run(
            [str(self.install.cli), *map(str, args)],
            env=private_env(self.work / "env"),
            capture_output=True,
            text=True,
            timeout=90,
            check=False,
        )
        assert done.returncode == 0, done.stdout + done.stderr

    def rewrite(self, library: Path) -> dict[str, Node]:
        """Export each footprint as SVG, and return KiCad's own copy of each."""
        names = {path.stem for path in library.glob("*.kicad_mod")}
        svg, copy = self.work / "svg", self.work / "copy.pretty"
        svg.mkdir()
        self.cli("fp", "export", "svg", "-o", svg, library)
        assert {path.stem for path in svg.glob("*.svg")} == names
        self.cli("fp", "upgrade", "--force", "-o", copy, library)
        assert {path.stem for path in copy.glob("*.kicad_mod")} == names
        return {name: parse_file(copy / f"{name}.kicad_mod").root for name in names}


@pytest.fixture
def kicad(kicad_install: SandboxInstall, tmp_path: Path) -> Kicad:
    return Kicad(kicad_install, tmp_path)


@pytest.fixture(params=[9, 10], ids=lambda major: f"format-{major}")
def major(request: pytest.FixtureRequest, kicad: Kicad) -> int:
    if request.param > kicad.major:
        pytest.skip("KiCad 9 cannot load the KiCad 10 format")
    return request.param


def key(node: Node) -> str | None:
    # A table in the KiCad 9 format has no id. KiCad 10 gives it a new one, but keeps its cells'.
    cells = node.find("cells")
    return item_id(next(cells.nodes()) if cells is not None else node)


def by_uuid(root: Node) -> dict[str, Node]:
    return {uuid: n for n in root.nodes() if (uuid := key(n)) is not None}


def lost(ours: Node, theirs: Node) -> list[str]:
    """Items and tokens of ours that KiCad's copy lacks."""
    copies, missing = by_uuid(theirs), list[str]()
    for uuid, node in by_uuid(ours).items():
        if uuid not in copies:
            missing.append(f"{node.head} {uuid}")
            continue
        heads = {n.head for n in copies[uuid].walk()}
        missing += [f"{node.head}: {h}" for n in node.walk() if (h := n.head) not in heads]
    top = {n.head for n in theirs.nodes()}
    return missing + [n.head for n in ours.nodes() if n.head not in top]


async def test_blank_footprint_loads(kicad: Kicad, major: int) -> None:
    library = kicad.work / "B.pretty"
    library.mkdir()
    (library / "Blank.kicad_mod").write_bytes(blank_footprint("Blank", major=major).to_bytes())
    assert kicad.rewrite(library)["Blank"].get(0) == "Blank"


async def test_new_footprints_load(tools: Tools, kicad: Kicad, major: int) -> None:
    library = kicad.work / "N.pretty"
    library.mkdir()
    (library / "Blank.kicad_mod").write_bytes(blank_footprint("Blank", major=major).to_bytes())
    smd = {"type": "smd", "y": 0, "width": 0.6, "height": 0.5}
    hole = {"type": "thru_hole", "y": 0, "width": 1.6, "height": 1.6, "drill": 0.8}
    pads: dict[str, list[dict[str, Any]]] = {
        "Chip": [{"number": "1", "x": -0.5, **smd}, {"number": "2", "x": 0.5, **smd}],
        "Round": [{"number": "1", "x": 0, **smd, "shape": "roundrect"}],
        "Holes": [
            {"number": "1", "x": 0, **hole, "shape": "rect"},
            {"number": "2", "x": 2.54, **hole, "shape": "circle"},
        ],
    }
    for name, items in pads.items():
        made = await tools.ok("create_footprint", library=str(library), name=name, pads=items)
        assert made["format_version"] == VERSIONS[major]
    picture = kicad.work / "logo.png"
    image = Image.new("L", (60, 40), 255)
    image.paste(0, (5, 5, 50, 35))
    image.paste(255, (20, 15, 30, 25))
    image.save(picture)
    for name, layer in (("Logo", "F.SilkS"), ("Back", "B.SilkS")):
        await tools.ok(
            "create_footprint_from_image",
            library=str(library),
            name=name,
            image=str(picture),
            width=10,
            layer=layer,
        )
    copies = kicad.rewrite(library)
    for name, theirs in copies.items():
        ours = parse_file(library / f"{name}.kicad_mod").root
        assert lost(ours, theirs) == [], name


async def test_edited_footprint_loads(tools: Tools, kicad: Kicad, major: int) -> None:
    library = kicad.work / "E.pretty"
    library.mkdir()
    path = library / "Sample.kicad_mod"
    # KiCad refuses the unknown token, which is there for the byte-for-byte tests.
    text = (SAMPLE % VERSIONS[major]).replace('  (future_token  1.50 (nested "x"))\n', "")
    # It also gives new ids to items whose id is not a real UUID.
    path.write_text(re.sub(r'(?<=uuid ")[^"]+', lambda _: str(uuid4()), text))
    ten = major >= 10

    async def edit(tool: str, **arguments: Any) -> dict[str, Any]:
        return await tools.ok(tool, footprint=str(path), **arguments)

    new: dict[str, Any] = {"action": "add", "y": 10, "width": 1, "height": 1}
    smd = {**new, "pad_type": "smd"}
    line = {"type": "line", "start": {"x": 0, "y": 0}, "end": {"x": 2, "y": 0}, "stroke_width": 1}
    shapes: list[dict[str, Any]] = [
        {"shape": "roundrect", "roundrect_rratio": 0.1},
        {"chamfer": {"ratio": 0.2, "corners": ["top_left", "bottom_right"]}},
        {"trapezoid_delta": {"x": 0.2, "y": 0}},
        {"custom_shape": {"anchor": "rect", "primitives": [line]}},
        {
            "shape": "oval",
            "die_length": 2,
            "fabrication_property": "bga",
            "overrides": {"clearance": 0.2, "paste_margin": 0.1, "thermal_spoke_angle": 45},
        },
    ]
    if ten:
        shapes.append({"shape": "rect", "die_delay": 3})
    for i, shape in enumerate(shapes):
        await edit(PAD, pad=str(20 + i), x=2 * i, **smd, **shape)
    array = {"count": 6, "columns": 3, "pitch": {"x": 2, "y": 2}, "numbering": "bga", "start": "A1"}
    await edit(PAD, pad="A1", x=0, **{**smd, "y": 20}, shape="circle", array=array)
    layers = {"inner": {**STACK, "width": 1.8, "height": 1.8}}
    await edit(PAD, pad="2", padstack={"mode": "front_inner_back", "layers": layers})
    if ten:
        machining = {"front": {"mode": "counterbore", "diameter": 1.5, "depth": 0.5}}
        await edit(PAD, pad="2", post_machining=machining)
        backdrill = {"side": "bottom", "diameter": 1.5, "must_cut_layer": "In2.Cu"}
        await edit(PAD, pad="2", backdrill=backdrill)

    Image.new("RGB", (30, 20), "red").save(kicad.work / "i.jpg")
    picture = {"type": "image", "path": str(kicad.work / "i.jpg"), "x": 0, "y": 0}
    graphics = [*EVERY_GRAPHIC, picture, *(BARCODES if ten else [])]
    await edit(GRAPHICS, layer="F.SilkS", mode="append", graphics=graphics)
    if ten:
        await edit(GRAPHICS, layer="In1.Cu", mode="append", graphics=EVERY_GRAPHIC[:1])
    shapes4 = {"stroke_width": 0.1, "type": "line"}
    corners = [{"x": 0, "y": 0}, {"x": 4, "y": 0}, {"x": 4, "y": 3}, {"x": 0, "y": 3}]
    sides = [{**shapes4, "start": corners[i - 1], "end": corners[i]} for i in range(4)]
    await edit(GRAPHICS, layer="F.Fab", mode="append", graphics=sides)
    assert (await edit(GRAPHICS, layer="F.Fab", mode="cleanup"))["cleanup"]["rectangles_created"]
    square = {"stroke_width": 0, "fill": "solid", "type": "rect"}
    square |= {"start": {"x": 0, "y": 2.8}, "end": {"x": 2, "y": 3.2}}
    await edit(GRAPHICS, layer="F.Cu", mode="append", graphics=[square])
    merged = await edit(GRAPHICS, layer="F.Cu", mode="cleanup", merge_into_pads=True)
    assert merged["cleanup"]["merged_into_pads"] == 1

    await edit(
        METADATA,
        description='New "text"',
        tags=["a", "b"],
        attributes=["smd", "exclude_from_bom", "dnp"],
        net_tie_pad_groups=["1, 2"],
        fields={"MPN": {"value": "RC0402"}},
        overrides={
            "clearance": 0.2,
            "solder_mask_margin": 0.05,
            "paste_margin": -0.05,
            "paste_ratio": -0.1,
            "zone_connection": "solid",
        },
        layers={"private_layers": ["User.2"]},
    )
    if ten:
        await edit(
            METADATA,
            jumper_pad_groups=[["1", "2"]],
            duplicate_pad_numbers_are_jumpers=True,
            layers={"copper_mode": "four", "user_layers": ["User.1"]},
        )
    models = [
        {"path": "${KIPRJMOD}/a.step", "offset": {"x": 1}, "rotate": {"z": 90}, "opacity": 0.5},
        {"path": "b.wrl", "hidden": True},
    ]
    await edit(MODELS, mode="append", models=models)

    theirs = kicad.rewrite(library)["Sample"]
    ours = parse_file(path).root
    assert lost(ours, theirs) == []
    before = await tools.ok("get_footprint_info", footprint=str(path))
    copy = kicad.work / "copy.pretty/Sample.kicad_mod"
    after = await tools.ok("get_footprint_info", footprint=str(copy))
    for key in ("pads", "models", "attributes", "description", "tags"):
        assert before[key] == after[key], key
