# SPDX-License-Identifier: Apache-2.0
"""Board setup, layers, drawings, groups, bulk edits, search and statistics with real KiCads."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from open_kicad_mcp.kicad.cli import run_drc
from tests.helpers import Tools
from tests.kicad.board_fakes import live_board

from .inventory_board import write_inventory_board
from .test_board_kicad import live, major, tools
from .test_board_layers import apply

__all__ = ["live", "live_board", "major", "tools"]
pytestmark = pytest.mark.kicad


def at(x: float, y: float) -> dict[str, float]:
    return {"x": x, "y": y}


async def _edit_everything(tools: Tools, board: str, major: int) -> None:
    for kind, more in (
        ("aligned", {"start": at(0, 0), "end": at(50, 0), "height": -5}),
        ("radial", {"start": at(30, 30), "end": at(32, 30)}),
        ("leader", {"start": at(5, 5), "end": at(12, 2), "format": {"override_text": "N"}}),
        ("center", {"start": at(20, 20), "end": at(22, 20)}),
    ):
        await tools.ok("add_board_dimension", board=board, kind=kind, **more)
    rect = {"kind": "rectangle", "start": at(2, 2), "end": at(6, 5), "layer": "F.SilkS"}
    await tools.ok("add_board_graphic", board=board, **rect, width=0.15)
    if major >= 10:
        await tools.ok("add_board_graphic", board=board, **rect | {"corner_radius": 0.5})
        await tools.ok("add_board_barcode", board=board, kind="qr", text="OKM", x=40, y=30)
        await tools.ok("add_board_barcode", board=board, kind="code128", text="A1", x=40, y=10)
        await tools.ok(
            "add_board_graphic", board=board, kind="point", position=at(45, 35), layer="F.Fab"
        )
    for section, values in (
        ("title_block", {"title": "T", "revision": "B", "comments": ["one"]}),
        ("via_tenting", {"back": False}),
        ("plot_settings", {"subtract_mask_from_silk": True, "gerber_precision": 5}),
        ("page", {"paper": "A3"}),
    ):
        await tools.ok("set_board_setup", board=board, section=section, values=values)
    await tools.ok(
        "edit_board_group", board=board, action="create", name="PWR", members=["U1", "C1"]
    )
    await apply(tools, "swap_board_layers", board=board, map={"F.SilkS": "B.SilkS"})
    await apply(
        tools, "batch_edit_board_items", board=board, filter={"nets": ["GND"]}, set={"width": 0.3}
    )
    await apply(tools, "delete_board_items", board=board, kinds=["tracks"], nets=["SIG"])


async def test_written_boards_load_in_kicad(tools: Tools, tmp_path: Path, major: int) -> None:
    path = write_inventory_board(tmp_path, major, layers=4)
    board = str(path)
    await _edit_everything(tools, board, major)
    report, _ = await run_drc(tools.server.kicad.cli_runner(), path)
    assert report.violations is not None
    # `kicad-cli pcb upgrade` is not used to check a save: on KiCad 10 it can hang for good.


async def test_scn_inv_pcb_023_statistics_engines(tools: Tools, tmp_path: Path, major: int) -> None:
    board = str(write_inventory_board(tmp_path, major, layers=4))
    ours = await tools.ok("get_board_statistics", board=board, engine="okm")
    auto = await tools.ok("get_board_statistics", board=board)
    if major < 10:
        assert auto["engine"] == "okm"
        assert "kicad_cli_stats_unavailable" in [w["code"] for w in auto["warnings"]]
        error = await tools.fail("get_board_statistics", board=board, engine="kicad_cli")
        assert (error["kind"], error["capability"]) == (
            "unsupported_capability",
            "cli_pcb_export_stats",
        )
        return
    assert (auto["engine"], auto["kicad_cli_version"][:2]) == ("kicad_cli", "10")
    for name in ("footprints", "pads", "vias", "drill_table", "min_track_width", "min_drill"):
        assert auto[name] == ours[name], name
    assert auto["board"]["area"] == pytest.approx(ours["board"]["area"], abs=0.01)
    assert auto["sources"]["copper_area.In1.Cu"] == "derived"
    for layer in ("F.Cu", "B.Cu"):  # KiCad approximates round pads more coarsely
        assert auto["copper_area"][layer] == pytest.approx(ours["copper_area"][layer], rel=0.02)
    holes = {"subtract_holes_from_board": True, "exclude_footprints_without_pads": True}
    cut = await tools.ok("get_board_statistics", board=board, engine="kicad_cli", **holes)
    ours_cut = await tools.ok("get_board_statistics", board=board, engine="okm", **holes)
    assert cut["board"]["area"] == pytest.approx(ours_cut["board"]["area"], abs=0.05)


# A live board -------------------------------------------------------------------------------------


async def test_live_drawings_groups_and_bulk_edits(
    live: Tools, live_board: Path, major: int
) -> None:
    board = str(live_board)
    rect = {"kind": "rectangle", "start": at(0, 0), "end": at(10, 10), "layer": "F.Cu"}
    made = await live.ok("add_board_graphic", board=board, **rect, width=0.2)
    assert made["source"] == "live"
    box = made["uuid"]
    line = await live.ok(
        "add_board_graphic",
        board=board,
        kind="line",
        start=at(20, 0),
        end=at(30, 0),
        layer="F.Cu",
    )
    hit = await live.ok("search_board", board=board, at={"x": 0, "y": 5, "radius": 0.2})
    assert hit["source"] == "live"
    assert [m["uuid"] for m in hit["matches"]] == [box]
    dimension: dict[str, Any] = {"kind": "aligned", "start": at(0, 20), "end": at(10, 20)}
    dimension["layer"] = "F.Cu"
    barcode = {"kind": "qr", "text": "OKM", "x": 40, "y": 30, "layer": "F.Cu"}
    group = {"action": "create", "name": "G", "members": [box]}
    title = {"section": "title_block", "values": {"title": "Live"}}
    if major >= 10:
        assert (await live.ok("add_board_dimension", board=board, **dimension))["source"] == "live"
        assert (await live.ok("add_board_barcode", board=board, **barcode))["source"] == "live"
        grouped = await live.ok("edit_board_group", board=board, **group)
        assert grouped["group"]["member_count"] == 1
        await live.ok("edit_board_group", board=board, action="ungroup", group="G")
        await live.ok("set_board_setup", board=board, **title)
        await live.ok("set_board_setup", board=board, **title | {"values": {"title": ""}})
    else:
        for name, arguments in (
            ("add_board_dimension", dimension),
            ("add_board_barcode", barcode),
            ("edit_board_group", group),
            ("set_board_setup", title),
        ):
            error = await live.fail(name, board=board, **arguments)
            # The title block is in the file, which KiCad holds open.
            refused = "not_permitted" if name == "set_board_setup" else "unsupported_capability"
            assert error["kind"] == refused, (name, error)
    locked = await apply(
        live, "batch_edit_board_items", board=board, filter={"uuids": [box]}, set={"locked": True}
    )
    assert locked["changed_count"] == 1
    kinds = ["graphics", "dimensions", "barcodes"]
    refused = await live.ok("delete_board_items", board=board, kinds=kinds)
    assert refused["plan"]["skipped_locked"] == [box]
    gone = await apply(live, "delete_board_items", board=board, kinds=kinds)
    assert sum(gone["deleted"].values()) == (3 if major >= 10 else 1)
    await apply(
        live, "batch_edit_board_items", board=board, filter={"uuids": [box]}, set={"locked": False}
    )
    assert line["source"] == "live"


async def test_live_update_of_a_default_stroke(live: Tools, live_board: Path) -> None:
    """KiCad stores "default" as "solid" after an update; that is not a failed change."""
    board = str(live_board)
    corners = [at(5, 5), at(8, 5), at(8, 9)]
    made = await live.ok("add_board_outline", board=board, shape="polygon", points=corners)
    uuid = made["created"][0]["uuid"]
    listed = await live.ok("list_board_graphics", board=board)
    assert [g["stroke_style"] for g in listed["graphics"]] == ["default"]
    moved = await live.ok("update_board_graphic", board=board, uuid=uuid, width=0.1)
    assert moved["source"] == "live"


async def test_mirroring_back_text_clears_kicads_drc(
    tools: Tools, tmp_path: Path, major: int
) -> None:
    path = write_inventory_board(tmp_path, major)
    board = str(path)
    runner = tools.server.kicad.cli_runner()

    async def rules() -> set[str]:
        report, _ = await run_drc(runner, path)
        return {v.rule for v in report.violations or ()}

    text = await tools.ok(
        "add_board_text", board=board, text="BACK", x=25, y=20, layer="B.SilkS", mirror=False
    )
    assert "nonmirrored_text_on_back_layer" in await rules()
    await tools.ok("update_board_graphic", board=board, uuid=text["uuid"], mirrored=True)
    assert "nonmirrored_text_on_back_layer" not in await rules()


async def test_live_text_mirror_and_justify(live: Tools, live_board: Path) -> None:
    """The shared sandbox board has only copper and Edge.Cuts, so B.Cu stands for a back layer."""
    board = str(live_board)
    text = await live.ok(
        "add_board_text", board=board, text="M", x=5, y=5, layer="B.Cu", mirror=False
    )
    body = await live.ok(
        "update_board_graphic", board=board, uuid=text["uuid"], mirrored=True, justify="left"
    )
    assert body["source"] == "live"
    assert (body["graphic"]["mirrored"], body["graphic"]["justify"]) == (True, "left")
    assert sorted(body["changed_fields"]) == ["justify", "mirrored"]
    listed = await live.ok("list_board_graphics", board=board, uuids=[text["uuid"]])
    assert (listed["graphics"][0]["mirrored"], listed["graphics"][0]["justify"]) == (True, "left")
    await live.ok("delete_board_graphics", board=board, uuids=[text["uuid"]])


async def test_reannotation_keeps_parity_and_netlist(
    tools: Tools, tmp_path: Path, major: int
) -> None:
    from open_kicad_mcp.kicad.cli import Output
    from open_kicad_mcp.kicad.sexpr import parse
    from tests.fixtures.generator import write_divider_project

    project = write_divider_project(tmp_path / "p", major=major)
    runner = tools.server.kicad.cli_runner()

    async def parity() -> list[str]:
        report, _ = await run_drc(runner, project.board, schematic_parity=True)
        assert report.schematic_parity is not None
        return sorted(v.description for v in report.schematic_parity)

    async def netlist() -> dict[str, str]:
        """Symbol uuid to reference, as KiCad's netlist of the schematic has them."""
        out = Output("n.net")
        result = await runner.run(["sch", "export", "netlist", "--output", out, project.schematic])
        root = parse(result.contents["n.net"]).root
        return {
            (c.value_of("tstamps") or ""): c.value_of("ref") or ""
            for c in root.walk()
            if c.head == "comp"
        }

    before_parity, before_netlist = await parity(), await netlist()
    plan = await tools.ok(
        "reannotate_board", board=str(project.board), direction="bottom_to_top_left_to_right"
    )
    await tools.ok(
        "reannotate_board",
        board=str(project.board),
        direction="bottom_to_top_left_to_right",
        dry_run=False,
        expected_plan_revision=plan["plan_revision"],
    )
    assert await parity() == before_parity
    after = await netlist()
    swapped = {"R1": "R2", "R2": "R1"}
    assert after == {k: swapped.get(v, v) for k, v in before_netlist.items()}
    board = parse(project.board.read_bytes()).root
    for footprint in board.find_all("footprint"):
        reference = next(p for p in footprint.find_all("property") if p.get(0) == "Reference")
        assert after[(footprint.value_of("path") or "").strip("/")] == reference.get(1)


