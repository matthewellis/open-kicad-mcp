# SPDX-License-Identifier: Apache-2.0
"""The footprint tools in real KiCads, compared with the same calls on a closed board."""

from __future__ import annotations

import shutil
from collections import Counter
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import pytest
from kipy import KiCad
from kipy.proto.board import board_commands_pb2

from open_kicad_mcp.kicad import ipc
from open_kicad_mcp.kicad.board import access, read_board
from open_kicad_mcp.kicad.board.layers import layer_to_ipc
from open_kicad_mcp.kicad.cli import run_drc
from open_kicad_mcp.kicad.discovery import private_env
from open_kicad_mcp.kicad.sandbox import KiCadSandbox, SandboxInstall
from open_kicad_mcp.kicad.sexpr import Node, build, parse_file
from tests.fixtures.generator import write_divider_project
from tests.helpers import Tools
from tests.kicad.board_fakes import context

from .test_footprint_tools import K1, K2, RESISTOR, add_user_texts, footprint

pytestmark = pytest.mark.kicad
CONNECTOR = "okm_fixture:Conn_01x03"


class Pair:
    """The same board twice: open in a private KiCad, and closed."""

    def __init__(self, tools: Tools, live: Path, file: Path, version: tuple[int, ...]) -> None:
        self.tools, self.live, self.file, self.version = tools, str(live), str(file), version

    async def both(self, tool: str, /, **arguments: Any) -> dict[str, Any]:
        """Run on both and compare everything but ids. Returns the live answer."""
        live = await self.tools.ok(tool, board=self.live, **arguments)
        file = await self.tools.ok(tool, board=self.file, **arguments)
        assert live["source"] == "live"
        assert file["source"] in ("file", "saved_file")
        assert comparable(live) == comparable(file), tool
        return live

    async def same_boards(self) -> None:
        await self.both("list_footprints", include_pads=True)
        listed = await self.both("get_footprint_pads", include_polygons=True, layer_presence=True)
        assert listed["pads"]
        await self.both("get_footprint_geometry")
        for name in {pad["reference"] for pad in listed["pads"]}:
            await self.both("get_footprint_properties", reference=name)


_DIFFERENT = {
    "uuid",
    "footprint_uuid",
    "source",
    "source_evidence",
    "sources",
    "revision",
    "undo",
    "saved",
    "fallback_reason",
    "warnings",
    "coverage",
    "plan_revision",
    "graphic_uuid",
}


def comparable(value: Any) -> Any:
    """Without ids and sources, and with lengths to 10 nm: turned positions are rounded."""
    if isinstance(value, dict):
        found = {k: comparable(v) for k, v in value.items() if k not in _DIFFERENT}  # pyright: ignore[reportUnknownVariableType]
        for name in ("Datasheet", "Description"):  # KiCad adds them to every footprint it opens
            if isinstance(found.get("fields"), dict) and not found["fields"].get(name):
                found["fields"].pop(name, None)
        if isinstance(found.get("fields"), list):
            found["fields"] = [
                f
                for f in found["fields"]
                if f["value"] or f["name"] not in ("Datasheet", "Description")
            ]
        return found
    if isinstance(value, list):
        return [comparable(v) for v in value]  # pyright: ignore[reportUnknownVariableType]
    if isinstance(value, float):
        return pytest.approx(value, abs=1e-5)
    return value


@pytest.fixture
async def pair(
    kicad_install: SandboxInstall,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    request: pytest.FixtureRequest,
) -> AsyncIterator[Pair]:
    """Parametrize indirectly with "user_texts" to give R1 and R2 texts of their own."""
    monkeypatch.setattr(access, "SEEN_LIVE", ipc.SeenLiveLatch())
    for name, value in private_env(tmp_path / "env").items():
        monkeypatch.setenv(name, value)
    version = tuple(int(n) for n in kicad_install.version.split("."))
    closed = write_divider_project(tmp_path / "closed", major=version[0]).board
    source = write_divider_project(tmp_path / "source", major=version[0]).board
    for board in (closed, source):
        prepare(board, version[0])
        if getattr(request, "param", None) == "user_texts":
            add_user_texts(str(board))
    sandbox = KiCadSandbox(kicad_install, source)
    try:
        sandbox.start()
        for name, value in sandbox.client_env.items():
            monkeypatch.setenv(name, value)
        for name in ("okm_fixture.pretty", "fp-lib-table"):
            target = sandbox.board.parent / name
            if not target.exists():
                target.symlink_to(closed.parent / name)
        tools = Tools(
            tmp_path,
            kicad_cli=str(kicad_install.cli),
            allowed_roots=(tmp_path, sandbox.board.parent),
        )
        await ready()
        yield Pair(tools, sandbox.board, closed, version)
    finally:
        sandbox.stop()


async def ready() -> None:
    """Wait until the private KiCad in the environment answers."""
    client = ipc.KiCadIpc(ipc.resolve_endpoint(), latch=ipc.SeenLiveLatch())
    assert (await client.ping(30)).responsive
    await client.close()


def prepare(board: Path, major: int) -> None:
    """On KiCad 9 the API loses schematic links, so take them away to have something to edit."""
    document = parse_file(board)
    if major == 9:
        for node in document.root.find_all("footprint"):
            for part in [n for n in node.nodes() if n.head in ("path", "sheetname", "sheetfile")]:
                node.remove(part)
    board.write_bytes(document.to_bytes())


async def test_live_edits_match_file_edits(pair: Pair, kicad_install: SandboxInstall) -> None:
    both, saved = pair.both, Path(pair.live).read_bytes()
    body = await both(
        "place_footprint", footprint=RESISTOR, reference="R9", x=130, y=90, rotation=30, value="1k"
    )
    assert (body["undo"], body["saved"]) == ({"steps": 1}, False)
    await both(
        "place_footprint_array",
        footprint=CONNECTOR,
        pattern="circular",
        x=160,
        y=100,
        count=5,
        radius=12,
        reference_prefix="J",
    )
    await both("move_footprint", reference="R1", x=118.5, y=99.25)
    await both("move_footprint", reference="R1", dx=1, dy=1, rotation=200)
    await both("rotate_footprint", reference="J1", rotation=45)
    await both("duplicate_footprint", reference="R2", offset={"x": 4.5, "y": 1}, count=2)
    await both("align_footprints", references=["R2", "R9", "R3"], axis="y", distribution="equal")
    await both("edit_footprint", reference="R1", new_reference="R77", value="47k")
    fields = {"reference": "R77", "fields": {"MPN": "ABC", "Vendor": "X"}}
    if pair.version >= (10,):
        await both("edit_footprint", **fields)
        await both("edit_footprint", reference="R77", fields={"Vendor": None, "MPN": "DEF"})
    else:  # the API of KiCad 9 drops every custom field
        error = await pair.tools.fail("edit_footprint", board=pair.live, **fields)
        assert (error["kind"], error["reason"]) == ("plan_blocked", "api_unrepresentable_item")
        assert "custom fields" in error["message"]
    await both("edit_footprint", reference="R77", locked=True)
    await both(
        "set_footprint_attributes",
        references=["R77", "J1"],
        dnp=True,
        exclude_from_bom=True,
        overrides={"clearance": 0.3, "solder_mask_margin": 0.05, "zone_connection": "solid"},
    )
    await both("set_footprint_field_visibility", visible=False)
    await both(
        "set_footprint_field_position",
        reference="J1",
        field="Value",
        x=105,
        y=97,
        rotation=90,
        size=0.8,
        visible=True,
    )
    await both("delete_footprint", reference="R4")
    await pair.same_boards()
    if pair.version >= (10,):
        jumper = {"reference": "J1", "jumper_pad_groups": [["1", "3"]]}
        await both("set_footprint_attributes", **jumper)
        group = await both("group_footprints", references=["R2", "R9"], name="PSU")
        await both("move_footprint", reference="R9", x=131, y=91)
        info = await both("get_footprint_properties", reference="R9")
        assert info["group"] == group["group"]
        await both("delete_footprint", reference="R9")
        await pair.same_boards()
    else:
        error = await pair.tools.fail(
            "group_footprints", board=pair.live, references=["R2"], name="PSU"
        )
        assert (error["kind"], error["capability"]) == ("unsupported_capability", "ipc_groups")
    assert Path(pair.live).read_bytes() == saved
    await same_drc(pair)