async def test_copies_load_in_kicad(tools: Tools, tmp_path: Path, major: int) -> None:
    from .inventory_board import uid

    path = write_inventory_board(tmp_path / "a", major)
    other = write_inventory_board(tmp_path / "b", major)
    await apply(
        tools,
        "copy_board_items",
        board=str(path),
        selection={"uuids": [uid("R1"), uid("R2"), uid("sig1"), uid("sig2")]},
        offset=at(20, 0),
        net_map={"SIG": "SIG2"},
    )
    await apply(
        tools,
        "copy_board_items",
        board=str(path),
        source_board=str(other),
        selection={"references": ["C1"]},
        reference_point=at(20, 10),
        place_at=at(40, 30),
        rotation=45,
    )
    report, _ = await run_drc(tools.server.kicad.cli_runner(), path)
    assert report.violations is not None
    stats = await tools.ok("get_board_statistics", board=str(path), engine="okm")
    assert stats["footprints"]["total"] == 8


async def test_tables_load_and_plot_in_kicad(tools: Tools, tmp_path: Path, major: int) -> None:
    if major < 10:
        pytest.skip("board tables are KiCad 10")
    path = write_inventory_board(tmp_path / "a", major, layers=4)
    plain = write_inventory_board(tmp_path / "b", major, layers=4)
    board = str(path)
    for content in ("stackup", "drill_table", "board_characteristics"):
        await tools.ok(
            "set_board_table", board=board, action="create", content=content, origin=at(60, 0)
        )
    made = await tools.ok(
        "set_board_table",
        board=board,
        action="create",
        cells=[["A", "B"], ["1", "2"]],
        origin=at(0, 50),
        merge=[{"row": 0, "col": 0, "cols": 2}],
    )
    await tools.ok("set_board_table", board=board, action="edit", uuid=made["uuid"], header=False)
    report, _ = await run_drc(tools.server.kicad.cli_runner(), path)
    assert report.violations is not None
    sizes = []
    for source in (plain, path):
        out = tmp_path / f"{source.parent.name}.svg"
        await tools.ok(
            "export_pcb_svg",
            board=str(source),
            output=str(out),
            layers=["Cmts.User"],
            exclude_drawing_sheet=True,
        )
        sizes.append(out.read_text().count("<path"))
    assert sizes[1] > sizes[0] + 50  # KiCad drew the tables' lines and text