async def test_live_pad_edits_match_file_edits(pair: Pair) -> None:
    both = pair.both
    stack = {"shape": "circle", "size": {"x": 1.3, "y": 1.3}}
    edits: list[dict[str, Any]] = [
        {"shape": "rect", "size": {"x": 1.9, "y": 1.8}, "zone_connection": "thermal"},
        {"thermal": {"gap": 0.3, "spoke_width": 0.4}, "overrides": {"clearance": 0.25}},
        {"chamfer": {"ratio": 0.2, "corners": ["top_left", "bottom_right"]}, "rotation": 90},
        {"trapezoid_delta": {"x": 0.3, "y": 0}, "die_length": 1.5},
        {"shape": "oval", "padstack": {"mode": "front_inner_back", "layers": {"inner": stack}}},
        {"padstack": {"mode": "normal"}, "unconnected_layer_removal": "remove_except_start_end"},
        {"net": "", "allow_routed_change": True},
        {"swap_net_with": "2", "allow_routed_change": True},
    ]
    if pair.version >= (10,):
        side = {"mode": "countersink", "diameter": 2.0, "angle": 82}
        edits += [{"post_machining": {"back": side}, "die_delay": 12.5}]
        edits += [{"hole": {"shape": "oval", "size": {"x": 1.1, "y": 0.8}}}]
    for edit in edits:
        body = await both("edit_placed_pad", reference="J1", pad="1", **edit)
        assert (body["changed"], body["undo"]) == (True, {"steps": 1}), edit
    await both("edit_placed_pad", reference="J1", pad="3", type="smd")
    await both("edit_placed_pad", reference="J1", pad="2", type="npth")
    await pair.same_boards()
    await same_drc(pair)
    for edit in ({"teardrop": {}}, {"fabrication_property": "castellated"}):
        error = await pair.tools.fail(
            "edit_placed_pad", board=pair.live, reference="J1", pad="1", **edit
        )
        assert (error["kind"], error["reason"]) == ("plan_blocked", "api_unrepresentable_footprint")
    await pair.same_boards()