async def test_transformed_shapes_load_in_kicad(tools: Tools, tmp_path: Path, major: int) -> None:
    from .inventory_board import uid

    path = write_inventory_board(tmp_path, major)
    board = str(path)
    edges = [uid(f"edge{i}") for i in range(4)]
    await apply(tools, "transform_board_shapes", board=board, items=edges, operation="fillet",
                radius=3)  # fmt: skip
    squares = []
    for x in (10, 15):
        points = [at(x, x), at(x + 10, x), at(x + 10, x + 10), at(x, x + 10)]
        done = await tools.ok("add_board_graphic", board=board, kind="polygon", points=points,
                              layer="Dwgs.User", width=0.1)  # fmt: skip
        squares.append(done["uuid"])
    await apply(tools, "transform_board_shapes", board=board, items=squares, operation="merge",
                keep_originals=True)  # fmt: skip
    await apply(tools, "transform_board_shapes", board=board, items=squares[:1],
                operation="convert", convert_to="zone", net="GND", layer="F.Cu")  # fmt: skip
    hole = [at(20, 20), at(25, 20), at(25, 25), at(20, 25)]
    await apply(tools, "transform_board_shapes", board=board, items=[uid("zone")],
                operation="add_cutout", outline=hole)  # fmt: skip
    report, _ = await run_drc(tools.server.kicad.cli_runner(), path)
    assert report.violations is not None
    assert not [v for v in report.violations if v.rule == "invalid_outline"]
    kicad = await tools.ok("get_board_statistics", board=board, engine="kicad_cli")
    okm = await tools.ok("get_board_statistics", board=board, engine="okm")
    assert kicad["board"]["area"] == pytest.approx(okm["board"]["area"], abs=0.1)