async def test_live_library_updates_match_file_updates(pair: Pair) -> None:
    """SC-PCB-037 and SC-PCB-051."""
    both, update = pair.both, "update_footprints_from_library"
    folders = [Path(b).parent / "okm_fixture.pretty" for b in (pair.live, pair.file)]
    text = (folders[0] / "R_0805.kicad_mod").read_text("utf-8")

    def save(name: str, content: str) -> None:
        for folder in folders:
            (folder / f"{name}.kicad_mod").write_text(content, "utf-8")

    extra = """(fp_line (start -1 1.5) (end 1 1.5) (stroke (width 0.12) (type default))
        (layer "F.SilkS"))
      (fp_poly (pts (xy -1 -1) (xy 0 -1) (xy 0 -0.5)) (stroke (width 0.1) (type solid))
        (fill yes) (layer "F.Fab"))
      (fp_text user "${REFERENCE}" (at 0 0 0) (layer "F.Fab")
        (effects (font (size 0.5 0.5) (thickness 0.08))))
      (model "${KIPRJMOD}/r.step" (offset (xyz 0 0 0.1)) (scale (xyz 1 1 1)) (rotate (xyz 0 0 90)))
      (embedded_fonts no)"""
    wide = text.replace("(embedded_fonts no)", extra).replace("(size 1 1.4)", "(size 1.1 1.5)")
    other = wide.replace('"R_0805"', '"R_other"', 1).replace("(at -1 0)", "(at -1.2 0)")
    save("R_other", other)

    replace = {"reference": "R2", "footprint": "R_other", "value": "1k"}
    error = await pair.tools.fail("replace_footprint", board=pair.live, **replace)
    assert error["reason"] == "routed_pad_moved"
    body = await both("replace_footprint", **replace, allow_routed_pad_changes=True)
    assert (body["undo"], body["uuid_changed"]) == ({"steps": 1}, False)
    await pair.same_boards()

    save("R_0805", wide)
    chosen = {"references": ["R1", "R2"]}
    plans = [await pair.tools.ok(update, board=b, **chosen) for b in (pair.live, pair.file)]
    assert [p["status"] for p in plans] == ["ready", "ready"], plans
    domains = [[c["changed_domains"] for c in p["changes"]] for p in plans]
    assert domains[0] == domains[1]
    assert domains[0][0] == ["pads", "graphics", "models"]
    for board, plan in zip((pair.live, pair.file), plans, strict=True):
        expected = plan["plan_revision"]
        done = await pair.tools.ok(
            update, board=board, **chosen, dry_run=False, expected_plan_revision=expected
        )
        assert done["status"] == "applied"
        again = await pair.tools.ok(update, board=board, **chosen)
        assert again["status"] == "noop", again
    await pair.same_boards()
    await same_drc(pair)

    if pair.version >= (10, 0, 6):
        await both("flip_footprint", reference="R1", layer="B.Cu")
        assert (await both(update, references=["R1"]))["status"] == "noop"
        move = {"reference": "R1", "footprint": "R_other", "allow_routed_pad_changes": True}
        body = await both("replace_footprint", **move)
        assert body["changed"] is True
        assert (await both(update, references=["R1"]))["status"] == "noop"
        await pair.same_boards()


async def test_live_graphic_and_model_edits_match_file_edits(pair: Pair) -> None:
    """SC-PCB-049 and SC-PCB-050."""
    both = pair.both
    for board in (pair.live, pair.file):
        folder = Path(board).parent / "okm_fixture.pretty"
        text = (folder / "R_0805.kicad_mod").read_text("utf-8")
        extra = """(fp_poly (pts (xy -1 -1) (xy 0 -1) (xy 0 -0.5)) (stroke (width 0.1) (type solid))
            (fill yes) (layer "F.Fab"))
          (model "${KIPRJMOD}/r.step" (offset (xyz 0 0 0.1)) (scale (xyz 1 1 1))
            (rotate (xyz 0 0 0)))
          (embedded_fonts no)"""
        other = text.replace("(embedded_fonts no)", extra).replace('"R_0805"', '"R_poly"', 1)
        (folder / "R_poly.kicad_mod").write_text(other, "utf-8")
    await both("rotate_footprint", reference="R2", rotation=90)  # at 30 KiCad makes a polygon
    await both("replace_footprint", reference="R2", footprint="R_poly")
    listed = await both("list_placed_footprint_graphics", reference="R2")
    assert [g["editable"] for g in listed["graphics"]] == [False, True]

    points = [{"x": -1, "y": -1}, {"x": 0.5, "y": -1}, {"x": 0.5, "y": -0.2}, {"x": -1, "y": 0}]
    for board in (pair.live, pair.file):
        found = await pair.tools.ok("list_placed_footprint_graphics", board=board, reference="R2")
        poly = next(g["uuid"] for g in found["graphics"] if g["editable"])
        body = await pair.tools.ok(
            "edit_placed_footprint_graphic", board=board, reference="R2", graphic_uuid=poly,
            points=points,
        )  # fmt: skip
        assert body["points"] == points
        assert body["changed"] is True
        assert body["undo"] == ({"steps": 1} if board == pair.live else None)
    await both("list_placed_footprint_graphics", reference="R2")

    tool = "set_placed_footprint_models"
    inspect = await both(tool, reference="R2", mode="inspect")
    revision = inspect["items"][0]["models_revision"]
    model = {"path": "${KIPRJMOD}/s.step", "rotation": {"x": 0, "y": 0, "z": 90}, "opacity": 0.4}
    await both(tool, reference="R2", mode="append", model=model, expected_models_revision=revision)
    body = await both(tool, references=["*"], mode="upsert", model={**model, "visible": False})
    assert [i["result"] for i in body["items"]] == ["added", "added", "replaced"]  # J1, R1, R2
    revision = body["items"][2]["models_revision"]
    await both(
        tool, reference="R2", mode="remove", model_index=0, expected_models_revision=revision
    )
    found = await both(tool, references=["*"], mode="inspect")
    assert [i["model_count"] for i in found["items"]] == [1, 1, 1]
    await pair.same_boards()