async def test_created_stackup_is_read_by_kicad(tools: Tools, tmp_path: Path) -> None:
    import re

    from open_kicad_mcp.kicad.documents import blank_board

    path = tmp_path / "new.kicad_pcb"
    path.write_bytes(blank_board(major=10, copper_layers=4).to_bytes())
    board = str(path)
    await tools.ok("set_stackup_layer", board=board, layer="dielectric 2", thickness=1.0,
                   create_stackup=True)  # fmt: skip
    out = tmp_path / "new.xml"
    await tools.ok("export_ipc2581", board=board, output=str(out))
    found = dict(re.findall(r'layerOrGroupRef="([^"]+)" thickness="([0-9.]+)"', out.read_text()))
    assert float(found["DIELECTRIC_1"]) == pytest.approx(0.48)
    assert float(found["DIELECTRIC_2"]) == pytest.approx(1.0)
    assert float(found["F.Mask"]) == pytest.approx(0.01)
    report, _ = await run_drc(tools.server.kicad.cli_runner(), path)
    assert report.violations is not None


async def test_set_board_stackup_is_read_by_kicad(tools: Tools, tmp_path: Path) -> None:
    import re

    from open_kicad_mcp.kicad.documents import blank_board

    path = tmp_path / "new.kicad_pcb"
    path.write_bytes(blank_board(major=10, copper_layers=4).to_bytes())
    prepreg = {"type": "prepreg", "thickness": 0.2104, "material": "7628", "epsilon_r": 4.4}
    await apply(
        tools,
        "set_board_stackup",
        board=str(path),
        copper_oz={"outer": 2, "inner": 1},
        dielectrics=[prepreg, {"type": "core", "thickness": "remainder"}, prepreg],
        finish="ENIG",
        board_thickness=1.6,
    )
    out = tmp_path / "new.xml"
    await tools.ok("export_ipc2581", board=str(path), output=str(out))
    text = out.read_text()
    found = dict(re.findall(r'layerOrGroupRef="([^"]+)" thickness="([0-9.]+)"', text))
    assert float(found["F.Cu"]) == float(found["B.Cu"]) == pytest.approx(0.07)
    assert float(found["In1.Cu"]) == pytest.approx(0.035)
    assert float(found["DIELECTRIC_1"]) == pytest.approx(0.2104)
    assert float(found["DIELECTRIC_2"]) == pytest.approx(0.9492)
    kinds = dict(re.findall(r'<Layer name="(DIELECTRIC_\d)" layerFunction="(\w+)"', text))
    assert kinds == {
        "DIELECTRIC_1": "DIELPREG",
        "DIELECTRIC_2": "DIELCORE",
        "DIELECTRIC_3": "DIELPREG",
    }
    assert 'overallThickness="1.60"' in text
    assert "ENIG" in text


async def test_live_copy(live: Tools, live_board: Path) -> None:
    board = str(live_board)
    line = {"kind": "line", "start": at(0, 0), "end": at(5, 0), "layer": "F.Cu"}
    made = await live.ok("add_board_graphic", board=board, **line)
    done = await apply(
        live, "copy_board_items", board=board, selection={"uuids": [made["uuid"]]}, offset=at(0, 3)
    )
    assert done["source"] == "live"
    assert done["plan"]["counts"] == {"graphic": 1}
    listed = await live.ok("list_board_graphics", board=board)
    assert len(listed["graphics"]) == 2