async def test_scn_pcb_061_live_sync_matches_file_sync(pair: Pair) -> None:
    """SC-PCB-055 and SC-PCB-061: the same plan and result live and in the file."""
    sync = "update_pcb_from_schematic"
    schematic = Path(pair.file).with_suffix(".kicad_sch")
    text = schematic.read_text("utf-8")
    schematic.write_text(text.replace('(property "Value" "10k"', '(property "Value" "22k"'))
    await pair.both("delete_footprint", reference="R2")
    plans = [
        await pair.tools.ok(sync, schematic=str(schematic), board=b) for b in (pair.live, pair.file)
    ]
    if pair.version < (10,):
        assert plans[0]["status"] == "conflict"
        codes = {d["code"] for d in plans[0]["diagnostics"]}
        assert "api_unrepresentable_footprint" in codes
        return
    assert [p["status"] for p in plans] == ["ready", "ready"]
    assert comparable(plans[0]["changes"]) == comparable(plans[1]["changes"])
    assert plans[0]["coverage"]["transport"] == "live"
    saved = Path(pair.live).read_bytes()
    for board, plan in zip((pair.live, pair.file), plans, strict=True):
        body = await pair.tools.ok(
            sync, schematic=str(schematic), board=board, dry_run=False,
            expected_plan_revision=plan["plan_revision"],
        )  # fmt: skip
        assert body["status"] == "applied"
        assert body["undo"] == ({"steps": 1} if board == pair.live else None)
    assert Path(pair.live).read_bytes() == saved  # not saved by a live apply
    await pair.same_boards()
    for board in (pair.live, pair.file):
        again = await pair.tools.ok(sync, schematic=str(schematic), board=board)
        assert again["status"] == "noop", again["changes"]


@pytest.mark.parametrize("pair", ["user_texts"], indirect=True)
async def test_live_user_text_and_mirror_match_file_edits(pair: Pair) -> None:
    """A footprint's own text on one instance (B16) and a field's mirror flag (U5)."""
    both = pair.both
    await both("move_footprint", reference="R2", dx=1, dy=0)
    error = await pair.tools.fail(
        "set_footprint_field_position",
        board=pair.live,
        reference="R1",
        user_text="K",
        visible=False,
    )
    assert (error["kind"], error["capability"]) == (
        "unsupported_capability",
        "ipc_footprint_text_visibility",
    )
    moved = await both(
        "set_footprint_field_position",
        reference="R1",
        user_text="K",
        x=121.2,
        y=99.3,
        layer="F.Fab",
        size=0.6,
    )
    assert (moved["user_text_uuid"], moved["layer"], moved["visible"]) == (K1, "F.Fab", True)
    body = await both(
        "set_footprint_field_position", reference="R1", user_text_uuid=K2, mirror=True, rotation=90
    )
    assert (body["mirrored"], body["rotation"]) == (True, 90)
    await both("move_footprint", reference="R1", dx=1, dy=0, rotation=90)
    flips = pair.version >= (10, 0, 6)
    if flips:
        await both("flip_footprint", reference="J1", layer="B.Cu")
        body = await both(
            "set_footprint_field_position", reference="J1", field="Reference", mirror=False
        )
        assert (body["layer"], body["mirrored"]) == ("B.SilkS", False)
    else:
        error = await pair.tools.fail(
            "flip_footprint", board=pair.live, reference="J1", layer="B.Cu"
        )
        assert (error["kind"], error["capability"]) == ("unsupported_capability", "flip_items")
    await pair.same_boards()
    await same_drc(pair)
    if flips:
        report, _ = await run_drc(pair.tools.server.kicad.cli_runner(), Path(pair.file))
        assert "nonmirrored_text_on_back_layer" in {v.rule for v in report.violations or ()}


async def same_drc(pair: Pair) -> None:
    """kicad-cli has to find the same problems in KiCad's own board and in our file."""
    runner = pair.tools.server.kicad.cli_runner()
    read = await read_board(context(Path(pair.live).parent), pair.live, "live")
    ours = Path(pair.file)
    copy = shutil.copytree(ours.parent, ours.parent.with_name("from_kicad")) / ours.name
    copy.write_bytes(read.board.document.to_bytes())
    found: list[Counter[str]] = []
    for board in (copy, ours):
        report, _ = await run_drc(runner, board)
        found.append(
            Counter(v.rule for v in (*(report.violations or ()), *(report.unconnected_items or ())))
        )
    assert found[0] == found[1]


async def test_live_flips_match_file_flips(pair: Pair) -> None:
    """SC-PCB-029 and SC-PCB-034."""
    tools = pair.tools
    back: dict[str, Any] = {"footprint": CONNECTOR, "reference": "J9", "layer": "B.Cu"}
    back |= {"x": 140, "y": 90, "rotation": 45}
    if pair.version < (10, 0, 6):
        saved = Path(pair.live).read_bytes()
        for tool, arguments in (
            ("place_footprint", back),
            ("flip_footprint", {"reference": "R1", "layer": "B.Cu"}),
        ):
            error = await tools.fail(tool, board=pair.live, **arguments)
            assert (error["kind"], error["required_version"]) == (
                "unsupported_capability",
                "10.0.6",
            )
        assert Path(pair.live).read_bytes() == saved
        for tool, arguments in (
            ("place_footprint", back),
            ("flip_footprint", {"reference": "R1", "layer": "B.Cu"}),
        ):
            await tools.ok(tool, board=pair.file, **arguments)
        report, _ = await run_drc(tools.server.kicad.cli_runner(), Path(pair.file))
        assert not [v for v in report.violations or () if v.rule.startswith("lib_")]
        return
    body = await pair.both("place_footprint", **back)
    assert (body["rotation"], body["layer"]) == (-45, "B.Cu")
    body = await pair.both("flip_footprint", reference="R1", layer="B.Cu")
    assert (body["changed"], body["undo"]) == (True, {"steps": 1})
    assert (await pair.both("get_footprint_properties", reference="R1"))["symbol_path"]
    body = await pair.both("flip_footprint", reference="R1", layer="B.Cu")
    assert (body["already_on_layer"], body["changed"]) == (True, False)
    items = [
        {"reference": "R1", "x": 121, "y": 100, "rotation": 10, "layer": "F.Cu"},
        {"reference": "R2", "x": 122, "y": 106, "layer": "B.Cu"},
        {"reference": "J1", "x": 108, "y": 100, "rotation": 120, "layer": "B.Cu"},
    ]
    body = await pair.both("set_footprint_placements", items=items)
    assert [i["flipped"] for i in body["items"]] == [True] * 3
    assert [i["rotation"] for i in body["items"]][::2] == [10, 120]
    await pair.same_boards()
    await same_drc(pair)


#: A model offset and rotation on each axis, as on the back-side parts of KiCad's stickhub demo.
TRANSFORMS = [
    {"offset": {"x": 0.5, "y": 0, "z": 0}},
    {"offset": {"x": 0, "y": 0.75, "z": 0}},
    {"offset": {"x": 0, "y": 0, "z": 1.25}},
    {"rotation": {"x": 90, "y": 0, "z": 0}},
    {"rotation": {"x": 0, "y": -90, "z": 0}},
    {"rotation": {"x": 0, "y": 0, "z": 30}},
    {"offset": {"x": 1, "y": -2, "z": 3}, "rotation": {"x": 10, "y": 20, "z": 30}},
]


async def test_live_flips_keep_model_transforms(pair: Pair) -> None:
    """KiCad 10.0.6 flips a footprint without changing its 3D models; the file route agrees."""
    if pair.version < (10, 0, 6):
        pytest.skip("KiCad's API can flip footprints from 10.0.6")
    tool = "set_placed_footprint_models"
    for i, transform in enumerate(TRANSFORMS):
        model = {"path": f"${{KIPRJMOD}}/m{i}.step", **transform}
        await pair.both(tool, reference="R1", mode="upsert", model=model)
    before = await pair.both(tool, reference="R1", mode="inspect")
    assert before["items"][0]["model_count"] == len(TRANSFORMS)
    for layer in ("B.Cu", "F.Cu", "B.Cu"):
        await pair.both("flip_footprint", reference="R1", layer=layer)
        after = await pair.both(tool, reference="R1", mode="inspect")
        assert after["items"][0]["models"] == before["items"][0]["models"]
    await pair.same_boards()


async def test_scn_pcb_067_live_reads_show_unsaved_edits(pair: Pair) -> None:
    tools, board = pair.tools, pair.live
    before = await tools.ok("get_footprint_pads", board=board, reference="R1")
    await tools.ok("move_footprint", board=board, reference="R1", dx=5, dy=0)
    live = await tools.ok("get_footprint_pads", board=board, reference="R1")
    saved = await tools.ok("get_footprint_pads", board=board, reference="R1", board_source="saved")
    assert (live["source"], saved["source"]) == ("live", "saved_file")
    assert live["pads"][0]["x"] == pytest.approx(before["pads"][0]["x"] + 5)
    assert saved["pads"][0]["x"] == before["pads"][0]["x"]


async def test_scn_pcb_004_other_board_open(pair: Pair) -> None:
    body = await pair.tools.ok(
        "place_footprint", board=pair.file, footprint=RESISTOR, reference="R9", x=1, y=1
    )
    assert (body["source"], body["fallback_reason"]["kind"]) == ("file", "board_not_open")
    assert Path(pair.live).name in body["fallback_reason"]["message"]
    listed = await pair.tools.ok("list_footprints", board=pair.live)
    assert listed["count"] == 3


async def test_pads_match_kicads_own_polygons(pair: Pair) -> None:
    """SC-INV-PCB-038: our outlines against KiCad's, for every shape of pad it can draw."""
    for i, angle in enumerate((0, 30)):
        place = {"footprint": RESISTOR, "reference": f"R{20 + i}", "x": 150, "y": 90 + 5 * i}
        await pair.tools.ok("place_footprint", board=pair.live, rotation=angle, **place)
    body = await pair.tools.ok(
        "get_footprint_pads", board=pair.live, include_polygons=True, layer_presence=True
    )
    kicad = KiCad()
    board = kicad.get_board()
    for pad in body["pads"]:
        for layer, ours in pad["polygons"].items():
            request = board_commands_pb2.GetPadShapeAsPolygon()
            request.board.CopyFrom(board.document)
            request.layer = layer_to_ipc(layer)
            request.pads.add().value = pad["uuid"]
            reply = board.client.send(request, board_commands_pb2.PadShapeAsPolygonResponse)
            theirs = [
                {"x": n.point.x_nm / 1e6, "y": n.point.y_nm / 1e6}
                for n in reply.polygons[0].outline.nodes
            ]
            assert area(ours) == pytest.approx(area(theirs), rel=0.005)
            for axis in ("x", "y"):
                for pick in (min, max):
                    a, b = pick(p[axis] for p in ours), pick(p[axis] for p in theirs)
                    assert a == pytest.approx(b, abs=0.006)
        question = board_commands_pb2.CheckPadstackPresenceOnLayers()
        question.board.CopyFrom(board.document)
        question.items.add().value = pad["uuid"]
        question.layers.extend([layer_to_ipc("F.Cu"), layer_to_ipc("B.Cu")])
        answer = board.client.send(question, board_commands_pb2.PadstackPresenceResponse)
        there = [e.layer for e in answer.entries if e.presence == board_commands_pb2.PSP_PRESENT]
        assert [layer_to_ipc(name) for name in pad["present_on"]] == there


def area(points: list[dict[str, float]]) -> float:
    pairs = zip(points, [*points[1:], points[0]], strict=True)
    return abs(sum(a["x"] * b["y"] - b["x"] * a["y"] for a, b in pairs)) / 2


async def test_scn_pcb_066_unrepresentable_footprint(
    kicad_install: SandboxInstall, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    if not kicad_install.version.startswith("10."):
        pytest.skip("KiCad 9 boards have no pad-to-unit map")
    version = tuple(int(n) for n in kicad_install.version.split("."))
    board = write_divider_project(tmp_path, major=10).board
    document = parse_file(board)
    add_units(document.root)
    board.write_bytes(document.to_bytes())
    sandbox = KiCadSandbox(kicad_install, board)
    try:
        sandbox.start()
        for name, value in sandbox.client_env.items():
            monkeypatch.setenv(name, value)
        await ready()
        tools = Tools(sandbox.board.parent)
        before = await tools.ok("get_board_info", board=str(sandbox.board), board_source="live")
        move = {"board": str(sandbox.board), "reference": "R1", "x": 1, "y": 1}
        if version >= (10, 0, 8):
            await tools.ok("move_footprint", **move)
            return
        error = await tools.fail("move_footprint", **move)
        assert (error["kind"], error["reasons"][0]["code"]) == (
            "plan_blocked",
            "api_unrepresentable_footprint",
        )
        after = await tools.ok("get_board_info", board=str(sandbox.board), board_source="live")
        assert after["revision"] == before["revision"]
    finally:
        sandbox.stop()


def add_units(root: Node) -> None:
    units = build("units", build("unit", build("name", "A"), build("pins", "1", "2")))
    node = footprint(root, "R1")
    node.insert_before(node.find("attr"), units)  # type: ignore[arg-type]


async def test_scn_pcb_003_board_lost_after_live_observation(
    kicad_install: SandboxInstall, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    major = int(kicad_install.version.split(".")[0])
    sandbox = KiCadSandbox(kicad_install, write_divider_project(tmp_path, major=major).board)
    sandbox.start()
    try:
        for name, value in sandbox.client_env.items():
            monkeypatch.setenv(name, value)
        board = sandbox.board
        text = board.read_bytes()
        await ready()
        tools = Tools(board.parent)
        assert (await tools.ok("get_board_info", board=str(board)))["source"] == "live"
    finally:
        sandbox.stop()
    board.parent.mkdir(parents=True, exist_ok=True)  # the sandbox removes its folder
    board.write_bytes(text)
    error = await tools.fail("move_footprint", board=str(board), reference="R1", x=1, y=1)
    assert (error["kind"], error["reason"]) == (
        "unsafe_file_fallback",
        "board_previously_observed_live",
    )
    assert board.read_bytes() == text
